"""Member-scoped, expiring confirmations and upstream QQ flash-transfer workflow."""

import asyncio
import hashlib
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from ..cards.views import clean_text
from ..commands import Command, CommandKind, command_text, match_rcon_target, match_server
from ..config import GroupConfig, ServerConfig
from ..integrations.http import ExternalHTTP
from ..integrations.panel import PanelClient, PanelError, selection
from ..integrations.rcon import RCONClient
from ..qq.protocol import GroupMessage
from ..qq.replies import ReplySession
from .downloads import DownloadTracker, bounded_text
from .flash import PanelFiles, Submission, file_prompt, multi_receipt

logger = logging.getLogger(__name__)

RCON_TEXT_MAX_CHARS = 200
FLASH_DENIED = "权限不足：本群仅管理员可使用 QQ 闪传。"


def _can_flash_transfer(group: GroupConfig, message: GroupMessage) -> bool:
    return (
        message.group_openid == group.group_openid
        and bool(message.member_openid.strip())
        and (message.member_openid in group.admin_openids or group.allow_non_admin_flash_transfer)
    )


@dataclass(repr=False)
class PendingOperation:
    stage: str
    servers: tuple[ServerConfig, ...] = ()
    server: ServerConfig | None = None
    command: str = ""
    share_url: str = ""
    panels: list[PanelFiles] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None
    token: object = field(default_factory=object)


class ManagementService:
    def __init__(self, http: ExternalHTTP, rcon: RCONClient | None = None):
        self.http = http
        self.downloads = DownloadTracker(http)
        self.rcon = rcon or RCONClient()
        self._sessions: dict[tuple[str, str], PendingOperation] = {}
        self._timeouts: set[asyncio.Task] = set()
        self._generation = 0

    def has_session(self, message: GroupMessage) -> bool:
        pending = self._sessions.get((message.group_openid, message.member_openid))
        return pending is not None and pending.timer is not None

    def flash_choice(self, message: GroupMessage) -> object | None:
        pending = self._sessions.get((message.group_openid, message.member_openid))
        if pending and pending.timer and pending.stage in {"server", "files"}:
            return pending.token
        return None

    def reconfigure(self, groups: list[GroupConfig], http: ExternalHTTP) -> None:
        self.http = http
        self.downloads.reconfigure(groups, http)
        self._generation += 1
        for pending in self._sessions.values():
            if pending.timer:
                pending.timer.cancel()
        self._sessions.clear()

    def cancel_all(self) -> None:
        self.reconfigure([], self.http)

    async def close(self) -> None:
        self.cancel_all()
        await self.downloads.close()
        for task in self._timeouts:
            task.cancel()
        await asyncio.gather(*self._timeouts, return_exceptions=True)
        self._timeouts.clear()

    async def progress(
        self,
        group: GroupConfig,
        message: GroupMessage,
        reply: ReplySession,
        server: ServerConfig | None,
        filename: str,
    ) -> None:
        if not _can_flash_transfer(group, message):
            await reply.text(FLASH_DENIED)
            return
        generation = self._generation
        text = await self.downloads.progress(group, message.member_openid, server, filename)
        if generation != self._generation or not _can_flash_transfer(group, message):
            text = "配置已变更，请重新查询。"
        await reply.text(text)

    def _pop(self, message: GroupMessage) -> PendingOperation | None:
        pending = self._sessions.pop((message.group_openid, message.member_openid), None)
        if pending and pending.timer:
            pending.timer.cancel()
            pending.timer = None
        return pending

    @contextmanager
    def _preparing(
        self, message: GroupMessage, pending: PendingOperation
    ) -> Iterator[tuple[str, str]]:
        # Reserve the member's slot while parsing or sending QQ prompts. A newer
        # command can supersede it, but selections are accepted only after delivery.
        key = message.group_openid, message.member_openid
        if len(self._sessions) >= 64:
            raise ValueError("当前等待操作过多，请稍后重试。")
        self._sessions[key] = pending
        try:
            yield key
        finally:
            if self._sessions.get(key) is pending:
                self._sessions.pop(key)

    async def _prompt(
        self, message: GroupMessage, reply: ReplySession, text: str, pending: PendingOperation
    ) -> None:
        generation = self._generation
        with self._preparing(message, pending) as key:
            await reply.text(text)
            if generation != self._generation:
                await reply.text("配置已变更，已取消")
                return
            if self._sessions.get(key) is not pending:
                return
        self._sessions[key] = pending

        async def notify():
            try:
                await reply.text("超时取消")
            except Exception:
                logger.warning("操作超时通知发送失败")

        def expire():
            if self._sessions.get(key) is pending:
                self._sessions.pop(key)
                task = asyncio.create_task(notify())
                self._timeouts.add(task)
                task.add_done_callback(self._timeouts.discard)

        pending.timer = asyncio.get_running_loop().call_later(30, expire)

    @staticmethod
    def _audit(message: GroupMessage, action: str, success: bool) -> None:
        identity = hashlib.sha256(
            f"{message.group_openid}:{message.member_openid}:{message.message_id}".encode()
        ).hexdigest()[:12]
        logger.info("管理操作 %s action=%s success=%s", identity, action, success)

    async def start(
        self,
        command: Command,
        group: GroupConfig,
        message: GroupMessage,
        reply: ReplySession,
        *,
        timeout_seconds: float = 90,
    ) -> None:
        self._pop(message)
        server, text = None, ""
        if command.kind == CommandKind.RCON:
            server, text = match_rcon_target(group.servers, command.argument)
            if server is None:
                return
        elif command.kind == CommandKind.RESTART:
            server, text = match_server(group.servers, command.argument), "_restart"
            if server is None:
                return
        if command.kind == CommandKind.FLASH:
            if not _can_flash_transfer(group, message):
                await reply.text(FLASH_DENIED)
                return
            servers = tuple(s.model_copy() for s in group.servers if s.panel_url and s.panel_token)
            if not servers:
                await reply.text("本群暂无可用的闪传服务器，请联系管理员配置面板地址和凭据。")
                return
            prompt = (
                "检测到 QQ 闪传链接，请选择要上传的服务器"
                "（回复序号，如 1 或 1,2,3,4，支持中文逗号；回复“全部”选择全部；"
                "输入其他内容取消，30 秒内有效）：\n"
                + "\n".join(f"{i}. {clean_text(s.name)}" for i, s in enumerate(servers, 1))
            )
            await self._prompt(
                message,
                reply,
                prompt,
                PendingOperation("server", servers=servers, share_url=command.argument),
            )
            return
        if message.member_openid not in group.admin_openids:
            await reply.text("权限不足：您不在管理员列表中。")
            return
        if command.kind != CommandKind.RESTART:
            if server is None:
                return
            if not text:
                await reply.text("请输入要执行的指令。")
                return
            if len(text.encode("utf-8")) > 4000 or any(ord(char) < 32 for char in text):
                await reply.text("指令格式错误。")
                return
        if not server.rcon_password:
            action = "重启" if command.kind == CommandKind.RESTART else "指令"
            await reply.text(f"服务器 {server.name} 未配置 RCON 密码，无法执行{action}。")
            return
        if command.kind == CommandKind.RCON:
            await self._execute_rcon(server, text, message, reply, timeout_seconds=timeout_seconds)
            return
        prompt = f"确认重启 {clean_text(server.name)}？"
        await self._prompt(
            message,
            reply,
            prompt + "（回复“确认”执行，输入其他内容取消，30 秒内有效）",
            PendingOperation("rcon", server=server, command=text),
        )

    async def _execute_rcon(
        self,
        server: ServerConfig,
        command: str,
        message: GroupMessage,
        reply: ReplySession,
        *,
        timeout_seconds: float,
    ) -> None:
        if timeout_seconds < 16:
            await reply.text("超时取消")
            return
        result = await self.rcon.execute(server.address, server.rcon_password, command)
        self._audit(message, "rcon", not result.startswith(("RCON 执行出错", "操作超时")))
        # A misconfigured server may echo the password; never forward it to QQ.
        secret = server.rcon_password
        text = (result.replace(secret, "***") if secret else result) or (
            "指令已发送。服务器无文本响应。"
        )
        # Count Unicode characters in the complete redacted reply, including its prefix.
        if len(text) <= RCON_TEXT_MAX_CHARS:
            await reply.text(text)
        else:
            await reply.text_file(text)

    async def respond(
        self,
        group: GroupConfig,
        message: GroupMessage,
        reply: ReplySession,
        *,
        timeout_seconds: float = 90,
    ) -> None:
        if not self.has_session(message):
            return
        pending = self._pop(message)
        if pending is None:
            return
        try:
            text = command_text(message.content)
            if pending.stage == "rcon":
                if message.member_openid not in group.admin_openids:
                    await reply.text("权限不足：您不在管理员列表中。")
                    return
                if text != "确认":
                    await reply.text("已取消")
                    return
                server = self._current_server(group, pending.server)
                if not server or not server.rcon_password:
                    await reply.text("配置已变更，已取消")
                    return
                await self._execute_rcon(
                    server, pending.command, message, reply, timeout_seconds=timeout_seconds
                )
                return
            if pending.stage not in {"server", "files"} or not _can_flash_transfer(group, message):
                await reply.text(FLASH_DENIED)
                return
            generation = self._generation

            def check_access() -> None:
                if generation != self._generation or not _can_flash_transfer(group, message):
                    raise PanelError("配置已变更，已取消")

            deadline = asyncio.get_running_loop().time() + timeout_seconds
            servers = pending.servers
            if pending.stage == "server":
                servers = tuple(servers[i] for i in selection(text, len(servers)))
            clients = []
            for server in servers:
                current = self._current_server(group, server)
                if not current or (current.panel_url, current.panel_token) != (
                    server.panel_url,
                    server.panel_token,
                ):
                    raise PanelError("配置已变更，已取消")
                clients.append(
                    PanelClient(
                        self.http, server.panel_url, server.panel_token, before_request=check_access
                    )
                )
            if pending.stage == "server":
                with self._preparing(message, pending) as key:
                    panels = await asyncio.gather(
                        *(
                            PanelFiles.resolve(server, client, pending.share_url, deadline)
                            for server, client in zip(servers, clients, strict=True)
                        )
                    )
                    check_access()
                    if self._sessions.get(key) is not pending:
                        return
                reference = next((p for p in panels if p.items), None)
                prompt = file_prompt(panels, reference)
                if not reference:
                    await reply.text(prompt)
                    return
                await self._prompt(
                    message,
                    reply,
                    prompt,
                    PendingOperation("files", servers=servers, panels=panels),
                )
                return
            reference = next(p for p in pending.panels if p.items)
            indices = selection(text, len(reference.items))
            submissions = [Submission.select(p, reference, indices) for p in pending.panels]
            batches = self.downloads.reserve(
                group, message.member_openid, [(s.server, s.files) for s in submissions]
            )
            summary_reply = None
            try:
                async with asyncio.TaskGroup() as tasks:
                    for i, submission in enumerate(submissions):
                        tasks.create_task(
                            submission.submit(
                                clients[i],
                                self.downloads,
                                batches[i] if batches else None,
                                deadline,
                            )
                        )
                files = [f for s in submissions for f in s.files]
                self._audit(message, "download", all(f.added_at for f in files))
                hint = ""
                if any(f.added_at for f in files):
                    if not batches or generation != self._generation:
                        hint = "本批无法跟踪下载进度，请查看面板任务列表。"
                    elif any(f.unknown or f.conflicted for f in files if f.added_at):
                        hint = "有任务的下载进度无法确认，请查看面板任务列表。"
                    else:
                        hint = "发送「下载进度」查看状态。"
                final = False
                if len(submissions) == 1:
                    results = [
                        (f.filename, bool(f.added_at), f.failure or f.unknown) for f in files
                    ]
                    receipt = format_transfer_result(results, hint, servers[0].name)
                else:
                    # If nothing can be tracked, the receipt is the only report.
                    final = all(not f.added_at or f.unknown for f in files)
                    receipt = multi_receipt(submissions, hint, final=final)
                await reply.text(receipt)
                if not final:
                    summary_reply = reply
            finally:
                self.downloads.finish(batches, summary_reply)
        except ValueError as exc:
            await reply.text(str(exc))

    @staticmethod
    def _current_server(group: GroupConfig, server: ServerConfig | None) -> ServerConfig | None:
        return next(
            (
                s
                for s in group.servers
                if server and s.name == server.name and s.address == server.address
            ),
            None,
        )


def format_transfer_result(
    results: list[tuple[str, bool, str]], hint: str = "", server_name: str = ""
) -> str:
    added = [name for name, ok, _ in results if ok]
    failed = [(name, error) for name, ok, error in results if not ok]
    target = f"（{clean_text(server_name, 80)}）" if server_name else ""
    lines = []
    if added:
        lines.append(f"已提交 {len(added)} 个下载任务{target}")
        lines.extend(f"- {clean_text(name, 40)}" for name in added)
    if failed:
        if lines:
            lines.append("")
        lines.append(f"提交失败 {len(failed)} 个{target if not added else ''}")
        lines.extend(f"- {clean_text(name, 40)}：{error}" for name, error in failed)
    if hint:
        lines.append(hint)
    if not lines:
        return "没有提交任何下载任务。"
    suffix = f"… 已提交 {len(added)} 个，提交失败或未确认 {len(failed)} 个。"
    if failed:
        suffix += "请核对面板任务列表。"
    if hint:
        suffix += f"\n{hint}"
    return bounded_text(lines, suffix)
