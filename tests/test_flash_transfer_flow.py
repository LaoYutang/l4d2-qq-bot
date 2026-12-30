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
FLASH_COMMAND = f"下载 {SHARE_URL}"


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
    custom = opened.model_copy(update={"group_openid": "custom", "flash_transfer_keyword": "取图"})
    rcon = AsyncMock()
    app = BotApplication(
        client,
        AppConfig(groups=[restricted, opened, custom]),
        Settings(_env_file=None),
        None,
        Mock(record=Mock(return_value=False)),
        management=ManagementService(ExternalHTTP(http_session), rcon),
    )
    ids = count()

    async def send(group, member, content, *, event_type="GROUP_MESSAGE_CREATE"):
        event = sample_event()
        event["t"] = event_type
        message_id = str(next(ids))
        event["d"].update(group_openid=group, content=content, id=message_id)
        event["d"]["author"]["member_openid"] = member
        assert app.offer_event(event)
        # Check before yielding to workers so ignored chat must bypass the queue.
        if app.queue.empty():
            return None
        await asyncio.wait_for(app.queue.join(), 2)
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


@pytest.mark.parametrize("member", ["admin", "visitor"])
@pytest.mark.parametrize("event_type", ["GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"])
async def test_shared_links_without_a_flash_command_are_silent(flash_flow, member, event_type):
    send, panel_calls, _ = flash_flow
    for text in (
        SHARE_URL,
        f"分享地图 {SHARE_URL}",
        f"请下载 {SHARE_URL}",
        f"下载这个 {SHARE_URL}",
        f"下载 https://example.org/?next={SHARE_URL}",
        f"<@!bot_id> {SHARE_URL}",
    ):
        assert await send("restricted", member, text, event_type=event_type) is None
    assert await send("restricted", member, "1") is None
    assert not panel_calls


@pytest.mark.parametrize(
    ("event_type", "command"),
    [
        ("GROUP_MESSAGE_CREATE", f"取图{SHARE_URL}"),
        ("GROUP_AT_MESSAGE_CREATE", f"<@!bot_id> /取图\n{SHARE_URL}"),
    ],
)
async def test_flash_keyword_is_group_specific(flash_flow, event_type, command):
    send, panel_calls, _ = flash_flow
    assert await send("custom", "visitor", FLASH_COMMAND) is None
    assert await send("open", "visitor", command, event_type=event_type) is None
    assert "1服" in await send("custom", "visitor", command, event_type=event_type)
    assert not panel_calls
    assert "a.vpk" in await send("custom", "visitor", "1")
    assert panel_calls == [("parse", SHARE_URL)]
    assert "已提交 1 个下载任务" in await send("custom", "visitor", "全部")
    assert panel_calls == [("parse", SHARE_URL), ("add", "a.vpk")]


async def test_chat_links_preserve_pending_flash_choices(flash_flow):
    send, panel_calls, _ = flash_flow
    other_url = "https://qfile.qq.com/q/other"
    assert "1服" in await send("open", "visitor", FLASH_COMMAND)
    assert await send("open", "visitor", other_url) is None
    assert not panel_calls
    assert "a.vpk" in await send("open", "visitor", "1")
    assert await send("open", "visitor", f"这张地图也不错 {other_url}") is None
    assert panel_calls == [("parse", SHARE_URL)]
    assert "已提交 1 个下载任务" in await send("open", "visitor", "全部")
    assert panel_calls == [("parse", SHARE_URL), ("add", "a.vpk")]


@pytest.mark.parametrize("group", ["restricted", "open"])
@pytest.mark.parametrize("member", ["admin", "visitor"])
async def test_flash_transfer_from_group_events(flash_flow, group, member):
    send, panel_calls, _ = flash_flow
    prompt = await send(group, member, FLASH_COMMAND, event_type="GROUP_AT_MESSAGE_CREATE")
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
    assert "1服" in await send("open", "visitor", FLASH_COMMAND)
    assert await send("unknown", "visitor", FLASH_COMMAND) is None
    assert await send("open", "", FLASH_COMMAND) is None
    assert "1服" not in await send("open", "   ", FLASH_COMMAND)
    assert "仅管理员" in await send("restricted", "visitor", FLASH_COMMAND)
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
    assert "1服" in await send("open", "visitor", FLASH_COMMAND)
    assert "权限不足" in await send("open", "visitor", command)
    assert await send("open", "visitor", "确认") is None
    rcon.execute.assert_not_awaited()
    assert not panel_calls
