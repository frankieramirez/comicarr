#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A stop leaves long work between two items, and never inside one.

Every test stops the app through the real lifespan shutdown, with a drain limit
that is far longer than the test may take. What was left has to be picked up at
the next start, or has to be harmless to lose.
"""

import asyncio
import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

import comicarr.app.search.engine as engine_module
from comicarr.app import main
from comicarr.app.acquisition.maintenance import MaintenanceController, ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, pacing, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.scheduler import build_scheduler
from comicarr.app.core.tables import (
    comics,
    ddl_info,
    issue_search_history,
    issues,
    jobhistory,
    metadata,
    provider_searches,
)
from comicarr.app.downloads import getcomics, journal, nzbget, postprocess_pipeline, recovery, sabnzbd
from comicarr.app.downloads import service as downloads
from comicarr.app.manga import mangadex, mangasync
from comicarr.app.manga import sync as manga_sync
from comicarr.app.metadata import service as metadata_service
from comicarr.app.search import rss_feeds
from comicarr.app.search import service as search_service
from comicarr.app.search.commands import enqueue_search_command, replay_search_obligations
from comicarr.app.series import add_workers, comicsync, watchlist_refresh
from comicarr.app.weekly import mangaupdates
from tests.fakes import folder_request

GAP = 60


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """A context of its own, installed as the process's, with a real database."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(main, "SHUTDOWN_DRAIN_TIMEOUT", float(GAP))
    context = AppContext(data_dir=str(tmp_path), log_level=0, search_queue=queue.Queue())
    monkeypatch.setattr(runtime, "_bootstrap", context)
    monkeypatch.setattr(runtime, "_runtime", None)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    context.config = SimpleNamespace(
        DDL_QUERY_DELAY=GAP, SECURE_DIR=str(tmp_path), PACK_PRIORITY=False, ENABLE_PROXY=False
    )
    yield context
    db.shutdown_engine()


async def _stop(ctx, monkeypatch, ready):
    """Run the app until *ready*, then stop it. Fails when the stop sits out a wait."""
    monkeypatch.setattr(main, "get_runtime", lambda: ctx)
    lifespan = main.lifespan(MagicMock(state=SimpleNamespace()))
    await lifespan.__aenter__()
    assert await asyncio.to_thread(ready.wait, 10), "the worker never got there"
    await asyncio.wait_for(lifespan.__aexit__(None, None, None), 20)


def _worker(ctx, field, target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    setattr(ctx, field, thread)
    thread.start()
    return thread


def _states(ledger):
    return {item["entity_id"]: item["state"] for item in ledger.list_recoverable_items("search")}


def _indexer_gap(_command):
    engine_module._honour_search_delay("indexer", GAP, time.time())


def _getcomics_gap(_command):
    query = {"comicname": "Saga", "issue": "1", "year": "2012"}
    getcomics.GC(query=query, provider_stat={"lastrun": time.time()}).search({"chktpb": 0})


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", [_indexer_gap, _getcomics_gap])
async def test_a_search_stopped_in_its_gap_is_replayed_not_finished(ctx, monkeypatch, gap):
    after_gap = []
    monkeypatch.setattr(getcomics.GC, "cookie_receipt", lambda self: None)
    monkeypatch.setattr(getcomics.search_diagnostics, "log_query", lambda *_args: None)
    waiting = threading.Event()
    real = pacing.wait
    monkeypatch.setattr(pacing, "wait", lambda seconds: (waiting.set(), real(seconds)))
    monkeypatch.setattr(
        search_service, "_process_search_command", lambda command: (gap(command), after_gap.append(command))
    )
    db.upsert("provider_searches", {"active": "0", "lastrun": 1000.5, "type": "newznab", "hits": 4}, {"provider": "i"})
    for issue_id in ("issue-1", "issue-2"):
        enqueue_search_command({"issueid": issue_id, "comicid": "c"}, trigger="issue_wanted")
    _worker(ctx, "search_pool", search_service.search_queue, ctx.search_queue)

    await _stop(ctx, monkeypatch, waiting)

    # The worker is left where it was, as after a drain that ran out of time.
    assert ctx.search_pool.is_alive()
    assert not ctx.disposed
    assert after_gap == []
    assert _states(RunLedger()) == {"issue-1": "running", "issue-2": "accepted"}
    assert [row["lastrun"] for row in db.select_all(select(provider_searches.c.lastrun))] == [1000.5]
    assert db.select_all(select(issue_search_history)) == []
    next_start = queue.Queue()
    assert replay_search_obligations(work_queue=next_start) == 2
    assert [next_start.get_nowait()["issueid"] for _ in range(2)] == ["issue-1", "issue-2"]


@pytest.mark.asyncio
async def test_a_search_under_way_is_finished_and_recorded_before_the_stop(ctx, monkeypatch):
    asked = threading.Event()

    def search(_command):
        asked.set()
        time.sleep(0.5)
        return {"status": True}

    monkeypatch.setattr(search_service, "_process_search_command", search)
    for issue_id in ("issue-1", "issue-2"):
        enqueue_search_command({"issueid": issue_id, "comicid": "c"}, trigger="issue_wanted")
    _worker(ctx, "search_pool", search_service.search_queue, ctx.search_queue)

    await _stop(ctx, monkeypatch, asked)

    assert _states(RunLedger()) == {"issue-2": "accepted"}


@pytest.mark.asyncio
async def test_other_work_still_finishes_while_the_search_worker_waits(ctx, monkeypatch, tmp_path):
    started, done = threading.Event(), []

    def run(item):
        started.set()
        time.sleep(0.4)
        (tmp_path / item["name"]).write_text("moved")
        db.upsert("comics", {"Status": "Active"}, {"ComicID": item["name"]})
        return SimpleNamespace(status="done")

    def series_add():
        pacing.wait(0.6)
        done.append("series add")

    monkeypatch.setattr(downloads.postprocessing, "run", run)
    ctx.pp_queue.put({"name": "first"})
    ctx.pp_queue.put({"name": "second"})
    ctx.background_workers.start(series_add, name="series-add")
    _worker(ctx, "search_pool", pacing.wait, GAP)
    _worker(ctx, "pp_pool", downloads.postprocess_main, ctx.pp_queue)

    await _stop(ctx, monkeypatch, started)

    assert ctx.search_parked.is_set()
    assert not ctx.pp_pool.is_alive()
    assert done == ["series add"]
    assert {row["ComicID"] for row in db.select_all(select(comics.c.ComicID))} == {"first", "second"}


@pytest.mark.asyncio
async def test_an_idle_app_is_still_torn_down_in_full(ctx, monkeypatch):
    ready = threading.Event()
    ready.set()
    _worker(ctx, "search_pool", search_service.search_queue, ctx.search_queue)

    await _stop(ctx, monkeypatch, ready)

    assert not ctx.search_pool.is_alive()
    assert not ctx.search_parked.is_set()
    assert ctx.disposed


def test_only_the_search_worker_leaves_its_wait_early(ctx, monkeypatch):
    slept = []
    monkeypatch.setattr(pacing.time, "sleep", slept.append)
    ctx.stopping.set()

    other = threading.Thread(target=pacing.wait, args=(GAP,), daemon=True)
    other.start()
    other.join(10)

    assert not other.is_alive()
    assert slept == [GAP]
    assert not ctx.search_parked.is_set()


def _client(monkeypatch, route, asked):
    """A download client that says for ever that the download is not finished."""

    def answer(*_args, **_kwargs):
        asked.set()
        if route == "nzbget":
            return {"status": nzbget.STILL_DOWNLOADING, "unfinished": ("7",)}
        if route == "torrent":
            return {"snatch_status": "IN PROGRESS"}
        slot = {"filename": "Saga", "status": "Downloading", "mbleft": "600", "timeleft": "1:00:00"}
        return SimpleNamespace(json=lambda: {"noofslots": 1, "queue": {"slots": [slot]}})

    monkeypatch.setattr(downloads, "IN_PROGRESS_POLL_SECONDS", GAP)
    monkeypatch.setattr(sabnzbd.requests, "get", answer)
    monkeypatch.setattr(nzbget, "NZBGet", lambda **_kwargs: SimpleNamespace(processor=answer))
    monkeypatch.setattr(search_service, "torrentinfo", answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["sabnzbd", "nzbget", "torrent"])
async def test_a_watched_download_is_watched_again_after_the_next_start(ctx, monkeypatch, route):
    ctx.config.SAB_APIKEY, ctx.config.SAB_HOST, ctx.config.SAB_VERIFY = "key", "http://sab.test", False
    asked = threading.Event()
    _client(monkeypatch, route, asked)
    ids = {"sabnzbd": {"nzo_id": "7"}, "nzbget": {"NZBID": "7"}, "torrent": {"hash": "7" * 40}}[route]
    key = journal.release_key("1", "indexer", nzbname="Saga", hash=ids.get("hash"), discriminant="Saga")
    payload = {"issueid": "1", "comicid": "c", "provider": "indexer", "nzbname": "Saga", "route": route, **ids}
    db.upsert("nzblog", {"PROVIDER": "indexer"}, {"IssueID": "1"})
    journal.record_transition(
        key, journal.SNATCHED, payload=payload, issueid="1", provider="indexer", downloader_type=route, nzbname="Saga"
    )
    item = {**payload, "clientmode": route, "journal_release_key": key}
    if route == "sabnzbd":
        item["queue"] = {"mode": "queue", "search": "x", "output": "json", "apikey": "key"}
    monitored = ctx.snatched_queue if route == "torrent" else ctx.nzb_queue
    monitored.put(item)
    if route == "torrent":
        pool, worker = "sn_pool", downloads.worker_main
    else:
        pool, worker = "nzb_pool", downloads.nzb_monitor
    before = journal.read_one(key)
    _worker(ctx, pool, worker, monitored)

    await _stop(ctx, monkeypatch, asked)

    # A clean end: nothing is still running, and no lease or outcome is left behind.
    assert ctx.disposed and not getattr(ctx, pool).is_alive()
    assert MaintenanceController().status().active_leases == 0
    assert journal.read_one(key) == before
    ctx.stopping.clear()
    monitored.queue.clear()
    recovery.replay_pipeline(probes={route: lambda _row: "still", "nzb": lambda _row: "still"})
    assert [waiting["journal_release_key"] for waiting in monitored.queue] == [key]


@pytest.mark.asyncio
async def test_the_next_direct_download_waits_for_the_next_start(ctx, monkeypatch, tmp_path):
    ctx.config.CACHE_DIR = str(tmp_path)
    ctx.config.POST_PROCESSING = False
    started, done = threading.Event(), []

    def download(item):
        started.set()
        time.sleep(0.5)
        done.append(item["id"])
        return {"success": True, "filename": "Saga.cbz", "path": str(tmp_path)}

    monkeypatch.setattr(downloads, "_download_ddl_link", download)
    monkeypatch.setattr(downloads, "_finalize_ddl_download", lambda *_args: True)
    command = {
        "link": "https://mirror.test/a",
        "site": "DDL(GetComics)",
        "series": "Saga",
        "year": "2012",
        "size": "50 MB",
        "comicid": "c",
        "oneoff": False,
        "link_type": "GC-Main",
        "filename": "Saga",
        "mainlink": "https://getcomics.test/saga",
        "comicinfo": [{"pack": False, "booktype": None}],
        "packinfo": None,
        "remote_filesize": 0,
        "resume": None,
        "issues": "1",
        "pack": False,
    }
    for number in ("1", "2"):
        assert downloads.queue_ddl_download({**command, "id": number, "issueid": number})["success"]
    _worker(ctx, "ddl_pool", downloads.ddl_downloader, ctx.ddl_queue)

    await _stop(ctx, monkeypatch, started)

    # The transfer under way is not cut: the next start could not tell whether it was complete.
    assert done == ["1"]
    assert not ctx.ddl_pool.is_alive()
    assert db.select_one(select(ddl_info.c.status).where(ddl_info.c.ID == "2"))["status"] == "Queued"
    ctx.ddl_queued.clear()
    assert downloads.recover_queued_ddl_commands(queue.Queue())["enqueued_ids"] == ["2"]


@pytest.mark.asyncio
async def test_a_refresh_is_finished_and_the_rest_run_after_the_next_start(ctx, monkeypatch):
    started, refreshed = threading.Event(), []

    def refresh(comic_ids, calledfrom=None):
        started.set()
        time.sleep(0.5)
        refreshed.extend(comic_ids)

    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", refresh)
    series = [{"comicid": i, "comicname": "Saga", "seriesyear": "2012"} for i in ("1", "2", "3")]
    add_workers.queue_refreshes(series, trigger="test", start_worker=False)
    _worker(ctx, "mass_refresh_pool", watchlist_refresh.run_refresh_queue, ctx.refresh_queue)

    await _stop(ctx, monkeypatch, started)

    assert refreshed == ["1"]
    assert not ctx.mass_refresh_pool.is_alive()
    assert MaintenanceController().status().active_leases == 0
    left = {
        item["entity_id"]: (item["state"], item["attempt_count"])
        for item in RunLedger().list_recoverable_items("refresh")
    }
    assert left == {"2": ("accepted", 0), "3": ("accepted", 0)}
    ctx.stopping.clear()
    ctx.refresh_queue.queue.clear()
    assert add_workers.replay_refresh_obligations(start_worker=False) == 2
    assert [item["comicid"] for item in ctx.refresh_queue.queue] == ["2", "3"]


def _manga(*ids):
    for comic_id in ids:
        db.upsert("comics", {"ComicName": comic_id, "Status": "Active", "ContentType": "manga"}, {"ComicID": comic_id})


def _manga_sync_job(ctx, monkeypatch, *, runs_before):
    """Run the real scheduled job once, as the app does."""
    monkeypatch.setattr("comicarr.app.search.rss.check_manga_releases", lambda: None)
    if runs_before is not None:
        db.upsert("jobhistory", {"prev_run_timestamp": runs_before}, {"JobName": "Manga ledger sync"})
    ctx.scheduler = build_scheduler()
    ctx.scheduler.add_job(manga_sync.run_manga_sync, id="manga_sync")
    ctx.scheduler.start()


def _last_run():
    return db.select_one(select(jobhistory).where(jobhistory.c.JobName == "Manga ledger sync"))["prev_run_timestamp"]


@pytest.mark.asyncio
async def test_a_chapter_check_left_half_way_is_due_again_at_the_next_start(ctx, monkeypatch):
    _manga("md-1", "md-2", "md-3")
    monkeypatch.setattr(manga_sync, "empty_ledger_series", lambda: [])
    asked, checked = threading.Event(), []

    def chapters(manga_id):
        checked.append(manga_id)
        asked.set()
        time.sleep(0.5)
        return [{"chapter": str(number), "publish_at": "2026-11-01T00:00:00"} for number in range(1, 4)]

    monkeypatch.setattr(mangadex, "get_all_chapters", chapters)
    _manga_sync_job(ctx, monkeypatch, runs_before=1000)

    await _stop(ctx, monkeypatch, asked)

    first = checked[0]
    assert len(checked) == 1
    assert ctx.disposed
    # All chapters of the series that was asked for, and the last run is still the old one.
    assert {row["ComicID"] for row in db.select_all(select(issues))} == {"md-" + first}
    assert len(db.select_all(select(issues))) == 3
    assert float(_last_run()) == 1000
    ctx.stopping.clear()
    manga_sync.run_manga_sync()
    assert len(db.select_all(select(issues))) == 9


def test_a_manga_feed_search_stops_between_two_chapters(ctx, monkeypatch):
    _manga("md-1")
    for number in ("1", "2", "3"):
        db.upsert(
            "issues",
            {"ComicID": "md-1", "Issue_Number": number, "ChapterNumber": number, "Status": "Wanted"},
            {"IssueID": "md-1-ch" + number},
        )
    searched = []
    monkeypatch.setattr(rss_feeds, "series_has_rss_match", lambda *_args: True)
    monkeypatch.setattr(
        "comicarr.app.manga.acquisition.search_plan_for_series",
        lambda _s, rows, _v: [
            {"kind": "chapter", "id": row["IssueID"], "number": row["ChapterNumber"]} for row in rows
        ],
    )
    monkeypatch.setattr(engine_module, "search_init", lambda *args, **_kwargs: searched.append(args[1]))

    rss_feeds.mangaCheck()
    assert len(searched) == 3
    ctx.stopping.set()
    with pytest.raises(pacing.Stopping):
        rss_feeds.mangaCheck()

    # The chapters are still Wanted, which is all that the next run looks at.
    assert len(searched) == 3
    assert {row["Status"] for row in db.select_all(select(issues.c.Status))} == {"Wanted"}


@pytest.mark.asyncio
async def test_a_chapter_check_that_ends_during_the_stop_counts_as_run(ctx, monkeypatch):
    _manga("md-1")
    monkeypatch.setattr(manga_sync, "empty_ledger_series", lambda: [])
    asked = threading.Event()
    monkeypatch.setattr(mangadex, "get_all_chapters", lambda _id: (asked.set(), time.sleep(0.5)) and [])
    _manga_sync_job(ctx, monkeypatch, runs_before=1000)

    await _stop(ctx, monkeypatch, asked)

    assert float(_last_run()) > 1000


@pytest.mark.asyncio
async def test_empty_manga_series_that_were_left_are_filled_after_the_next_start(ctx, monkeypatch):
    _manga("md-1", "md-2", "md-3")
    asked, healed = threading.Event(), []

    def add_manga(comic_id):
        asked.set()
        time.sleep(0.5)
        healed.append(comic_id)
        db.upsert("issues", {"ComicID": comic_id, "Status": "Wanted"}, {"IssueID": comic_id + "-ch1"})

    monkeypatch.setattr("comicarr.app.series.add.add_manga", add_manga)
    monkeypatch.setattr("comicarr.app.search.rss.check_mangadex_new_chapters", lambda: None)
    _manga_sync_job(ctx, monkeypatch, runs_before=None)

    await _stop(ctx, monkeypatch, asked)

    assert len(healed) == 1
    assert db.select_all(select(jobhistory)) == []
    ctx.stopping.clear()
    manga_sync.run_manga_sync()
    assert sorted(healed) == ["md-1", "md-2", "md-3"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["comic", "manga"])
async def test_a_library_scan_is_left_between_folders_and_can_be_run_again(ctx, monkeypatch, tmp_path, kind):
    library = tmp_path / "library"
    for name in ("Akira", "Batman", "Saga"):
        (library / name).mkdir(parents=True)
        (library / name / "001.cbz").write_bytes(b"x")
    ctx.config.FOLDER_FORMAT, ctx.config.COMICVINE_API = "$Series", None
    module, scan = (comicsync, comicsync.comicScan) if kind == "comic" else (mangasync, mangasync.mangaScan)
    asked, matched = threading.Event(), []

    def match(name, _files, *_args):
        asked.set()
        time.sleep(0.4 if not ctx.stopping.is_set() else 0)
        matched.append(name)
        return {"series_name": name, "matched": False}

    monkeypatch.setattr(module, "_match_series", match)
    ctx.background_workers.start(scan, args=(str(library),), name="scan")

    await _stop(ctx, monkeypatch, asked)

    assert len(matched) == 1
    assert ctx.disposed
    assert not module._SCAN_LOCK.locked()
    # Half a scan is not offered as a whole one.
    assert module.get_scan_progress()["results"] is None
    ctx.stopping.clear()
    assert len(scan(str(library))["scan_results"]) == 3


@pytest.mark.asyncio
async def test_tagging_stops_between_files_and_the_series_is_still_rescanned(ctx, monkeypatch):
    started, tagged, rescanned = threading.Event(), [], []

    def tag(issue_id, group=False):
        started.set()
        time.sleep(0.4)
        tagged.append(issue_id)
        return True

    monkeypatch.setattr(metadata_service, "_do_manual_metatag", tag)
    # Tagging can turn a .cbr into a .cbz, and the rescan is what notes the new name.
    monkeypatch.setattr(metadata_service.series_rescan, "rescan_series", rescanned.append)
    series = {"ComicID": "c", "ComicName": "Saga", "ComicYear": "2012"}
    files = [{"IssueID": str(number)} for number in range(100)]
    ctx.background_workers.start(metadata_service._thread_group_meta, args=(series, files), name="tag")

    await _stop(ctx, monkeypatch, started)

    assert tagged == ["0"]
    assert rescanned == ["c"]


@pytest.mark.parametrize("key, placed", [(None, ["1"]), ("release", ["1", "2", "3"])])
def test_only_a_folder_scan_leaves_files_for_the_next_one(ctx, monkeypatch, tmp_path, key, placed):
    seen = []

    def place(_run, _deps, _comic_id, issue_id, *_args):
        seen.append(issue_id)
        ctx.stopping.set()

    monkeypatch.setattr(postprocess_pipeline, "_process_library_issue", place)
    monkeypatch.setattr(downloads, "duplicate_filecheck", lambda *_args, **_kwargs: {"action": "write"})
    monkeypatch.setattr(postprocess_pipeline, "_damaged_since_it_passed", lambda *_args: False)
    matches = [
        {"ComicID": "c", "IssueID": i, "IssueNumber": i, "ComicName": "Saga", "SeriesYear": "2012", "ComicLocation": i}
        for i in ("1", "2", "3")
    ]
    run = folder_request.folder_run("Manual Run", tmp_path, journal_release_key=key)

    postprocess_pipeline.dispatch_library_matches(run, SimpleNamespace(settle=lambda _path: None), matches, [])

    assert seen == placed


@pytest.mark.asyncio
async def test_a_mangaupdates_refresh_left_half_way_runs_again(ctx, monkeypatch, tmp_path):
    ctx.config.CACHE_DIR = str(tmp_path)
    monkeypatch.setattr(mangaupdates, "_cache", {"path": None, "mtime": None, "data": None})
    monkeypatch.setattr(mangaupdates, "_state", {"thread": None, "last_attempt": 0.0, "last_error": None})
    monkeypatch.setattr(mangaupdates, "_last_request", [0.0])
    monkeypatch.setattr(mangaupdates, "REQUEST_SPACING", GAP)
    asked = threading.Event()
    answer = SimpleNamespace(status_code=200, json=lambda: {"results": []})
    monkeypatch.setattr(mangaupdates.requests, "request", lambda *_args, **_kwargs: (asked.set(), answer)[1])
    monkeypatch.setattr("comicarr.app.core.workers._runtime_registry", lambda: ctx.background_workers)
    mangaupdates._last_request[0] = time.monotonic() - GAP

    assert mangaupdates.ensure_fresh() == "refreshing"
    await _stop(ctx, monkeypatch, asked)

    assert not mangaupdates._state["thread"].is_alive()
    assert mangaupdates.load()["fetched_at"] is None
    assert mangaupdates._state["last_error"] is None


def test_a_wait_is_not_shorter_while_the_app_runs(ctx):
    started = time.monotonic()

    assert pacing.stopped_within(0.3) is False
    assert time.monotonic() - started >= 0.3
