#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A stop does not sit out the search worker's waits, and cuts no other work short.

Every test stops the app through the real lifespan shutdown, with a drain limit
that is far longer than the test may take.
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
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, pacing, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import comics, issue_search_history, metadata, provider_searches
from comicarr.app.downloads import getcomics
from comicarr.app.downloads import service as downloads
from comicarr.app.search import service as search_service
from comicarr.app.search.commands import enqueue_search_command, replay_search_obligations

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
