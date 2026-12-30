"""Task ownership, UUID pinning and lifecycle, without a live panel or QQ."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from l4d2_qq_bot.config import GroupConfig, ServerConfig
from l4d2_qq_bot.integrations.http import ExternalAPIError
from l4d2_qq_bot.integrations.panel import DownloadTask, PanelClient, PanelFile, download_url_digest
from l4d2_qq_bot.qq.replies import MAX_PASSIVE_REPLIES, TEXT_MESSAGE_MAX_BYTES, split_text
from l4d2_qq_bot.services import downloads
from l4d2_qq_bot.services.downloads import Download, DownloadTracker
from l4d2_qq_bot.services.flash import PanelFiles, Submission, file_prompt, multi_receipt
from l4d2_qq_bot.services.management import format_transfer_result

NAME = "同名 战役.vpk"
URL = "https://files.example/map?signature=fixture"


def task(uuid="unique", status=1, name=NAME, **extra):
    return {"id": uuid, "filename": name, "status": status, **extra}


@pytest.fixture
def group():
    return GroupConfig(
        group_openid="local",
        admin_openids=["admin"],
        allow_non_admin_flash_transfer=True,
        servers=[
            ServerConfig(
                name=f"{i}服",
                address=f"127.0.0.{i}",
                panel_url="https://panel.example" if i != 2 else "https://Panel.example:443",
                panel_token="shared" if i < 3 else "separate",
            )
            for i in range(1, 4)
        ],
    )


@pytest.fixture
async def tracker():
    http = AsyncMock()
    http.json.return_value = []
    tracker = DownloadTracker(http)
    try:
        yield tracker
    finally:
        await tracker.close()


async def prepare(tracker, group, *names, server_index=0, member="user"):
    server = group.servers[server_index]
    client = PanelClient(tracker.http, server.panel_url, server.panel_token)
    files = [
        Download(name, download_url_digest(URL + (str(i) if i else "")))
        for i, name in enumerate(names or (NAME,))
    ]
    batches = tracker.reserve(group, member, [(server, files)])
    if not batches:
        return None
    await tracker.snapshot(batches[0], client, 90)
    return batches[0]


async def wait_for_read(batch):
    # The in-memory panel answers synchronously on the worker's first turn.
    await asyncio.sleep(0)
    assert batch.refreshed


async def follow(tracker, batch, rows):
    tracker.http.json.return_value = rows
    reply = AsyncMock()
    for i in range(len(batch.files)):
        tracker.accepted(batch, i)
    tracker.finish([batch], reply)
    await wait_for_read(batch)
    return reply


async def test_wait_download_processing_failure_and_only_one_summary(tracker, group):
    batch = await prepare(tracker, group)
    reply = await follow(tracker, batch, [task(status=0)])
    assert "等待下载" in await tracker.progress(group, "user", None, "")
    tracker.http.json.return_value = [task(progress=32.5, downloadSpeed=2097152, totalSize=2**30)]
    result = await tracker.progress(group, "user", None, "")
    assert "32.5%" in result and "2.00 MB/s" in result and "1.00 GB" in result
    tracker.http.json.side_effect = ExternalAPIError("网络失败或超时")
    failed = await tracker.progress(group, "user", None, "")
    assert "结果未知" in failed and "32.5%" in failed and batch.active
    tracker.http.json.side_effect = None
    tracker.http.json.return_value = [task(progress=100)]
    assert "等待处理" in await tracker.progress(group, "user", None, "")
    reply.try_summary.assert_not_called()
    tracker.http.json.return_value = [
        task(status=3, import_rejection={"reason": "fixture-private"}, progress=100)
    ]
    result = await tracker.progress(group, "user", None, "")
    assert "导入被拒绝" in result and "fixture-private" not in result
    await tracker.progress(group, "user", None, "")
    reply.try_summary.assert_awaited_once()
    assert "失败 1" in reply.try_summary.await_args.args[0]


async def test_disappeared_uuid_never_rebinds_to_a_successful_namesake(tracker, group):
    batch = await prepare(tracker, group)
    reply = await follow(tracker, batch, [task(progress=45)])
    tracker.http.json.return_value = [task("other", status=2)]
    result = await tracker.progress(group, "user", None, "")
    assert "结果未知" in result and "45%" in result and "成功" not in result
    reply.try_summary.assert_awaited_once()
    assert "结果未知 1" in reply.try_summary.await_args.args[0]
    tracker.http.json.return_value.append(task(status=2))
    assert "导入成功" in await tracker.progress(group, "user", None, "")
    reply.try_summary.assert_awaited_once()


@pytest.mark.parametrize("with_url", [True, False])
async def test_unrelated_new_duplicate_needs_exact_url_or_is_unknown(tracker, group, with_url):
    tracker.http.json.return_value = [task("historical", status=3, url=URL)]
    batch = await prepare(tracker, group)
    rows = [
        *tracker.http.json.return_value,
        task("other", status=3),
        task("new", status=2, **({"url": URL} if with_url else {})),
    ]
    await follow(tracker, batch, rows)
    result = await tracker.progress(group, "user", None, "")
    if with_url:
        assert "导入成功" in result and batch.files[0].last.uuid == "new"
    else:
        assert "同名" in result and "结果未知" in result and not batch.files[0].last


async def test_duplicate_selection_with_two_distinct_links_uses_each_uuid_once(tracker, group):
    batch = await prepare(tracker, group, NAME, NAME)
    await follow(tracker, batch, [task("b", status=3, url=URL + "1"), task("a", status=2, url=URL)])
    assert [file.last.uuid for file in batch.files] == ["a", "b"]


async def test_matching_uses_whole_filename_and_skips_old_and_mismatched_links(tracker, group):
    name = "长" * 80 + " End.VPK"
    tracker.http.json.return_value = [task("old", 2, name)]
    batch = await prepare(tracker, group, name)
    await follow(
        tracker,
        batch,
        [
            task("old", 2, name),
            task("wrong", 2, name, url="https://other.example/file"),
            task("case", 2, name.lower()),
            task("same-prefix", 2, name[:40] + "x.vpk"),
        ],
    )
    assert batch.files[0].last is None
    batch.files[0].added_at -= downloads.MATCH_SECONDS + 1
    tracker.http.json.return_value = [task("late", 2, name, url=URL)]
    assert "结果未知" in await tracker.progress(group, "user", None, name)
    assert "未找到" in await tracker.progress(group, "user", None, name.lower())
    assert batch.files[0].last is None


async def test_slow_later_add_does_not_delay_first_lookup_or_send_early(tracker, group):
    batch = await prepare(tracker, group, NAME, "second.zip")
    tracker.http.json.return_value = [task(status=2), task("unrelated", 3, "second.zip")]
    tracker.accepted(batch, 0)
    await wait_for_read(batch)
    assert batch.files[0].finished and not batch.files[1].last
    assert not batch.transfer.notification
    batch.started -= 30
    tracker.http.json.return_value = [task("second", 2, "second.zip", url=URL + "1")]
    tracker.accepted(batch, 1)
    reply = AsyncMock()
    sent = asyncio.Event()
    reply.try_summary.side_effect = lambda text: sent.set()
    tracker.finish([batch], reply)
    await asyncio.wait_for(sent.wait(), 2)
    assert "成功 2" in reply.try_summary.await_args.args[0]


async def test_timed_out_poll_stops_but_manual_lookup_still_uses_original_id(tracker, group):
    batch = await prepare(tracker, group)
    await follow(tracker, batch, [task(progress=31)])
    batch.started -= downloads.TRACK_SECONDS + 1
    await tracker._refresh(batch.panel)
    assert not batch.active and batch.files[0].unknown == "自动跟踪超时"
    tracker.http.json.return_value = [task(progress=75)]
    result = await tracker.progress(group, "user", None, "")
    assert "75%" in result and "未知" not in result and not batch.active
    tracker.http.json.return_value = [task(status=2)]
    assert "导入成功" in await tracker.progress(group, "user", None, "")


async def test_same_panel_shared_reads_and_separate_credentials(tracker, group):
    batches = [await prepare(tracker, group, f"{i}.vpk", server_index=i) for i in range(3)]
    tracker.http.json.reset_mock()
    tracker.http.json.return_value = [
        task(str(i), 1, f"{i}.vpk", progress=i + 10) for i in range(3)
    ]
    for batch in batches:
        tracker.accepted(batch, 0)
        tracker.finish([batch], None)
    await asyncio.gather(*(wait_for_read(b) for b in batches))
    assert tracker.http.json.await_count == 2
    assert {c.kwargs["headers"]["Authorization"] for c in tracker.http.json.await_args_list} == {
        "Bearer shared",
        "Bearer separate",
    }
    text = await tracker.progress(group, "admin", None, "")
    assert tracker.http.json.await_count == 4
    assert all(f"{i + 1}服" in text and f"{i + 10}%" in text for i in range(3))
    assert "1.vpk" not in await tracker.progress(group, "user", group.servers[0], "")


async def test_parallel_manual_queries_join_one_pending_request(tracker, group):
    batch = await prepare(tracker, group)
    await follow(tracker, batch, [task(progress=15)])
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return [task(progress=26)]

    tracker.http.json.reset_mock()
    tracker.http.json.side_effect = delayed
    first = asyncio.create_task(tracker.progress(group, "user", None, ""))
    await asyncio.wait_for(entered.wait(), 1)
    second = asyncio.create_task(tracker.progress(group, "admin", None, ""))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    release.set()
    assert all("26%" in r for r in await asyncio.gather(first, second))
    tracker.http.json.assert_awaited_once()


@pytest.mark.parametrize("change", ["panel_url", "panel_token", "demotion", "removed"])
async def test_reload_discards_revoked_records(tracker, group, change):
    batch = await prepare(tracker, group, member="admin")
    reply = await follow(tracker, batch, [task(progress=10)])
    updated = group.model_copy(deep=True)
    if change == "demotion":
        updated.allow_non_admin_flash_transfer = False
        updated.admin_openids = []
    elif change == "removed":
        updated.servers.pop(0)
    else:
        setattr(updated.servers[0], change, "")
    tracker.reconfigure([updated], tracker.http)
    tracker.http.json.return_value = [task(status=2)]
    assert "未找到" in await tracker.progress(group, "admin", None, "")
    reply.try_summary.assert_not_awaited()
    assert batch.transfer.expiry.cancelled()


async def test_bounded_capacity_and_shutdown_during_poll(tracker, group, monkeypatch):
    monkeypatch.setattr(downloads, "MAX_BATCHES", 1)
    batch = await prepare(tracker, group)
    entered = asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    tracker.http.json.side_effect = blocked
    tracker.accepted(batch, 0)
    tracker.finish([batch], AsyncMock())
    await asyncio.wait_for(entered.wait(), 1)
    worker = batch.panel.worker
    assert await prepare(tracker, group, "other.zip") is None
    await asyncio.wait_for(tracker.close(), 1)
    assert worker.cancelled() and batch.transfer.expiry.cancelled()
    assert not tracker._batches and not tracker._tasks


async def test_capacity_fallback_cannot_claim_another_members_task(tracker, group, monkeypatch):
    monkeypatch.setattr(downloads, "MAX_BATCHES", 1)
    batch = await prepare(tracker, group)
    tracker.accepted(batch, 0)
    tracker.finish([batch], None)
    assert await prepare(tracker, group, member="other") is None
    tracker.http.json.return_value = [task("other", 2, url=URL)]
    result = await tracker.progress(group, "user", None, "")
    assert "同名" in result and "结果未知" in result and not batch.files[0].last


async def test_five_recent_transfers_and_whole_transfer_eviction(tracker, group, monkeypatch):
    monkeypatch.setattr(downloads, "MAX_BATCHES", 12)
    for i in range(6):
        batches = tracker.reserve(
            group,
            "user",
            [(s, [Download(f"map{i}.vpk", b"", failure="缺少文件")]) for s in group.servers[:2]],
        )
        tracker.finish(batches, None)
    report = await tracker.progress(group, "user", None, "")
    assert "map0" not in report
    assert all(report.count(f"map{i}.vpk") == 2 for i in range(1, 6))
    assert "map0" in await tracker.progress(group, "user", group.servers[1], "map0.vpk")
    assert await prepare(tracker, group, "new.vpk")
    assert "未找到" in await tracker.progress(group, "user", None, "map0.vpk")
    assert len(tracker._batches) == 11


async def test_largest_menu_keeps_every_index_and_one_compact_reply_per_stage(tracker, group):
    servers = [
        group.servers[0].model_copy(
            update={
                "name": "服" + "🌍" * 75 + f"-{n:02d}",
                "panel_url": f"https://panel{n}.example",
            }
        )
        for n in range(32)
    ]
    group.servers = servers
    items = [PanelFile("🌍" * 90 + f"{i:03d}.vpk", f"{URL}-{i}") for i in range(100)]
    panels = [PanelFiles(server, items) for server in servers]
    prompt = file_prompt(panels, panels[0])
    assert "100. " in prompt and len(split_text(prompt)) < MAX_PASSIVE_REPLIES
    submissions = [Submission.select(p, panels[0], list(range(100))) for p in panels]
    batches = tracker.reserve(group, "user", [(s.server, s.files) for s in submissions])
    for batch in batches:
        for i, file in enumerate(batch.files):
            file.added_at = 1
            file.last = DownloadTask(str(i), file.filename, 2)
    receipt = multi_receipt(submissions, "发送「下载进度」查看状态。")
    reply = AsyncMock()
    tracker.finish(batches, reply)
    await asyncio.sleep(0)
    reply.try_summary.assert_awaited_once()
    summary = reply.try_summary.await_args.args[0]
    assert "成功 3200" in summary and "已提交 3200" in receipt
    for text in (receipt, summary, await tracker.progress(group, "user", None, "")):
        assert len(text.encode()) <= TEXT_MESSAGE_MAX_BYTES and "已省略" in text
        assert all(f"-{i:02d}" in text for i in range(32))
    exact = await tracker.progress(group, "user", servers[31], items[-1].filename)
    assert "099.vpk" in exact and "下载并导入成功" in exact


async def test_hundred_files_one_bounded_summary_and_history_eviction(tracker, group, monkeypatch):
    monkeypatch.setattr(downloads, "HISTORY_SECONDS", 0.2)
    names = ["地" * 100 + f"{i}.vpk" for i in range(100)]
    batch = await prepare(tracker, group, *names)
    reply = await follow(tracker, batch, [task(str(i), 2, name) for i, name in enumerate(names)])
    await asyncio.sleep(0)
    reply.try_summary.assert_awaited_once()
    report = reply.try_summary.await_args.args[0]
    assert "成功 100" in report and "已省略" in report and len(report.encode()) <= 3500
    await asyncio.sleep(0.25)
    assert not tracker._batches
    assert "未找到" in await tracker.progress(group, "user", None, names[-1])


async def test_explicit_cancellation_and_invalidated_record_are_not_success(tracker, group):
    batch = await prepare(tracker, group)
    await follow(tracker, batch, [task(status=3, message="下载已取消")])
    report = await tracker.progress(group, "user", None, "")
    assert report.endswith("已取消") and "成功" not in report and "失败" not in report


def test_oversize_receipt_keeps_submission_counts_and_query_hint():
    entries = [("测" * 50 + str(i) + ".zip", True, "") for i in range(99)]
    entries.append(("last.zip", False, "请求超时"))
    receipt = format_transfer_result(entries, "发送「下载进度」查看状态。", "1服")
    assert len(receipt.encode()) <= 3500
    assert "已提交 99 个" in receipt and "提交失败或未确认 1 个" in receipt
    assert "1服" in receipt and "下载进度" in receipt


async def test_read_started_before_cutoff_counts_even_if_response_or_receipt_is_late(
    tracker, group, monkeypatch
):
    now = 100.0
    monkeypatch.setattr(downloads, "time", SimpleNamespace(monotonic=lambda: now))
    batch = await prepare(tracker, group, "M16 AR15.vpk")
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_response(*args, before_request, **kwargs):
        before_request()
        entered.set()
        await release.wait()
        return [task("instant", 2, "M16 AR15.vpk", url=URL)]

    tracker.http.json.side_effect = slow_response
    tracker.accepted(batch, 0)
    now += downloads.MATCH_SECONDS - 1
    await asyncio.wait_for(entered.wait(), 1)
    now += 2
    reply = AsyncMock()
    tracker.finish([batch], reply)
    release.set()
    await wait_for_read(batch)
    assert batch.files[0].finished
    await asyncio.sleep(0)
    reply.try_summary.assert_awaited_once()


async def test_read_waiting_for_http_slot_cannot_claim_late_new_task(tracker, group):
    batch = await prepare(tracker, group)

    async def delayed_request(*args, before_request, **kwargs):
        batch.files[0].added_at -= downloads.MATCH_SECONDS + 1
        before_request()
        return [task(status=2, url=URL)]

    tracker.http.json.side_effect = delayed_request
    await follow(tracker, batch, [])
    assert not batch.files[0].last
    assert "结果未知" in await tracker.progress(group, "user", None, "")


async def test_pending_empty_name_pins_only_exact_new_url_then_rejects_replacement(tracker, group):
    tracker.http.json.return_value = [task("old", 0, "", url=URL)]
    batch = await prepare(tracker, group, "M16 AR15.vpk")
    await follow(
        tracker,
        batch,
        [
            task("old", 2, "M16 AR15.vpk", url=URL),
            task("other", 0, "", url=URL + "-different"),
            task("ours", 0, "", url=URL),
        ],
    )
    assert batch.files[0].last.uuid == "ours"
    assert "等待下载" in await tracker.progress(group, "user", None, "")
    tracker.http.json.return_value = [task("replacement", 2, "M16 AR15.vpk", url=URL)]
    report = await tracker.progress(group, "user", None, "")
    assert "结果未知" in report and "成功" not in report


@pytest.mark.parametrize(
    ("original", "new_name"),
    [
        ("M16 AR15.vpk", "M16 AR15.vpk"),
        ("M16 AR15.vpk", "M16%20AR15.vpk"),
        ("M16 AR15.VPK", "M16 AR15.VPK.vpk"),
    ],
)
async def test_pending_to_named_terminal_uses_original_name_and_uuid(
    tracker, group, original, new_name
):
    batch = await prepare(tracker, group, original)
    await follow(tracker, batch, [task("ours", 0, "", url=URL)])
    batch.files[0].added_at -= downloads.MATCH_SECONDS + 1
    tracker.http.json.return_value = [task("ours", 2, new_name, url=URL)]
    report = await tracker.progress(group, "user", None, "")
    assert original in report and "导入成功" in report


@pytest.mark.parametrize("status", [0, 1, 3])
async def test_empty_name_without_unique_url_is_never_claimed(tracker, group, status):
    batch = await prepare(tracker, group)
    await follow(
        tracker,
        batch,
        [
            task("missing", status, ""),
            task("one", status, "", url=URL),
            task("two", status, "", url=URL),
        ],
    )
    assert batch.files[0].last is None
    assert "结果未知" in await tracker.progress(group, "user", None, "")


async def test_same_url_with_two_submitted_names_cannot_claim_blank_name(tracker, group):
    a = await prepare(tracker, group, "a.vpk")
    b = await prepare(tracker, group, "b.vpk", server_index=1, member="other")
    await follow(tracker, a, [task("only", 0, "", url=URL)])
    await follow(tracker, b, [task("only", 0, "", url=URL)])
    assert a.files[0].last is None and b.files[0].last is None
    tracker.http.json.return_value = [task("only", 2, "b.vpk", url=URL)]
    assert "成功" not in await tracker.progress(group, "user", None, "")
    assert "成功" in await tracker.progress(group, "other", None, "")


@pytest.mark.parametrize("wrong_name", ["other.vpk", "M16 AR15.vpk.zip", "m16 ar15.vpk"])
async def test_link_alone_does_not_override_a_different_name(tracker, group, wrong_name):
    batch = await prepare(tracker, group, "M16 AR15.vpk")
    await follow(tracker, batch, [task("other", 2, wrong_name, url=URL)])
    assert batch.files[0].last is None
    assert "成功" not in await tracker.progress(group, "user", None, "")


@pytest.mark.parametrize(
    "different_url", [URL + "-changed", "not-a-link", "https://files.example/map"]
)
async def test_no_name_only_match_for_changed_or_invalid_link(tracker, group, different_url):
    batch = await prepare(tracker, group)
    await follow(tracker, batch, [task("foreign", 2, url=different_url)])
    assert batch.files[0].last is None
    tracker.http.json.return_value = [task("ours", 2, url=URL)]
    report = await tracker.progress(group, "user", None, "")
    assert "成功" in report and batch.files[0].last.uuid == "ours"


async def test_bound_id_survives_metadata_changes_without_logging_values(tracker, group, caplog):
    caplog.set_level(logging.INFO, logger=downloads.__name__)
    batch = await prepare(tracker, group)
    reply = await follow(tracker, batch, [task("private-id", 1, "", url=URL, progress=0)])
    changed = task("private-id", 1, "private-name.rar", url=URL + "-other", progress=100)
    tracker.http.json.return_value = [changed]
    assert "等待处理结果" in await tracker.progress(group, "user", None, NAME)
    reply.try_summary.assert_not_called()
    tracker.http.json.return_value = [{**changed, "status": 2, "message": "private-message"}]
    report = await tracker.progress(group, "user", None, NAME)
    assert NAME in report and "导入成功" in report
    reply.try_summary.assert_awaited_once()
    assert "文件名=改写" in caplog.text and "链接=变化" in caplog.text
    assert NAME not in caplog.text
    for value in ("private-", "files.example", "signature", "fixture", "shared"):
        assert value not in report + caplog.text


@pytest.mark.parametrize("change", ["name", "url", "both"])
async def test_reappearing_id_with_conflicting_metadata_stays_unknown(tracker, group, change):
    batch = await prepare(tracker, group)
    reply = await follow(tracker, batch, [task(url=URL, progress=23)])
    tracker.http.json.return_value = []
    assert "结果未知" in await tracker.progress(group, "user", None, "")
    name = NAME if change == "url" else "private-new.vpk"
    url = URL if change == "name" else URL + "-different"
    tracker.http.json.return_value = [task(status=2, name=name, url=url)]
    report = await tracker.progress(group, "user", None, "")
    assert "结果未知" in report and "23%" in report and "成功" not in report
    reply.try_summary.assert_awaited_once()


async def test_invalid_snapshot_does_not_break_id_continuity_or_infer_success(tracker, group):
    batch = await prepare(tracker, group)
    reply = await follow(tracker, batch, [task(url=URL, progress=8)])
    for rows in ([task(status=2), task(status=3)], [task("", 2)], [task(status=4)]):
        tracker.http.json.return_value = rows
        report = await tracker.progress(group, "user", None, "")
        assert "暂时无法读取" in report and "8%" in report and "成功" not in report
    reply.try_summary.assert_not_called()
    tracker.http.json.return_value = [task(status=3, name="private.7z", message="下载已取消")]
    assert "已取消" in await tracker.progress(group, "user", None, "")
    reply.try_summary.assert_awaited_once()


async def test_same_name_tasks_follow_ids_despite_swapped_urls_and_panel_retry(tracker, group):
    batch = await prepare(tracker, group, NAME, NAME)
    reply = await follow(tracker, batch, [task("a", url=URL), task("b", url=URL + "1")])
    tracker.http.json.return_value = [
        task("b", 2, "converted.zip", url=URL),
        task("a", 3, "converted.zip", url=URL + "1", import_rejection={"reason": "private"}),
    ]
    report = await tracker.progress(group, "user", None, NAME)
    assert [item.last.uuid for item in batch.files] == ["a", "b"]
    assert report.index("导入被拒绝") < report.index("下载并导入成功")
    tracker.http.json.return_value = [task("a", 2, url=URL), task("b", 0, url=URL + "1")]
    assert await tracker.progress(group, "user", None, NAME) == report
    reply.try_summary.assert_awaited_once()


async def test_early_failure_without_filename_only_uses_unique_original_link(tracker, group):
    batch = await prepare(tracker, group)
    await follow(tracker, batch, [task("ours", 3, "", url=URL, message="private failure")])
    report = await tracker.progress(group, "user", None, "")
    assert NAME in report and "失败" in report and "private failure" not in report


async def test_success_without_confirmed_filename_is_not_inferred(tracker, group):
    batch = await prepare(tracker, group)
    await follow(tracker, batch, [task("unknown", 2, "", url=URL)])
    assert batch.files[0].last is None
    assert "成功" not in await tracker.progress(group, "user", None, "")
