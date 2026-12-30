import copy
from pathlib import Path

import pytest
from pydantic import ValidationError

from l4d2_qq_bot.address import parse_address
from l4d2_qq_bot.app import route_event
from l4d2_qq_bot.commands import Command, CommandKind, match_server, parse_command
from l4d2_qq_bot.config import AppConfig, GroupConfig, Settings, load_config
from l4d2_qq_bot.demo import sample_config, sample_event


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("game.example.com", "game.example.com:27015"),
        ("127.0.0.1:27016", "127.0.0.1:27016"),
        ("[2001:db8::1]", "[2001:db8::1]:27015"),
        ("[::1]:27017", "[::1]:27017"),
    ],
)
def test_endpoints(text, expected):
    assert parse_address(text).address == expected


@pytest.mark.parametrize(
    "text",
    ["", "a:0", "a:65536", "a:no", "https://example.com", "a/b", "a b", "::1", "-bad.example"],
)
def test_invalid_endpoints(text):
    with pytest.raises(ValueError):
        parse_address(text)


@pytest.mark.parametrize("text", ["查询1服", "查询 1 服", "/查询 1服", "<@!bot_id> /查询 1服"])
def test_alias_matching_ignores_whitespace(text):
    command = parse_command(text)
    assert command is not None and command.kind == CommandKind.QUERY
    server = match_server(sample_config().groups[0].servers, command.argument)
    assert server is not None and server.name == "合作服"


@pytest.mark.parametrize(
    "text",
    [
        "语音1服",
        "查询1服语音",
        "1服语音",
        "查询合作服语音",
        "合作服语音",
        "查询 1 服 语音",
        "1 服 语音",
        "/1服语音",
        "<@!bot_id> /查询1服语音",
    ],
)
def test_voice_query_forms_match_the_same_server(text):
    command = parse_command(text)
    assert command is not None and command.kind == CommandKind.VOICE
    server = match_server(sample_config().groups[0].servers, command.argument)
    assert server is not None and server.name == "合作服"


@pytest.mark.parametrize("text", ["语音", "查询语音", "查询   语音"])
def test_voice_queries_require_a_server_name(text):
    with pytest.raises(ValueError, match="请输入服务器快捷名"):
        parse_command(text)


@pytest.mark.parametrize("separator", ["", " ", "\n", "　\r\n "])
def test_flash_keyword_is_literal_and_only_the_link_goes_to_the_panel(separator):
    group = GroupConfig(group_openid="group", flash_transfer_keyword="  Get+图  ")
    url = "http://qfile.qq.com/q/Ab-c_123"
    command = parse_command(f" <@bot> /Get+图{separator}{url}?ref=qq", group)
    assert command == Command(CommandKind.FLASH, url)
    assert parse_command(f"get+图 {url}", group) is None
    assert parse_command(f"Gettt图 {url}", group) is None


@pytest.mark.parametrize(
    "text",
    [
        "下载",
        "下载地图 https://qfile.qq.com/q/abc",
        "下载 ftp://qfile.qq.com/q/abc",
        "下载 https://qfile.qq.com/q/",
        "下载 https://qfile.qq.com/q/abc/extra",
        "下载 https://qfile.qq.com/q/abc.vpk",
        "下载 https://example.org/q/abc https://qfile.qq.com/q/abc",
        "https://example.org/?下载=https://qfile.qq.com/q/abc",
        "下载进度 https://qfile.qq.com/q/abc",
    ],
)
def test_invalid_flash_messages_do_not_route(text):
    event = sample_event()
    event["d"]["content"] = text
    assert route_event(event, sample_config()) is None


@pytest.mark.parametrize(
    "keyword",
    [
        None,
        42,
        "取" * 81,
        "取\n图",
        "<@!bot> 取图",
        "/取图",
        "https://example.org/?next=",
        "设置",
        "重启1服",
        "查询",
        "帮助",
        "connect",
        "下载进度",
        "下载进度 1服",
    ],
)
def test_invalid_or_conflicting_flash_keywords_are_rejected(keyword):
    with pytest.raises(ValidationError, match="flash_transfer_keyword"):
        GroupConfig(group_openid="group", flash_transfer_keyword=keyword)


def test_flash_keyword_does_not_consume_other_group_commands():
    group = sample_config().groups[0]
    group.overview_aliases = ["下载全部"]
    assert parse_command("下载全部", group).kind == CommandKind.OVERVIEW
    assert parse_command("下载进度 1服 地图.vpk", group) == Command(
        CommandKind.DOWNLOAD_PROGRESS, "1服 地图.vpk"
    )
    url = "https://qfile.qq.com/q/abc"
    assert parse_command(f"设置1服 say {url}", group) == Command(CommandKind.RCON, f"1服 say {url}")
    group.flash_transfer_keyword = "https"
    assert parse_command(url, group) is None


def test_unmatched_server_and_group_do_not_route():
    config = sample_config()
    event = sample_event()
    event["d"]["content"] = "查询不存在"
    assert route_event(event, config) is None
    event["d"]["group_openid"] = "OTHER_GROUP"
    event["d"]["content"] = "查询"
    assert route_event(event, config) is None


@pytest.mark.parametrize(
    "text",
    [
        "帮助",
        "获取群ID",
        "获取用户ID",
        "综合查询",
        "查服",
        "查询全部",
        "查询1服",
        "1服语音",
        "服务器列表",
        "connect 203.0.113.10",
        "重启1服",
        "设置1服 status",
        "重启不存在",
        "设置不存在 status",
        "https://qfile.qq.com/q/fixture",
    ],
)
def test_direct_server_query_never_replaces_an_existing_command(text):
    data = sample_config().model_dump()
    group = data["groups"][0]
    group["overview_aliases"] = ["查服", "查询全部"]
    group["servers"].append({"name": text, "address": "203.0.113.20"})
    config = AppConfig.model_validate(data)
    event = sample_event()
    event["d"]["content"] = text
    original = route_event(event, config)
    config.groups[0].direct_server_query = True
    assert route_event(event, config) == original


@pytest.mark.parametrize(
    "aliases",
    [
        " 查服， , 查询全部,查服, ALL，all，综合查询, ",
        [" 查服 ", "查询全部", "", "查服", "ALL", "all", "综合查询"],
    ],
)
def test_overview_aliases_preserve_first_spelling_and_ignore_empty_entries(aliases):
    data = sample_config().model_dump()
    data["groups"][0]["overview_aliases"] = aliases
    group = AppConfig.model_validate(data).groups[0]
    assert group.overview_aliases == ["查服", "查询全部", "ALL"]
    for text in ["查服", "查询全部", "all", "综合查询"]:
        assert parse_command(text, group) == parse_command("综合查询")
    assert parse_command("查服") is None


@pytest.mark.parametrize(
    "alias",
    [
        "帮助",
        "HELP",
        "获取群ID",
        "获取用户ID @成员",
        "服务器列表 2",
        "查询",
        "查询 1 服",
        "查询 合作服",
        "1服语音",
        "connect 203.0.113.10",
        "重启1服",
        "设置1服 status",
        "https://qfile.qq.com/q/abc",
        "确认",
        "全部",
        "1",
        "01 2",
    ],
)
def test_overview_aliases_reject_existing_commands(alias):
    data = sample_config().model_dump()
    data["groups"][0]["overview_aliases"] = [alias]
    with pytest.raises(ValidationError, match="综合查询别名.*冲突"):
        AppConfig.model_validate(data)


@pytest.mark.parametrize(
    "aliases", [["查\n服"], [123], "/查服", "查" * 81, [f"查{i}" for i in range(21)]]
)
def test_invalid_overview_aliases_are_rejected(aliases):
    data = sample_config().model_dump()
    data["groups"][0]["overview_aliases"] = aliases
    with pytest.raises(ValidationError, match="overview_aliases"):
        AppConfig.model_validate(data)


def test_openids_are_strings_and_group_aliases_unique():
    data = sample_config().model_dump()
    invalid = copy.deepcopy(data)
    invalid["groups"][0]["group_openid"] = 123456
    with pytest.raises(ValidationError):
        AppConfig.model_validate(invalid)
    invalid = copy.deepcopy(data)
    invalid["groups"][0]["servers"].append(
        {"name": "其他服", "aliases": ["1 服"], "address": "203.0.113.20"}
    )
    with pytest.raises(ValidationError):
        AppConfig.model_validate(invalid)


def test_bad_base_url_rejected():
    data = sample_config().model_dump()
    data["connect_base_url"] = "https://user:password@example.com"
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_admin_remarks_are_optional_and_follow_member_ids():
    data = sample_config().model_dump()
    group = data["groups"][0]
    group["admin_openids"] = ["fixture-admin", "fixture-other-admin"]
    group.pop("admin_remarks", None)
    assert AppConfig.model_validate(data).groups[0].admin_remarks == {}

    group["admin_remarks"] = {
        "fixture-admin": " 群主 ",
        "fixture-other-admin": "",
        "fixture-visitor": "只有备注的成员",
    }
    loaded = AppConfig.model_validate(data).groups[0]
    assert loaded.admin_openids == ["fixture-admin", "fixture-other-admin"]
    assert loaded.admin_remarks == {"fixture-admin": "群主"}

    group["admin_openids"] = ["fixture-other-admin"]
    assert AppConfig.model_validate(data).groups[0].admin_remarks == {}


def test_voice_connection_url_preserves_invitation_parameters_and_is_optional():
    data = sample_config().model_dump()
    server = data["groups"][0]["servers"][0]
    server.pop("voice_connect_url", None)
    assert AppConfig.model_validate(data).groups[0].servers[0].voice_connect_url == ""
    url = "https://voice.example.test/invite?room=fixture&channel=one#join"
    server["voice_connect_url"] = url
    assert AppConfig.model_validate(data).groups[0].servers[0].voice_connect_url == url


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://user:password@voice.example.test/invite",
        "https://voice.example.test:invalid/invite",
        "https://voice.example.test/in vite",
        "https://voice.example.test/in\nvite",
    ],
)
def test_invalid_voice_connection_url_rejected(url):
    data = sample_config().model_dump()
    data["groups"][0]["servers"][0]["voice_connect_url"] = url
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_removed_server_fields_do_not_resolve_environment_credentials(monkeypatch):
    monkeypatch.setenv("LEGACY_RCON", "fixture-env-rcon")
    monkeypatch.setenv("LEGACY_PANEL", "fixture-env-panel")
    data = sample_config().model_dump()
    server = data["groups"][0]["servers"][0]
    server.update(
        rcon_password="fixture-config-rcon",
        panel_token="fixture-config-panel",
        rcon_password_env="LEGACY_RCON",
        panel_token_env="LEGACY_PANEL",
        connect_url="https://obsolete.example/join",
    )
    loaded = AppConfig.model_validate(data).groups[0].servers[0]
    assert loaded.rcon_password == "fixture-config-rcon"
    assert loaded.panel_token == "fixture-config-panel"
    removed = {"rcon_password_env", "panel_token_env", "connect_url"}
    assert not removed.intersection(loaded.model_dump())
    server["rcon_password"] = ""
    server["panel_token"] = ""
    loaded = AppConfig.model_validate(data).groups[0].servers[0]
    assert loaded.rcon_password == "" and loaded.panel_token == ""
    server["unexpected_field"] = True
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_example_config():
    path = Path(__file__).resolve().parents[1] / "config.example.json"
    config = load_config(path)
    assert len(config.groups[0].servers) == 2


def test_removed_integration_settings_are_absent_from_schema_and_unknown_keys_still_fail():
    schema = AppConfig.model_json_schema()["$defs"]["IntegrationConfig"]["properties"]
    assert set(schema) == {"timeout_seconds", "concurrency"}
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"integrations": {"unexpected_field": True}})


def test_empty_font_environment_and_secret_repr(monkeypatch):
    monkeypatch.setenv("L4D2_CARD_FONT_PATH", "")
    monkeypatch.setenv("L4D2_CLIENT_SECRET", "not-a-real-secret")
    settings = Settings(_env_file=None)
    assert settings.card_font_path is None
    assert "not-a-real-secret" not in repr(settings)
