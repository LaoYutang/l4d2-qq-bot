"""Member-scoped, expiring confirmations and upstream QQ flash-transfer workflow."""

import asyncio
import hashlib
import logging
from dataclasses import dataclass, field

from ..cards.views import clean_text
from ..commands import Command, CommandKind, command_text, match_rcon_target, match_server
from ..config import GroupConfig, ServerConfig
from ..integrations.http import ExternalHTTP
from ..integrations.panel import PanelClient, PanelError, file_size, selection
from ..integrations.rcon import RCONClient
from ..qq.protocol import GroupMessage
from ..qq.replies import ReplySession
from .downloads import DownloadTracker, bounded_text

logger = logging.getLogger(__name__)

RCON_TEXT_MAX_CHARS = 200
FLASH_DENIED = "权限不足：本群仅管理员可使用 QQ 闪传。"


def _can_flash_transfer(group: GroupConfig, message: GroupMessage) -> bool:
    return (
        message.group_openid == group.group_openid
        and bool(message.member_openid.strip())
        and (message.member_openid in group.admin_openids or group.allow_non_admin_flash_transfer)
    )


@dataclass
class PendingOperation:
    stage: str
    servers: tuple[ServerConfig, ...] = ()
    server: ServerConfig | None = None
    command: str = ""
    share_url: str = ""
    items: list[dict] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None


class ManagementService:
    def __init__(self, http: ExternalHTTP, rcon: RCONClient | None = None):
        self.http = http
        self.downloads = DownloadTracker(http)
        self.rcon = rcon or RCONClient()
        self._sessions: dict[tuple[str, str], PendingOperation] = {}
        self._timeouts: set[asyncio.Task] = set()
        self._generation = 0

    def has_session(self, message: GroupMessage) -> bool:
        return (message.group_openid, message.member_openid) in self._sessions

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
        return pending

    async def _prompt(
        self, message: GroupMessage, reply: ReplySession, text: str, pending: PendingOperation
    ) -> None:
        generation = self._generation
        await reply.text(text)
        # A reload during the QQ request must not restore a cancelled session.
        if generation != self._generation:
            await reply.text("配置已变更，已取消")
            return
        self._pop(message)
        if len(self._sessions) >= 64:
            raise ValueError("当前等待操作过多，请稍后重试。")
        key = message.group_openid, message.member_openid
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
            servers = tuple(s for s in group.servers if s.panel_url and s.panel_token)
            if not servers:
                await reply.text("本群暂无可用的闪传服务器，请联系管理员配置面板地址和凭据。")
                return
            prompt = (
                "检测到 QQ 闪传链接，请选择要上传的服务器"
                "（回复序号，输入其他内容取消，30 秒内有效）：\n"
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

            target = pending.server
            if pending.stage == "server":
                index = selection(text, len(pending.servers), multiple=False)[0]
                target = pending.servers[index]
            server = self._current_server(group, target)
            if not server or not server.panel_url or not server.panel_token:
                await reply.text("配置已变更，已取消")
                return
            panel = PanelClient(
                self.http, server.panel_url, server.panel_token, before_request=check_access
            )
            if pending.stage == "server":
                try:
                    items = await panel.parse(pending.share_url)
                except PanelError as exc:
                    await reply.text(f"解析闪传链接失败：{exc}")
                    return
                check_access()
                if not items:
                    await reply.text("未解析到可下载的文件（仅支持 .vpk/.zip/.rar/.7z）。")
                    return
                lines = [
                    f"{clean_text(server.name)} 解析成功，共 {len(items)} 个可下载文件，"
                    "请选择要下载的文件（回复序号，多个用逗号分隔；回复“全部”下载全部；"
                    "输入其他内容取消，30 秒内有效）："
                ]
                lines.extend(
                    f"{i}. {clean_text(item['filename'], 40)}（{file_size(item.get('file_size'))}）"
                    for i, item in enumerate(items, 1)
                )
                await self._prompt(
                    message,
                    reply,
                    "\n".join(lines),
                    PendingOperation("files", server=server, items=items),
                )
                return
            indices = selection(text, len(pending.items))
            items = [pending.items[i] for i in indices]
            deadline = asyncio.get_running_loop().time() + timeout_seconds
            batch = None
            if timeout_seconds > 0:
                batch = await self.downloads.prepare(
                    panel, group, server, message.member_openid, items, timeout_seconds
                )
            results = []
            acknowledged = False
            try:
                for index, item in enumerate(items):
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        results.append((item["filename"], False, "处理超时，未提交"))
                        continue
                    try:
                        check_access()
                        async with asyncio.timeout(remaining):
                            await panel.add(item)
                        results.append((item["filename"], True, ""))
                        if batch:
                            self.downloads.accepted(batch, index)
                    except TimeoutError:
                        results.append(
                            (item["filename"], False, "提交状态未确认，请检查面板任务列表")
                        )
                    except PanelError as exc:
                        results.append((item["filename"], False, str(exc)))
                self._audit(message, "download", all(ok for _, ok, _ in results))
                hint = ""
                if any(ok for _, ok, _ in results):
                    if not batch or generation != self._generation:
                        hint = "本批无法跟踪下载进度，请查看面板任务列表。"
                    elif any(f.unknown or f.conflicted for f in batch.files):
                        hint = "有任务的下载进度无法确认，请查看面板任务列表。"
                    else:
                        hint = "发送「下载进度」查看状态。"
                await reply.text(format_transfer_result(results, hint, server.name))
                acknowledged = True
            finally:
                if batch:
                    self.downloads.finish(batch, reply if acknowledged else None)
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
