#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A stop ends the waits between two pieces of work, and never the work itself.

Each worker here is stopped through the real lifespan shutdown. The drain gets
a short timeout, so a worker that sits out its wait is still alive when it ends
and the context is not disposed.
"""

import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import insert, select

import comicarr.app.search.engine as engine_module
from comicarr.app import main
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, job_history, lifecycle, logger, pacing, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import (
    acquisition_maintenance_leases,
    comics,
    issue_search_history,
    issues,
    jobhistory,
    metadata,
    provider_searches,
)
from comicarr.app.downloads import getcomics, sabnzbd
from comicarr.app.downloads import service as downloads
from comicarr.app.search import service as search_service
from comicarr.app.search.commands import enqueue_search_command, replay_search_obligations
from comicarr.app.search.evaluation import EvaluationSession
from comicarr.app.series import watchlist_refresh
from comicarr.app.weekly import mangaupdates

GAP = 60


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """A context of its own, installed as the process's, with a real database."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(main, "SHUTDOWN_DRAIN_TIMEOUT", 2.0)
    monkeypatch.setattr(main, "SCHEDULER_DRAIN_TIMEOUT", 2.0)
    context = AppContext(data_dir=str(tmp_path), log_level=0, search_queue=queue.Queue())
    monkeypatch.setattr(runtime, "_bootstrap", context)
    monkeypatch.setattr(runtime, "_runtime", None)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    context.config = SimpleNamespace(
        DDL_QUERY_DELAY=GAP, SAB_CATEGORY=None, SAB_APIKEY="k", SAB_VERIFY=False, ENABLE_PROXY=False
    )
    yield context
    # Releases a worker that a failed test left waiting.
    context.stopping.set()
    db.shutdown_engine()


async def _enter(ctx, monkeypatch):
    monkeypatch.setattr(main, "get_runtime", lambda: ctx)
    lifespan = main.lifespan(MagicMock(state=SimpleNamespace()))
    await lifespan.__aenter__()
    return lifespan


async def _stop(ctx, monkeypatch, ready):
    lifespan = await _enter(ctx, monkeypatch)
    assert ready.wait(10), "the worker never reached its wait"
    await lifespan.__aexit__(None, None, None)


def _worker(ctx, field, target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    setattr(ctx, field, thread)
    thread.start()
    return thread


def _announce_waits(monkeypatch, ready):
    """Set *ready* once a worker starts to wait, without changing the wait."""
    real = pacing.wait

    def wait(seconds):
        ready.set()
        real(seconds)

    monkeypatch.setattr(pacing, "wait", wait)


def _open_leases():
    leases = acquisition_maintenance_leases
    return db.select_all(select(leases.c.owner).where(leases.c.released_at.is_(None)))


@pytest.mark.asyncio
async def test_a_search_stopped_in_its_indexer_gap_is_replayed_not_finished(ctx, monkeypatch):
    requests, waiting = [], threading.Event()

    def search(command):
        engine_module._honour_search_delay("indexer", GAP, time.time())
        requests.append(command.issueid)
        return {"status": False}

    monkeypatch.setattr(search_service, "_process_search_command", search)
    _announce_waits(monkeypatch, waiting)
    db.upsert("provider_searches", {"active": "0", "lastrun": 1000.5, "type": "newznab", "hits": 4}, {"provider": "i"})
    for issue_id in ("issue-1", "issue-2"):
        enqueue_search_command({"issueid": issue_id, "comicid": "c"}, trigger="issue_wanted")

    worker = _worker(ctx, "search_pool", search_service.search_queue, ctx.search_queue)
    await _stop(ctx, monkeypatch, waiting)

    assert not worker.is_alive()
    assert ctx.disposed
    assert requests == []
    ledger = RunLedger()
    states = {item["entity_id"]: item["state"] for item in ledger.list_recoverable_items("search")}
    assert states == {"issue-1": "running", "issue-2": "accepted"}
    assert _open_leases() == []
    assert [row["lastrun"] for row in db.select_all(select(provider_searches.c.lastrun))] == [1000.5]

    next_start = queue.Queue()
    assert replay_search_obligations(work_queue=next_start) == 2
    assert [next_start.get_nowait()["issueid"] for _ in range(2)] == ["issue-1", "issue-2"]


def test_an_interrupted_search_leaves_no_history(ctx, monkeypatch):
    outcomes = [pacing.AppStopping(), ValueError("indexer broke"), ({"status": False}, "None")]
    recorded = []

    def attempt(*_args, **_kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(engine_module, "_search_init", attempt)
    monkeypatch.setattr(engine_module, "_record_search_history", lambda *_args: recorded.append(1))

    with pytest.raises(pacing.AppStopping):
        engine_module.search_init(IssueID="1")
    assert recorded == []
    with pytest.raises(ValueError):
        engine_module.search_init(IssueID="1")
    engine_module.search_init(IssueID="1")
    assert recorded == [1, 1]
    assert db.select_all(select(issue_search_history)) == []


@pytest.mark.asyncio
async def test_the_manga_check_stops_after_the_series_it_is_on(ctx, monkeypatch):
    from comicarr.app.manga import mangadex, sync

    with db.get_engine().begin() as conn:
        conn.execute(
            insert(comics),
            [
                {"ComicID": "md-%02d" % n, "ComicName": "Series %d" % n, "Status": "Active", "ContentType": "manga"}
                for n in range(20)
            ],
        )
    asked, on_third, go_on = [], threading.Event(), threading.Event()

    def chapters(manga_id):
        asked.append(manga_id)
        if len(asked) == 3:
            on_third.set()
            go_on.wait(10)
        return [{"chapter": "1", "title": "One"}]

    monkeypatch.setattr(mangadex, "get_all_chapters", chapters)
    monkeypatch.setattr(sync, "heal_empty_ledgers", lambda: 0)
    monkeypatch.setattr("comicarr.app.common.configured.issuedigits", lambda _number: 1)

    ctx.config.DBUPDATE_INTERVAL = 60
    ctx.scheduler = BackgroundScheduler(timezone="UTC")
    ctx.scheduler.add_listener(job_history.persist_scheduler_event)
    lifecycle._add_recurring_job(func=sync.run_manga_sync, id="manga_sync").modify(
        next_run_time=job_history.datetime.datetime.now(job_history.datetime.timezone.utc)
    )
    ctx.scheduler.start()
    # The shutdown begins while the third series is being fetched.
    monkeypatch.setattr(main, "_shutdown_scheduler", lambda s, stop=main._shutdown_scheduler: (go_on.set(), stop(s)))
    await _stop(ctx, monkeypatch, on_third)

    assert ctx.disposed
    assert len(asked) == 3
    # The series it was on is saved in full, and the job is still due.
    assert len(db.select_all(select(issues.c.IssueID))) == 3
    assert db.select_all(select(jobhistory).where(jobhistory.c.JobName == "Manga ledger sync")) == []


@pytest.mark.asyncio
async def test_post_processing_under_way_and_queued_still_finishes(ctx, monkeypatch, tmp_path):
    started, moved = threading.Event(), []

    def run(item):
        started.set()
        time.sleep(0.3)
        (tmp_path / item["name"]).write_text("moved")
        db.upsert("comics", {"Status": "Active"}, {"ComicID": item["name"]})
        moved.append(item["name"])
        return SimpleNamespace(status="done")

    monkeypatch.setattr(downloads.postprocessing, "run", run)
    ctx.pp_queue.put({"name": "first"})
    ctx.pp_queue.put({"name": "second"})
    _worker(ctx, "pp_pool", downloads.postprocess_main, ctx.pp_queue)

    await _stop(ctx, monkeypatch, started)

    assert ctx.disposed
    assert moved == ["first", "second"]
    assert {row["ComicID"] for row in db.select_all(select(comics.c.ComicID))} == {"first", "second"}


@pytest.mark.asyncio
async def test_a_series_refresh_finishes_and_the_next_one_waits_for_the_next_start(ctx, monkeypatch):
    from comicarr.app.series.add_workers import queue_refreshes

    started, refreshed = threading.Event(), []

    def refresh(comic_ids, calledfrom=None):
        started.set()
        time.sleep(0.3)
        refreshed.extend(comic_ids)

    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", refresh)
    monkeypatch.setattr(watchlist_refresh.time, "sleep", lambda _s, real=time.sleep: real(0.01))
    queue_refreshes([{"comicid": "1"}, {"comicid": "2"}], run_id="run-1", start_worker=False)
    worker = _worker(ctx, "mass_refresh_pool", watchlist_refresh.run_refresh_queue, ctx.refresh_queue)

    await _stop(ctx, monkeypatch, started)

    assert not worker.is_alive()
    assert refreshed == ["1"]
    assert [item["entity_id"] for item in RunLedger().list_recoverable_items("refresh")] == ["2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["torrent client down", "torrent downloading", "nzb idle", "ddl idle"])
async def test_download_monitors_stop_without_asking_the_client_again(ctx, monkeypatch, kind):
    waiting, asked = threading.Event(), []
    status = {
        "torrent client down": {"snatch_status": "MONITOR ERROR", "error": "refused", "client_unreachable": True},
        "torrent downloading": {"snatch_status": "IN PROGRESS"},
    }.get(kind)
    monkeypatch.setattr(search_service, "torrentinfo", lambda **_kwargs: asked.append(1) or dict(status))
    monkeypatch.setattr(downloads, "recover_queued_ddl_commands", lambda _queue: asked.append(1))
    monkeypatch.setattr(downloads, "IN_PROGRESS_POLL_SECONDS", GAP)
    monkeypatch.setattr("comicarr.app.acquisition.maintenance.maintenance_retry_delay", lambda _attempt: GAP)
    monkeypatch.setattr(downloads, "_monitor_outage_delay", lambda _attempt: GAP)
    # The idle monitors wait five seconds, longer than the drain allows here.
    _announce_waits(monkeypatch, waiting)
    if status:
        ctx.snatched_queue.put({"hash": "a" * 40, "issueid": "1"})
        _worker(ctx, "sn_pool", downloads.worker_main, ctx.snatched_queue)
    elif kind == "nzb idle":
        _worker(ctx, "nzb_pool", downloads.nzb_monitor, ctx.nzb_queue)
    else:
        _worker(ctx, "ddl_pool", downloads.ddl_downloader, ctx.ddl_queue)

    await _stop(ctx, monkeypatch, waiting)

    assert ctx.disposed
    assert len(asked) == (0 if kind == "nzb idle" else 1)
    assert _open_leases() == []


@pytest.mark.asyncio
async def test_watching_a_sabnzbd_download_stops_and_records_nothing(ctx, monkeypatch):
    waiting, asked = threading.Event(), []
    slot = {"filename": "f", "status": "Downloading", "mbleft": "10", "timeleft": "1:00:00"}
    answer = {"noofslots": 1, "queue": {"slots": [slot]}}

    def get(*_args, **_kwargs):
        asked.append(1)
        if len(asked) == 2:
            waiting.set()
        return SimpleNamespace(json=lambda: answer)

    monkeypatch.setattr(sabnzbd.requests, "get", get)
    monkeypatch.setattr(downloads, "cdh_monitor", lambda *_a, **_k: pytest.fail("no outcome to record"))
    # The first wait comes before the first request: make it short.
    real_wait = pacing.wait
    monkeypatch.setattr(pacing, "wait", lambda _s: real_wait(GAP if asked else 0.01))
    monkeypatch.setattr(downloads.sabnzbd, "SABnzbd", _watched_job(sabnzbd.SABnzbd))
    ctx.nzb_queue.put({"nzo_id": "SAB_1", "clientmode": "sabnzbd"})
    _worker(ctx, "nzb_pool", downloads.nzb_monitor, ctx.nzb_queue)

    await _stop(ctx, monkeypatch, waiting)

    assert ctx.disposed
    assert len(asked) == 2
    assert _open_leases() == []


def _watched_job(real):
    def build(item):
        job = real.__new__(real)
        job.sab_url = "http://sab.invalid/api"
        job.params = {"nzo_id": item["nzo_id"], "queue": {"apikey": "k", "search": None}}
        return job

    return build


@pytest.mark.parametrize("review", [False, True])
def test_getcomics_asks_for_no_further_page_unless_someone_is_waiting(ctx, monkeypatch, review):
    ctx.config.SECURE_DIR = ctx.data_dir
    ctx.config.PACK_PRIORITY = False
    slept, asked = [], []
    monkeypatch.setattr(getcomics.time, "sleep", slept.append)
    monkeypatch.setattr(getcomics.GC, "cookie_receipt", lambda self: None)
    monkeypatch.setattr(getcomics.search_diagnostics, "log_query", lambda *_args: None)
    client = getcomics.GC(
        query={"comicname": "Saga", "issue": "1", "year": "2012"}, provider_stat={"lastrun": time.time()}
    )
    client.session = SimpleNamespace(
        get=lambda *_a, **_k: asked.append(1) or SimpleNamespace(status_code=503, json=list, headers={})
    )
    evaluator = EvaluationSession(review=review)
    evaluator.evaluate = lambda results, *_a, **_k: SimpleNamespace(selected=[list(results)])
    ctx.stopping.set()

    if review:
        client.search({"chktpb": 0}, evaluator=evaluator)
        assert (len(asked), slept) == (1, [pytest.approx(GAP, abs=1)])
    else:
        with pytest.raises(pacing.AppStopping):
            client.search({"chktpb": 0}, evaluator=evaluator)
        assert (asked, slept) == ([], [])


def test_no_request_starts_after_the_stop_even_when_its_gap_is_over(ctx, monkeypatch):
    monkeypatch.setattr(mangaupdates.requests, "request", lambda *_a, **_k: pytest.fail("asked MangaUpdates"))
    ctx.stopping.set()

    with pytest.raises(pacing.AppStopping):
        engine_module._honour_search_delay("indexer", GAP, 0)
    with pytest.raises(pacing.AppStopping):
        mangaupdates._request("GET", "/releases/days")
    # Interactive Search never waits, and a stop lets it finish.
    engine_module._honour_search_delay("indexer", GAP, time.time(), review=True)


@pytest.mark.asyncio
async def test_a_second_run_in_the_same_process_can_wait_again(ctx, monkeypatch):
    ready = threading.Event()
    ready.set()
    await _stop(ctx, monkeypatch, ready)
    with pytest.raises(pacing.AppStopping):
        pacing.wait(0)

    ctx.disposed = False
    lifespan = await _enter(ctx, monkeypatch)
    pacing.wait(0)
    pacing.raise_if_stopping()
    await lifespan.__aexit__(None, None, None)

    # A new context, as a new process builds, starts out running.
    assert not AppContext().stopping.is_set()


def test_a_stopped_background_thread_is_not_logged_as_failed(ctx, monkeypatch):
    errors = []
    monkeypatch.setattr(logger, "error", errors.append)
    ctx.stopping.set()
    ctx.background_workers.start(pacing.wait, args=(GAP,), name="polite").join(5)
    assert errors == []
    assert ctx.background_workers.snapshot() == ()
