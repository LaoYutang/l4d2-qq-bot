"""Upstream panel_client API and selection rules, without AstrBot or response-body logs."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath

import aiohttp

from ..cards.views import clean_text
from .http import ExternalAPIError, ExternalHTTP, public_link


class PanelError(ValueError):
    pass


class SubmissionUnconfirmed(PanelError):
    """An add request may have reached the panel. Never replay it."""


def download_url_digest(value: object) -> bytes:
    """Compare the exact submitted URL without retaining signed links in the tracker."""
    url = public_link(value)
    if not url:
        return b""
    try:
        return hashlib.sha256(url.encode()).digest()
    except UnicodeEncodeError:
        return b""


def _metric(value: object, maximum: int) -> float | None:
    if type(value) in (int, float) and 0 <= value <= maximum:
        return float(value)
    return None


@dataclass(frozen=True, slots=True, repr=False)
class DownloadTask:
    uuid: str
    filename: str
    status: int
    url_digest: bytes = b""
    progress: float | None = None
    speed: float | None = None
    total_size: int | None = None
    import_rejected: bool = False
    cancelled: bool = False
    invalid_url: bool = False


def _task_snapshot(data: object) -> dict[str, DownloadTask]:
    # Skipping a malformed entry in the baseline could make an old task appear new.
    if not isinstance(data, list):
        raise PanelError("面板任务列表格式异常")
    tasks = {}
    for row in data:
        if not isinstance(row, dict):
            raise PanelError("面板任务列表格式异常")
        uuid = row.get("id", row.get("uuid"))
        filename = row.get("filename")
        status = row.get("status")
        if (
            not isinstance(uuid, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uuid)
            or ("uuid" in row and row["uuid"] != uuid)
            or uuid in tasks
            or not isinstance(filename, str)
            # The panel assigns filename after the download response arrives.
            # Its initial empty string still carries a real UUID for the baseline.
            or (filename != "" and not filename.strip())
            or type(status) is not int
            or status not in (0, 1, 2, 3)
        ):
            raise PanelError("面板任务列表格式异常")
        size = row.get("totalSize")
        # Only recognize explicit cancellation labels. The raw message can contain
        # signed download links, file paths or other private diagnostic details.
        message = row.get("message")
        raw_url = row.get("url")
        digest = download_url_digest(raw_url)
        tasks[uuid] = DownloadTask(
            uuid=uuid,
            filename=filename,
            status=status,
            url_digest=digest,
            invalid_url=raw_url not in (None, "") and not digest,
            progress=_metric(row.get("progress"), 100),
            speed=_metric(row.get("downloadSpeed"), 2**63 - 1),
            total_size=size if type(size) is int and 0 < size < 2**63 else None,
            import_rejected=bool(row.get("import_rejection")),
            cancelled=status == 3
            and isinstance(message, str)
            and message.strip()
            in {
                "已取消",
                "任务已取消",
                "下载已取消",
                "下载任务已取消",
                "用户取消下载",
            },
        )
    return tasks


def selection(text: str, count: int, *, multiple: bool = True) -> list[int]:
    tokens = [token for token in re.split(r"[,，\s]+", text.strip()) if token]
    if text.strip() == "全部" and multiple:
        return list(range(count))
    if (
        not tokens
        or any(not re.fullmatch(r"[0-9]{1,3}", token) for token in tokens)
        or (not multiple and len(tokens) != 1)
    ):
        raise ValueError("已取消")
    numbers = [int(token) for token in tokens]
    if any(not 1 <= number <= count for number in numbers):
        raise ValueError(f"序号超出范围（1-{count}），已取消")
    return list(dict.fromkeys(number - 1 for number in numbers))


@dataclass(frozen=True, slots=True, repr=False)
class PanelFile:
    filename: str
    file_url: str
    referer: str = ""
    file_size: str = ""
    file_id: str = ""


def supported_items(items: list[dict]) -> list[PanelFile]:
    result = []
    for item in items:
        name = item.get("filename") or item.get("title")
        if not isinstance(name, str):
            continue
        name = clean_text(name.replace("\\", "/").rsplit("/", 1)[-1], 200)
        url = public_link(item.get("file_url"))
        if not url or item.get("supported") is not True:
            continue
        if PurePosixPath(name).suffix.lower() not in {".vpk", ".zip", ".rar", ".7z"}:
            continue
        # Keep only bounded metadata and this panel's own form fields in the session.
        size = item.get("file_size")
        size = str(size).strip() if type(size) in (int, float, str) else ""
        if re.fullmatch(r"[0-9]+(?:\.0+)?", size):
            size = size.partition(".")[0].lstrip("0") or "0"
        identity = item.get("file_id", item.get("id"))
        if identity is not None and (type(identity) not in (int, str) or len(str(identity)) > 512):
            continue
        result.append(
            PanelFile(
                name,
                url,
                public_link(item.get("referer")),
                size if len(size) <= 40 else "",
                str(identity) if identity is not None else "",
            )
        )
    return result


def file_size(value: object) -> str:
    try:
        number = float(value) if not isinstance(value, bool) else 0
    except (ValueError, TypeError):
        return clean_text(value, 40) if isinstance(value, str) and value else "未知大小"
    if not 0 < number < 2**63:
        return "未知大小"
    for unit, step in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if number >= step:
            return f"{number / step:.2f} {unit}"
    return f"{int(number)} B"


class PanelClient:
    def __init__(
        self,
        http: ExternalHTTP,
        base_url: str,
        token: str,
        *,
        before_request: Callable[[], None] | None = None,
    ):
        self.http, self.base_url = http, base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._before_request = before_request

    async def parse(self, share_url: str) -> list[PanelFile]:
        try:
            data = await self.http.json(
                "POST",
                self.base_url + "/download/link/parse",
                json={"url": share_url},
                headers=self._headers,
                timeout_seconds=60,
                before_request=self._before_request,
            )
        except ExternalAPIError as exc:
            raise PanelError(f"面板请求失败（{exc.reason}）") from None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) > 100:
            raise PanelError("面板返回的数据格式异常（缺少文件列表或文件过多）")
        return supported_items([item for item in items if isinstance(item, dict)])

    async def list_tasks(self) -> dict[str, DownloadTask]:
        try:
            data = await self.http.json(
                "POST",
                self.base_url + "/download/list",
                headers=self._headers,
                timeout_seconds=3,
                before_request=self._before_request,
            )
        except ExternalAPIError as exc:
            raise PanelError(f"面板任务列表请求失败（{exc.reason}）") from None
        return _task_snapshot(data)

    async def add(self, item: PanelFile) -> None:
        # Check before queueing as well as when the HTTP slot becomes available.
        if self._before_request:
            self._before_request()
        form = aiohttp.FormData()
        for field, value in (
            ("url", item.file_url),
            ("filename", item.filename),
            ("referer", item.referer),
        ):
            if value:
                form.add_field(field, value)
        try:
            await self.http.read(
                "POST",
                self.base_url + "/download/add",
                data=form,
                headers=self._headers,
                timeout_seconds=30,
                before_request=self._before_request,
            )
        except ExternalAPIError as exc:
            # A timed out POST may have been accepted. Never retry it automatically.
            raise SubmissionUnconfirmed(
                f"面板请求未确认成功（{exc.reason}），请检查面板任务列表"
            ) from None
