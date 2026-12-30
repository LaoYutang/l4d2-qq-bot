"""Pure command parsing, without framework event decorators."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .address import normalize_name, parse_address

if TYPE_CHECKING:
    from .config import GroupConfig, ServerConfig

DEFAULT_FLASH_TRANSFER_KEYWORD = "下载"
FLASH_LINK = re.compile(r"https?://qfile\.qq\.com/q/[A-Za-z0-9_-]+(?=$|[\s。，；,;?#])")


class CommandKind(StrEnum):
    HELP = "help"
    QUERY = "query"
    OVERVIEW = "overview"
    ADDRESSES = "addresses"
    CONNECT = "connect"
    VOICE = "voice"
    GROUP_ID = "group_id"
    USER_ID = "user_id"
    RCON = "rcon"
    RESTART = "restart"
    FLASH = "flash"
    DOWNLOAD_PROGRESS = "download_progress"


@dataclass(frozen=True, slots=True)
class Command:
    kind: CommandKind
    argument: str = ""
    page: int = 1


def command_text(content: str) -> str:
    # QQ's current event already strips the bot mention; older payloads may retain it.
    content = re.sub(r"^\s*<@!?[A-Za-z0-9_-]+>\s*", "", content).strip()
    return content.removeprefix("/").strip()


def parse_command(content: str, group: GroupConfig | None = None) -> Command | None:
    content = command_text(content)
    keyword = group.flash_transfer_keyword if group else DEFAULT_FLASH_TRANSFER_KEYWORD
    if keyword and content.startswith(keyword):
        if link := FLASH_LINK.match(content[len(keyword) :].lstrip()):
            return Command(CommandKind.FLASH, link[0])

    command = _parse_builtin(content)
    if group and group.overview_aliases:
        key = content.casefold()
        is_alias = any(key == alias.casefold() for alias in group.overview_aliases)
        if is_alias and _is_unmatched(command, group.servers):
            return Command(CommandKind.OVERVIEW)
    # Only plain messages can be server selectors. Never reinterpret a command
    # (even one with an unknown target) or parse the configured name as a command.
    if (
        command is None
        and group
        and group.direct_server_query
        and not FLASH_LINK.search(content)
        and match_server(group.servers, content)
    ):
        return Command(CommandKind.QUERY, content)
    # Existing commands, overview aliases and direct selectors keep their priority.
    if command is None and (match := re.fullmatch(r"下载进度(?:\s+(.+))?", content)):
        argument = match[1] or ""
        if not argument or group is None or match_server_prefix(group.servers, argument)[0]:
            return Command(CommandKind.DOWNLOAD_PROGRESS, argument)
    return command


def flash_keyword_available(keyword: str) -> bool:
    if keyword.casefold() in {"connect", "确认", "全部"} or re.match(r"下载进度(?:\s|$)", keyword):
        return False
    try:
        return _parse_builtin(keyword.casefold()) is None
    except ValueError:
        return False


def overview_alias_available(alias: str, servers: list[ServerConfig]) -> bool:
    # Restart confirmations and flash-transfer selections are handled outside the parser.
    if alias in {"确认", "全部"} or re.fullmatch(r"[0-9]{1,3}(?:\s+[0-9]{1,3})*", alias):
        return False
    if FLASH_LINK.search(alias.casefold()):
        return False
    try:
        command = _parse_builtin(alias.casefold())
    except ValueError:
        return False
    return _is_unmatched(command, servers)


def _is_unmatched(command: Command | None, servers: list[ServerConfig]) -> bool:
    # “查询全部” is available unless “全部” already selects a server in this group.
    return command is None or (
        command.kind == CommandKind.QUERY and match_server(servers, command.argument) is None
    )


def _parse_builtin(content: str) -> Command | None:
    if content.casefold() in {"获取群id", "群id"}:
        return Command(CommandKind.GROUP_ID)
    if content.casefold() in {"获取用户id", "获取我的id", "我的id"}:
        return Command(CommandKind.USER_ID)
    if match := re.fullmatch(
        r"获取用户id(?:\s+|(?=@|<@|<qqbot-at-))(.+)", content, flags=re.IGNORECASE | re.DOTALL
    ):
        return Command(CommandKind.USER_ID, match[1].strip())
    if content in {"帮助", "help"}:
        return Command(CommandKind.HELP)
    if content == "综合查询":
        return Command(CommandKind.OVERVIEW)
    for prefix, kind in (("设置", CommandKind.RCON), ("重启", CommandKind.RESTART)):
        if content.startswith(prefix):
            return Command(kind, content.removeprefix(prefix).strip())
    voice_argument = None
    if content.startswith("语音"):
        voice_argument = content.removeprefix("语音").strip()
    elif content.endswith("语音"):
        voice_argument = content.removeprefix("查询").removesuffix("语音").strip()
    if voice_argument is not None:
        if not voice_argument:
            raise ValueError("请输入服务器快捷名，例如：语音1服")
        return Command(CommandKind.VOICE, voice_argument)
    if match := re.fullmatch(r"(?:服务器列表|服务器地址|连接指令)(?:\s+([0-9]{1,3}))?", content):
        page = int(match[1]) if match[1] else 0
        if match[1] and page < 1:
            raise ValueError("页码从 1 开始")
        return Command(CommandKind.ADDRESSES, page=page)
    if content.startswith("查询"):
        argument = content.removeprefix("查询").strip()
        if not argument:
            raise ValueError("请输入服务器名称，例如：查询 主服务器")
        return Command(CommandKind.QUERY, argument)
    if match := re.fullmatch(r"connect\s+(.+)", content, flags=re.IGNORECASE):
        return Command(CommandKind.CONNECT, parse_address(match[1]).address)
    return None


def match_server(servers: list[ServerConfig], name: str) -> ServerConfig | None:
    target = normalize_name(name)
    matches = [
        server
        for server in servers
        if target in {normalize_name(item) for item in [server.name, *server.aliases]}
    ]
    return matches[0] if len(matches) == 1 else None


def match_server_prefix(
    servers: list[ServerConfig], argument: str
) -> tuple[ServerConfig | None, str]:
    """Match the longest complete selector, with whitespace before any command."""
    # A full selector can contain a shorter server name followed by whitespace.
    # It still identifies that full server and needs a command, not a shorter target.
    if server := match_server(servers, argument):
        return server, ""
    candidates = []
    for index, character in enumerate(argument):
        if character.isspace():
            server = match_server(servers, argument[:index])
            if server:
                candidates.append((index, server, argument[index:].strip()))
    if candidates:
        _, server, command = max(candidates, key=lambda entry: entry[0])
        return server, command
    return None, ""


def match_rcon_target(
    servers: list[ServerConfig], argument: str
) -> tuple[ServerConfig | None, str]:
    return match_server_prefix(servers, argument)


def server_query_command(server: ServerConfig, servers: list[ServerConfig]) -> str:
    """Round-trip a configured selector instead of guessing from the A2S title."""
    for selector in (server.name, *server.aliases):
        if any(ord(char) < 32 for char in selector):
            continue
        text = f"查询 {selector}"
        try:
            command = parse_command(text)
        except ValueError:
            continue
        if (
            command is not None
            and command.kind == CommandKind.QUERY
            and match_server(servers, command.argument) is server
        ):
            return text
    # Names ending in “语音” may all select the voice command. CONNECT is an
    # existing query command and keeps an otherwise unaddressable target exact.
    return f"connect {server.address}"
