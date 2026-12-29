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
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from comicarr.app.acquisition import runs
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.activity.service import cancel_in_flight
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import acquisition_run_items, acquisition_runs, activity_events, comics, issues, metadata
from comicarr.app.manga import add as manga_add
from comicarr.app.series import add as series_add
from comicarr.app.series import add_workers, comic_add, comicsync, location, service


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
    runtime.current().library_import_open = True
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
        return {"status": "incomplete", "reported": True}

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


def test_a_single_add_never_reads_the_ledger(ctx, adds, monkeypatch):
    monkeypatch.setattr(RunLedger, "next_accepted_item", lambda *_args: pytest.fail("read the ledger"))
    series_add.queue_series_adds([{"comicid": "single", "comicname": None}])
    _drain(ctx)

    assert adds.ran == ["single"]


@pytest.mark.parametrize("broken", ["next_accepted_item", "claim_item", "record_outcome"])
def test_an_import_carries_on_by_itself_after_a_database_outage(ctx, adds, monkeypatch, broken):
    real = getattr(RunLedger, broken)
    outage = iter([True, True])

    def unreachable(*args, **kwargs):
        if next(outage, False):
            raise RuntimeError("database is gone")
        return real(*args, **kwargs)

    monkeypatch.setattr(RunLedger, broken, unreachable)
    series_add.queue_library_import(_series("1", "2", "3"))
    _drain(ctx)

    assert set(adds.ran) == {"1", "2", "3"}
    assert _states() == [("1", "succeeded"), ("2", "succeeded"), ("3", "succeeded")]


def test_a_worker_waiting_for_the_database_still_adds_and_stops(ctx, adds, monkeypatch):
    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            ctx.add_list.put({"comicid": "single", "comicname": None})
            ctx.add_list.put({"comicid": "another", "comicname": None})
            ctx.add_list.put("exit")

    def unreachable(*_args):
        raise RuntimeError("database is gone")

    _record("1")
    monkeypatch.setattr(add_workers.time, "sleep", nap)
    monkeypatch.setattr(RunLedger, "next_accepted_item", unreachable)

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert adds.ran == ["single", "another"]
    assert len(naps) == 3, "two waits for the database, one between the two adds, none before the exit"
    assert _states() == [("1", "accepted")]


def test_an_add_whose_outcome_can_never_be_recorded_is_not_repeated_forever(ctx, adds, monkeypatch):
    real = RunLedger.record_outcome

    def refuses_success(self, run_id, entity_type, entity_id, outcome, reason=None):
        if entity_id == "1" and outcome == "succeeded":
            raise RuntimeError("refused")
        return real(self, run_id, entity_type, entity_id, outcome, reason=reason)

    monkeypatch.setattr(RunLedger, "record_outcome", refuses_success)
    series_add.queue_library_import(_series("1", "2"))
    _drain(ctx)

    assert adds.ran == ["1", "2"] + ["1"] * runs.MAX_RECOVERY_ATTEMPTS
    assert _states() == [("1", "quarantined"), ("2", "succeeded")]


def test_status_counts_each_series_once_and_names_the_failures(ctx, adds):
    def fetch_failed():
        db.upsert("comics", {"ComicName": "Fetch failed, try refreshing. (2)"}, {"ComicID": "2"})
        return {"status": "incomplete", "reported": True}

    adds.answers.update({"1": RuntimeError("boom"), "2": fetch_failed, "3": None})
    series_add.queue_library_import(_series("1", "2", "3", "4"))
    _drain(ctx)

    assert add_workers.library_import_status() == {
        "waiting": 0,
        "added": 1,
        "stopped": 0,
        "failed": 3,
        "failures": [
            {"comicid": "1", "name": "Series 1", "reason": "boom"},
            {"comicid": "2", "name": "Series 2", "reason": "metadata_fetch_failed"},
            {"comicid": "3", "name": "Series 3", "reason": "add_unfinished"},
        ],
    }

    adds.answers.clear()
    assert add_workers.retry_library_import() == {"queued": 3}
    _drain(ctx)

    status = add_workers.library_import_status()
    assert (status["added"], status["failed"], status["failures"]) == (4, 0, [])
    assert add_workers.retry_library_import() == {"queued": 0}
    assert adds.ran == ["1", "2", "3", "4", "1", "2", "3"]


def test_status_forgets_an_import_after_a_day_but_not_an_open_one(ctx, adds):
    done = _record("1", run_id="old")
    done.record_outcome("old", "series", "1", "failed", reason="boom")
    _record("2", run_id="open")
    long_ago = "2020-01-01T00:00:00+00:00"
    with get_engine().begin() as conn:
        conn.execute(update(acquisition_runs).values(created_at=long_ago))
        conn.execute(update(acquisition_runs).where(acquisition_runs.c.run_id == "old").values(completed_at=long_ago))

    status = add_workers.library_import_status()

    assert (status["waiting"], status["failed"]) == (1, 0)


def test_stop_drops_the_waiting_series_and_lets_the_current_one_finish(ctx, adds):
    ledger = _record("1", "2", "3")
    adds.answers["1"] = lambda: add_workers.stop_library_import() and {"status": "complete"}

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert adds.ran == ["1"]
    assert _states() == [("1", "succeeded"), ("2", "cancelled"), ("3", "cancelled")]
    assert ledger.get_run("run")["completed_at"]
    assert add_workers.library_import_status()["stopped"] == 2
    assert add_workers.stop_library_import() == {"stopped": 0}


def test_stopping_the_series_being_added_does_not_hold_up_the_rest(ctx, adds, monkeypatch):
    ledger = _record("1", "2")
    monkeypatch.setattr(add_workers.time, "sleep", lambda _seconds: pytest.fail("waited"))
    item_id = ledger.get_item("run", "series", "1")["item_id"]
    adds.answers["1"] = lambda: cancel_in_flight("run", item_id=item_id) and {"status": "complete"}

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert _states() == [("1", "cancelled"), ("2", "succeeded")]
    assert db.select_all(select(activity_events)) == []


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


def _import_one(ctx, folder, comicid="1"):
    ledger = RunLedger()
    ledger.create_run("run", command_kind="add", trigger="library_import")
    ledger.accept_series("run", [{**_series(comicid)[0], "folder": str(folder)}])
    ctx.library_import_open = True
    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)


@pytest.fixture
def library(ctx, tmp_path):
    root = tmp_path / "comics"
    root.mkdir()
    ctx.config = SimpleNamespace(
        DESTINATION_DIR=str(root),
        MANGA_DIR=None,
        MANGA_DESTINATION_DIR=None,
        MULTIPLE_DEST_DIRS=None,
        FOLDER_FORMAT="$Series ($Year)",
        AUTOWANT_UPCOMING=False,
        AUTOWANT_ALL=False,
        CV_ONLY=False,
        COMIC_COVER_LOCAL=True,
    )
    return root


def test_an_import_keeps_the_folder_the_scan_found(ctx, library, monkeypatch):
    folder = library / "Amber Beacon"
    folder.mkdir()
    given = []
    monkeypatch.setattr(
        comic_add, "add_comic", lambda _id, location=None, **_kw: given.append(location) or {"status": "complete"}
    )

    _import_one(ctx, folder)

    assert given == [str(folder)]


@pytest.mark.parametrize("folder", ["../elsewhere", "Taken/Specials", "Gone", "."])
def test_a_folder_the_series_cannot_have_leaves_the_choice_to_the_add(ctx, library, monkeypatch, folder):
    for name in ("../elsewhere", "Taken/Specials"):
        (library / name).mkdir(parents=True)
    db.upsert("comics", {"ComicName": "Taken", "ComicLocation": str(library / "Taken")}, {"ComicID": "9"})
    given = []
    monkeypatch.setattr(
        comic_add, "add_comic", lambda _id, location=None, **_kw: given.append(location) or {"status": "complete"}
    )

    _import_one(ctx, library / folder)

    assert given == [None]


@pytest.mark.parametrize("name, custom", [("Amber Beacon (2001)", 0), ("Amber Beacon", 1)])
def test_only_an_unusual_folder_is_shown_as_custom(ctx, library, monkeypatch, name, custom):
    folder = library / name
    folder.mkdir()

    def add(comicid, location=None, **_kw):
        values = {"ComicName": "Amber Beacon", "ComicYear": "2001", "ComicLocation": location, "dirlocked": 1}
        db.upsert("comics", values, {"ComicID": comicid})
        return {"status": "complete"}

    monkeypatch.setattr(comic_add, "add_comic", add)
    monkeypatch.setattr(
        location,
        "default_series_location",
        lambda row: str(library / ("%s (%s)" % (row["ComicName"], row["ComicYear"]))),
    )

    _import_one(ctx, folder)

    row = db.select_one(select(comics).where(comics.c.ComicID == "1"))
    assert (row["dirlocked"], row["ComicLocation"]) == (custom, str(folder))


def test_the_files_of_an_imported_manga_are_linked(ctx, library, monkeypatch):
    folder = library / "Paper Lantern"
    folder.mkdir()
    (folder / "Paper Lantern c002.cbz").write_bytes(b"x")

    def add(comicid, location=None, **_kw):
        db.upsert(
            "comics",
            {"ComicName": "Paper Lantern", "ContentType": "manga", "ComicLocation": location},
            {"ComicID": comicid},
        )
        for number in ("1", "2"):
            db.upsert(
                "issues",
                {"ComicID": comicid, "Issue_Number": number, "ChapterNumber": number, "Status": "Wanted"},
                {"IssueID": "c" + number},
            )
        return {"status": "complete", "comicid": comicid}

    monkeypatch.setattr(manga_add, "add_mangadex", add)

    _import_one(ctx, folder, "md-1")

    rows = db.select_all(select(issues).order_by(issues.c.IssueID))
    assert [(row["Status"], row["Location"]) for row in rows] == [
        ("Wanted", None),
        ("Downloaded", "Paper Lantern c002.cbz"),
    ]


class _Clock:
    """time.monotonic() that only moves when the worker sleeps."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(add_workers, "time", self)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _refused_add(ctx, comicid):
    """What add_comic does when ComicVine refuses a request for its limit."""

    def add(limit_since):
        ctx.cv_limit_reached_at = add_workers.time.monotonic()
        return comic_add._abandon_add(comicid, None, limit_since)

    return add


def test_an_import_waits_for_comicvines_hourly_limit(ctx, monkeypatch):
    clock = _Clock(monkeypatch)
    refused_until = clock.now + 1500
    ran = []

    def add(comicid, limit_since=None, **_kw):
        ran.append((comicid, clock.now - 1000))
        if comicid == "2" and clock.now < refused_until:
            if len(ran) == 2:
                ctx.add_list.put({"comicid": "single", "comicname": None})
            return _refused_add(ctx, comicid)(limit_since)
        return {"status": "complete"}

    monkeypatch.setattr(comic_add, "add_comic", add)
    _record("1", "2", "3")

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert _states() == [("1", "succeeded"), ("2", "succeeded"), ("3", "succeeded")]
    assert _failures() == []
    assert [comicid for comicid, _at in ran] == ["1", "2", "single", "2", "2", "2", "3"]
    # The single add did not wait for the limit, and the import asked every ten minutes.
    assert ran[2][1] < 60
    assert [round((b[1] - a[1]) / 600) for a, b in zip(ran[3:5], ran[4:6], strict=True)] == [1, 1]


def test_an_import_does_not_wait_forever(ctx, monkeypatch):
    _Clock(monkeypatch)
    tries = []

    def add(comicid, limit_since=None, **_kw):
        tries.append(comicid)
        if comicid == "1":
            return _refused_add(ctx, comicid)(limit_since)
        return {"status": "complete"}

    monkeypatch.setattr(comic_add, "add_comic", add)
    _record("1", "2")

    add_workers.run_mass_add_queue(ctx.add_list, ctx.issue_watch_list)

    assert tries == ["1"] * 7 + ["2"]
    assert _states() == [("1", "failed"), ("2", "succeeded")]
    assert _failures() == [("1", "Metadata provider fetch failed")]
