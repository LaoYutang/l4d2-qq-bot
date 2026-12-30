"""Multi-server flash transfers through the group queue and loopback QQ and panel APIs."""

import asyncio
from collections import defaultdict
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web

from l4d2_qq_bot.app import BotApplication
from l4d2_qq_bot.config import AppConfig, GroupConfig, ServerConfig, Settings
from l4d2_qq_bot.demo import sample_event
from l4d2_qq_bot.integrations.http import ExternalHTTP
from l4d2_qq_bot.qq.client import QQClient
from l4d2_qq_bot.qq.replies import TEXT_MESSAGE_MAX_BYTES
from l4d2_qq_bot.runtime import integrations
from l4d2_qq_bot.services.management import ManagementService

SHARE = "https://qfile.qq.com/q/fixture"
COMMAND = f"取图 {SHARE}"
MAP, PACK, EXTRA = "测试 地图.vpk", "更新.zip", "补丁.7z"
SERVERS = range(1, 7)


@pytest.fixture
async def multi(local_server, http_session, monkeypatch, request):
    monkeypatch.setattr("l4d2_qq_bot.services.downloads.POLL_SECONDS", 0.05)
    flow = SimpleNamespace(
        replies=[],
        summary=asyncio.Event(),
        parsed=[],
        added=defaultdict(list),
        tasks=defaultdict(list),
        status={},
        errors=set(),
        reload_on=None,
        share=SHARE,
        parse_started=asyncio.Event(),
        parse_gate=None,
    )
    flow.files = {
        i: [
            {
                "filename": name,
                "file_size": n * 1024,
                "file_url": f"https://files.example/{n}?ticket=private-{i}",
                "referer": f"https://files.example/ref/{i}",
                "supported": True,
            }
            for n, name in enumerate((MAP, PACK, EXTRA), 1)
        ]
        for i in SERVERS
    }

    async def token(request):
        return web.json_response({"access_token": "fixture", "expires_in": 7200})

    async def messages(request):
        body = await request.json()
        flow.replies.append(body)
        if body["msg_seq"] > 1:
            flow.summary.set()
        return web.json_response({"id": "sent"})

    async def panel(request):
        i = int(request.match_info["server"])
        action = request.match_info["action"]
        assert request.headers["Authorization"] == f"Bearer private-panel-{i}"
        if action == flow.reload_on:
            flow.reload_on = None
            config = app.config.model_copy(deep=True)
            config.groups[0].allow_non_admin_flash_transfer = False
            app.reconfigure(config, **integrations(http_session, config, app.settings))
        if action == "link/parse":
            assert await request.json() == {"url": flow.share}
            flow.parsed.append(i)
            flow.parse_started.set()
            if flow.parse_gate is not None:
                await asyncio.wait_for(flow.parse_gate.wait(), 3)
        if action == "add":
            form = dict(await request.post())
            flow.added[i].append(form)
        if (i, action) in flow.errors:
            return web.Response(status=503, text="private-response")
        if action == "link/parse":
            return web.json_response({"items": flow.files[i]})
        if action == "list":
            return web.json_response(flow.tasks[i])
        assert action == "add"
        # Task IDs are local to a panel. The first read may already see the terminal state.
        flow.tasks[i].append(
            {
                "id": f"private-task-{len(flow.tasks[i])}",
                "url": form["url"],
                "filename": form["filename"],
                "status": flow.status.get(i, 2),
                "progress": 75,
            }
        )
        return web.Response()

    server = web.Application()
    server.router.add_post("/token", token)
    server.router.add_post("/v2/groups/group/messages", messages)
    server.router.add_post("/{server}/download/{action:.*}", panel)
    base = await local_server(server)
    client = QQClient(
        http_session, app_id="test", client_secret="test", api_base=base, token_url=base + "/token"
    )
    group = GroupConfig(
        group_openid="group",
        admin_openids=["admin"],
        allow_non_admin_flash_transfer=True,
        flash_transfer_keyword="取图",
        servers=[
            ServerConfig(name="缺凭据", address="127.0.0.7", panel_url=base),
            ServerConfig(name="缺地址", address="127.0.0.8", panel_token="fixture"),
            *(
                ServerConfig(
                    name=f"{i}服",
                    address=f"127.0.0.{i}",
                    panel_url=f"{base}/{i}",
                    panel_token=f"private-panel-{i}",
                )
                for i in SERVERS
            ),
        ],
    )
    app = BotApplication(
        client,
        AppConfig(groups=[group]),
        Settings(_env_file=None, worker_count=getattr(request, "param", 2)),
        None,
        Mock(record=Mock(return_value=False)),
        management=ManagementService(ExternalHTTP(http_session)),
    )
    ids = count()

    def offer(text, *, member="visitor"):
        event = sample_event()
        message_id = str(next(ids))
        event["d"].update(content=text, group_openid="group", id=message_id)
        event["d"]["author"]["member_openid"] = member
        assert app.offer_event(event)
        # The same reply delivered on both gateway event types must run only once.
        assert app.offer_event({**event, "t": "GROUP_MESSAGE_CREATE"})
        return message_id

    async def send(text, *, member="visitor"):
        message_id = offer(text, member=member)
        await asyncio.wait_for(app.queue.join(), 3)
        bodies = [b for b in flow.replies if b["msg_id"] == message_id and b["msg_seq"] == 1]
        if not bodies:
            return None
        (body,) = bodies
        assert body["msg_type"] == 0
        return body["content"]

    async def summary():
        await asyncio.wait_for(flow.summary.wait(), 3)
        (body,) = [b for b in flow.replies if b["msg_seq"] > 1]
        (receipt,) = [b for b in flow.replies if b["msg_seq"] == 1 and "已提交" in b["content"]]
        assert (body["msg_id"], body["msg_seq"], body["msg_type"]) == (receipt["msg_id"], 2, 0)
        assert len(body["content"].encode()) <= TEXT_MESSAGE_MAX_BYTES
        assert "下载汇总" in body["content"]
        return body["content"]

    flow.app, flow.offer, flow.send, flow.get_summary = app, offer, send, summary
    app.start()
    try:
        yield flow
    finally:
        await app.close()


async def test_multi_selection_uses_each_panels_own_files_and_credentials(multi, caplog):
    multi.files[2].reverse()
    prompt = await multi.send(COMMAND)
    assert "全部" in prompt and "缺地址" not in prompt and "缺凭据" not in prompt
    files = await multi.send("2, 1，2,3")
    assert sorted(multi.parsed) == [1, 2, 3] and not multi.added
    assert files.index(EXTRA) < files.index(PACK) < files.index(MAP)
    assert "已提交" in await multi.send("1，2,1")
    assert set(multi.added) == {1, 2, 3}
    for i, forms in multi.added.items():
        by_name = {item["filename"]: item for item in multi.files[i]}
        assert [f["filename"] for f in forms] == [EXTRA, PACK]
        for form in forms:
            item = by_name[form["filename"]]
            assert form["url"] == item["file_url"] and form["referer"] == item["referer"]
    summary = await multi.get_summary()
    assert "成功 6" in summary and PACK in summary and EXTRA in summary and MAP not in summary
    output = str(multi.replies) + caplog.text
    assert "private-" not in output and "files.example" not in output


async def test_all_servers_count_as_one_batch_with_mixed_outcomes_and_one_summary(multi):
    multi.status.update({2: 3, 3: 1})
    multi.errors.add((4, "list"))
    await multi.send(COMMAND)
    assert MAP in await multi.send("全部")
    assert sorted(multi.parsed) == list(SERVERS)
    assert "已提交" in await multi.send("1")
    assert {i: len(forms) for i, forms in multi.added.items()} == dict.fromkeys(SERVERS, 1)
    progress = await multi.send("下载进度")
    assert all(f"{i}服" in progress for i in SERVERS)
    assert "75%" in progress and "结果未知" in progress and "失败" in progress
    assert MAP not in await multi.send("下载进度", member="peer")
    exact = await multi.send(f"下载进度 3服 {MAP}", member="admin")
    assert "3服" in exact and "75%" in exact and "2服" not in exact
    assert not multi.summary.is_set()
    multi.tasks[3][0].update(status=2)
    result = await multi.get_summary()
    assert all(f"{i}服" in result for i in SERVERS)
    assert "成功 4" in result and "失败 1" in result and "未知 1" in result
    assert "成功" in await multi.send("下载进度 3服")
    assert sum(b["msg_seq"] > 1 for b in multi.replies) == 1


async def test_failed_panels_and_missing_or_ambiguous_files_do_not_change_other_targets(multi):
    multi.errors.update({(1, "link/parse"), (5, "add")})
    duplicate = dict(multi.files[3][0], file_url="https://files.example/ambiguous")
    multi.files[3].append(duplicate)
    multi.files[4].pop(0)
    await multi.send(COMMAND)
    prompt = await multi.send("1,2,3,4,5")
    assert "1服" in prompt and "失败" in prompt and MAP in prompt
    receipt = await multi.send("全部")
    assert "已提交" in receipt and "5服" in receipt and "503" in receipt
    assert {i: [f["filename"] for f in forms] for i, forms in multi.added.items()} == {
        2: [MAP, PACK, EXTRA],
        3: [PACK, EXTRA],
        4: [PACK, EXTRA],
        5: [MAP, PACK, EXTRA],
    }
    result = await multi.get_summary()
    assert "成功 7" in result and "失败 5" in result and "结果未知 3" in result
    assert "同名" in result and "缺少" in result and "private-response" not in str(multi.replies)
    assert "解析闪传链接失败" in await multi.send(f"下载进度 1服 {MAP}")
    assert "未确认" in await multi.send(f"下载进度 5服 {MAP}")


async def test_duplicates_on_reference_and_conflicting_metadata_never_cross_panels(multi):
    for i in (1, 2, 3):
        multi.files[i][1]["file_id"] = "pack"
    multi.files[1].append(dict(multi.files[1][0], file_url="https://files.example/second"))
    multi.files[2][1]["file_id"] = "other"
    multi.files[2][2]["file_size"] = 1
    multi.files[3][1]["file_size"] = 2048.0
    multi.files[3].append(dict(multi.files[3][1], filename="extra.zip"))
    await multi.send(COMMAND)
    assert "4 个可下载文件" in await multi.send("1,2,3")
    receipt = await multi.send("4,2,3")
    assert "同名" in receipt and "文件标识不一致" in receipt and "文件大小不一致" in receipt
    assert multi.added[1][0]["url"] == "https://files.example/second"
    assert 2 not in multi.added
    assert [f["filename"] for f in multi.added[3]] == [PACK, EXTRA]
    summary = await multi.get_summary()
    assert "成功 5" in summary and "失败 4" in summary and f"[4] {MAP}" in summary
    assert "extra.zip" not in str(multi.replies)


async def test_invalid_file_cancels_all_targets_and_same_server_repeats_stay_single(multi):
    await multi.send(COMMAND)
    await multi.send("1,2,3,4")
    assert "已取消" in await multi.send("1,4")
    assert await multi.send("全部") is None
    assert not multi.added
    await multi.send(COMMAND)
    assert "2服 解析成功" in await multi.send("2，2,2")
    assert "已提交 1 个下载任务（2服）" in await multi.send("2，2")
    assert sorted(multi.parsed) == [1, 2, 2, 3, 4]
    assert len(multi.added[2]) == 1 and multi.added[2][0]["filename"] == PACK


async def test_hot_reload_discards_only_the_changed_panel_from_a_running_transfer(
    multi, http_session
):
    multi.status[1] = 1
    await multi.send(COMMAND)
    await multi.send("1,2")
    await multi.send("1")
    assert "75%" in await multi.send("下载进度")
    updated = multi.app.config.model_copy(deep=True)
    updated.groups[0].servers[2].panel_token = "changed"
    multi.app.reconfigure(updated, **integrations(http_session, updated, multi.app.settings))
    result = await multi.get_summary()
    assert "1服" not in result and "2服" in result
    assert "未找到" in await multi.send("下载进度 1服")
    assert "下载并导入成功" in await multi.send("下载进度 2服")


async def test_no_usable_panel_ends_selection_without_submitting(multi):
    multi.errors.add((1, "link/parse"))
    multi.files[2].clear()
    multi.files[3] = [dict(multi.files[3][0], filename="unsupported.exe")]
    await multi.send(COMMAND)
    result = await multi.send("1,2,3")
    assert sorted(multi.parsed) == [1, 2, 3]
    assert all(f"{i}服" in result for i in (1, 2, 3))
    assert "失败" in result and "请选择要下载的文件" not in result
    assert await multi.send("全部") is None
    assert not multi.added and not multi.summary.is_set()


@pytest.mark.parametrize("multi", [1], indirect=True)
@pytest.mark.parametrize("while_resolving", [False, True])
async def test_two_queued_server_choices_cannot_confirm_files(multi, while_resolving):
    group = multi.app.config.groups[0]
    group.direct_server_query = True
    group.servers[2].aliases = ["全部"]
    await multi.send(COMMAND)
    # With one worker the second message is processed only after the file menu is sent.
    multi.parse_gate = asyncio.Event()
    first = multi.offer("全部")
    if while_resolving:
        await asyncio.wait_for(multi.parse_started.wait(), 3)
    second = multi.offer("全部")
    multi.parse_gate.set()
    await asyncio.wait_for(multi.app.queue.join(), 3)
    assert first != second and not multi.added
    assert any(b["msg_id"] == first and MAP in b["content"] for b in multi.replies)
    assert "已提交" in await multi.send("1")
    assert {i: len(forms) for i, forms in multi.added.items()} == dict.fromkeys(SERVERS, 1)


@pytest.mark.parametrize("disappears", [False, True])
async def test_slow_post_cannot_delay_other_panels_tracking_or_trigger_a_replay(
    multi, monkeypatch, disappears
):
    http = multi.app.management.http
    read = http.read
    fast_finished = asyncio.Event()
    first_listed = False
    attempts = []
    if disappears:
        multi.status[2] = 1

    async def delayed(method, url, **kwargs):
        nonlocal first_listed
        if url.endswith("/1/download/add"):
            attempts.append(url)
            await fast_finished.wait()
            raise TimeoutError
        response = await read(method, url, **kwargs)
        if url.endswith("/2/download/list") and multi.tasks[2]:
            if disappears and not first_listed:
                first_listed = True
                return response
            fast_finished.set()
            if disappears:
                return b"[]"
        return response

    monkeypatch.setattr(http, "read", delayed)
    await multi.send(COMMAND)
    await multi.send("1,2")
    receipt = await multi.send("1")
    assert "已提交 1" in receipt and "提交未确认 1" in receipt
    assert len(attempts) == 1 and fast_finished.is_set()
    if disappears:
        assert "下载汇总" in receipt and "成功 0" in receipt and "结果未知 2" in receipt
        assert "任务已从列表消失" in receipt
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(multi.summary.wait(), 0.2)
    else:
        result = await multi.get_summary()
        assert "成功 1" in result and "结果未知 1" in result
    assert "提交状态未确认" in await multi.send("下载进度 1服")
    assert len(attempts) == 1


async def test_late_parse_cannot_replace_a_new_flash_session(multi, monkeypatch):
    await multi.send(COMMAND)
    multi.parse_gate = asyncio.Event()
    multi.offer("1,2")
    await asyncio.wait_for(multi.parse_started.wait(), 3)
    handle = multi.app.handle_message
    replacement = f"取图 {SHARE}_new"

    async def release_after_replacement(message, *args, **kwargs):
        await handle(message, *args, **kwargs)
        if message.content == replacement:
            multi.parse_gate.set()

    monkeypatch.setattr(multi.app, "handle_message", release_after_replacement)
    assert "请选择要上传的服务器" in await multi.send(replacement)
    multi.share = SHARE + "_new"
    assert MAP in await multi.send("3")
    assert not multi.added and sorted(multi.parsed) == [1, 2, 3]
    assert "已提交" in await multi.send("1")
    assert set(multi.added) == {3}


@pytest.mark.parametrize("selection", ["1,7", "0，2", "1,全部", "取消"])
async def test_invalid_server_selection_cancels_before_any_panel_request(multi, selection):
    await multi.send(COMMAND)
    assert "已取消" in await multi.send(selection)
    assert await multi.send("全部") is None
    assert not multi.parsed and not multi.added


@pytest.mark.parametrize("stage", ["link/parse", "add"])
async def test_revocation_during_multi_transfer_stops_queued_requests(multi, http_session, stage):
    multi.app.management.http = ExternalHTTP(http_session, concurrency=1)
    multi.reload_on = stage
    await multi.send(COMMAND)
    response = await multi.send("全部")
    if stage == "link/parse":
        assert len(multi.parsed) == 1 and not multi.added
    else:
        assert MAP in response
        response = await multi.send("全部")
        assert sum(map(len, multi.added.values())) == 1
    assert "配置已变更" in response
    assert await multi.send("全部") is None
    assert "仅管理员" in await multi.send(COMMAND)
    assert "权限" in await multi.send("下载进度")
    assert not multi.summary.is_set()
