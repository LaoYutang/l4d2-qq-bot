"""Build presentation models; preserve unknown and offline states."""

import math
import unicodedata
from dataclasses import replace

from ..domain import (
    Card,
    CardLink,
    CardSection,
    CompactDetail,
    CompactRow,
    ServerStatus,
    VoiceStatus,
)


def clean_text(value: str, limit: int = 200) -> str:
    value = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cf", "Cs"})
    return value[:limit].strip()


def player_name(value: str, *, safe_mode: bool) -> str:
    value = clean_text(value, 80) or "匿名玩家"
    if not safe_mode:
        return value
    if len(value) == 1:
        return value + "*"
    return value[0] + "*" * max(len(value) - 2, 1) + value[-1]


def duration_text(seconds: float) -> str:
    total = max(0, int(seconds)) if math.isfinite(seconds) else 0
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    if days:
        return f"{days}:{hours:02d}:{minutes:02d}:{seconds:02d}"
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def server_card(
    status: ServerStatus,
    *,
    safe_mode: bool = True,
    demo: bool = False,
    temporary: bool = False,
    connection_url: str | None = None,
    voice_connection_url: str = "",
) -> Card:
    label = "模拟数据 · " if demo else ""
    links = (CardLink("🎧 进入语音", voice_connection_url),) if voice_connection_url else ()
    content = server_text(
        status,
        safe_mode=safe_mode,
        temporary=temporary,
        connection_url=connection_url,
        demo=demo,
    )
    if not status.online:
        return Card(
            title=clean_text(status.alias),
            subtitle=f"{label}离线 / 无法连接 · 未获取到真实服务器名",
            accent="#ff987c",
            sections=(CardSection("连接状态", (status.error or "服务器暂不可达，请稍后重试。",)),),
            footer="",
            links=links,
            content=content,
        )
    if status.players is None:
        player_lines = ("玩家列表获取失败或未开放，在线人数以服务器报告为准。",)
    elif not status.players:
        player_lines = (
            ("当前无玩家在线。" if status.player_count == 0 else "服务器未返回可显示的玩家名称。"),
        )
    else:
        player_lines = tuple(
            f"{index:02d}   {player_name(player.name, safe_mode=safe_mode)}"
            f"     {duration_text(player.duration_seconds)}"
            for index, player in enumerate(status.players[:10], 1)
        )
        if len(status.players) > 10:
            player_lines += (f"另有 {len(status.players) - 10} 位玩家未在本卡片展示。",)
    map_name = clean_text(status.map_name or status.map_code)
    voice_sections = ()
    if status.voice_configured:
        voice_sections = (
            CardSection(
                "黑盒语音",
                (f"{status.voice_count} 人在线",)
                if status.voice_count is not None
                else ("语音人数查询失败，不影响游戏服务器状态。",),
            ),
        )
    return Card(
        title=clean_text(status.server_name) or "服务器未返回名称",
        subtitle=f"{label}在线 · 查询快捷名：{clean_text(status.alias)}",
        sections=(
            CardSection(
                "实时状态",
                (
                    f"地图   {map_name}",
                    f"人数   {status.player_count} / {status.max_players}"
                    f"     延迟   {status.ping_ms} ms",
                ),
            ),
            CardSection("在线玩家", player_lines),
        )
        + voice_sections,
        footer="",
        links=links,
        content=content,
    )


def server_text(
    status: ServerStatus,
    *,
    safe_mode: bool,
    temporary: bool,
    connection_url: str | None,
    demo: bool = False,
) -> str:
    lines = []
    if status.online:
        lines.append(clean_text(status.server_name) or "服务器未返回名称")
        if demo:
            lines.insert(0, "模拟数据")
    if status.address:
        lines.append(f"地址: {status.address}")
    if not status.online:
        target = clean_text(status.address if temporary else status.alias)
        lines.append(f"无法连接到服务器 {target}，可能服务器离线或网络问题。")
        return "\n".join(lines)
    lines.append(f"地图: {clean_text(status.map_name or status.map_code)}")
    voice = f" (🎧{status.voice_count})" if status.voice_count is not None and not temporary else ""
    lines.extend(
        [
            f"人数: {status.player_count}/{status.max_players}{voice}",
            f"延迟: {status.ping_ms}ms",
            "",
        ]
    )
    if status.players:
        lines.append("在线玩家:")
        lines.extend(
            f"{player_name(p.name, safe_mode=safe_mode)} ({duration_text(p.duration_seconds)})"
            for p in status.players
        )
    elif status.players is None:
        lines.append("玩家列表获取失败或未开放，在线人数以服务器报告为准。")
    else:
        lines.append(
            "当前无玩家在线。" if status.player_count == 0 else "服务器未返回可显示的玩家名称。"
        )
    if connection_url is not None:
        lines.append(
            f"点击直连: {connection_url}"
            if connection_url
            else f"连接指令: connect {status.address}"
        )
    return "\n".join(lines)


def display_width(text: str) -> int:
    return sum(
        2 if "\u4e00" <= char <= "\u9fff" or "\uff00" <= char <= "\uffef" else 1 for char in text
    )


def truncate_width(text: str, width: int) -> str:
    if display_width(text) <= width:
        return text
    result = ""
    for char in text:
        if display_width(result + char) > width:
            break
        result += char
    return result + "..."


def _single_line(value: str) -> str:
    # Unicode line/paragraph separators must not create extra rows in a server entry.
    return " ".join(clean_text(value).splitlines())


def _has_visible_name(name: str) -> bool:
    # Invalid A2S bytes decode to U+FFFD. Blank glyphs and combining marks alone
    # also leave the server unidentifiable, but punctuation and emoji are valid.
    return any(
        char not in "\ufffd\u2800\u115f\u1160\u3164\uffa0"
        and unicodedata.category(char)[0] in "LNPS"
        for char in name
    )


def with_display_name(status: ServerStatus, display_name: str) -> ServerStatus:
    """Override the online title for rendering without changing the A2S result or selector."""
    if not status.online or not display_name:
        return status
    name = _single_line(display_name)
    return replace(status, server_name=name) if _has_visible_name(name) else status


def _overview_body(
    statuses: list[ServerStatus],
    *,
    show_header: bool,
    show_server_label: bool,
    compact: bool,
    demo: bool,
) -> tuple[str, tuple[CompactRow, ...]]:
    online = [s for s in statuses if s.online]
    lengths = [len(f"{s.player_count}/{s.max_players}") for s in online]
    player_width = max(lengths, default=0)
    lines = ["模拟数据"] if demo else []
    if show_header:
        lines.extend(
            [
                "L4D2 服务器概览",
                f"服务器: {len(online)}/{len(statuses)} 在线",
                f"人数: {sum(s.player_count for s in online)}/{sum(s.max_players for s in online)}",
            ]
        )
    # Keep roles beside the source lines. Names can themselves look like Markdown
    # or counts, and the page boundary may fall between a title and its details.
    rows: list[CompactRow] = [None] * len(lines) if compact else []
    for status in statuses:
        if compact:
            rows.append("heading")
        prefix = f"[{_single_line(status.alias)}]"
        if not status.online:
            lines.append(f"{prefix} 离线或无法连接")
            continue
        server_name = _single_line(status.server_name or "")
        title = truncate_width(server_name, 20)
        visible_name = title if title == server_name else title.removesuffix("...")
        has_name = _has_visible_name(visible_name)
        if compact and not has_name:
            title = ""
        if not show_server_label and has_name:
            prefix = ""
        lines.append(f"{prefix} {title}".strip())
        players = f"{status.player_count}/{status.max_players}"
        # The map API returns plain text. Only the upstream pipe convention
        # separates a suffix; dots and colons may be part of a custom title.
        name = _single_line(status.map_name or status.map_code).partition("|")[0].strip()
        if compact:
            if not _has_visible_name(name):
                code = _single_line(status.map_code)
                name = code if _has_visible_name(code) else "未知地图"
            row = CompactDetail(players, truncate_width(name, 28))
            rows.append(row)
            # A figure space keeps the width of a digit even when ordinary spaces collapse.
            counts = players.ljust(player_width, "\u2007")
            lines.append(f"👥 {counts} · {row.map_name}")
            continue
        width = display_width(prefix)
        padding = "\u3000" * (width // 2) + " " * (width % 2) + " "
        voice = f"   🎧{status.voice_count}" if status.voice_count is not None else ""
        lines.extend(
            [
                f"{padding}👥 {players}{' ' * ((player_width - len(players)) * 2)}{voice}",
                f"{padding}{truncate_width(name, 40)}",
            ]
        )
    return "\n".join(lines), tuple(rows)


def overview_text(
    statuses: list[ServerStatus],
    *,
    show_header: bool = True,
    show_server_label: bool = True,
    compact: bool = False,
    demo: bool = False,
) -> str:
    return _overview_body(
        statuses,
        show_header=show_header,
        show_server_label=show_server_label,
        compact=compact,
        demo=demo,
    )[0]


def overview_card(
    statuses: list[ServerStatus],
    *,
    show_header: bool = True,
    show_server_label: bool = True,
    compact: bool = False,
    demo: bool = False,
) -> Card:
    visible = statuses[:8]
    label = "模拟数据 · " if demo else ""
    subtitle = ""
    if show_header:
        online = [status for status in statuses if status.online]
        subtitle = (
            f"{label}{len(online)}/{len(statuses)} 台在线 · "
            f"{sum(status.player_count for status in online)} / "
            f"{sum(status.max_players for status in online)} 人"
        )
    sections = []
    for status in visible:
        if status.online:
            lines = (
                f"查询快捷名：{clean_text(status.alias)}",
                f"{status.player_count}/{status.max_players} 人 · {status.ping_ms} ms"
                f" · {clean_text(status.map_name or status.map_code)}",
            )
        else:
            lines = ("离线 / 查询超时",)
        if status.voice_configured:
            lines += (
                f"黑盒语音 {status.voice_count} 人在线"
                if status.voice_count is not None
                else "黑盒语音人数暂不可用",
            )
        title = status.server_name if status.online and status.server_name else status.alias
        sections.append(CardSection(clean_text(title), lines))
    if len(statuses) > 8:
        # A later QQ router will paginate before rendering. Local callers still get a visible note.
        sections[-1] = CardSection(
            sections[-1].heading,
            (*sections[-1].lines, f"另有 {len(statuses) - 8} 台服务器需在后续卡片展示。"),
        )
    content, rows = _overview_body(
        statuses,
        show_header=show_header,
        show_server_label=show_server_label,
        compact=compact,
        demo=demo,
    )
    return Card(
        title="L4D2 服务器概览" if show_header else "",
        subtitle=subtitle,
        sections=tuple(sections) or (CardSection("暂无服务器", ("请先配置本群服务器。",)),),
        footer=f"{label}在线统计采用服务器报告 · L4D2 QQ BOT",
        content=content,
        compact_rows=rows,
    )


def voice_card(status: VoiceStatus) -> Card:
    if status.count is None:
        return Card(
            title=f"{clean_text(status.alias)} · 黑盒语音",
            subtitle="未配置" if not status.configured else "查询失败",
            sections=(CardSection("状态", (status.error,)),),
            footer="",
            content=status.error,
        )
    if status.names is None:
        lines = ("在线人数已获取，成员昵称暂不可用。",)
    elif status.count == 0:
        lines = ("当前频道无人在线。",)
    else:
        lines = tuple(clean_text(name, 80) or "匿名成员" for name in status.names[:20])
        if status.count > len(lines):
            lines += (f"另有 {status.count - len(lines)} 位成员未在本卡片展示。",)
        if status.error:
            lines += (status.error,)
    return Card(
        title=f"{clean_text(status.alias)} · 黑盒语音",
        subtitle=f"{status.count} 人在线",
        sections=(CardSection("在线成员", lines),),
        footer="",
        content=(
            f"{clean_text(status.alias)} 语音频道当前无人在线。"
            if status.count == 0
            else f"{clean_text(status.alias)} 语音频道\n在线人数: {status.count}\n"
            + (
                "\n".join(f"- {clean_text(name, 80) or '匿名成员'}" for name in status.names)
                if status.names is not None
                else "在线人数已获取，成员昵称暂不可用。"
            )
        ),
    )
