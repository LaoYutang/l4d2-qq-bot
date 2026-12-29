import asyncio
from itertools import count
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from l4d2_qq_bot.app import BotApplication
from l4d2_qq_bot.config import AppConfig, GroupConfig, ServerConfig, Settings
from l4d2_qq_bot.demo import sample_event
from l4d2_qq_bot.integrations.http import ExternalHTTP
from l4d2_qq_bot.qq.client import QQClient
from l4d2_qq_bot.services.management import ManagementService

SHARE_URL = "https://qfile.qq.com/q/fixture"


@pytest.fixture
async def flash_flow(local_server, http_session):
    replies, panel_calls = [], []

    async def token(request):
        return web.json_response({"access_token": "fixture", "expires_in": 7200})

    async def messages(request):
        replies.append((request.match_info["group"], await request.json()))
        return web.json_response({"id": "sent"})

    async def parse(request):
        panel_calls.append(("parse", (await request.json())["url"]))
        item = {"filename": "a.vpk", "supported": True, "file_url": "https://files.example/a"}
        return web.json_response({"items": [item]})

    async def add(request):
        panel_calls.append(("add", (await request.post())["filename"]))
        return web.Response(status=200)

    server = web.Application()
    server.router.add_post("/token", token)
    server.router.add_post("/v2/groups/{group}/messages", messages)
    server.router.add_post("/download/link/parse", parse)
    server.router.add_post("/download/add", add)
    base = await local_server(server)
    client = QQClient(
        http_session,
        app_id="fixture",
        client_secret="fixture",
        api_base=base,
        token_url=base + "/token",
    )
    target = ServerConfig(
        name="1服",
        address="127.0.0.1",
        panel_url=base,
        panel_token="fixture",
        rcon_password="fixture",
    )
    no_token = ServerConfig(name="2服", address="127.0.0.2", panel_url=base)
    restricted = GroupConfig(
        group_openid="restricted", admin_openids=["admin"], servers=[no_token, target]
    )
    opened = restricted.model_copy(deep=True)
    opened.group_openid = "open"
    opened.allow_non_admin_flash_transfer = True
    rcon = AsyncMock()
    app = BotApplication(
        client,
        AppConfig(groups=[restricted, opened]),
        Settings(_env_file=None),
        None,
        Mock(record=Mock(return_value=False)),
        management=ManagementService(ExternalHTTP(http_session), rcon),
    )
    ids = count()

    async def send(group, member, content):
        event = sample_event()
        message_id = str(next(ids))
        event["d"].update(group_openid=group, content=content, id=message_id)
        event["d"]["author"]["member_openid"] = member
        if content != SHARE_URL:
            event["t"] = "GROUP_MESSAGE_CREATE"
        assert app.offer_event(event)
        await asyncio.wait_for(app.queue.join(), 2)
        if not replies:
            return None
        assert len(replies) == 1
        recipient, body = replies.pop()
        assert (recipient, body["msg_id"], body["msg_seq"], body["msg_type"]) == (
            group,
            message_id,
            1,
            0,
        )
        return body["content"]

    app.start()
    try:
        yield send, panel_calls, rcon
    finally:
        await app.close()


@pytest.mark.parametrize("group", ["restricted", "open"])
@pytest.mark.parametrize("member", ["admin", "visitor"])
async def test_flash_transfer_from_group_events(flash_flow, group, member):
    send, panel_calls, _ = flash_flow
    prompt = await send(group, member, SHARE_URL)
    assert prompt and "2服" not in prompt
    assert not panel_calls
    if group == "restricted" and member == "visitor":
        assert "仅管理员" in prompt and "闪传" in prompt and "1服" not in prompt
        assert await send(group, member, "1") is None
        assert not panel_calls
        return
    assert "1服" in prompt
    assert "a.vpk" in await send(group, member, "1")
    assert panel_calls == [("parse", SHARE_URL)]
    assert "已提交 1 个下载任务" in await send(group, member, "全部")
    assert panel_calls == [("parse", SHARE_URL), ("add", "a.vpk")]


async def test_open_flash_transfer_stays_within_group_and_member(flash_flow):
    send, panel_calls, _ = flash_flow
    assert "1服" in await send("open", "visitor", SHARE_URL)
    assert await send("unknown", "visitor", SHARE_URL) is None
    assert await send("open", "", SHARE_URL) is None
    assert "1服" not in await send("open", "   ", SHARE_URL)
    assert "仅管理员" in await send("restricted", "visitor", SHARE_URL)
    assert await send("restricted", "visitor", "1") is None
    assert await send("open", "admin", "1") is None
    assert not panel_calls
    assert "a.vpk" in await send("open", "visitor", "1")
    assert await send("restricted", "visitor", "全部") is None
    assert await send("open", "admin", "全部") is None
    assert panel_calls == [("parse", SHARE_URL)]
    assert "已提交 1 个下载任务" in await send("open", "visitor", "全部")
    assert panel_calls == [("parse", SHARE_URL), ("add", "a.vpk")]


@pytest.mark.parametrize("command", ["设置1服 status", "重启1服"])
async def test_open_flash_transfer_does_not_grant_rcon(flash_flow, command):
    send, panel_calls, rcon = flash_flow
    assert "1服" in await send("open", "visitor", SHARE_URL)
    assert "权限不足" in await send("open", "visitor", command)
    assert await send("open", "visitor", "确认") is None
    rcon.execute.assert_not_awaited()
    assert not panel_calls
