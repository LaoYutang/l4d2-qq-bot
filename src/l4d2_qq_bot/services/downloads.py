"""Bind confirmed flash submissions to panel tasks and follow them in memory."""

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

from ..cards.views import clean_text
from ..config import GroupConfig, ServerConfig
from ..integrations.http import ExternalHTTP
from ..integrations.panel import (
    DownloadTask,
    PanelClient,
    PanelError,
    file_size,
)
from ..qq.replies import TEXT_MESSAGE_MAX_BYTES, ReplySession

logger = logging.getLogger(__name__)

POLL_SECONDS = 5
MATCH_POLL_SECONDS = 1
MATCH_SECONDS = 15
TRACK_SECONDS = 30 * 60
HISTORY_SECONDS = 60 * 60
MAX_BATCHES = 128
AMBIGUOUS = "同名任务无法唯一确认"
MISSING = "任务已从列表消失"


def _panel_key(url: str) -> tuple:
    parts = urlsplit(url)
    default = 443 if parts.scheme == "https" else 80
    return (
        parts.scheme,
        parts.hostname,
        parts.port if parts.port is not None else default,
        parts.path,
    )


@dataclass(eq=False, repr=False)
class Download:
    filename: str
    digest: bytes
    added_at: float = 0
    require_url: bool = False
    require_name: bool = False
    conflicted: bool = False
    last: DownloadTask | None = None
    unknown: str = ""
    mismatch: str = ""
    failure: str = ""
    menu_index: int = 0

    def label(self, limit: int) -> str:
        prefix = f"[{self.menu_index}] " if self.menu_index else ""
        return prefix + short_name(self.filename, limit)

    @property
    def finished(self) -> bool:
        return bool(self.failure) or (self.last is not None and self.last.status in (2, 3))

    def _matches_candidate(self, task: DownloadTask) -> bool:
        """Only for the first match. The panel can rewrite metadata after binding."""
        if task.invalid_url or (task.url_digest and task.url_digest != self.digest):
            return False
        if task.filename == self.filename:
            return True
        # Never use a changed or not-yet-populated name on its own. The panel
        # keeps the original request URL even when it later adds a VPK suffix.
        if self.require_name or not self.digest or task.url_digest != self.digest:
            return False
        if task.filename == "":
            return task.status != 2
        return task.filename == quote(self.filename, safe="") or (
            not self.filename.endswith(".vpk") and task.filename == self.filename + ".vpk"
        )

    def _metadata(self, task: DownloadTask) -> tuple[str, str]:
        # Keep log fields categorical even when the panel returns sensitive values.
        name = "原名" if task.filename == self.filename else "改写" if task.filename else "空"
        if task.invalid_url:
            return name, "无效"
        if not task.url_digest:
            return name, "缺失"
        return name, "原值" if task.url_digest == self.digest else "变化"

    def _record(self, task: DownloadTask) -> None:
        previous = self.last
        metadata = self._metadata(task)
        if not previous or previous.status != task.status or self._metadata(previous) != metadata:
            logger.info(
                "闪传任务跟踪 状态=%s→%d 文件名=%s 链接=%s",
                previous.status if previous else "关联",
                task.status,
                *metadata,
            )
        self.last, self.unknown = task, ""

    def update(
        self,
        tasks: dict[str, DownloadTask],
        same_name: list[DownloadTask],
        same_url: list[DownloadTask],
        before: set[str],
        claimed: set[str],
    ) -> None:
        if self.finished:
            return
        if self.last:
            # The UUID pins a continuously visible task even when the panel fills
            # in a sanitized filename, renames a VPK or changes a signed link.
            current = tasks.get(self.last.uuid)
            if current is None:
                if self.unknown != MISSING:
                    logger.info("闪传任务跟踪 任务消失 上次状态=%d", self.last.status)
                self.unknown = MISSING
                return
            # A valid snapshot that omitted this ID broke continuity. Manual
            # recovery must corroborate it against the last known metadata.
            if self.unknown == MISSING and (
                current.filename != (self.last.filename or self.filename)
                or self.last.invalid_url
                or current.invalid_url
                or current.url_digest != self.last.url_digest
            ):
                logger.info("闪传任务跟踪 任务消失后信息不符，保留上次状态")
                return
            self._record(current)
            return
        if self.unknown:
            return
        if self.conflicted:
            self.unknown = AMBIGUOUS
            return
        links = [task for task in same_url if task.uuid not in before]
        if links:
            if len(links) > 1:
                self.unknown = "同一链接对应多个新增任务"
                return
            match = links[0]
            if not self._matches_candidate(match):
                self.mismatch = "文件名未确认"
                return
        else:
            candidates = [task for task in same_name if task.uuid not in before]
            if not candidates:
                return
            if all(t.url_digest or t.invalid_url for t in candidates):
                # An unrelated same-name task may arrive before our own.
                self.mismatch = "下载链接不一致"
                return
            if len(candidates) != 1 or self.require_url or self.mismatch:
                self.unknown = AMBIGUOUS
                return
            match = candidates[0]
        if match.uuid in claimed:
            self.unknown = AMBIGUOUS
            return
        self._record(match)
        claimed.add(match.uuid)


@dataclass(eq=False, repr=False)
class PanelWatch:
    url: str
    token: str
    revision: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task | None = None


@dataclass(eq=False, repr=False)
class Transfer:
    """One file-selection reply owns the receipt, history entry and delayed summary."""

    reply: ReplySession | None = None
    notification: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None


@dataclass(eq=False, repr=False)
class Batch:
    group_id: str
    owner: str
    server: str
    address: str
    panel: PanelWatch
    files: list[Download]
    transfer: Transfer
    before: set[str] = field(default_factory=set)
    started: float = 0
    ready: bool = False
    refreshed: int = 0
    unavailable: bool = False
    timed_out: bool = False

    @property
    def active(self) -> bool:
        return (
            bool(self.started)
            and not self.timed_out
            and any(f.added_at and not f.finished and not f.unknown for f in self.files)
        )

    def authorized(self, group: GroupConfig) -> bool:
        return (
            self.group_id == group.group_openid
            and (self.owner in group.admin_openids or group.allow_non_admin_flash_transfer)
            and any(
                (s.name, s.address, s.panel_token) == (self.server, self.address, self.panel.token)
                and _panel_key(s.panel_url) == _panel_key(self.panel.url)
                for s in group.servers
            )
        )

    def expire(self, now: float, *, after_read: bool = False, manual: bool = False) -> None:
        elapsed = now - self.started
        self.timed_out = elapsed >= TRACK_SECONDS
        for item in self.files:
            if item.unknown or item.finished or not item.added_at:
                continue
            if item.conflicted:
                item.unknown = AMBIGUOUS
            elif after_read and not item.last and now - item.added_at >= MATCH_SECONDS:
                reason = item.mismatch or ("列表读取失败" if self.unavailable else "未见匹配记录")
                item.unknown = f"未能关联任务，{reason}"
            elif self.timed_out and not manual:
                item.unknown = "自动跟踪超时"
        if all(f.last or f.unknown or f.failure for f in self.files):
            self.before.clear()


class DownloadTracker:
    def __init__(self, http: ExternalHTTP):
        self.http = http
        self._batches: list[Batch] = []
        self._tasks: set[asyncio.Task] = set()

    def _remove(self, batch: Batch) -> None:
        self._batches.remove(batch)
        transfer = batch.transfer
        if transfer.expiry and not any(b.transfer is transfer for b in self._batches):
            transfer.expiry.cancel()
        if transfer.notification:
            transfer.notification.cancel()
            transfer.notification = None
        batch.panel.wake.set()

    def _expire(self, transfer: Transfer) -> None:
        for batch in self._batches.copy():
            if batch.transfer is transfer:
                self._remove(batch)

    def reconfigure(self, groups: list[GroupConfig], http: ExternalHTTP) -> None:
        self.http = http
        current = {g.group_openid: g for g in groups}
        for batch in self._batches.copy():
            group = current.get(batch.group_id)
            if not group or not batch.authorized(group):
                self._remove(batch)
        for transfer in self._transfers():
            self._maybe_notify(transfer)

    async def close(self) -> None:
        self.reconfigure([], self.http)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def reserve(
        self, group: GroupConfig, owner: str, targets: list[tuple[ServerConfig, list[Download]]]
    ) -> list[Batch]:
        """Reserve all servers together, without evicting part of an active transfer."""
        needed = len(self._batches) + len(targets) - MAX_BATCHES
        if needed > 0:
            removable = []
            for batches in self._transfers().values():
                if all(b.ready and not b.active and not b.transfer.notification for b in batches):
                    removable.extend(batches)
                    if len(removable) >= needed:
                        break
            if len(removable) < needed:
                # Even untracked adds can appear in another member's panel list.
                for server, files in targets:
                    self._protect_matches(_panel_key(server.panel_url), files)
                return []
            for batch in removable:
                self._remove(batch)
        transfer = Transfer()
        return [
            self._reserve_server(group, owner, server, files, transfer) for server, files in targets
        ]

    def _transfers(self) -> dict[Transfer, list[Batch]]:
        transfers = defaultdict(list)
        for batch in self._batches:
            transfers[batch.transfer].append(batch)
        return transfers

    def _reserve_server(
        self,
        group: GroupConfig,
        owner: str,
        server: ServerConfig,
        files: list[Download],
        transfer: Transfer,
    ) -> Batch:
        key = _panel_key(server.panel_url)
        watch = next(
            (
                b.panel
                for b in self._batches
                if _panel_key(b.panel.url) == key and b.panel.token == server.panel_token
            ),
            PanelWatch(server.panel_url, server.panel_token),
        )
        batch = Batch(
            group.group_openid, owner, server.name, server.address, watch, files, transfer
        )
        self._protect_matches(key, files)
        self._batches.append(batch)
        return batch

    def _protect_matches(self, key: tuple, files: list[Download]) -> None:
        # Reserve names before the first await. Even two different credentials can
        # see overlapping task lists, so collisions are checked across the panel.
        pending: dict[str, list[Download]] = defaultdict(list)
        by_url: dict[bytes, list[Download]] = defaultdict(list)
        cutoff = time.monotonic() - MATCH_SECONDS
        for previous in self._batches:
            if _panel_key(previous.panel.url) == key:
                for item in previous.files:
                    if (
                        item.digest
                        and not item.last
                        and not item.failure
                        and (not previous.ready or not item.unknown or item.added_at > cutoff)
                    ):
                        pending[item.filename].append(item)
                        by_url[item.digest].append(item)
        for item in files:
            if item.failure:
                continue
            for other in pending[item.filename]:
                if other.digest == item.digest:
                    item.conflicted = other.conflicted = True
                else:
                    item.require_url = other.require_url = True
            pending[item.filename].append(item)
            for other in by_url[item.digest]:
                if item.filename != other.filename:
                    item.require_name = other.require_name = True
            by_url[item.digest].append(item)

    async def snapshot(self, batch: Batch, client: PanelClient, budget: float) -> None:
        try:
            # The client's 3 s timeout starts after the shared HTTP queue.
            async with asyncio.timeout(budget / 2):
                batch.before = set(await client.list_tasks())
        except Exception as exc:
            if not isinstance(exc, (PanelError, TimeoutError)):
                logger.warning("读取下载任务快照异常（%s）", type(exc).__name__)
            # A failed read must not suppress a confirmed add or let us claim old tasks.
            for item in batch.files:
                if not item.failure:
                    item.unknown = "提交前未能读取任务列表"

    def accepted(self, batch: Batch, index: int) -> None:
        """An earlier file may finish while a later POST or the QQ receipt is pending."""
        now = time.monotonic()
        batch.files[index].added_at = now
        if batch not in self._batches:
            return
        first = not batch.started
        if first:
            batch.started = now
        batch.expire(now)
        if not batch.active:
            return
        watch = batch.panel
        if watch.worker is None:
            watch.worker = asyncio.create_task(self._poll(watch))
            self._tasks.add(watch.worker)
            watch.worker.add_done_callback(self._tasks.discard)
        elif first or index == len(batch.files) - 1:
            watch.wake.set()

    def finish(self, batches: list[Batch], reply: ReplySession | None) -> None:
        """Arm one summary only after all submissions and the combined receipt."""
        notify = False
        for batch in batches:
            if batch not in self._batches:
                continue
            batch.files = [
                f
                for f in batch.files
                if f.added_at or len(batches) > 1 and (f.failure or f.unknown)
            ]
            if not batch.files:
                self._remove(batch)
                continue
            if not batch.transfer.expiry:
                batch.transfer.expiry = asyncio.get_running_loop().call_later(
                    HISTORY_SECONDS, self._expire, batch.transfer
                )
            batch.ready = True
            batch.expire(time.monotonic())
            if batch.active or batch.refreshed or any(f.last for f in batch.files):
                notify = True
        if notify and reply:
            transfer = batches[0].transfer
            transfer.reply = reply
            self._maybe_notify(transfer)

    async def _poll(self, watch: PanelWatch) -> None:
        try:
            while any(b.panel is watch and b.active for b in self._batches):
                watch.wake.clear()
                started = time.monotonic()
                await self._refresh(watch)
                active = [b for b in self._batches if b.panel is watch and b.active]
                if not active:
                    break
                # A task may first be absent or unnamed, then finish and be
                # cleared before a normal poll. Share the faster reads per panel.
                now = time.monotonic()
                early = any(
                    f.added_at
                    and not f.finished
                    and not f.unknown
                    and (not batch.ready or not f.last or now - f.added_at < POLL_SECONDS)
                    for batch in active
                    for f in batch.files
                )
                interval = min(POLL_SECONDS, MATCH_POLL_SECONDS) if early else POLL_SECONDS
                try:
                    async with asyncio.timeout(interval - (now - started)):
                        await watch.wake.wait()
                except TimeoutError:
                    pass
        except Exception as exc:
            logger.error("下载进度跟踪中断（%s）", type(exc).__name__)
        finally:
            watch.worker = None

    async def _refresh(self, watch: PanelWatch, requested: tuple[Batch, ...] = ()) -> None:
        # Join only reads completed while waiting on the lock. A clock tick can
        # cover multiple sequential commands on Windows.
        revision = watch.revision
        async with watch.lock:
            batches = {
                b: {f for f in b.files if f.added_at and not f.finished}
                for b in self._batches
                if b.panel is watch and b.refreshed <= revision and (b.active or b in requested)
            }
            if not batches:
                return

            requested_at = time.monotonic()

            def check_access() -> None:
                nonlocal requested_at
                if not any(b in self._batches for b in batches):
                    raise PanelError("配置已变更")
                # Called after ExternalHTTP has acquired its concurrency slot.
                requested_at = time.monotonic()

            client = PanelClient(self.http, watch.url, watch.token, before_request=check_access)
            try:
                async with asyncio.timeout(5):
                    tasks = await client.list_tasks()
            except Exception as exc:
                if not isinstance(exc, (PanelError, TimeoutError)):
                    logger.warning("刷新下载任务异常（%s）", type(exc).__name__)
                tasks = None
            by_name: dict[str, list[DownloadTask]] = defaultdict(list)
            by_url: dict[bytes, list[DownloadTask]] = defaultdict(list)
            if tasks and any(not f.last for files in batches.values() for f in files):
                for row in tasks.values():
                    by_name[row.filename].append(row)
                    if row.url_digest:
                        by_url[row.url_digest].append(row)
            claimed = {
                f.last.uuid
                for b in self._batches
                if _panel_key(b.panel.url) == _panel_key(watch.url)
                for f in b.files
                if f.last
            }
            now = time.monotonic()
            watch.revision += 1
            for batch, files in batches.items():
                if batch not in self._batches:
                    continue
                if all(not f.added_at or f.finished or f in files for f in batch.files):
                    batch.refreshed = watch.revision
                batch.unavailable = tasks is None
                for item in files:
                    if tasks is not None and (
                        item.last or requested_at - item.added_at < MATCH_SECONDS
                    ):
                        item.update(
                            tasks,
                            by_name[item.filename],
                            by_url[item.digest],
                            batch.before,
                            claimed,
                        )
                batch.expire(now, after_read=True, manual=batch in requested and tasks is not None)
                self._maybe_notify(batch.transfer)

    def _maybe_notify(self, transfer: Transfer) -> None:
        if not transfer.reply:
            return
        batches = [b for b in self._batches if b.transfer is transfer]
        if not batches or any(b.active for b in batches):
            return
        reply, transfer.reply = transfer.reply, None
        task = asyncio.create_task(self._notify(transfer, reply))
        transfer.notification = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _notify(self, transfer: Transfer, reply: ReplySession) -> None:
        try:
            visible = [(b, b.files) for b in self._batches if b.transfer is transfer]
            if visible:
                await reply.try_summary(_report(visible, summary=True))
        except Exception as exc:
            logger.warning("下载汇总发送失败（%s）", type(exc).__name__)
        finally:
            transfer.notification = None

    async def progress(
        self, group: GroupConfig, member: str, server: ServerConfig | None, filename: str
    ) -> str:
        visible = []
        matched = 0
        for batches in reversed(self._transfers().values()):
            previous = len(visible)
            for batch in batches:
                if not batch.ready or not batch.authorized(group):
                    continue
                if batch.owner != member and member not in group.admin_openids:
                    continue
                if server and (server.name, server.address) != (batch.server, batch.address):
                    continue
                files = [f for f in batch.files if not filename or f.filename == filename]
                if files:
                    visible.append((batch, files))
            if len(visible) > previous:
                matched += 1
            if matched == 5:
                break
        if not visible:
            return "未找到可查询的下载记录，请确认服务器及完整文件名。"
        refresh = [
            b
            for b, files in visible
            if any(not f.finished and (f.last or not f.unknown) for f in files)
        ]
        await asyncio.gather(
            *(
                self._refresh(w, tuple(b for b in refresh if b.panel is w))
                for w in {b.panel for b in refresh}
            )
        )
        if any(b not in self._batches for b, _ in visible):
            return "下载记录已失效。"
        return _report(visible)


def _status(item: Download, unavailable: bool) -> str:
    if item.failure:
        return f"未提交（{item.failure}）"
    last = item.last
    reason = item.unknown or ("暂时无法读取进度" if unavailable else "")
    if not last:
        return f"结果未知（{reason}）" if reason else "正在关联任务"
    if last.status == 2:
        return "下载并导入成功"
    if last.status == 3:
        if last.import_rejected:
            return "导入被拒绝"
        return "已取消" if last.cancelled else "失败或已取消"
    if last.status == 0:
        state = "等待下载"
    elif last.progress == 100:
        state = "100% · 等待处理结果"
    else:
        parts = ["下载中"]
        if last.progress is not None:
            parts.append(f"{last.progress:g}%")
        if last.speed:
            parts.append(f"{file_size(last.speed)}/s")
        if last.total_size:
            parts.append(f"共 {file_size(last.total_size)}")
        state = " · ".join(parts)
    return f"结果未知（{reason}，上次为{state}）" if reason else state


def short_name(name: str, limit: int) -> str:
    """Keep both ends so similar long names and extensions remain distinguishable."""
    if len(name) <= limit:
        return name
    tail = limit // 3
    return name[: limit - tail - 1] + "…" + name[-tail:]


def _report(visible: list[tuple[Batch, list[Download]]], *, summary: bool = False) -> str:
    lines = []
    compact = []
    if summary and len(visible) > 1:
        files = [f for _, selected in visible for f in selected]
        succeeded = sum(bool(f.last and f.last.status == 2) for f in files)
        failed = sum(f.finished for f in files) - succeeded
        unknown = len(files) - succeeded - failed
        lines.append(
            f"{len(visible)} 台服务器下载汇总 · 成功 {succeeded} · 失败 {failed}"
            f" · 结果未知 {unknown}"
        )
        compact.append(lines[0])
    compact.append("各服任务数（成功 / 失败 / 未知 / 进行中）")
    transfers = list(dict.fromkeys(batch.transfer for batch, _ in visible))
    previous = None
    for batch, files in visible:
        if len(transfers) > 1 and previous is not batch.transfer:
            label = f"第 {transfers.index(batch.transfer) + 1} 批（共 {len(transfers)} 批）"
            lines.append(label)
            compact.append(label)
            previous = batch.transfer
        succeeded = sum(bool(f.last and f.last.status == 2) for f in files)
        failed = sum(f.finished for f in files) - succeeded
        unknown = sum(not f.finished and bool(f.unknown or batch.unavailable) for f in files)
        pending = len(files) - succeeded - failed - unknown
        name = clean_text(batch.server, 80)
        compact.append(f"{short_name(name, 16)}　{succeeded} / {failed} / {unknown} / {pending}")
        if summary:
            unknown = len(files) - succeeded - failed
            title = f"{name} 下载汇总 · 成功 {succeeded} · 失败 {failed}"
            if unknown:
                title += f" · 结果未知 {unknown}"
        else:
            title = f"{name} 下载进度（已结束 {succeeded + failed}/{len(files)}）"
        lines.append(title)
        for item in files:
            lines.append(f"- {item.label(60)}　{_status(item, batch.unavailable)}")
    if len(visible) > 1 and len("\n".join(lines).encode()) > TEXT_MESSAGE_MAX_BYTES:
        return bounded_text([*compact, "明细已省略，请用「下载进度 服名 完整文件名」查询。"])
    return bounded_text(lines)


def bounded_text(
    lines: list[str], suffix: str = "… 内容已省略，请用「下载进度 服名 完整文件名」查询。"
) -> str:
    """Keep a batch receipt or summary within one passive reply."""
    suffix = "\n" + suffix
    text = "\n".join(lines)
    if len(text.encode()) <= TEXT_MESSAGE_MAX_BYTES:
        return text
    budget = TEXT_MESSAGE_MAX_BYTES - len(suffix.encode())
    return text.encode()[:budget].decode(errors="ignore").rsplit("\n", 1)[0] + suffix
