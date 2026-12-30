import asyncio
import json
from itertools import count
from unittest.mock import AsyncMock, Mock

import pytest

from l4d2_qq_bot.app import BotApplication
from l4d2_qq_bot.config import Settings, load_config
from l4d2_qq_bot.config_store import ConfigStore
from l4d2_qq_bot.demo import sample_config, sample_event, sample_statuses
from l4d2_qq_bot.integrations.http import ExternalHTTP
from l4d2_qq_bot.qq.protocol import GroupMessage
from l4d2_qq_bot.qq.replies import ReplySession
from l4d2_qq_bot.runtime import integrations
from l4d2_qq_bot.services.management import ManagementService
from l4d2_qq_bot.services.query import QueryService
from l4d2_qq_bot.web import create_web_app

PASSWORD = "fixture-config-password"
HEADERS = {"X-Config-Password": PASSWORD}


def test_missing_web_password_cannot_open_an_unprotected_api(tmp_path):
    with pytest.raises(ValueError, match="L4D2_WEB_PASSWORD"):
        create_web_app(Settings(_env_file=None), ConfigStore(tmp_path / "config.json"))


async def test_password_is_required_on_reads_and_writes(local_server, http_session, tmp_path):
    path = tmp_path / "config.json"
    settings = Settings(
        _env_file=None, web_password=PASSWORD, app_id="private-app-id", client_secret="private-key"
    )
    base = await local_server(create_web_app(settings, ConfigStore(path)))
    async with http_session.get(base + "/api/config", headers=HEADERS) as response:
        text = await response.text()
        assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
        assert not any(value in text for value in (PASSWORD, "private-app-id", "private-key"))
        assert json.loads(text)["revision"] == "missing"
    attempts = 0
    for method in ("GET", "POST"):
        for headers in ({}, {"X-Config-Password": "wrong"}, {"Authorization": PASSWORD}):
            attempts += 1
            async with http_session.request(
                method, base + "/api/config", headers=headers
            ) as response:
                assert response.status == (401 if attempts <= 5 else 429)
                assert "Set-Cookie" not in response.headers
    assert not path.exists()
    for route in ("/", "/app.js", "/style.css"):
        async with http_session.get(base + route) as response:
            assert response.status == 200


async def test_save_validates_conflicts_and_applies_without_restart(
    local_server, http_session, tmp_path
):
    applied = []
    path = tmp_path / "config.json"
    store = ConfigStore(path, applied.append)
    base = await local_server(
        create_web_app(Settings(_env_file=None, web_password=PASSWORD), store)
    )
    config, revision = await store.read()
    data = sample_config().model_dump()
    data["heybox_token"] = "fixture-heybox-token"
    data["groups"][0]["admin_openids"] = ["fixture-admin"]
    data["groups"][0]["admin_remarks"] = {"fixture-admin": "群主"}
    data["groups"][0]["servers"][0]["rcon_password"] = "fixture-rcon-password"
    voice_url = "https://voice.example.test/invite?room=fixture#join"
    data["groups"][0]["servers"][0]["voice_connect_url"] = voice_url
    async with http_session.post(
        base + "/api/config", headers=HEADERS, json={"config": data, "revision": revision}
    ) as response:
        result = await response.json()
        assert response.status == 200 and result["saved"]
    assert applied[-1].heybox_token == "fixture-heybox-token"
    assert result["config"]["groups"][0]["admin_remarks"] == {"fixture-admin": "群主"}
    assert load_config(path).groups[0].admin_remarks == {"fixture-admin": "群主"}
    assert load_config(path).groups[0].servers[0].rcon_password == "fixture-rcon-password"
    assert result["config"]["groups"][0]["servers"][0]["voice_connect_url"] == voice_url
    assert load_config(path).groups[0].servers[0].voice_connect_url == voice_url
    assert path.stat().st_mode & 0o777 == 0o600
    raw = path.read_bytes()
    for payload, status in (
        ({"config": data, "revision": revision}, 409),
        ({"config": data}, 400),
        ({"config": {"groups": [data["groups"][0]] * 2}, "revision": result["revision"]}, 400),
        ({"config": {"client_secret": "must-not-leak"}, "revision": result["revision"]}, 400),
    ):
        async with http_session.post(
            base + "/api/config", headers=HEADERS, json=payload
        ) as response:
            assert response.status == status
            assert "must-not-leak" not in await response.text()
        assert path.read_bytes() == raw
    assert len(applied) == 2  # Initial snapshot and one successful write.


async def start_configurable_bot(legacy, path, local_server, http_session, monkeypatch):
    path.write_text(json.dumps(legacy), encoding="utf-8")
    settings = Settings(_env_file=None, web_password=PASSWORD)
    client = AsyncMock()
    query = AsyncMock(return_value=sample_statuses()[0])
    monkeypatch.setattr(QueryService, "query", query)
    app = BotApplication(client, load_config(path), settings, None, Mock())

    def apply(config):
        app.reconfigure(config, **integrations(http_session, config, settings))

    store = ConfigStore(path, apply)
    url = await local_server(create_web_app(settings, store)) + "/api/config"
    app.start()
    return app, client, query, url


async def test_display_name_round_trip_and_live_queries(
    local_server, http_session, tmp_path, monkeypatch
):
    path = tmp_path / "config.json"
    legacy = sample_config().model_dump(exclude_defaults=True)
    app, client, query, url = await start_configurable_bot(
        legacy, path, local_server, http_session, monkeypatch
    )
    symbols = "♠♥♦♣🌐🌎🚫🚗⚠⛔⭕❌🚙🚗🚛😺🌸🌻🌹⭐🌙🌕"
    name = symbols.ljust(80, "🌕")
    try:
        async with http_session.get(url, headers=HEADERS) as response:
            data = await response.json()
        server = data["config"]["groups"][0]["servers"][0]
        assert server["display_name"] == ""
        server["display_name"] = name + "🌕"
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 400
            errors = (await response.json())["errors"]
            assert errors[0]["field"] == "groups.0.servers.0.display_name"

        for index, value in enumerate((name, "  ")):
            server["display_name"] = value
            async with http_session.post(url, headers=HEADERS, json=data) as response:
                assert response.status == 200
            async with http_session.get(url, headers=HEADERS) as response:
                data = await response.json()
            server = data["config"]["groups"][0]["servers"][0]
            assert server["display_name"] == value.strip()
            assert load_config(path).groups[0].servers[0].display_name == value.strip()
            event = sample_event()
            event["d"]["id"] = f"query-{index}"
            event["d"]["author"]["member_openid"] = f"user-{index}"
            assert app.offer_event(event)
            await asyncio.wait_for(app.queue.join(), 1)
            payload = client.send_group.await_args.args[3]
            title = value.strip() or query.return_value.server_name
            assert payload["markdown"]["content"].splitlines()[0] == f"# {title}"
    finally:
        await app.close()


async def test_overview_aliases_apply_to_group_messages_on_save_and_clear(
    local_server, http_session, tmp_path, monkeypatch
):
    path = tmp_path / "config.json"
    legacy = sample_config().model_dump()
    del legacy["groups"][0]["overview_aliases"]
    app, client, query, url = await start_configurable_bot(
        legacy, path, local_server, http_session, monkeypatch
    )
    try:
        async with http_session.get(url, headers=HEADERS) as response:
            data = await response.json()
        group = data["config"]["groups"][0]
        assert group["overview_aliases"] == []
        event = sample_event()
        event["d"]["content"] = "查服"
        assert app.offer_event(event) and app.queue.empty()

        group["overview_aliases"] = " 查服， ,ALL,all, 查服 "
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 200
            saved = await response.json()
        assert saved["config"]["groups"][0]["overview_aliases"] == ["查服", "ALL"]
        assert load_config(path).groups[0].overview_aliases == ["查服", "ALL"]
        assert app.offer_event(event)
        await asyncio.wait_for(app.queue.join(), 1)
        query.assert_awaited_once()
        assert client.send_group.await_args.args[3]["msg_type"] == 2

        saved["config"]["groups"][0]["overview_aliases"] = ["设置1服 fixture-private"]
        async with http_session.post(url, headers=HEADERS, json=saved) as response:
            assert response.status == 400
            assert "fixture-private" not in await response.text()
        async with http_session.get(url, headers=HEADERS) as response:
            current = await response.json()
        assert current["revision"] == saved["revision"]
        assert current["config"]["groups"][0]["overview_aliases"] == ["查服", "ALL"]
        current["config"]["groups"][0]["overview_aliases"] = []
        async with http_session.post(url, headers=HEADERS, json=current) as response:
            assert response.status == 200
        event["d"]["id"] = "after-clear"
        assert app.offer_event(event) and app.queue.empty()
        assert load_config(path).groups[0].overview_aliases == []
    finally:
        await app.close()


async def test_direct_server_query_is_opt_in_and_applies_per_group_on_save(
    local_server, http_session, tmp_path, monkeypatch
):
    path = tmp_path / "config.json"
    legacy = sample_config().model_dump(exclude_defaults=True)
    group = legacy["groups"][0]
    legacy["groups"].append({**group, "group_openid": "OTHER_GROUP"})
    app, client, query, url = await start_configurable_bot(
        legacy, path, local_server, http_session, monkeypatch
    )

    def offer(identifier, content="1服", group_id=group["group_openid"]):
        event = sample_event()
        event["t"] = "GROUP_MESSAGE_CREATE"
        event["d"].update(content=content, id=identifier, group_openid=group_id)
        event["d"]["author"]["member_openid"] = f"member-{identifier}"
        assert app.offer_event(event)

    try:
        async with http_session.get(url, headers=HEADERS) as response:
            data = await response.json()
        assert all(g["direct_server_query"] is False for g in data["config"]["groups"])
        offer("legacy")
        assert app.queue.empty()

        data["config"]["groups"][0]["direct_server_query"] = True
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 200
        offer("other", group_id="OTHER_GROUP")
        assert app.queue.empty()
        offer("enabled")
        await asyncio.wait_for(app.queue.join(), 1)
        query.assert_awaited_once()
        assert client.send_group.await_args.args[:2] == (group["group_openid"], "enabled")

        async with http_session.get(url, headers=HEADERS) as response:
            saved = await response.json()
        assert [g["direct_server_query"] for g in saved["config"]["groups"]] == [True, False]
        saved["config"]["groups"][0]["direct_server_query"] = False
        async with http_session.post(url, headers=HEADERS, json=saved) as response:
            assert response.status == 200
        offer("disabled")
        assert app.queue.empty()
        offer("explicit", "查询1服")
        await asyncio.wait_for(app.queue.join(), 1)
        assert query.await_count == 2
        assert client.send_group.await_args.args[1] == "explicit"
        assert load_config(path).groups[0].direct_server_query is False
    finally:
        await app.close()


async def test_flash_keyword_migrates_and_changes_live_without_enabling_bare_links(
    local_server, http_session, tmp_path, monkeypatch
):
    path = tmp_path / "config.json"
    legacy = {"groups": [{"group_openid": "DEMO_GROUP_OPENID"}, {"group_openid": "OTHER"}]}
    app, client, _, url = await start_configurable_bot(
        legacy, path, local_server, http_session, monkeypatch
    )
    app.management = ManagementService(ExternalHTTP(http_session))
    field = "flash_transfer_keyword"
    link = "https://qfile.qq.com/q/example"
    ids = count()

    async def send(text):
        event = sample_event()
        event["d"].update(content=text, id=f"command-{next(ids)}")
        assert app.offer_event(event)
        if app.queue.empty():
            return None
        client.send_group.reset_mock()
        await asyncio.wait_for(app.queue.join(), 1)
        client.send_group.assert_awaited_once()
        return client.send_group.await_args.args[3]

    try:
        async with http_session.get(url, headers=HEADERS) as response:
            data = await response.json()
        assert [g[field] for g in data["config"]["groups"]] == ["下载", "下载"]
        assert json.loads(path.read_text(encoding="utf-8")) == legacy
        assert await send(link) is None
        assert "仅管理员" in (await send(f"下载 {link}"))["content"]

        data["config"]["groups"][0][field] = "下载进度"
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 400
            error = (await response.json())["errors"][0]
            assert error["field"] == f"groups.0.{field}" and "冲突" in error["message"]
        assert json.loads(path.read_text(encoding="utf-8")) == legacy

        for value, current, old in [("  取图  ", "取图", "下载"), ("   ", "下载", "取图")]:
            data["config"]["groups"][0][field] = value
            async with http_session.post(url, headers=HEADERS, json=data) as response:
                assert response.status == 200
            assert load_config(path).groups[0].flash_transfer_keyword == current
            assert await send(link) is None
            assert await send(f"{old} {link}") is None
            assert "仅管理员" in (await send(f"{current}{link}"))["content"]
            assert f"{current} QQ 闪传链接" in (await send("帮助"))["markdown"]["content"]
            async with http_session.get(url, headers=HEADERS) as response:
                data = await response.json()
            assert [g[field] for g in data["config"]["groups"]] == [current, "下载"]
    finally:
        await app.close()


async def test_flash_transfer_permission_is_opt_in_per_group(local_server, http_session, tmp_path):
    path = tmp_path / "config.json"
    legacy = {"groups": [{"group_openid": "FIRST"}, {"group_openid": "SECOND"}]}
    path.write_text(json.dumps(legacy), encoding="utf-8")
    applied = []
    settings = Settings(_env_file=None, web_password=PASSWORD)
    url = await local_server(create_web_app(settings, ConfigStore(path, applied.append)))
    url += "/api/config"
    field = "allow_non_admin_flash_transfer"

    async with http_session.get(url, headers=HEADERS) as response:
        data = await response.json()
    assert all(group[field] is False for group in data["config"]["groups"])
    for invalid in ("true", 1, None):
        data["config"]["groups"][0][field] = invalid
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 400
            assert (await response.json())["errors"][0]["field"] == f"groups.0.{field}"
    assert len(applied) == 1
    assert json.loads(path.read_text(encoding="utf-8")) == legacy

    for enabled in (True, False):
        data["config"]["groups"][0][field] = enabled
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 200
        for config in (applied[-1], load_config(path)):
            assert config.groups[0].allow_non_admin_flash_transfer is enabled
            assert config.groups[1].allow_non_admin_flash_transfer is False
        async with http_session.get(url, headers=HEADERS) as response:
            data = await response.json()
        assert [group[field] for group in data["config"]["groups"]] == [enabled, False]


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("show_header", [True, False])
@pytest.mark.parametrize("show_label", [True, False])
async def test_overview_switches_are_live_and_group_specific_for_alias_and_refresh(
    local_server, http_session, tmp_path, monkeypatch, show_header, show_label, compact
):
    path = tmp_path / "config.json"
    legacy = sample_config().model_dump(exclude_defaults=True)
    group = legacy["groups"][0]
    group["overview_aliases"] = ["查服"]
    legacy["groups"].append({**group, "group_openid": "OTHER_GROUP"})
    app, client, _, url = await start_configurable_bot(
        legacy, path, local_server, http_session, monkeypatch
    )

    async def send(command, identifier, group_id=group["group_openid"]):
        event = sample_event()
        event["d"].update(content=command, id=identifier, group_openid=group_id)
        event["d"]["author"]["member_openid"] = f"member-{identifier}"
        assert app.offer_event(event)
        await asyncio.wait_for(app.queue.join(), 1)
        target, message_id, sequence, payload = client.send_group.await_args.args
        assert (target, message_id, sequence) == (group_id, identifier, 1)
        return payload

    try:
        async with http_session.get(url, headers=HEADERS) as response:
            data = await response.json()
        assert all(g["show_overview_header"] is True for g in data["config"]["groups"])
        assert all(g["show_overview_server_label"] is True for g in data["config"]["groups"])
        assert all(g["compact_overview"] is False for g in data["config"]["groups"])
        original = await send("综合查询", "legacy")
        header = "# L4D2 服务器概览\n\n> 服务器: 1/1 在线\n> 人数: 3/8\n\n"
        label = "&#91;合作服&#93; "
        expected = original["markdown"]["content"]
        assert expected.startswith(header + "**" + label)
        normal_details = "\n\n- 👥 3/8\n- c1m1\\_hotel"
        assert expected.endswith(normal_details)

        data["config"]["groups"][0].update(
            show_overview_header=show_header,
            show_overview_server_label=show_label,
            compact_overview=compact,
        )
        async with http_session.post(url, headers=HEADERS, json=data) as response:
            assert response.status == 200
        if not show_header:
            expected = expected.removeprefix(header)
        if not show_label:
            expected = expected.replace(label, "", 1)
        if compact:
            expected = expected.removesuffix(normal_details) + "\n👥 3/8 · c1m1\\_hotel"
        updated = await send("查服", "alias")
        assert updated["markdown"]["content"] == expected
        assert updated["keyboard"] == original["keyboard"]
        assert await send("综合查询", "refresh") == updated
        assert await send("查服", "other", "OTHER_GROUP") == original
        groups = load_config(path).groups
        assert [g.show_overview_header for g in groups] == [show_header, True]
        assert [g.show_overview_server_label for g in groups] == [show_label, True]
        assert [g.compact_overview for g in groups] == [compact, False]

        async with http_session.get(url, headers=HEADERS) as response:
            saved = await response.json()
        saved_group = saved["config"]["groups"][0]
        assert saved_group["show_overview_header"] is show_header
        assert saved_group["show_overview_server_label"] is show_label
        assert saved_group["compact_overview"] is compact
        saved_group.update(
            show_overview_header=True, show_overview_server_label=True, compact_overview=False
        )
        async with http_session.post(url, headers=HEADERS, json=saved) as response:
            assert response.status == 200
        assert await send("查服", "restored") == original
    finally:
        await app.close()


async def test_removed_workshop_settings_are_dropped_on_read_and_save(
    local_server, http_session, tmp_path
):
    path = tmp_path / "config.json"
    data = sample_config().model_dump()
    data["integrations"].update(
        timeout_seconds=7.0,
        concurrency=2,
        workshop_api_url="https://obsolete.example/api",
        workshop_max_items=20,
    )
    path.write_text(json.dumps(data), encoding="utf-8")
    base = await local_server(
        create_web_app(Settings(_env_file=None, web_password=PASSWORD), ConfigStore(path))
    )
    async with http_session.get(base + "/api/config", headers=HEADERS) as response:
        assert response.status == 200
        result = await response.json()
    expected = {"timeout_seconds": 7.0, "concurrency": 2}
    assert result["config"]["integrations"] == expected
    assert load_config(path).integrations.model_dump() == expected
    async with http_session.post(
        base + "/api/config", headers=HEADERS, json={"config": data, "revision": result["revision"]}
    ) as response:
        assert response.status == 200
        saved = await response.json()
    assert saved["config"]["integrations"] == expected
    assert json.loads(path.read_text(encoding="utf-8"))["integrations"] == expected
    assert saved["config"]["groups"] == data["groups"]


async def test_inflight_queries_keep_their_configuration_and_new_queries_use_the_save():
    config = sample_config()
    config.connect_base_url = "https://old.example"
    old_maps, new_maps = AsyncMock(), AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def old_name(code):
        entered.set()
        await release.wait()
        return "旧地图名称"

    old_maps.name.side_effect = old_name
    query = AsyncMock()
    query.query.return_value = sample_statuses()[0]
    client = AsyncMock()
    app = BotApplication(
        client,
        config,
        Settings(_env_file=None),
        None,
        AsyncMock(),
        query_service=query,
        maps=old_maps,
    )
    message = GroupMessage.from_payload(sample_event())
    task = asyncio.create_task(app.handle_message(message, ReplySession(client, message)))
    await entered.wait()
    updated = config.model_copy(deep=True)
    updated.connect_base_url = "https://new.example"
    app.reconfigure(updated, maps=new_maps, voice=AsyncMock())
    old_maps.close.assert_not_awaited()
    release.set()
    await task
    payload = client.send_group.await_args.args[3]
    assert "旧地图名称" in payload["markdown"]["content"]
    assert payload["keyboard"]["content"]["rows"][0]["buttons"][0]["action"]["data"].startswith(
        "https://old.example/"
    )
    assert app.config.connect_base_url == "https://new.example"
    old_maps.close.assert_awaited_once()
    await app.close()
