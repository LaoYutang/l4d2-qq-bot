"""Native QQ Markdown from the same sanitized presentation model as PNG cards."""

import html
import re
from itertools import pairwise

from ..domain import Card, CompactRow
from .views import clean_text


def escape_text(value: str, limit: int = 200) -> str:
    value = html.escape(clean_text(value, limit), quote=False)
    # QQ treats \( ... \) and \[ ... \] as math delimiters. Bare parentheses
    # are ordinary prose; entities keep square brackets literal without creating links.
    value = re.sub(r"([\\`*_{}#+!|>~])", r"\\\1", value)
    # Escape list/separator markers without splitting hyphens inside URL hostnames.
    value = re.sub(r"^-", r"\\-", value)
    return value.replace("[", "&#91;").replace("]", "&#93;")


def _overview_headings(lines: list[str]) -> set[int]:
    # The indented player count identifies an online server even without either label.
    return {
        index
        for index, (heading, detail) in enumerate(pairwise(lines))
        if re.match(r"\S", heading) and re.match(r"\s+👥 \d+/\d+", detail)
    }


def _is_voice_content(lines: list[str]) -> bool:
    return (
        len(lines) >= 2
        and lines[0].endswith(" 语音频道")
        and re.fullmatch(r"在线人数: \d+", lines[1]) is not None
    )


def markdown_text(
    content: str,
    *,
    player_list_continuation: bool = False,
    overview_headings: set[int] | None = None,
    line_offset: int = 0,
    voice_list_continuation: bool = False,
    compact_rows: tuple[CompactRow, ...] = (),
) -> str:
    """Style the existing reply body without adding titles, labels or footer text."""
    blocks: list[str] = []
    first = True
    in_player_list = player_list_continuation
    lines = content.splitlines()
    if overview_headings is None:
        overview_headings = _overview_headings(lines)
    is_overview = bool(compact_rows or overview_headings) or "L4D2 服务器概览" in lines[:2]
    is_server = not is_overview and any(line.startswith(("地址: ", "地图: ")) for line in lines[:4])
    is_voice = voice_list_continuation or _is_voice_content(lines)
    for index, line in enumerate(lines, start=line_offset):
        padding = line[: len(line) - len(line.lstrip())]
        is_voice_member = is_voice and line.startswith("- ")
        text = escape_text(line[2:] if is_voice_member else line.lstrip(), len(line))
        if not text:
            blocks.append("")
            continue
        if index < len(compact_rows) and (role := compact_rows[index]):
            row = f"**{text}**" if role == "heading" else text
            if index > line_offset and compact_rows[index - 1]:
                blocks[-1] += "\n" + row
            else:
                blocks.append(row)
            first = False
            continue
        if index in overview_headings:
            blocks.append(f"**{text}**")
            first = False
            continue
        if line == "在线玩家:" and (not first or player_list_continuation):
            in_player_list = True
        is_player = in_player_list and re.fullmatch(r".+ \(\d+(?::\d{2}){1,3}\)", line)
        if line != "在线玩家:" and not is_player:
            in_player_list = False
        short = len(text.encode("utf-8")) <= 1000
        is_quote = not padding and (
            (is_overview and line.startswith(("服务器: ", "人数: ")))
            or (is_server and line.startswith(("地址: ", "地图: ", "人数: ", "延迟: ")))
        )
        is_player_notice = is_server and line in {
            "当前无玩家在线。",
            "服务器未返回可显示的玩家名称。",
            "玩家列表获取失败或未开放，在线人数以服务器报告为准。",
        }
        if is_player or is_player_notice or is_quote:
            if blocks and blocks[-1].startswith("> "):
                blocks[-1] += f"\n> {text}"
            else:
                blocks.append(f"> {text}")
        elif is_voice_member or (is_overview and padding):
            item = f"- {text}"
            if blocks and blocks[-1].startswith("- "):
                blocks[-1] += f"\n{item}"
            else:
                blocks.append(item)
        elif not padding and short and line.startswith("["):
            blocks.append(f"**{text}**")
        elif first and short:
            blocks.append(f"# {text}")
        elif not padding and short and text.endswith((":", "：")):
            blocks.append(f"## {text}")
        elif not padding and short and re.match(r"^.{1,12}[:：] ", line):
            blocks.append(f"**{text}**")
        else:
            # Escape numbered prompts so Markdown cannot renumber file/server choices.
            text = re.sub(r"^(\d+)\.(?=\s)", r"\1\\.", text)
            # Plain-text alignment spaces would create an indented code block in QQ.
            blocks.append(text)
        first = False
    return "\n\n".join(blocks)


def markdown_text_pages(
    content: str, *, max_bytes: int = 3200, compact_rows: tuple[CompactRow, ...] = ()
) -> list[tuple[str, str]]:
    """Paginate source text before formatting so escapes and styles stay complete.

    Each page keeps its original text for an explicitly rejected Markdown reply.
    """
    pages: list[tuple[str, str]] = []
    start = 0
    player_list_start = content.find("\n在线玩家:\n")
    lines = content.splitlines()
    # A page can end between a server name and its player count.
    overview_headings = _overview_headings(lines)
    line_offset = 0
    is_voice = _is_voice_content(lines)

    def format_page(plain: str) -> str:
        return markdown_text(
            plain,
            player_list_continuation=0 <= player_list_start < start,
            overview_headings=overview_headings,
            line_offset=line_offset,
            voice_list_continuation=is_voice and start > 0,
            compact_rows=compact_rows,
        )

    while start < len(content):
        lower, upper = 0, min(len(content) - start, max_bytes)
        while lower < upper:
            middle = (lower + upper + 1) // 2
            formatted = format_page(content[start : start + middle])
            if len(formatted.encode("utf-8")) <= max_bytes:
                lower = middle
            else:
                upper = middle - 1
        if not lower:
            raise ValueError("Markdown 单页字节预算不足")
        end = start + lower
        if end < len(content):
            boundary = content.rfind("\n", start, end)
            if boundary >= start + lower // 2:
                end = boundary + 1
        plain = content[start:end]
        formatted = format_page(plain)
        if formatted.strip():
            pages.append((formatted, plain))
        line_offset += plain.count("\n")
        start = end
    return pages


def markdown_card(card: Card, *, connection_command: str = "", max_bytes: int = 3200) -> str:
    """Bound one message and reserve space for the connection command and footer."""
    if card.content:
        content = markdown_text(card.content, compact_rows=card.compact_rows)
        if len(content.encode("utf-8")) > max_bytes:
            content = (
                content.encode("utf-8")[: max_bytes - 3].decode("utf-8", errors="ignore") + "…"
            )
        return content
    ending = []
    if connection_command:
        ending.append(f"**连接指令**\n{escape_text(connection_command)}")
    for link in card.links[:2]:
        if len(link.url) <= 512:
            url = link.url.replace("(", "%28").replace(")", "%29").replace("\\", "%5C")
            ending.append(f"[{escape_text(link.label, 40)}]({url})")
        else:
            ending.append(f"{escape_text(link.label, 40)}：请使用下方按钮。")
    if card.footer:
        ending.append(f"> {escape_text(card.footer)}")
    suffix = "\n\n".join(ending)
    notice = "\n\n部分内容较长，已省略。"
    budget = max_bytes - len((suffix + notice + "\n\n").encode("utf-8"))
    blocks = [f"# {escape_text(card.title, 80)}"]
    if card.subtitle:
        blocks.append(escape_text(card.subtitle))
    for section in card.sections:
        if connection_command and section.heading in {"连接服务器", "服务器地址"}:
            continue
        blocks.append(f"## {escape_text(section.heading, 80)}")
        blocks.extend(escape_text(line, 160) for line in section.lines)
    result = ""
    truncated = False
    for block in blocks:
        candidate = result + ("\n\n" if result else "") + block
        if len(candidate.encode("utf-8")) > budget:
            truncated = True
            break
        result = candidate
    if truncated:
        result += notice
    return result + ("\n\n" + suffix if suffix else "")
