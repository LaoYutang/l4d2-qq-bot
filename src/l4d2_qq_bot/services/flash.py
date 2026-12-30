"""Resolve a single file menu to panel-local downloads, without sharing signed URLs."""

import asyncio
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass

from ..cards.views import clean_text
from ..config import ServerConfig
from ..integrations.panel import (
    PanelClient,
    PanelError,
    PanelFile,
    SubmissionUnconfirmed,
    download_url_digest,
    file_size,
)
from ..qq.replies import MAX_PASSIVE_REPLIES, TEXT_MESSAGE_MAX_BYTES, split_text
from .downloads import Batch, Download, DownloadTracker, bounded_text, short_name

logger = logging.getLogger(__name__)


@dataclass(repr=False)
class PanelFiles:
    server: ServerConfig
    items: list[PanelFile]
    error: str = ""

    @classmethod
    async def resolve(
        cls, server: ServerConfig, panel: PanelClient, share_url: str, deadline: float
    ) -> "PanelFiles":
        try:
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            async with asyncio.timeout_at(deadline):
                items = await panel.parse(share_url)
        except TimeoutError:
            return cls(server, [], "解析闪传链接失败：处理超时")
        except PanelError as exc:
            return cls(server, [], f"解析闪传链接失败：{exc}")
        except Exception as exc:
            logger.warning("解析闪传链接异常（%s）", type(exc).__name__)
            return cls(server, [], "解析闪传链接失败：面板响应异常")
        if not items:
            return cls(server, [], "未解析到可下载的文件（仅支持 .vpk/.zip/.rar/.7z）。")
        return cls(server, items)


def file_prompt(panels: list[PanelFiles], reference: PanelFiles | None) -> str:
    errors = [
        f"{clean_text(p.server.name)}：{p.error}" if len(panels) > 1 else p.error
        for p in panels
        if p.error
    ]
    if reference is None:
        return "\n".join(errors)
    name = clean_text(reference.server.name)
    if len(panels) == 1:
        title = f"{name} 解析成功"
    else:
        names = "、".join(clean_text(p.server.name) for p in panels if not p.error)
        title = f"{names} 解析成功。以 {name} 的文件列表为准"
        errors.append("各服只下载能确认对应的文件，缺失或同名有歧义的文件将跳过。")
    lines = [
        *errors,
        f"{title}，共 {len(reference.items)} 个可下载文件，"
        "请选择要下载的文件（回复序号，多个用逗号分隔；回复“全部”下载全部；"
        "输入其他内容取消，30 秒内有效）：",
    ]

    def menu(limit: int) -> str:
        rows = [
            f"{i}. {short_name(item.filename, limit)}"
            f"（{short_name(file_size(item.file_size), 10)}）"
            for i, item in enumerate(reference.items, 1)
        ]
        return "\n".join([*lines, *rows])

    prompt = menu(40)
    # Keep every index visible and leave one passive reply for the timeout.
    if len(split_text(prompt)) >= MAX_PASSIVE_REPLIES:
        usable = sum(bool(p.items) for p in panels)
        lines = [
            f"{usable}/{len(panels)} 台解析成功，以 {name} 的 {len(reference.items)} 个文件为准。"
            "未解析或无法确认的文件将跳过。请在 30 秒内回复文件序号（多个用逗号分隔）"
            "或“全部”，输入其他内容取消。"
        ]
        prompt = menu(16)
    return prompt


@dataclass(repr=False)
class Submission:
    server: ServerConfig
    files: list[Download]
    items: dict[int, PanelFile]

    @classmethod
    def select(cls, panel: PanelFiles, reference: PanelFiles, indices: list[int]) -> "Submission":
        # An index identifies a row only on the panel whose menu the user saw.
        counts = Counter(item.filename for item in reference.items)
        by_name = defaultdict(list)
        for item in panel.items:
            by_name[item.filename].append(item)
        files = []
        items = {}
        for position, index in enumerate(indices):
            source = reference.items[index]
            name = source.filename
            candidates = by_name[name]
            if panel is reference:
                item = source
            elif not candidates:
                files.append(Download(name, b"", failure=panel.error or "该服缺少此文件"))
                continue
            elif counts[name] != 1 or len(candidates) != 1:
                files.append(Download(name, b"", failure="同名文件无法唯一确认"))
                continue
            else:
                item = candidates[0]
                if source.file_id and item.file_id and source.file_id != item.file_id:
                    files.append(Download(name, b"", failure="文件标识不一致"))
                    continue
                if source.file_size and item.file_size and source.file_size != item.file_size:
                    files.append(Download(name, b"", failure="文件大小不一致"))
                    continue
            files.append(Download(name, download_url_digest(item.file_url)))
            items[position] = item
        for file, index in zip(files, indices, strict=True):
            if counts[file.filename] > 1:
                file.menu_index = index + 1
        return cls(panel.server, files, items)

    async def submit(
        self,
        panel: PanelClient,
        tracker: DownloadTracker,
        batch: Batch | None,
        deadline: float,
    ) -> None:
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if batch and self.items and remaining > 0:
            await tracker.snapshot(batch, panel, remaining)
        for index, item in self.items.items():
            file = self.files[index]
            if loop.time() >= deadline:
                file.failure = "处理超时，未提交"
                continue
            try:
                async with asyncio.timeout_at(deadline):
                    await panel.add(item)
            except TimeoutError:
                file.unknown = "提交状态未确认，请检查面板任务列表"
            except SubmissionUnconfirmed as exc:
                file.unknown = str(exc)
            except PanelError as exc:
                file.failure = str(exc)
            except Exception as exc:
                logger.warning("提交闪传任务异常（%s）", type(exc).__name__)
                file.unknown = "提交状态未确认，请检查面板任务列表"
            else:
                if batch:
                    tracker.accepted(batch, index)
                else:
                    file.added_at = time.monotonic()
                    file.unknown = "跟踪记录已满"


def multi_receipt(submissions: list[Submission], hint: str, *, final: bool = False) -> str:
    files = [f for submission in submissions for f in submission.files]
    added = sum(bool(f.added_at) for f in files)
    failed = sum(bool(f.failure) for f in files)
    unknown = len(files) - added - failed
    lines = [
        f"{len(submissions)} 台服务器 · 已提交 {added} 个下载任务 · "
        f"未提交 {failed} · 提交未确认 {unknown}"
    ]
    if hint:
        lines.append(hint)
    if final:
        lines.append(f"下载汇总 · 成功 0 · 失败 {failed} · 结果未知 {len(files) - failed}")
    compact = [*lines, "各服任务数（已提交 / 未提交 / 提交未确认）"]
    for submission in submissions:
        name = clean_text(submission.server.name)
        sent = sum(bool(f.added_at) for f in submission.files)
        skipped = sum(bool(f.failure) for f in submission.files)
        unsure = len(submission.files) - sent - skipped
        compact.append(f"{short_name(name, 16)}　{sent} / {skipped} / {unsure}")
        lines.append(f"【{name}】")
        for file in submission.files:
            if file.added_at and file.unknown:
                status = f"已提交，结果未知（{file.unknown}）"
            elif file.added_at:
                status = "已提交"
            elif file.failure:
                status = f"未提交：{file.failure}"
            else:
                status = f"提交未确认：{file.unknown}"
            lines.append(f"- {file.label(40)}　{status}")
    text = "\n".join(lines)
    if len(text.encode()) > TEXT_MESSAGE_MAX_BYTES:
        return bounded_text([*compact, "明细已省略，请用「下载进度 服名 完整文件名」查询。"])
    return text
