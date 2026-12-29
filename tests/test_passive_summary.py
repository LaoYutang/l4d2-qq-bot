import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from l4d2_qq_bot.demo import sample_event
from l4d2_qq_bot.qq import replies
from l4d2_qq_bot.qq.client import QQAPIError, QQClient, QQTransportError
from l4d2_qq_bot.qq.protocol import GroupMessage
from l4d2_qq_bot.qq.replies import ReplySession


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(
        now=1000.0, epoch=datetime.fromisoformat("2026-10-01T00:00:00Z").timestamp()
    )
    monkeypatch.setattr(
        replies, "time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.epoch)
    )
    return clock


def selection_message(**fields):
    event = sample_event()
    event["d"].update(id="selection", group_openid="group", content="全部", **fields)
    return GroupMessage.from_payload(event)


async def test_summary_shares_selection_sequence_and_is_sent_only_once():
    client = AsyncMock()
    reply = ReplySession(client, selection_message())
    await reply.text("已提交")
    sent = await asyncio.gather(reply.try_summary("已完成"), reply.try_summary("已完成"))
    assert sent.count(True) == 1
    assert reply.sent_count == reply.sequence == client.send_group.await_count == 2
    assert client.send_group.await_args.args == (
        "group",
        "selection",
        2,
        {"msg_type": 0, "content": "已完成"},
    )


@pytest.mark.parametrize("event_type", ["GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"])
async def test_gateway_delay_and_elapsed_processing_reduce_window(event_type, clock):
    event = sample_event()
    event["t"] = event_type
    event["d"]["timestamp"] = "2026-10-01T07:56:00+08:00"  # 240 seconds old at dispatch.
    client = AsyncMock()
    reply = ReplySession(client, GroupMessage.from_payload(event), queued_seconds=10)
    clock.now += 55
    assert not await reply.try_summary("已完成")
    client.send_group.assert_not_awaited()


@pytest.mark.parametrize("timestamp", [None, "", "invalid", {}, "2026-10-01T00:00:00", False])
async def test_unusable_timestamp_falls_back_to_queue_arrival(timestamp, clock):
    message = selection_message(timestamp=timestamp)
    assert message.timestamp is None
    client = AsyncMock()
    eligible = ReplySession(client, message, queued_seconds=100)
    stale = ReplySession(client, message, queued_seconds=101)
    clock.now += 194
    assert await eligible.try_summary("已完成")
    assert not await stale.try_summary("已完成")
    client.send_group.assert_awaited_once()


async def test_future_timestamp_never_extends_the_local_window(clock):
    client = AsyncMock()
    reply = ReplySession(
        client, selection_message(timestamp="2026-10-02T00:00:00Z"), queued_seconds=300
    )
    assert not await reply.try_summary("已完成")
    client.send_group.assert_not_awaited()


async def test_summary_skips_empty_or_multipart_text_and_accepts_exact_byte_limit():
    client = AsyncMock()
    reply = ReplySession(client, selection_message())
    text = "文" * 1166 + "ab"
    assert not await reply.try_summary("  \n")
    assert not await reply.try_summary(text + "a")
    assert reply.sequence == 0
    assert await reply.try_summary(text)
    client.send_group.assert_awaited_once()


@pytest.mark.parametrize("used", [4, 5])
async def test_summary_respects_remaining_sequence_budget(used):
    client = AsyncMock()
    reply = ReplySession(client, selection_message())
    for _ in range(used):
        await reply.text("已提交")
    assert await reply.try_summary("已完成") is (used == 4)
    assert client.send_group.await_count == reply.sequence == 5


async def test_transport_failure_consumes_attempt_without_replay():
    client = AsyncMock()
    client.send_group.side_effect = QQTransportError()
    reply = ReplySession(client, selection_message())
    with pytest.raises(QQTransportError):
        await reply.try_summary("已完成")
    assert not await reply.try_summary("已完成")
    assert reply.sent_count == 0 and reply.sequence == 1
    client.send_group.assert_awaited_once()


@pytest.mark.parametrize("status", [401, 429])
async def test_summary_does_not_retry_rejected_posts(status, local_server, http_session):
    messages = []

    async def token(request):
        return web.json_response({"access_token": "fixture", "expires_in": 7200})

    async def reject(request):
        messages.append(await request.json())
        return web.json_response({"code": 1}, status=status)

    app = web.Application()
    app.router.add_post("/token", token)
    app.router.add_post("/v2/groups/group/messages", reject)
    base = await local_server(app)
    client = QQClient(
        http_session,
        app_id="fixture",
        client_secret="fixture",
        api_base=base,
        token_url=base + "/token",
    )
    reply = ReplySession(client, selection_message())
    with pytest.raises(QQAPIError):
        await reply.try_summary("已完成")
    assert messages == [{"msg_id": "selection", "msg_seq": 1, "msg_type": 0, "content": "已完成"}]
