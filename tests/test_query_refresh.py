import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import l4d2_qq_bot.app as app_module
from l4d2_qq_bot.app import BotApplication
from l4d2_qq_bot.cards.markdown import markdown_card
from l4d2_qq_bot.cards.views import server_card
from l4d2_qq_bot.commands import CommandKind, match_server, parse_command, server_query_command
from l4d2_qq_bot.config import GroupConfig, ServerConfig, Settings
from l4d2_qq_bot.demo import sample_config, sample_event, sample_statuses
from l4d2_qq_bot.domain import Player
from l4d2_qq_bot.qq.client import QQAPIError
from l4d2_qq_bot.qq.protocol import GroupMessage
from l4d2_qq_bot.qq.replies import ReplySession


def event(text, identifier, *, member="DEMO_MEMBER_OPENID", group="DEMO_GROUP_OPENID"):
    payload = sample_event()
    payload["t"] = "GROUP_MESSAGE_CREATE"
    payload["d"].update(content=text, id=identifier, group_openid=group)
    payload["d"]["author"]["member_openid"] = member
    return payload


def application(*, config=None, status=None, buttons=True):
    client, query = AsyncMock(), AsyncMock()
    config = config or sample_config()
    config.connect_base_url = "https://connect.example.test"

    async def result(address, *, alias="", **kwargs):
        return replace(status or sample_statuses()[0], alias=alias, address=address)

    query.query.side_effect = result
    app = BotApplication(
        client,
        config,
        Settings(_env_file=None, connect_buttons=buttons),
        None,
        Mock(),
        query_service=query,
    )
    return app, client, query


async def handle(app, client, text, identifier="source"):
    message = GroupMessage.from_payload(event(text, identifier))
    await app.handle_message(message, ReplySession(client, message))


def controls(payload):
    return [
        button
        for row in payload["keyboard"]["content"]["rows"]
        for button in row["buttons"]
        if button["id"].startswith("query_")
    ]


@pytest.mark.parametrize(
    "players,count,expected",
    [
        ((), 0, "当前无玩家在线。"),
        ((), 4, "服务器未返回可显示的玩家名称。"),
        (None, 4, "玩家列表获取失败或未开放，在线人数以服务器报告为准。"),
    ],
)
def test_player_states_are_quoted_without_claiming_a_failed_list_is_empty(players, count, expected):
    status = replace(sample_statuses()[0], players=players, player_count=count)
    content = markdown_card(server_card(status))
    assert f"> {expected}" in content
    assert "在线玩家:" not in content
    if count:
        assert "当前无玩家在线" not in content


@pytest.mark.parametrize(
    "name,aliases,expected",
    [
        ("合作服", ["1服"], "查询 合作服"),
        ("合作语音", ["3服"], "查询 3服"),
        ("语音", ["3服"], "查询 3服"),
        ("合作语音", ["晚间语音"], "connect 203.0.113.10:27015"),
    ],
)
def test_retry_selector_round_trips_the_original_configured_target(name, aliases, expected):
    server = ServerConfig(name=name, aliases=aliases, address="203.0.113.10:27015")
    text = server_query_command(server, [server])
    assert text == expected and not text.startswith("/")
    command = parse_command(text)
    if command.kind == CommandKind.QUERY:
        assert match_server([server], command.argument) is server
    else:
        assert command.kind == CommandKind.CONNECT and command.argument == server.address


@pytest.mark.parametrize(
    "text,expected",
    [
        ("综合查询", [("查询合作服", "查询 合作服"), ("再次查询", "综合查询")]),
        ("查询1服", [("🌐 综合查询", "综合查询"), ("🔍 再次查询", "查询 合作服")]),
        (
            "connect 203.0.113.10:27015",
            [("🌐 综合查询", "综合查询"), ("🔍 再次查询", "connect 203.0.113.10:27015")],
        ),
    ],
)
async def test_query_buttons_send_plain_commands_with_no_callback_or_emoji_data(text, expected):
    app, client, query = application()
    try:
        await handle(app, client, text)
        payload = client.send_group.await_args.args[3]
        assert payload["msg_type"] == 2
        buttons = controls(payload)
        assert [(b["render_data"]["label"], b["action"]["data"]) for b in buttons] == expected
        for button in buttons:
            assert button["action"]["type"] == 2
            assert button["action"]["enter"] is True
            assert button["action"]["reply"] is False
            assert button["action"]["permission"] == {"type": 2}
            assert not button["action"]["data"].startswith("/")
            assert not any(icon in button["action"]["data"] for icon in ("🌐", "🔍", "👥"))
        if text == "综合查询":
            assert "- 👥 3/8" in payload["markdown"]["content"]
            assert query.query.await_args.kwargs["include_players"] is False
    finally:
        await app.close()


async def test_display_name_changes_only_configured_query_titles(monkeypatch):
    config = sample_config()
    config.query.allow_private_connect = True
    group = config.groups[0]
    group.direct_server_query = True
    server = group.servers[0]
    symbols = "♠♥♦♣🌐🌎🚫🚗⚠⛔⭕❌🚙🚗🚛😺🌸🌻🌹⭐🌙🌕"
    server.display_name = symbols + "[花园]*"
    info = SimpleNamespace(
        server_name="原服名", map_name="c1m1_hotel", player_count=1, max_players=8, ping=0.03
    )
    monkeypatch.setattr("a2s.ainfo", AsyncMock(return_value=info))
    monkeypatch.setattr("a2s.aplayers", AsyncMock(side_effect=TimeoutError))
    client = AsyncMock()
    app = BotApplication(client, config, Settings(_env_file=None), None, Mock())
    try:
        name = server.display_name
        for text in (name, f"查询{name}", f"重启{name}", f"设置{name} status"):
            assert app_module.route_event(event(text, text), config) is None
            assert app.offer_event(event(text, text)) and app.queue.empty()
        for text in ("重启1服", "设置合作服 status"):
            assert app_module.route_event(event(text, text), config).server is server

        app.start()
        for text in ("查询1服", "合 作服", f"connect {server.address}"):
            assert app.offer_event(event(text, text, member=text))
            await asyncio.wait_for(app.queue.join(), 1)
            assert client.send_group.await_args.args[1] == text
            payload = client.send_group.await_args.args[3]
            body = payload["markdown"]["content"]
            assert body.splitlines()[0] == rf"# {symbols}&#91;花园&#93;\*"
            assert "原服名" not in body and "玩家列表获取失败" in body
            retry = text if text.startswith("connect") else "查询 合作服"
            assert controls(payload)[-1]["action"]["data"] == retry

        await handle(app, client, "connect 203.0.113.20:27015")
        assert client.send_group.await_args.args[3]["markdown"]["content"].startswith("# 原服名\n")
        await handle(app, client, "服务器列表")
        listing = client.send_group.await_args.args[3]["markdown"]["content"]
        assert "合作服" in listing and symbols not in listing
    finally:
        await app.close()


async def test_offline_single_server_keeps_a_short_markdown_card_and_query_buttons():
    app, client, _ = application(status=sample_statuses()[1])
    app.config.groups[0].servers[0].display_name = "🌸 花园"
    try:
        await handle(app, client, "查询1服")
        payload = client.send_group.await_args.args[3]
        assert payload["msg_type"] == 2
        assert payload["markdown"]["content"].startswith("# 合作服\n")
        assert "🌸 花园" not in payload["markdown"]["content"]
        assert "无法连接" in payload["markdown"]["content"]
        assert [b["action"]["data"] for b in controls(payload)] == ["综合查询", "查询 合作服"]
    finally:
        await app.close()


@pytest.mark.parametrize("text", ["查询1服", "合作服"])
async def test_all_player_quotes_and_query_keyboard_survive_pagination(text):
    players = tuple(Player(f"玩家[{i}]*", duration_seconds=i) for i in range(200))
    status = replace(sample_statuses()[0], players=players, player_count=200)
    app, client, _ = application(status=status)
    app.config.safe_mode = False
    app.config.groups[0].direct_server_query = True
    try:
        await handle(app, client, text)
        calls = client.send_group.await_args_list
        assert 1 < len(calls) <= 5
        assert all("keyboard" not in call.args[3] for call in calls[:-1])
        assert len(controls(calls[-1].args[3])) == 2
        text = "\n".join(c.args[3]["markdown"]["content"] for c in calls)
        assert sum(line.startswith("> 玩家&#91;") for line in text.splitlines()) == 200
        assert "&#93;\\* (" in text
        assert all(c.args[3]["markdown"]["content"].startswith("> ") for c in calls[1:])
        assert all(len(c.args[3]["markdown"]["content"].encode()) <= 3200 for c in calls)
    finally:
        await app.close()


async def test_button_rejection_keeps_copyable_query_text_and_does_not_query_again():
    app, client, query = application()
    client.send_group.side_effect = [QQAPIError(403, "304057"), None]
    try:
        await handle(app, client, "查询1服")
        query.query.assert_awaited_once()
        fallback = client.send_group.await_args.args[3]
        assert "keyboard" not in fallback
        assert "综合查询" in fallback["markdown"]["content"]
        assert "查询 合作服" in fallback["markdown"]["content"]
    finally:
        await app.close()


async def test_button_commands_follow_the_ordinary_group_message_path_and_cooldown(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    config = sample_config()
    config.groups[0].servers.append(ServerConfig(name="2服", address="203.0.113.20:27015"))
    config.groups.append(GroupConfig(group_openid="OTHER_GROUP", servers=config.groups[0].servers))
    app, client, query = application(config=config)
    app.start()

    async def send(text, identifier, **kwargs):
        assert app.offer_event(event(text, identifier, **kwargs))
        await asyncio.wait_for(app.queue.join(), 1)

    try:
        await send("综合查询", "overview")
        command = controls(client.send_group.await_args.args[3])[-1]["action"]["data"]
        clock[0] += 3
        await send(command, "button-overview")
        assert query.query.await_count == 4
        await send("查询1服", "first")
        await send("查询 合作服", "same-target-alias")
        assert query.query.await_count == 5
        await send("查询1服", "different-member", member="OTHER_MEMBER")
        await send("查询1服", "different-group", group="OTHER_GROUP")
        await send("查询2服", "different-target")
        assert query.query.await_count == 8
        clock[0] += 3
        await send("查询1服", "after-cooldown")
        assert query.query.await_count == 9
        for identifier in ("help-1", "help-2"):
            await send("帮助", identifier)
        assert client.send_group.await_args.args[1] == "help-2"
    finally:
        await app.close()


@pytest.mark.parametrize(
    "event_type,text",
    [
        ("GROUP_AT_MESSAGE_CREATE", " <@!bot> /aLl "),
        ("GROUP_MESSAGE_CREATE", "查询全部"),
    ],
)
async def test_overview_aliases_share_card_and_cooldown_with_refresh(monkeypatch, event_type, text):
    clock = [100.0]
    monkeypatch.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    config = sample_config()
    config.groups[0].overview_aliases = ["查服", "查询全部", "ALL"]
    app, client, query = application(config=config)
    try:
        first = event(text, "alias")
        first["t"] = event_type
        assert app_module.route_event(first, config).command.kind == CommandKind.OVERVIEW
        assert app.offer_event(first)
        assert app.queue.qsize() == 1
        assert app.offer_event(event(text, "alias"))
        assert app.queue.qsize() == 1
        app.start()
        await asyncio.wait_for(app.queue.join(), 1)
        payload = client.send_group.await_args.args[3]
        assert payload["msg_type"] == 2
        assert "- 👥 3/8" in payload["markdown"]["content"]
        assert [b["action"]["data"] for b in controls(payload)] == ["查询 合作服", "综合查询"]
        assert query.query.await_args.kwargs["include_players"] is False

        assert app.offer_event(event("综合查询", "refresh"))
        assert app.offer_event(event("查服", "another-alias"))
        await asyncio.wait_for(app.queue.join(), 1)
        query.query.assert_awaited_once()
        client.send_group.assert_awaited_once()

        clock[0] += 3
        assert app.offer_event(event("综合查询", "after-cooldown"))
        await asyncio.wait_for(app.queue.join(), 1)
        assert query.query.await_count == 2
        assert client.send_group.await_args.args[1:] == ("after-cooldown", 1, payload)
    finally:
        await app.close()


async def test_overview_aliases_only_queue_whole_messages_in_their_own_group():
    config = sample_config()
    config.groups[0].overview_aliases = ["查服"]
    config.groups.append(GroupConfig(group_openid="OTHER_GROUP", servers=config.groups[0].servers))
    app, _, _ = application(config=config)
    try:
        for ignored in (
            event("查服", "other", group="OTHER_GROUP"),
            event("查服", "unknown", group="UNCONFIGURED"),
            event("查服吗", "suffix"),
            event("帮我查服", "prefix"),
            event("查 服", "space"),
        ):
            assert app_module.route_event(ignored, config) is None
            assert app.offer_event(ignored)
            assert app.queue.empty()
        assert app.offer_event(event("查服", "exact"))
        assert app.queue.qsize() == 1
    finally:
        await app.close()


async def test_direct_query_requires_a_whole_configured_selector():
    config = sample_config()
    group = config.groups[0]
    group.direct_server_query = True
    group.servers.append(
        ServerConfig(name="重启1服", aliases=["Co Op", "11服"], address="203.0.113.20")
    )
    app, client, query = application(config=config)
    try:
        for text in ("帮我查1服", "合作服有人吗", "合作", "服", "1服！", "1服 11服", "Co Op 2"):
            ignored = event(text, text)
            assert app_module.route_event(ignored, config) is None
            assert app.offer_event(ignored) and app.queue.empty()
        assert app.offer_event(event("合作服", "unknown", group="UNCONFIGURED"))
        assert app.queue.empty()

        direct = event("  <@!bot> /cOo P  ", "direct")
        direct["t"] = "GROUP_AT_MESSAGE_CREATE"
        routed = app_module.route_event(direct, config)
        assert routed.command.kind == CommandKind.QUERY and routed.server is group.servers[1]
        assert app.offer_event(direct)
        assert app.offer_event(event("CoOp", "direct"))
        assert app.queue.qsize() == 1
        app.start()
        await asyncio.wait_for(app.queue.join(), 1)
        query.query.assert_awaited_once_with(
            "203.0.113.20:27015", alias="重启1服", allow_private=True, include_players=True
        )
        assert client.send_group.await_args.args[1] == "direct"
        payload = client.send_group.await_args.args[3]
        assert [b["action"]["data"] for b in controls(payload)] == ["综合查询", "查询 重启1服"]
    finally:
        await app.close()


@pytest.mark.parametrize("first,second", [("1 服", "查询 合作服"), ("查询1服", "合作服")])
async def test_direct_and_explicit_queries_share_cooldown_and_card(monkeypatch, first, second):
    clock = [100.0]
    monkeypatch.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    app, client, query = application()
    app.config.groups[0].direct_server_query = True
    app.start()
    try:
        assert app.offer_event(event(first, "first"))
        await asyncio.wait_for(app.queue.join(), 1)
        payload = client.send_group.await_args.args[3]
        assert app.offer_event(event(second, "duplicate"))
        await asyncio.wait_for(app.queue.join(), 1)
        query.query.assert_awaited_once()
        client.send_group.assert_awaited_once()

        clock[0] += 2
        assert app.offer_event(event(second, "after-cooldown"))
        await asyncio.wait_for(app.queue.join(), 1)
        assert query.query.await_count == 2
        assert client.send_group.await_args.args[1:] == ("after-cooldown", 1, payload)
    finally:
        await app.close()


@pytest.mark.parametrize("duplicate", ["查询 合作服", "合作服"])
async def test_inflight_duplicate_is_suppressed_even_after_two_seconds(monkeypatch, duplicate):
    clock = [100.0]
    monkeypatch.setattr(app_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    app, client, query = application()
    app.config.groups[0].direct_server_query = True
    started, release, duplicate_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def result(address, **kwargs):
        started.set()
        await release.wait()
        return sample_statuses()[0]

    query.query.side_effect = result
    original = app._query_key

    def observe(message):
        key = original(message)
        if message.message_id == "duplicate":
            duplicate_seen.set()
        return key

    monkeypatch.setattr(app, "_query_key", observe)
    app.start()
    try:
        assert app.offer_event(event("查询1服", "first"))
        await asyncio.wait_for(started.wait(), 1)
        clock[0] += 4
        assert app.offer_event(event(duplicate, "duplicate"))
        await asyncio.wait_for(duplicate_seen.wait(), 1)
        query.query.assert_awaited_once()
        release.set()
        await asyncio.wait_for(app.queue.join(), 1)
        client.send_group.assert_awaited_once()
    finally:
        release.set()
        await app.close()


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("show_label", [True, False])
@pytest.mark.parametrize(
    "count,show_header",
    [(0, True), (1, True), (3, True), (8, True), (9, True), (32, True), (32, False)],
)
async def test_overview_shortcuts_keep_two_columns_and_a_separate_refresh_row(
    count, show_header, show_label, compact
):
    config = sample_config()
    config.groups[0].compact_overview = compact
    config.groups[0].show_overview_header = show_header
    config.groups[0].show_overview_server_label = show_label
    config.groups[0].servers = [
        ServerConfig(name=f"{i + 1}服", address=f"203.0.113.{i + 1}:27015")
        for i in range(max(1, count))
    ]
    status = replace(
        sample_statuses()[0],
        server_name="周末合作战役服务器",
        player_count=3 if count else 0,
        # Escaped brackets force a second page even with short, unlabelled compact entries.
        map_name="[地图]" * 3 + "战役：重返学校" if compact else "地图" * 10,
    )
    app, client, _ = application(config=config, status=status)
    try:
        await handle(app, client, "综合查询")
        calls = client.send_group.await_args_list
        if count == 32:
            assert 1 < len(calls) <= 5
        assert [c.args[1:3] for c in calls] == [("source", i + 1) for i in range(len(calls))]
        assert all("keyboard" not in c.args[3] for c in calls[:-1])
        payload = calls[-1].args[3]
        rows = payload["keyboard"]["content"]["rows"]
        assert 1 <= len(rows) <= 5
        assert all(1 <= len(row["buttons"]) <= 2 for row in rows)
        assert len(rows[-1]["buttons"]) == 1
        buttons = controls(payload)
        assert [(b["render_data"]["label"], b["action"]["data"]) for b in buttons] == [
            *((f"查询{i + 1}服", f"查询 {i + 1}服") for i in range(min(count, 8))),
            ("再次查询", "综合查询"),
        ]
        body = "\n".join(c.args[3]["markdown"]["content"] for c in calls)
        assert ("L4D2 服务器概览" in body) is show_header
        assert ("仅显示前 8 台" in body) is (count > 8)
        for server in config.groups[0].servers:
            assert (f"&#91;{server.name}&#93;" in body) is show_label
        assert body.count(f"{status.server_name}**") == max(1, count)
        if compact:
            detail = f"👥 {status.player_count}/8 · " + "&#91;地图&#93;" * 3 + "战役：重返..."
            assert [line for line in body.splitlines() if "👥" in line] == [detail] * max(1, count)
        assert all(len(c.args[3]["markdown"]["content"].encode()) <= 3200 for c in calls)
    finally:
        await app.close()


@pytest.mark.parametrize("compact", [False, True])
async def test_overview_filters_empty_and_failed_servers_without_renumbering(compact):
    config = sample_config()
    config.groups[0].compact_overview = compact
    config.groups[0].show_overview_server_label = False
    config.groups[0].servers = [
        ServerConfig(name=name, address=f"203.0.113.{i + 1}:27015")
        for i, name in enumerate(("5服", "3服", "9服", "12服"))
    ]
    config.groups[0].servers[0].display_name = "🌙[月光]*"
    config.groups[0].servers[1].display_name = "⭐ 星光"
    app, client, query = application(config=config)

    async def result(address, *, alias, **kwargs):
        return replace(
            sample_statuses()[0],
            address=address,
            alias=alias,
            online=alias != "3服",
            server_name=" \t\u200b" if alias == "12服" else f"战役{alias}",
            player_count=0 if alias == "9服" else 3,
        )

    query.query.side_effect = result
    try:
        await handle(app, client, "综合查询")
        payload = client.send_group.await_args.args[3]
        body = payload["markdown"]["content"]
        assert [line for line in body.splitlines() if line.startswith("**")] == [
            r"**🌙&#91;月光&#93;\***",
            "**&#91;3服&#93; 离线或无法连接**",
            "**战役9服**",
            "**&#91;12服&#93;**",
        ]
        detail = "👥 0/8 · 死亡中心 · 旅馆" if compact else "- 👥 0/8\n- 死亡中心 · 旅馆"
        assert detail in body
        assert [(b["render_data"]["label"], b["action"]["data"]) for b in controls(payload)] == [
            ("查询5服", "查询 5服"),
            ("查询12服", "查询 12服"),
            ("再次查询", "综合查询"),
        ]
    finally:
        await app.close()


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("text", ["综合查询", "查服", "查询1服", "1服", "服务器列表"])
async def test_overview_layout_is_scoped_to_group_and_command(text, compact):
    config = sample_config()
    group = config.groups[0]
    group.overview_aliases = ["查服"]
    group.direct_server_query = True
    config.groups.append(
        group.model_copy(
            update={
                "group_openid": "OTHER_GROUP",
                "show_overview_server_label": False,
                "compact_overview": compact,
            }
        )
    )
    status = replace(sample_statuses()[0], server_name="合作战役", voice_count=2)
    app, client, _ = application(config=config, status=status)
    app.start()
    try:
        for target in config.groups:
            assert app.offer_event(event(text, "same-id", group=target.group_openid))
            await asyncio.wait_for(app.queue.join(), 1)
        original, hidden = [call.args[3] for call in client.send_group.await_args_list]
        assert original["msg_type"] == hidden["msg_type"] == 2
        if text in ("综合查询", "查服"):
            prefix = "&#91;合作服&#93; "
            body = original["markdown"]["content"]
            assert f"**{prefix}{status.server_name}**" in body
            details = "\n\n- 👥 3/8   🎧2\n- 死亡中心 · 旅馆"
            assert body.endswith(details)
            if compact:
                body = body.removesuffix(details) + "\n👥 3/8 · 死亡中心 · 旅馆"
            assert hidden["markdown"]["content"] == body.replace(prefix, "")
            assert hidden["keyboard"] == original["keyboard"]
        else:
            assert hidden == original
    finally:
        await app.close()


async def test_disabled_buttons_and_image_offline_messages_keep_the_existing_modes():
    app, client, _ = application(buttons=False)
    try:
        await handle(app, client, "综合查询")
        assert "keyboard" not in client.send_group.await_args.args[3]
        assert "仅显示前 8 台" not in client.send_group.await_args.args[3]["markdown"]["content"]
    finally:
        await app.close()
    app, client, _ = application(status=sample_statuses()[1])
    app.settings.reply_format = "image"
    try:
        await handle(app, client, "查询1服")
        assert client.send_group.await_args.args[3]["msg_type"] == 0
        assert "keyboard" not in client.send_group.await_args.args[3]
    finally:
        await app.close()
