import hashlib
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from l4d2_qq_bot.integrations.http import ExternalHTTP
from l4d2_qq_bot.integrations.panel import (
    DownloadTask,
    PanelClient,
    PanelError,
    download_url_digest,
)

TASK = {"id": "task-1", "filename": "地图.vpk", "status": 1}


async def test_panel_list_uses_existing_auth_and_keeps_only_task_data(local_server, http_session):
    calls = []
    name = "合作 战役" * 20 + ".VPK"
    url = "https://files.example/a?ticket=fixture"

    async def tasks(request):
        calls.append((request.headers["Authorization"], request.query_string, await request.read()))
        return web.json_response(
            [
                {
                    **TASK,
                    "filename": name,
                    "url": url,
                    "progress": 100,
                    "downloadSpeed": 2048.5,
                    "totalSize": 65536,
                    "message": "private data",
                    "formattedSpeed": "private data",
                    "formattedSize": "private data",
                },
                {"uuid": "old", "filename": "a.zip", "status": 0},
                {**TASK, "id": "done", "status": 2},
                {**TASK, "id": "failed", "status": 3, "import_rejection": {"reason": url}},
            ]
        )

    app = web.Application()
    app.router.add_post("/download/list", tasks)
    base = await local_server(app)
    check = Mock()
    client = PanelClient(ExternalHTTP(http_session), base + "/", "fixture", before_request=check)
    result = await client.list_tasks()
    check.assert_called_once_with()
    assert calls == [("Bearer fixture", "", b"")]
    assert result == {
        "task-1": DownloadTask(
            "task-1", name, 1, hashlib.sha256(url.encode()).digest(), 100, 2048.5, 65536
        ),
        "old": DownloadTask("old", "a.zip", 0),
        "done": DownloadTask("done", "地图.vpk", 2),
        "failed": DownloadTask("failed", "地图.vpk", 3, import_rejected=True),
    }
    assert name not in repr(result) and url not in repr(result)
    assert result["task-1"].url_digest == download_url_digest(url)
    assert result["task-1"].url_digest != download_url_digest(url + "2")


@pytest.mark.parametrize(
    "response",
    [
        None,
        {"items": []},
        [TASK, None],
        [TASK, TASK],
        [{**TASK, "uuid": "different-id"}],
        [TASK, {"filename": "a.zip", "status": 1}],
        [TASK, {"id": "other", "status": 1}],
        [{**TASK, "id": ""}],
        [{**TASK, "filename": "  "}],
        [{**TASK, "status": True}],
        [{**TASK, "status": 4}],
    ],
)
async def test_panel_rejects_incomplete_and_ambiguous_snapshots(response):
    http = AsyncMock()
    http.json.return_value = response
    with pytest.raises(PanelError, match="任务列表格式异常"):
        await PanelClient(http, "https://panel.example", "fixture").list_tasks()


@pytest.mark.parametrize("value", [True, -1, float("nan"), float("inf"), 10**400, "private"])
async def test_optional_metrics_do_not_expose_untrusted_text_or_invent_progress(value):
    http = AsyncMock()
    http.json.return_value = [
        {**TASK, "url": "invalid", "progress": value, "downloadSpeed": value, "totalSize": value}
    ]
    result = await PanelClient(http, "https://panel.example", "fixture").list_tasks()
    assert result["task-1"] == DownloadTask("task-1", "地图.vpk", 1, invalid_url=True)
    assert http.json.await_args.kwargs["timeout_seconds"] == 3
    http.json.return_value = []
    assert await PanelClient(http, "https://panel.example", "fixture").list_tasks() == {}


async def test_panel_list_error_does_not_echo_response_or_retry(local_server, http_session):
    calls = 0

    async def fail(request):
        nonlocal calls
        calls += 1
        return web.Response(status=403, text="private data")

    app = web.Application()
    app.router.add_post("/download/list", fail)
    base = await local_server(app)
    client = PanelClient(ExternalHTTP(http_session), base, "fixture")
    with pytest.raises(PanelError, match="HTTP 403") as error:
        await client.list_tasks()
    assert calls == 1
    assert "private data" not in str(error.value)


@pytest.mark.parametrize("status", [0, 1, 3])
async def test_panel_keeps_unnamed_task_ids_in_snapshot(status):
    http = AsyncMock()
    http.json.return_value = [
        {**TASK, "filename": "", "status": status},
        {**TASK, "id": "done", "status": 2},
    ]
    snapshot = await PanelClient(http, "https://panel.example", "fixture").list_tasks()
    assert snapshot["task-1"].filename == "" and snapshot["task-1"].status == status
    assert snapshot["done"].filename == TASK["filename"]
