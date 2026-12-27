#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A library import runs on the mass-add worker and survives a restart."""

import threading

import pytest
from sqlalchemy import select

from comicarr.app.acquisition import runs
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.activity.service import cancel_in_flight
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import acquisition_run_items, activity_events, metadata
from comicarr.app.series import add as series_add
from comicarr.app.series import add_workers, comic_add, comicsync, service


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    context = AppContext(data_dir=str(tmp_path))
    monkeypatch.setattr(runtime, "_runtime", context)
    monkeypatch.setattr(add_workers.time, "sleep", lambda _seconds: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    yield context
    if context.mass_add_pool is not None:
        context.mass_add_pool.join(timeout=10)
    shutdown_engine()


class _Adds:
    """Stands in for the provider add: what ran, and what each series answers."""

    def __init__(self):
        self.ran = []
        self.answers = {}

    def __call__(self, comicid, **_kwargs):
        self.ran.append(comicid)
        answer = self.answers.get(comicid, {"status": "complete"})
        if isinstance(answer, Exception):
            raise answer
        return answer() if callable(answer) else answer


@pytest.fixture
def adds(monkeypatch):
    fake = _Adds()
    monkeypatch.setattr(comic_add, "add_comic", fake)
    return fake


def _series(*ids):
    return [{"comicid": i, "comicname": "Series %s" % i, "seriesyear": "2004"} for i in ids]


def _record(*ids, run_id="run"):
    """Leave an import in the ledger the way a stopped process does: no worker."""
    ledger = RunLedger()
    ledger.create_run(run_id, command_kind="add", trigger="library_import")
    ledger.accept_series(run_id, _series(*ids))
    return ledger


def _states():
    rows = db.select_all(select(acquisition_run_items).order_by(acquisition_run_items.c.item_id))
    return [(row["entity_id"], row["state"]) for row in rows]


def _failures():
    rows = db.select_all(select(activity_events).where(activity_events.c.status == "failed"))
    return [(row["subject_id"], row["reason_detail"]) for row in rows]


def _drain(ctx):
    worker = ctx.mass_add_pool
    if worker is not None:
        worker.join(timeout=10)
        assert not worker.is_alive()


def test_confirm_answers_before_any_series_is_added(ctx, adds, monkeypatch):
    release = threading.Event()
    adds.answers["1"] = lambda: release.wait(10) and {"status": "complete"}
    monkeypatch.setattr(comicsync, "COMIC_SCAN_ID", "scan")
    monkeypatch.setattr(
        comicsync,
        "COMIC_SCAN_RESULTS",
        [{"matched": True, "match": {"comicid": i, "name": i, "year": "2004"}} for i in ("1", "2", "3")],
    )

    try:
        assert service.comic_scan_confirm(ctx, ["1", "2", "3"], "scan") == {"success": True, "queued": 3}
        assert "2" not in adds.ran
        assert service.comic_scan_confirm(ctx, ["1", "2", "3"], "scan")["stale"] is True
    finally:
        release.set()
    _drain(ctx)

    assert adds.ran == ["1", "2", "3"]
    assert {state for _id, state in _states()} == {"succeeded"}
    assert (
        RunLedger().get_run(db.select_one(select(acquisition_run_items))["run_id"])["completion_state"] == "completed"
    )


def test_every_failure_is_narrated_once_and_the_rest_continue(ctx, adds):
    def told(comicid):
        def answer():
            comic_add.emit_add_activity("failed", comicid, reason_detail="told")
            return {"status": "duplicate", "error": "told"}

        return answer

    def fetch_failed():
        db.upsert("comics", {"ComicName": "Fetch failed, try refreshing. (5)"}, {"ComicID": "5"})
        comic_add.emit_add_activity("failed", "5", reason_detail="told")
        return {"status": "incomplete"}

    adds.answers.update(
        {"1": RuntimeError("boom"), "2": {"status": "incomplete"}, "3": None, "4": told("4"), "5": fetch_failed}
    )

    series_add.queue_library_import(_series("1", "2", "3", "4", "5", "6"))
    _drain(ctx)

    unfinished = "The add did not finish. See the server log for details."
    assert _failures() == [("1", "boom"), ("2", unfinished), ("3", unfinished), ("4", "told"), ("5", "told")]
    assert _states() == [(i, "failed") for i in "12345"] + [("6", "succeeded")]


def test_restart_midway_finishes_the_import(ctx, adds):
    ledger = _record("1", "2", "3")
    ledger.record_outcome("run", "series", "1", "succeeded")
    ledger.claim_item("run", "series", "2")

    assert add_workers.resume_library_imports() == 2
    _drain(ctx)

    assert adds.ran == ["2", "3"]
    assert _states() == [("1", "succeeded"), ("2", "succeeded"), ("3", "succeeded")]
    assert add_workers.resume_library_imports() == 0


def test_a_series_that_keeps_stopping_the_process_is_dropped_out_loud(ctx, adds, monkeypatch):
    ledger = _record("1", "2")
    monkeypatch.setattr(add_workers, "queue_series_adds", lambda _series: None)
    for _restart in range(runs.MAX_RECOVERY_ATTEMPTS):
        ledger.claim_item("run", "series", "1")
        assert add_workers.resume_library_imports() == 2
    ledger.claim_item("run", "series", "1")

    assert add_workers.resume_library_imports() == 1

    assert _states() == [("1", "quarantined"), ("2", "accepted")]
    assert _failures() == [("1", "Comicarr stopped several times while adding this series.")]


def test_shutdown_stops_after_the_current_series_and_keeps_the_rest(ctx, adds):
    _record("1", "2", "3")
    adds.answers["1"] = lambda: ctx.add_list.put("exit") or {"status": "complete"}

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert adds.ran == ["1"]
    assert _states() == [("1", "succeeded"), ("2", "accepted"), ("3", "accepted")]


def test_a_single_add_does_not_wait_behind_an_import(ctx, adds):
    _record("1", "2", "3")
    adds.answers["1"] = lambda: ctx.add_list.put({"comicid": "single", "comicname": None}) or {"status": "complete"}

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert adds.ran == ["1", "single", "2", "3"]


def test_a_series_already_waiting_is_not_queued_twice(ctx, adds, monkeypatch):
    monkeypatch.setattr(add_workers, "queue_series_adds", lambda _series: None)

    series_add.queue_library_import(_series("1", "2"))
    series_add.queue_library_import(_series("2", "3"))
    series_add.queue_library_import(_series("3"))

    assert _states() == [("1", "accepted"), ("2", "accepted"), ("3", "accepted")]


def test_a_cancelled_series_is_skipped(ctx, adds):
    _record("1", "2")
    cancel_in_flight("run", item_id=RunLedger().get_item("run", "series", "1")["item_id"])

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert adds.ran == ["2"]


def test_an_import_that_cannot_be_recorded_queues_nothing(ctx, adds):
    with pytest.raises(ValueError):
        series_add.queue_library_import([*_series("1"), {"comicid": "2", "comicname": "x" * runs.MAX_PAYLOAD_BYTES}])

    assert _states() == []
    assert ctx.mass_add_pool is None


def test_a_ledger_that_cannot_be_read_does_not_stop_single_adds(ctx, adds, monkeypatch):
    def unreadable(*_args):
        raise RuntimeError("no database")

    monkeypatch.setattr(RunLedger, "next_accepted_item", unreadable)
    series_add.queue_series_adds([{"comicid": "single", "comicname": None}])
    _drain(ctx)

    assert adds.ran == ["single"]


def test_an_import_queued_while_the_worker_retires_still_runs(ctx, adds, monkeypatch):
    real = add_workers._next_library_import
    producer = threading.Thread(target=series_add.queue_library_import, args=(_series("1"),))

    def next_import():
        found = real()
        # Inside the retirement check: the producer must wait for its outcome.
        if producer.ident is None and add_workers._MASS_ADD_WORKER_LOCK._is_owned():
            producer.start()
            producer.join(timeout=0.2)
            assert producer.is_alive()
        return found

    monkeypatch.setattr(add_workers, "_next_library_import", next_import)
    series_add.queue_series_adds([{"comicid": "single", "comicname": None}])
    ctx_worker = ctx.mass_add_pool
    if ctx_worker is not None:
        ctx_worker.join(timeout=10)
    producer.join(timeout=10)
    _drain(ctx)

    assert adds.ran == ["single", "1"]
