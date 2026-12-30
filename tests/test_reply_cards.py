import html
import re
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from l4d2_qq_bot.app import BotApplication
from l4d2_qq_bot.cards.markdown import markdown_card, markdown_text_pages
from l4d2_qq_bot.cards.renderer import CardRenderer
from l4d2_qq_bot.cards.views import overview_card, server_card, voice_card, with_display_name
from l4d2_qq_bot.config import ServerConfig, Settings
from l4d2_qq_bot.demo import sample_config, sample_event, sample_statuses
from l4d2_qq_bot.domain import VoiceStatus
from l4d2_qq_bot.qq.client import QQAPIError, QQTransportError
from l4d2_qq_bot.qq.protocol import GroupMessage
from l4d2_qq_bot.qq.replies import ReplySession, split_text
from l4d2_qq_bot.services.management import ManagementService


def visible_lines(content):
    lines = []
    for line in content.splitlines():
        line = re.sub(r"^(?:#{1,2} |> |- )", "", line)
        if line.startswith("**") and line.endswith("**"):
            line = line[2:-2]
        line = html.unescape(re.sub(r"\\(.)", r"\1", line))
        if line.strip():
            lines.append(line.strip())
    return lines


@pytest.mark.parametrize(
    "card",
    [
        server_card(sample_statuses()[0], connection_url="https://connect.example/a"),
        server_card(sample_statuses()[0], temporary=True, connection_url=""),
        server_card(sample_statuses()[1]),
        server_card(sample_statuses()[2]),
        overview_card(sample_statuses()),
        voice_card(VoiceStatus("1服", True, count=0, names=())),
        voice_card(VoiceStatus("1服", True, error="语音查询失败。")),
    ],
)
def test_native_layout_keeps_the_existing_visible_body(card):
    content = markdown_card(card)
    assert content.startswith("> 地址: " if card.content.startswith("地址: ") else "# ")
    assert visible_lines(content) == [
        line.strip() for line in card.content.splitlines() if line.strip()
    ]
    assert "查询快捷名" not in content and "查询时间" not in content and "已脱敏" not in content


def test_overview_player_count_and_map_are_compact_list_items():
    online = replace(
        sample_statuses()[0],
        alias="1服",
        server_name="真实服务器(测试)",
        map_name="[地图]* | 旅馆",
        voice_count=2,
    )
    content = markdown_card(overview_card([online, sample_statuses()[1]]))
    assert content.startswith("# L4D2 服务器概览\n\n> 服务器: 1/2 在线\n> 人数: 3/8")
    assert ("**&#91;1服&#93; 真实服务器(测试)**\n\n- 👥 3/8   🎧2\n- &#91;地图&#93;\\*") in content
    assert "**&#91;对抗服&#93; 离线或无法连接**" in content
    assert sum(line.startswith("- ") for line in content.splitlines()) == 2


@pytest.mark.parametrize("show_header", [True, False])
@pytest.mark.parametrize("show_label", [True, False])
def test_overview_details_keep_list_format_and_order_across_pages(show_header, show_label):
    statuses = [
        replace(
            sample_statuses()[0],
            alias=f"{index}服",
            server_name=f"真实服务器{index}(测试)",
            map_name="很长的地图名称" * 10,
        )
        for index in range(1, 33)
    ]
    card = overview_card(statuses, show_header=show_header, show_server_label=show_label)
    pages = markdown_text_pages(card.content)
    assert 1 < len(pages) <= 5
    assert "".join(plain for _, plain in pages) == card.content
    assert sum(line.startswith("- ") for content, _ in pages for line in content.splitlines()) == 64
    assert sum(content.count("**") for content, _ in pages) == 64
    assert all(not content.startswith("# ") for content, _ in pages[1:])
    assert all(len(content.encode("utf-8")) <= 3200 for content, _ in pages)
    assert [line for content, _ in pages for line in visible_lines(content)] == [
        line.strip() for line in card.content.splitlines() if line.strip()
    ]


def test_hidden_overview_header_only_removes_summary_even_with_offline_first():
    online, offline, _ = sample_statuses()
    statuses = [offline, replace(online, player_count=0, voice_count=2, map_name="[旅馆]*")]
    original = overview_card(statuses)
    hidden = overview_card(statuses, show_header=False)
    assert hidden.content == original.content.split("\n", 3)[3]
    assert hidden.content.startswith("[对抗服] 离线或无法连接\n[合作服]")
    assert markdown_card(hidden) == markdown_card(original).split("\n\n", 2)[2]
    assert "- 👥 0/8   🎧2\n- &#91;旅馆&#93;\\*" in markdown_card(hidden)


def test_unlabelled_title_keeps_its_own_brackets_and_style_at_page_boundary():
    status = replace(sample_statuses()[0], server_name="人数: [实服]*", map_name="旅馆")
    card = overview_card([status], show_header=False, show_server_label=False)
    heading = r"**人数: &#91;实服&#93;\***"
    details = "- 👥 3/8\n- 旅馆"
    assert markdown_card(card) == f"{heading}\n\n{details}"
    pages = markdown_text_pages(card.content, max_bytes=len(heading.encode()))
    assert [body for body, _ in pages] == [heading, details]


@pytest.mark.parametrize("name", ["", "\t\u200b", "\u2800\u3164\ufe0f", "\ufffd" * 30 + "服"])
def test_overview_keeps_label_without_a_recognizable_server_name(name):
    status = replace(sample_statuses()[0], server_name=name)
    card = overview_card([status], show_header=False, show_server_label=False)
    assert card.content.startswith("[合作服]")
    assert markdown_card(card).startswith("**&#91;合作服&#93;")


def test_overview_unicode_separators_do_not_shift_headings_across_pages():
    status = replace(sample_statuses()[0], server_name="A\u2028B", map_name="Map\u2029A")
    card = overview_card(
        [status, replace(status, server_name="🎮")], show_header=False, show_server_label=False
    )
    pages = markdown_text_pages(card.content, max_bytes=34)
    assert len(pages) > 1
    assert [line for body, _ in pages for line in body.splitlines() if line] == [
        "**A B**",
        "- 👥 3/8",
        "- Map A",
        "**🎮**",
        "- 👥 3/8",
        "- Map A",
    ]


def test_display_name_is_one_visible_line_and_keeps_the_original_status():
    status = sample_statuses()[0]
    assert with_display_name(status, "\t\u200b\u2800\ufe0f") is status
    renamed = with_display_name(status, "🌐\x00合\n作\u2028服\u2029(周末)\u202e")
    assert renamed == replace(status, server_name="🌐合作 服 (周末)")
    assert server_card(renamed).title == "🌐合作 服 (周末)"
    assert status.server_name == "一起打僵尸 · 合作战役"
    long_title = with_display_name(status, "🌕" * 21)
    for compact in (False, True):
        card = overview_card([long_title], show_header=False, compact=compact)
        assert card.content.splitlines()[0] == "[合作服] " + "🌕" * 20 + "..."


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("mode", ["image", "markdown"])
@pytest.mark.parametrize("show_label", [True, False])
async def test_overview_switches_in_png_and_plain_text_fallback(mode, show_label, compact):
    client = AsyncMock()
    config = sample_config()
    group = config.groups[0]
    group.show_overview_header = False
    group.show_overview_server_label = show_label
    group.compact_overview = compact
    settings = Settings(_env_file=None, reply_format=mode, connect_buttons=False)
    renderer = CardRenderer()
    query = AsyncMock()
    online, offline, unnamed = sample_statuses()
    statuses = [
        replace(online, server_name="合作战役", map_name="死亡中心 | 旅馆", voice_count=0),
        offline,
        replace(unnamed, server_name="", player_count=12),
    ]
    group.servers = [ServerConfig(name=s.alias, address=s.address) for s in statuses]
    group.servers[0].display_name = "合作战役"
    query.query.side_effect = [replace(statuses[0], server_name="原始服名"), *statuses[1:]]
    app = BotApplication(client, config, settings, renderer, Mock(), query_service=query)
    message = replace(GroupMessage.from_payload(sample_event()), content="综合查询")
    original = overview_card(statuses, show_header=False, compact=compact)
    body = original.content
    if compact:
        if not show_label:
            body = body.removeprefix("[合作服] ")
        _, first, _, _, last = body.splitlines()
        assert first == "👥 3/8\u2007\u2007 · 死亡中心"
        assert last == "👥 12/16 · 重返学校 · 校园"
    elif not show_label:
        _, players, map_name, rest = body.split("\n", 3)
        body = f"合作战役\n {players.lstrip()}\n {map_name.lstrip()}\n{rest}"
    assert body.splitlines()[0] == ("[合作服] 合作战役" if show_label else "合作战役")
    assert "[对抗服] 离线或无法连接\n[三方图服]\n" in body
    try:
        if mode == "image":
            client.upload_png.return_value.file_info = "fixture-image"
        else:
            client.send_group.side_effect = [QQAPIError(403, 304036), None]
        await app.handle_message(message, ReplySession(client, message))
        payload = client.send_group.await_args.args[3]
        if mode == "image":
            client.upload_png.assert_awaited_once_with(
                message.group_openid, renderer.render(replace(original, content=body))
            )
            assert payload == {"msg_type": 7, "media": {"file_info": "fixture-image"}}
        else:
            assert payload["msg_type"] == 0
            assert payload["content"].split("\n\n", 1)[1] == body
        assert query.query.await_count == len(statuses)
    finally:
        await app.close()


@pytest.mark.parametrize(
    "command, expected, msg_type",
    [
        ("帮助", "查询 服务器名", 2),
        ("查询1服", "一起打僵尸", 2),
        ("connect 203.0.113.10:27015", "地址: 203.0.113.10:27015", 2),
        ("综合查询", "L4D2 服务器概览", 2),
        ("服务器列表", "服务器列表", 2),
        ("语音1服", "合作服 语音频道当前无人在线。", 0),
        ("查询1服语音", "合作服 语音频道当前无人在线。", 0),
        ("1服语音", "合作服 语音频道当前无人在线。", 0),
        ("获取群ID", "DEMO_GROUP_OPENID", 0),
        ("获取用户ID", "DEMO_MEMBER_OPENID", 0),
        ("查询", "请输入服务器名称，例如：查询 主服务器", 0),
        ("服务器列表 2", "页码超出范围，当前共 1 页。", 0),
    ],
)
async def test_command_replies_use_cards_for_results_and_plain_text_for_notices(
    command, expected, msg_type
):
    client = AsyncMock()
    query = AsyncMock()
    query.query.return_value = sample_statuses()[0]
    voice = AsyncMock()
    voice.configured = Mock(return_value=False)
    voice.query.return_value = VoiceStatus("合作服", True, count=0, names=())
    app = BotApplication(
        client,
        sample_config(),
        Settings(_env_file=None),
        None,
        Mock(),
        query_service=query,
        voice=voice,
    )
    message = replace(GroupMessage.from_payload(sample_event()), content=command)
    try:
        await app.handle_message(message, ReplySession(client, message))
        client.send_group.assert_awaited_once()
        group, message_id, sequence, payload = client.send_group.await_args.args
        assert (group, message_id, sequence) == (message.group_openid, message.message_id, 1)
        assert payload["msg_type"] == msg_type
        if msg_type == 2:
            assert "content" not in payload
            assert payload["markdown"]["content"].startswith("# ")
            lines = visible_lines(payload["markdown"]["content"])
        else:
            assert "markdown" not in payload
            lines = payload["content"].splitlines()
        assert any(expected in line for line in lines)
        if command == "帮助":
            assert "工坊" not in payload["markdown"]["content"]
            assert "查询服务器名语音" in payload["markdown"]["content"]
            assert "服务器名语音" in payload["markdown"]["content"]
        if command in {"查询1服", "connect 203.0.113.10:27015"}:
            assert (
                "> 地址: 203.0.113.10:27015\n> 地图: 死亡中心 · 旅馆\n> 人数: 3/8\n> 延迟: 42ms"
            ) in payload["markdown"]["content"]
        if command in {"语音1服", "查询1服语音", "1服语音"}:
            voice.query.assert_awaited_once()
            query.query.assert_not_awaited()
        client.upload_png.assert_not_awaited()
    finally:
        await app.close()


@pytest.mark.parametrize(
    "base_url, buttons, expected_urls",
    [
        (
            "https://connect.example",
            True,
            [
                "https://connect.example/203.0.113.10:27015",
                "https://connect.example/203.0.113.20:27015",
            ],
        ),
        ("", True, []),
        ("https://connect.example", False, []),
    ],
)
@pytest.mark.parametrize("command", ["服务器地址", "服务器列表", "连接指令"])
async def test_address_list_uses_buttons_or_copyable_commands(
    base_url, buttons, expected_urls, command
):
    client = AsyncMock()
    config = sample_config()
    config.connect_base_url = base_url
    config.groups[0].servers.append(ServerConfig(name="对抗服", address="203.0.113.20:27015"))
    app = BotApplication(
        client, config, Settings(_env_file=None, connect_buttons=buttons), None, Mock()
    )
    message = replace(GroupMessage.from_payload(sample_event()), content=command)
    try:
        await app.handle_message(message, ReplySession(client, message))
        client.send_group.assert_awaited_once()
        payload = client.send_group.await_args.args[3]
        content = payload["markdown"]["content"]
        assert visible_lines(content)[0] == "服务器列表"
        assert "===" not in content and "点击下方" not in content and "https://" not in content
        assert content.count("connect ") == 2 - len(expected_urls)
        rows = payload.get("keyboard", {}).get("content", {}).get("rows", [])
        actual = [button for row in rows for button in row["buttons"]]
        assert [button["action"]["data"] for button in actual] == expected_urls
        expected_labels = ["合作服", "对抗服"] if len(expected_urls) == 2 else []
        assert [button["render_data"]["label"] for button in actual] == expected_labels
        prefix = "" if expected_urls else "connect "
        assert visible_lines(content) == [
            "服务器列表",
            f"[合作服] {prefix}203.0.113.10:27015",
            f"[对抗服] {prefix}203.0.113.20:27015",
        ]
    finally:
        await app.close()


@pytest.mark.parametrize("count", [1, 5, 6, 10, 11, 26, 32])
async def test_address_list_keeps_all_button_targets_within_platform_limits(count):
    client = AsyncMock()
    config = sample_config()
    config.connect_base_url = "https://connect.example"
    config.groups[0].servers = [
        ServerConfig(name=f"{index}服", address=f"203.0.113.{index}:27015")
        for index in range(1, count + 1)
    ]
    app = BotApplication(client, config, Settings(_env_file=None), None, Mock())
    message = replace(GroupMessage.from_payload(sample_event()), content="服务器列表")
    try:
        await app.handle_message(message, ReplySession(client, message))
        calls = client.send_group.await_args_list
        assert len(calls) == (count + 9) // 10
        assert [call.args[2] for call in calls] == list(range(1, len(calls) + 1))
        targets = []
        labels = []
        for index, call in enumerate(calls):
            assert call.args[1] == message.message_id and call.args[3]["msg_type"] == 2
            content = call.args[3]["markdown"]["content"]
            batch = config.groups[0].servers[index * 10 : (index + 1) * 10]
            assert visible_lines(content) == [
                "服务器列表",
                *(f"[{server.name}] {server.address}" for server in batch),
            ]
            assert len(content.encode("utf-8")) <= 3200
            rows = call.args[3]["keyboard"]["content"]["rows"]
            assert 1 <= len(rows) <= 5
            assert all(1 <= len(row["buttons"]) <= 2 for row in rows)
            targets.extend(button["action"]["data"] for row in rows for button in row["buttons"])
            labels.extend(
                button["render_data"]["label"] for row in rows for button in row["buttons"]
            )
        assert targets == [
            f"https://connect.example/203.0.113.{index}:27015" for index in range(1, count + 1)
        ]
        assert labels == [f"{index}服" for index in range(1, count + 1)]
    finally:
        await app.close()


@pytest.mark.parametrize(
    "address", ["203.0.113.42:27016", "l4d2-server.example.test:28015", "[2001:db8::42]:27017"]
)
async def test_address_list_displays_game_endpoint_without_exposing_other_urls(address):
    client = AsyncMock()
    config = sample_config()
    config.connect_base_url = "https://connect.example.test/custom/join"
    server = ServerConfig(
        name="合作服",
        address=address,
        panel_url="https://internal-panel.example.test:8443/manage",
        panel_token="fixture-panel-token",
        rcon_password="fixture-rcon-password",
        voice_connect_url="https://voice.example.test/invite",
    )
    config.groups[0].servers = [server]
    app = BotApplication(client, config, Settings(_env_file=None), None, Mock())
    message = replace(GroupMessage.from_payload(sample_event()), content="服务器地址")
    try:
        await app.handle_message(message, ReplySession(client, message))
        client.send_group.assert_awaited_once()
        payload = client.send_group.await_args.args[3]
        assert visible_lines(payload["markdown"]["content"]) == [
            "服务器列表",
            f"[合作服] {address}",
        ]
        assert "https://" not in payload["markdown"]["content"]
        assert payload["keyboard"]["content"]["rows"][0]["buttons"][0]["action"]["data"] == (
            f"https://connect.example.test/custom/join/{address}"
        )
        assert all(
            value not in str(payload)
            for value in (
                server.panel_url,
                server.panel_token,
                server.rcon_password,
                server.voice_connect_url,
            )
        )
    finally:
        await app.close()


@pytest.mark.parametrize("rejection_codes", [(304057,), (304036, 304036)])
async def test_address_list_rejection_keeps_game_address_and_copyable_command(rejection_codes):
    client = AsyncMock()
    client.send_group.side_effect = [*(QQAPIError(200, code) for code in rejection_codes), None]
    config = sample_config()
    config.connect_base_url = "https://connect.example.test"
    app = BotApplication(client, config, Settings(_env_file=None), None, Mock())
    message = replace(GroupMessage.from_payload(sample_event()), content="服务器地址")
    try:
        await app.handle_message(message, ReplySession(client, message))
        calls = client.send_group.await_args_list
        assert [call.args[2] for call in calls] == list(range(1, len(rejection_codes) + 2))
        assert all(call.args[1] == message.message_id for call in calls)
        payload = calls[-1].args[3]
        assert "keyboard" not in payload
        if len(rejection_codes) == 1:
            assert payload["msg_type"] == 2
            content = payload["markdown"]["content"]
            lines = visible_lines(content)
        else:
            assert payload["msg_type"] == 0
            content = payload["content"]
            lines = content.splitlines()
        assert "[合作服] 203.0.113.10:27015" in lines
        assert "[合作服] connect 203.0.113.10:27015" in lines
        assert "被平台拒绝" in content
        assert "https://" not in content
    finally:
        await app.close()


async def test_address_list_without_servers_does_not_invent_an_address_or_button():
    client = AsyncMock()
    config = sample_config()
    config.groups[0].servers = []
    config.connect_base_url = "https://connect.example.test"
    app = BotApplication(client, config, Settings(_env_file=None), None, Mock())
    message = replace(GroupMessage.from_payload(sample_event()), content="服务器地址")
    try:
        await app.handle_message(message, ReplySession(client, message))
        client.send_group.assert_awaited_once()
        assert client.send_group.await_args.args[3] == {
            "msg_type": 0,
            "content": "本群未配置任何服务器。",
        }
    finally:
        await app.close()


async def test_rcon_immediate_redacted_result_is_plain_text():
    client = AsyncMock()
    config = sample_config()
    config.groups[0].admin_openids = ["DEMO_MEMBER_OPENID"]
    config.groups[0].servers[0].rcon_password = "fixture-rcon"
    rcon = AsyncMock()
    rcon.execute.return_value = "服务器响应: fixture-rcon"
    management = ManagementService(AsyncMock(), rcon)
    app = BotApplication(
        client, config, Settings(_env_file=None), None, Mock(), management=management
    )
    message = replace(GroupMessage.from_payload(sample_event()), content="设置1服 status")
    try:
        await app.handle_message(message, ReplySession(client, message))
        assert not management.has_session(message)
        rcon.execute.assert_awaited_once_with("203.0.113.10:27015", "fixture-rcon", "status")
        confirmation = replace(message, message_id="confirmation", content="确认")
        await app.handle_message(confirmation, ReplySession(client, confirmation))
        rcon.execute.assert_awaited_once_with("203.0.113.10:27015", "fixture-rcon", "status")
        calls = client.send_group.await_args_list
        assert [call.args[1] for call in calls] == [message.message_id]
        assert all(call.args[2] == 1 and call.args[3]["msg_type"] == 0 for call in calls)
        assert calls[0].args[3]["content"] == "服务器响应: ***"
    finally:
        await app.close()


@pytest.mark.parametrize("direct", [False, True])
async def test_flash_choices_and_submission_result_are_plain_text(direct):
    client = AsyncMock()
    config = sample_config()
    config.groups[0].admin_openids = ["DEMO_MEMBER_OPENID"]
    config.groups[0].direct_server_query = direct
    server = config.groups[0].servers[0]
    server.aliases.extend(["1", "全部"])
    server.panel_url = "https://panel.example"
    server.panel_token = "fixture-panel-token"
    http = AsyncMock()
    http.json.return_value = {
        "items": [
            {"filename": "地图.vpk", "file_url": "https://files.example/a", "supported": True}
        ]
    }
    management = ManagementService(http)
    app = BotApplication(
        client, config, Settings(_env_file=None), None, Mock(), management=management
    )
    original = GroupMessage.from_payload(sample_event())
    try:
        for message_id, content in [
            ("share", "下载 https://qfile.qq.com/q/fixture"),
            ("select-server", "1"),
            ("select-file", "全部"),
        ]:
            message = replace(original, message_id=message_id, content=content)
            await app.handle_message(message, ReplySession(client, message))
        calls = client.send_group.await_args_list
        assert [call.args[1] for call in calls] == ["share", "select-server", "select-file"]
        assert all(call.args[2] == 1 and call.args[3]["msg_type"] == 0 for call in calls)
        bodies = [call.args[3]["content"].splitlines() for call in calls]
        assert bodies[0][0].startswith("检测到 QQ 闪传链接，请选择要上传的服务器")
        assert bodies[0][1] == "1. 合作服"
        assert bodies[1][0].startswith("合作服 解析成功，共 1 个可下载文件")
        assert bodies[1][1].startswith("1. 地图.vpk")
        assert bodies[2] == [
            "已提交 1 个下载任务（合作服）",
            "- 地图.vpk",
            "有任务的下载进度无法确认，请查看面板任务列表。",
        ]
        http.read.assert_awaited_once()
        assert "fixture-panel-token" not in str(bodies)
    finally:
        await app.close()


async def test_paginated_card_keeps_its_button_on_the_last_reply():
    client = AsyncMock()
    config = sample_config()
    config.connect_base_url = "https://connect.example"
    app = BotApplication(client, config, Settings(_env_file=None), None, Mock())
    message = GroupMessage.from_payload(sample_event())
    card = replace(
        server_card(sample_statuses()[0]),
        content="合作服\n在线玩家:\n" + "幸*者 (1:00)\n" * 200,
    )
    try:
        await app._card(ReplySession(client, message), card, server=config.groups[0].servers[0])
        calls = client.send_group.await_args_list
        assert 1 < len(calls) <= 5
        assert [call.args[2] for call in calls] == list(range(1, len(calls) + 1))
        assert all(
            call.args[1] == message.message_id and call.args[3]["msg_type"] == 2 for call in calls
        )
        assert all("keyboard" not in call.args[3] for call in calls[:-1])
        assert (
            sum(
                line.startswith("> ")
                for call in calls
                for line in call.args[3]["markdown"]["content"].splitlines()
            )
            == 200
        )
        assert all(call.args[3]["markdown"]["content"].startswith("> ") for call in calls[1:])
        button = calls[-1].args[3]["keyboard"]["content"]["rows"][0]["buttons"][0]
        assert button["render_data"]["label"] == "🎮 进入服务器"
        assert button["action"]["data"] == "https://connect.example/203.0.113.10:27015"
        actual = [
            line for call in calls for line in visible_lines(call.args[3]["markdown"]["content"])
        ]
        assert actual == card.content.splitlines()
        assert all(
            len(call.args[3]["markdown"]["content"].encode("utf-8")) <= 3200 for call in calls
        )
    finally:
        await app.close()


async def test_voice_members_keep_compact_list_format_and_order_across_pages():
    client = AsyncMock()
    app = BotApplication(client, sample_config(), Settings(_env_file=None), None, Mock())
    message = GroupMessage.from_payload(sample_event())
    names = tuple(f"成员{index:03d} [原名]* <用户>" for index in range(120))
    card = voice_card(VoiceStatus("合作服", True, count=len(names), names=names))
    pages = markdown_text_pages(card.content)
    assert "".join(plain for _, plain in pages) == card.content
    try:
        await app._card(ReplySession(client, message), card)
        calls = client.send_group.await_args_list
        assert 1 < len(calls) <= 5
        assert [call.args[2] for call in calls] == list(range(1, len(calls) + 1))
        assert all(
            call.args[1] == message.message_id and call.args[3]["msg_type"] == 2 for call in calls
        )
        bodies = [call.args[3]["markdown"]["content"] for call in calls]
        assert all(body.startswith("- ") for body in bodies[1:])
        assert sum(line.startswith("- ") for body in bodies for line in body.splitlines()) == len(
            names
        )
        assert all("\n\n- " not in body for body in bodies[1:])
        assert all(len(body.encode("utf-8")) <= 3200 for body in bodies)
        assert [line for body in bodies for line in visible_lines(body)] == [
            "合作服 语音频道",
            f"在线人数: {len(names)}",
            *names,
        ]
    finally:
        await app.close()


async def test_card_rejection_preserves_original_body_and_notices_stay_plain():
    client = AsyncMock()
    client.send_group.side_effect = [QQAPIError(403, 304036), None, None]
    message = GroupMessage.from_payload(sample_event())
    reply = ReplySession(client, message)
    await reply.markdown(
        "# 权限不足：您不在管理员列表中。",
        plain_content="权限不足：您不在管理员列表中。",
    )
    await reply.text("服务器响应: ***")
    calls = client.send_group.await_args_list
    assert [call.args[2] for call in calls] == [1, 2, 3]
    assert [call.args[3]["msg_type"] for call in calls] == [2, 0, 0]
    assert calls[1].args[3]["content"] == (
        "原生卡片被平台拒绝，请检查应用 Markdown 权限。\n\n权限不足：您不在管理员列表中。"
    )
    assert calls[2].args[3]["content"] == "服务器响应: ***"
    assert reply.sent_count == 2


async def test_uncertain_notice_send_is_never_replayed():
    client = AsyncMock()
    client.send_group.side_effect = QQTransportError()
    reply = ReplySession(client, GroupMessage.from_payload(sample_event()))
    with pytest.raises(QQTransportError):
        await reply.text("确认重启 合作服？（回复“确认”执行）")
    client.send_group.assert_awaited_once()


async def test_long_replies_preserve_text_escaping_sequence_and_budget():
    text = "服务器响应:\n" + "[外部](名称) <qqbot-at-everyone /> *文字*\n" * 100
    pages = markdown_text_pages(text)
    assert 1 < len(pages) <= 5
    assert "".join(plain for _, plain in pages) == text
    assert all(len(content.encode("utf-8")) <= 3200 for content, _ in pages)
    assert all("<qqbot-at-everyone" not in content for content, _ in pages)
    assert [line for content, _ in pages for line in visible_lines(content)] == text.splitlines()
    client = AsyncMock()
    message = GroupMessage.from_payload(sample_event())
    reply = ReplySession(client, message)
    for content, plain in pages:
        await reply.markdown(content, plain_content=plain)
    calls = client.send_group.await_args_list
    assert [call.args[2] for call in calls] == list(range(1, len(pages) + 1))
    assert all(
        call.args[1] == message.message_id and call.args[3]["msg_type"] == 2 for call in calls
    )
    client.reset_mock()
    with pytest.raises(ValueError, match="文字过长"):
        await reply.text(text * 10)
    client.send_group.assert_not_awaited()


async def test_long_plain_text_keeps_literal_content_and_reply_context():
    text = "提示内容 *原样* [保留]😀\n" * 200
    chunks = split_text(text)
    client = AsyncMock()
    message = GroupMessage.from_payload(sample_event())
    reply = ReplySession(client, message)
    await reply.text(text)
    calls = client.send_group.await_args_list
    assert [call.args[2] for call in calls] == list(range(1, len(chunks) + 1))
    assert all(
        call.args[1] == message.message_id and call.args[3]["msg_type"] == 0 for call in calls
    )
    assert [call.args[3]["content"] for call in calls] == chunks
    assert all("markdown" not in call.args[3] and "keyboard" not in call.args[3] for call in calls)


def test_long_literal_line_is_not_cut_inside_an_escape_or_truncated():
    text = "[名字]*" * 1500
    pages = markdown_text_pages(text)
    assert "".join(plain for _, plain in pages) == text
    assert all(len(content.encode("utf-8")) <= 3200 for content, _ in pages)
    assert "".join(line for content, _ in pages for line in visible_lines(content)) == text


def test_numbered_selection_prompt_keeps_original_numbers_and_literal_markup():
    text = "请选择要下载的文件：\n2. 地图[测试](一).vpk\n8. <qqbot-at-everyone />.zip"
    content = markdown_text_pages(text)[0][0]
    assert "2\\. " in content and "8\\. " in content
    assert "<qqbot-at-everyone" not in content
    assert visible_lines(content) == text.splitlines()
