"""Exercise flash transfer through actual group events, using loopback HTTP only."""

import asyncio
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from aiohttp import web

from l4d2_qq_bot.app import BotApplication
from l4d2_qq_bot.commands import CommandKind, parse_command
from l4d2_qq_bot.config import AppConfig, GroupConfig, ServerConfig, Settings
from l4d2_qq_bot.demo import sample_event
from l4d2_qq_bot.integrations.http import ExternalHTTP
from l4d2_qq_bot.qq.client import QQClient
from l4d2_qq_bot.runtime import integrations
from l4d2_qq_bot.services import downloads
from l4d2_qq_bot.services.management import ManagementService

SHARE = "https://qfile.qq.com/q/fixture"
FLASH_COMMAND = f"下载 {SHARE}"
MAP = "测试 战役.vpk"
PACK = "资料包.zip"
FLASH_MAP = "M16 AR15.vpk"
REDIRECT = "https://cdn.example/private?ticket=rotated"
POLL_INTERVAL = 0.05


@pytest.fixture
async def download_flow(local_server, http_session, monkeypatch):
    monkeypatch.setattr("l4d2_qq_bot.services.downloads.POLL_SECONDS", POLL_INTERVAL)
    replies, tasks, calls = [], [], []
    panel = SimpleNamespace(snapshot_barrier=None, fail_snapshot=False, fast=False, snapshot=None)
    summary = asyncio.Event()
    listed = asyncio.Event()
    files = [
        {"filename": name, "supported": True, "file_url": f"https://files.example/{i}?key=test"}
        for i, name in enumerate([MAP, PACK])
    ]

    async def token(request):
        return web.json_response({"access_token": "fixture", "expires_in": 7200})

    async def messages(request):
        body = await request.json()
        replies.append((request.match_info["group"], body))
        if body["msg_seq"] > 1:
            summary.set()
        return web.json_response({"id": "sent"})

    async def parse(request):
        assert await request.json() == {"url": SHARE}
        return web.json_response({"items": files})

    async def add(request):
        form = await request.post()
        calls.append(("add", form["filename"]))
        tasks.append(
            {
                "id": str(UUID(int=len(tasks) + 1)),
                "url": form["url"],
                "filename": form["filename"],
                "status": 2 if panel.fast else 1,
                "progress": 65 if not panel.fast and form["filename"] == MAP else 100,
                "totalSize": 2097152,
                "downloadSpeed": 1048576,
                "message": "internal failure detail: fixture-panel-token",
            }
        )
        return web.Response(text="下载任务已添加")

    async def list_tasks(request):
        assert request.headers["Authorization"] == "Bearer fixture-panel-token"
        calls.append(("list", len(tasks)))
        if tasks:
            listed.set()
        elif panel.fail_snapshot:
            return web.Response(status=503, text="fixture-panel-token")
        elif panel.snapshot_barrier:
            # Both members must have requested the snapshot before either can add.
            await asyncio.wait_for(panel.snapshot_barrier.wait(), 2)
        history = [
            {"id": str(UUID(int=i)), "filename": name, "status": 2, "progress": 100}
            for i, name in enumerate([MAP, "other-user.vpk"], 100)
        ]
        rows = panel.snapshot(tasks) if panel.snapshot else tasks
        return web.json_response([*history, *rows])

    server = web.Application()
    server.router.add_post("/token", token)
    server.router.add_post("/v2/groups/{group}/messages", messages)
    server.router.add_post("/download/link/parse", parse)
    server.router.add_post("/download/add", add)
    server.router.add_post("/download/list", list_tasks)
    base = await local_server(server)
    client = QQClient(
        http_session, app_id="test", client_secret="test", api_base=base, token_url=base + "/token"
    )
    group = GroupConfig(
        group_openid="first",
        admin_openids=["admin"],
        allow_non_admin_flash_transfer=True,
        servers=[
            ServerConfig(
                name=f"{i}服",
                address=f"127.0.0.{i}",
                panel_url=base,
                panel_token="fixture-panel-token",
            )
            for i in (1, 2)
        ],
    )
    second = group.model_copy(deep=True, update={"group_openid": "second"})
    app = BotApplication(
        client,
        AppConfig(groups=[group, second]),
        Settings(_env_file=None, worker_count=2),
        None,
        Mock(record=Mock(return_value=False)),
        management=ManagementService(ExternalHTTP(http_session)),
    )
    ids = count()

    async def send(text, *, group="first", member="visitor", age=0):
        event = sample_event()
        message_id = str(next(ids))
        event["d"].update(content=text, group_openid=group, id=message_id)
        event["d"]["timestamp"] = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
        event["d"]["author"]["member_openid"] = member
        if text != FLASH_COMMAND:
            event["t"] = "GROUP_MESSAGE_CREATE"
        assert app.offer_event(event)
        await asyncio.wait_for(app.queue.join(), 3)
        matched = [(g, b) for g, b in replies if b["msg_id"] == message_id and b["msg_seq"] == 1]
        if not matched:
            return None
        ((recipient, body),) = matched
        assert recipient == group and body["msg_type"] == 0
        return body["content"]

    async def select_server(member="visitor"):
        assert "1服" in await send(FLASH_COMMAND, member=member)
        assert MAP in await send("1", member=member)

    async def submit(selection="全部", *, age=0):
        await select_server()
        receipt = await send(selection, age=age)
        assert "已提交" in receipt and "下载进度" in receipt
        assert calls[0] == ("list", 0)
        await asyncio.wait_for(listed.wait(), 3)
        return replies[2][1]["msg_id"]

    app.start()
    try:
        yield SimpleNamespace(
            app=app,
            panel=panel,
            files=files,
            select_server=select_server,
            submit=submit,
            send=send,
            replies=replies,
            tasks=tasks,
            calls=calls,
            summary=summary,
        )
    finally:
        await app.close()


async def test_batch_progress_and_one_summary_on_selection_message(download_flow, caplog):
    flow = download_flow
    selection_id = await flow.submit()
    progress = await flow.send("下载进度")
    assert MAP in progress and "65" in progress and PACK in progress
    assert "100" in progress or "处理" in progress
    exact = await flow.send(f"下载进度 1服 {MAP}")
    assert MAP in exact and "65" in exact and PACK not in exact
    assert not flow.summary.is_set()

    flow.tasks[0].update(status=2, progress=100)
    flow.tasks[1].update(status=3)
    await asyncio.wait_for(flow.summary.wait(), 3)
    ((recipient, body),) = [(g, b) for g, b in flow.replies if b["msg_seq"] > 1]
    assert (recipient, body["msg_id"], body["msg_seq"], body["msg_type"]) == (
        "first",
        selection_id,
        2,
        0,
    )
    result = body["content"]
    assert MAP in result and PACK in result and "失败" in result
    assert "成功" in result or "完成" in result
    assert [value for action, value in flow.calls if action == "add"] == [MAP, PACK]
    output = str(flow.replies) + caplog.text
    for value in ["files.example", "fixture-panel-token", "other-user.vpk", flow.tasks[0]["id"]]:
        assert value not in output


async def test_same_panel_does_not_expose_unrelated_downloads(download_flow):
    flow = download_flow
    await flow.submit("1")
    assert MAP in await flow.send("下载进度", member="admin")
    for result in [
        await flow.send("下载进度", member="peer"),
        await flow.send("下载进度", group="second", member="admin"),
        await flow.send("下载进度", group="second"),
        await flow.send(f"下载进度 2服 {MAP}"),
        await flow.send("下载进度 1服 战役.vpk"),
    ]:
        assert result and MAP not in result and "65" not in result
    assert await flow.send("下载进度", group="unknown") is None
    assert await flow.send("下载进度后再说") is None


async def test_revoked_submitter_cannot_query_or_receive_summary(download_flow, http_session):
    flow = download_flow
    await flow.submit("1")
    assert MAP in await flow.send("下载进度")
    updated = flow.app.config.model_copy(deep=True)
    updated.groups[0].allow_non_admin_flash_transfer = False
    flow.app.reconfigure(updated, **integrations(http_session, updated, flow.app.settings))
    flow.tasks[0].update(status=2, progress=100)
    result = await flow.send(f"下载进度 1服 {MAP}")
    assert result and "权限" in result and MAP not in result
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(flow.summary.wait(), POLL_INTERVAL * 4)


async def test_expired_gateway_selection_is_not_executed_or_replied_to(download_flow):
    flow = download_flow
    await flow.select_server()
    assert await flow.send("1", age=301) is None
    assert not flow.calls and not flow.tasks


async def test_delayed_selection_uses_new_manual_reply_instead_of_late_summary(download_flow):
    flow = download_flow
    selection_id = await flow.submit("1", age=298)
    flow.tasks[0].update(status=2, progress=100)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(flow.summary.wait(), POLL_INTERVAL * 4)
    result = await flow.send("下载进度")
    assert MAP in result and ("成功" in result or "完成" in result)
    assert flow.replies[-1][1]["msg_id"] != selection_id
    assert not flow.summary.is_set()


async def test_concurrent_members_submitting_the_same_link_cannot_claim_each_others_task(
    download_flow,
):
    flow = download_flow
    members = ("visitor", "peer")
    for member in members:
        await flow.select_server(member)
    flow.panel.snapshot_barrier = asyncio.Barrier(2)
    receipts = await asyncio.gather(*(flow.send("1", member=member) for member in members))
    assert all("已提交" in text and "无法确认" in text for text in receipts)
    assert flow.calls == [("list", 0), ("list", 0), ("add", MAP), ("add", MAP)]
    assert flow.tasks[0]["url"] == flow.tasks[1]["url"]
    flow.tasks[0].update(status=2, progress=100)
    flow.tasks[1].update(status=3)
    for member in members:
        report = await flow.send("下载进度", member=member)
        assert report.count(MAP) == 1 and "结果未知" in report and "同名" in report
        assert "成功" not in report and "失败" not in report
    assert not flow.summary.is_set()


async def test_first_post_add_list_can_already_contain_the_finished_task(download_flow):
    flow = download_flow
    flow.panel.fast = True
    selection_id = await flow.submit("1")
    await asyncio.wait_for(flow.summary.wait(), 3)
    assert "下载并导入成功" in await flow.send("下载进度")
    ((recipient, body),) = [(g, b) for g, b in flow.replies if b["msg_seq"] > 1]
    assert (recipient, body["msg_id"], body["msg_seq"]) == ("first", selection_id, 2)
    assert MAP in body["content"] and "成功 1" in body["content"]
    assert flow.calls == [("list", 0), ("add", MAP), ("list", 1)]


@pytest.mark.parametrize(
    "case", ["unnamed-waiting", "unnamed-downloading", "old-unnamed", "brief", "never-listed"]
)
async def test_short_lived_flash_tasks_on_second_server(download_flow, monkeypatch, caplog, case):
    flow = download_flow
    name = FLASH_MAP
    flow.files[0]["filename"] = name
    # Scale panel seconds down 10x. A task visible on the first retry can disappear
    # before the usual 5-second refresh. Start the clock at the first post-add read.
    tick = 0.1
    monkeypatch.setattr(downloads, "POLL_SECONDS", 5 * tick)
    monkeypatch.setattr(downloads, "MATCH_POLL_SECONDS", tick)
    monkeypatch.setattr(downloads, "MATCH_SECONDS", 8 * tick)
    first_read = None

    def snapshot(tasks):
        nonlocal first_read
        old = {"id": "private-old-task", "filename": "", "status": 0}
        if not tasks:
            return [old, {**old, "id": "renamed-task"}] if case == "old-unnamed" else []
        (task,) = tasks
        done = {**task, "status": 2, "progress": 100}
        if case == "old-unnamed":
            # One historical task stays unnamed, another acquires our exact name
            # and URL. Its original UUID must still exclude it from the candidates.
            return [old, {**done, "id": "renamed-task"}, done]
        if case == "never-listed":
            return []
        now = asyncio.get_running_loop().time()
        if first_read is None:
            first_read = now
            if case == "brief":
                return []
            status = 0 if case == "unnamed-waiting" else 1
            return [{**task, "filename": "", "status": status, "progress": 0}]
        return [done] if 0.5 * tick <= now - first_read < 4 * tick else []

    flow.panel.snapshot = snapshot
    assert "2服" in await flow.send(FLASH_COMMAND)
    assert name in await flow.send("2")
    receipt = await flow.send("1")
    assert "已提交" in receipt and "无法确认" not in receipt
    selection_id = flow.replies[2][1]["msg_id"]
    await asyncio.wait_for(flow.summary.wait(), 3)
    ((group, summary),) = [(g, b) for g, b in flow.replies if b["msg_seq"] > 1]
    assert (group, summary["msg_id"], summary["msg_seq"]) == ("first", selection_id, 2)
    manual = await flow.send(f"下载进度 2服 {name}")
    assert flow.replies[-1][1]["msg_id"] != selection_id
    for text in (summary["content"], manual):
        assert "2服" in text and name in text
        if case == "never-listed":
            assert "结果未知" in text and "下载并导入成功" not in text
        else:
            assert "下载并导入成功" in text
    assert [value for action, value in flow.calls if action == "add"] == [name]
    output = str(flow.replies) + caplog.text
    for value in [
        "private-old-task",
        "renamed-task",
        "files.example",
        "fixture-panel-token",
        flow.tasks[0]["id"],
    ]:
        assert value not in output


@pytest.mark.parametrize(
    ("initial", "changes", "expected"),
    [
        ("", {"filename": "renamed.vpk", "url": REDIRECT, "status": 2}, "下载并导入成功"),
        ("", {"filename": "renamed.zip", "url": REDIRECT, "status": 3}, "失败或已取消"),
        (FLASH_MAP, {"filename": "M16+AR15.vpk", "status": 2}, "下载并导入成功"),
        (FLASH_MAP, {"filename": "M16%20AR15.7z", "url": REDIRECT, "status": 3}, "失败或已取消"),
        (FLASH_MAP, {"url": REDIRECT, "status": 2}, "下载并导入成功"),
        ("", {"id": "replacement", "filename": FLASH_MAP, "status": 2}, "结果未知"),
    ],
    ids=["late-name-success", "late-name-failure", "encoded", "archive", "redirect", "new-id"],
)
async def test_bound_task_follows_id_and_preserves_original_name(
    download_flow, caplog, initial, changes, expected
):
    flow = download_flow
    flow.files[0]["filename"] = FLASH_MAP
    row = {"id": "opaque-task_42", "filename": initial, "progress": 0}
    flow.panel.snapshot = lambda tasks: [{**task, **row} for task in tasks]
    assert "2服" in await flow.send(FLASH_COMMAND)
    assert FLASH_MAP in await flow.send("2")
    assert "已提交" in await flow.send("1")
    selection_id = flow.replies[2][1]["msg_id"]
    progress = await flow.send("下载进度")
    assert FLASH_MAP in progress and "下载中" in progress and "0%" in progress

    if "id" in changes:
        # Neither a malformed list nor a subsequent valid namesake can replace the bound ID.
        row.update(changes, id="invalid id", progress=100)
        invalid = await flow.send("下载进度 2服")
        assert "结果未知" in invalid and "下载并导入成功" not in invalid
    row.update(changes, progress=100)
    await asyncio.wait_for(flow.summary.wait(), 3)
    ((group, body),) = [(g, b) for g, b in flow.replies if b["msg_seq"] > 1]
    assert (group, body["msg_id"], body["msg_seq"]) == ("first", selection_id, 2)
    command = f"下载进度 2服 {FLASH_MAP}"
    for result in (
        body["content"],
        await flow.send(command),
        await flow.send(command, member="admin"),
    ):
        assert "2服" in result and FLASH_MAP in result and expected in result
    assert FLASH_MAP not in await flow.send(command, member="peer")
    assert FLASH_MAP not in await flow.send(command, member="admin", group="second")
    assert [value for action, value in flow.calls if action == "add"] == [FLASH_MAP]
    output = str(flow.replies) + caplog.text
    hidden = [
        "opaque-task_42",
        "invalid id",
        "replacement",
        "files.example",
        "cdn.example",
        "fixture-panel-token",
    ]
    if row["filename"] != FLASH_MAP:
        hidden.append(row["filename"])
    assert all(value not in output for value in hidden)


async def test_snapshot_failure_keeps_one_submission_and_does_not_guess_later(download_flow):
    flow = download_flow
    await flow.select_server()
    flow.panel.fail_snapshot = True
    receipt = await flow.send("1")
    assert "已提交" in receipt and "无法确认" in receipt
    flow.panel.fail_snapshot = False
    flow.tasks[0].update(status=2, progress=100)
    report = await flow.send(f"下载进度 1服 {MAP}")
    assert MAP in report and "结果未知" in report and "提交前" in report
    assert "成功" not in report and "fixture-panel-token" not in str(flow.replies)
    assert flow.calls == [("list", 0), ("add", MAP)]
    assert not flow.summary.is_set()


def test_existing_overview_alias_and_server_name_keep_precedence():
    group = GroupConfig(group_openid="test", overview_aliases=["下载进度"])
    assert parse_command("下载进度", group).kind == CommandKind.OVERVIEW
    group = GroupConfig(
        group_openid="test",
        direct_server_query=True,
        servers=[ServerConfig(name="下载进度", address="127.0.0.1")],
    )
    assert parse_command("下载进度", group).kind == CommandKind.QUERY
