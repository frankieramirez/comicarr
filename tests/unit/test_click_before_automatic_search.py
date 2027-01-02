#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An automatic search waits up to minutes between its requests. A search that a person starts meanwhile goes first."""

import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, pacing, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.search import engine, queue, service
from comicarr.app.search.commands import enqueue_search_command
from comicarr.app.search.queue import FairSearchQueue, GaveWay, giving_way, pause_before_request


@pytest.fixture
def work(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    work = FairSearchQueue()
    monkeypatch.setattr(ctx, "search_queue", work)
    monkeypatch.setattr(ctx, "search_lock", threading.Lock())
    monkeypatch.setattr(ctx, "pack_issueids_dont_queue", {})
    monkeypatch.setattr(ctx, "ddl_queued", [])
    monkeypatch.setattr(pacing, "wait", lambda _seconds: None)
    monkeypatch.setattr(service, "_record_search_worker_health", lambda *_args: None)
    yield work
    db.shutdown_engine()


class _OpenMaintenance:
    def lease(self, *_args, **_kwargs):
        return nullcontext("lease")

    def assert_lease_current(self, _lease):
        return True


def put(issue_id, trigger="wanted_scan"):
    enqueue_search_command({"issueid": issue_id, "comicid": "1"}, trigger=trigger)


def click(issue_id):
    put(issue_id, trigger="issue_wanted")


@pytest.fixture
def run(work, monkeypatch):
    """Run the worker until the queue is empty. ``during[(issue, turn)]`` happens in the pause of that search."""

    def run(during):
        log = []
        turns = {}

        def search(command):
            issue_id = command.issueid
            turns[issue_id] = turns.get(issue_id, 0) + 1
            log.append(issue_id)
            during.pop((issue_id, turns[issue_id]), lambda: None)()
            pause_before_request(0.01)
            log.append(issue_id + " done")
            if not work.qsize():
                work.put("exit")
            return {"status": False}

        monkeypatch.setattr(service, "_process_search_command", search)
        service.search_queue(work, ledger=RunLedger(), maintenance=_OpenMaintenance())
        return log

    return run


def outcomes():
    return {item["entity_id"]: item["state"] for item in RunLedger().list_recoverable_items("search")}


def test_a_click_goes_before_the_automatic_search_that_waits(work, run):
    put("auto")
    put("next")

    log = run({("auto", 1): lambda: click("clicked")})

    assert log == ["auto", "clicked", "clicked done", "auto", "auto done", "next", "next done"]
    assert outcomes() == {}


def test_an_automatic_search_is_interrupted_once_at_most(work, run):
    put("auto")

    log = run({("auto", turn): lambda turn=turn: click("click-%s" % turn) for turn in (1, 2)})

    assert log == ["auto", "click-1", "click-1 done", "auto", "auto done", "click-2", "click-2 done"]


@pytest.mark.parametrize("lane", ["new_issue", "routine", "recovery", "later"])
def test_a_search_that_gave_way_is_first_of_its_kind_again(lane):
    work = FairSearchQueue()
    for number in range(3):
        work.put({"issueid": number, "run_id": number, "queue_priority": lane})
    gave_way = work.get()
    work.task_done()
    work.put_back(gave_way)

    assert [work.get()["issueid"] for _ in range(3)] == [0, 1, 2]
    for _ in range(3):
        work.task_done()
    work.join()


def test_it_has_its_turn_between_many_clicks(work, run):
    """Three searches of a person, then one other. That one does not end at once for the next click."""
    for number in range(5):
        click("click-%s" % number)
    put("auto")

    log = [entry for entry in run({}) if entry.endswith("done")]

    assert log.index("auto done") == 3


@pytest.mark.parametrize(
    "more",
    [
        lambda: put("other"),
        lambda: put("other", trigger="search_all_missing"),
    ],
    ids=["another automatic search", "a whole series"],
)
def test_only_a_click_on_one_issue_interrupts(work, run, more):
    put("auto")

    assert run({("auto", 1): more})[:2] == ["auto", "auto done"]


def test_a_click_on_the_issue_that_is_searched_for_does_not_start_it_again(work, run):
    """The search would lose what it did so far, so the answer would come later than without the click."""
    put("auto")

    assert run({("auto", 1): lambda: click("auto")}) == ["auto", "auto done", "auto", "auto done"]


def test_a_search_of_a_person_is_not_interrupted(work, run):
    click("first")

    assert run({("first", 1): lambda: click("second")}) == ["first", "first done", "second", "second done"]


def test_the_real_search_frees_its_lock_and_keeps_no_history(work, monkeypatch):
    with db.get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID="1", ComicName="Glass Orchard", ComicYear="2020", Status="Active"))
        conn.execute(
            insert(issues).values(
                IssueID="11", ComicID="1", ComicName="Glass Orchard", Issue_Number="1", Status="Wanted"
            )
        )
    recorded = []
    monkeypatch.setattr(engine, "search_providers_available", lambda _config: True)
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(EXTRA_NEWZNABS=[], FAILED_DOWNLOAD_HANDLING=False))
    monkeypatch.setattr(engine, "searchforissue_checker", lambda *_args, **_kwargs: {"status": True})
    monkeypatch.setattr(engine, "_search_init", lambda *_args, **_kwargs: pause_before_request(1))
    monkeypatch.setattr("comicarr.app.search.search_history.record", lambda *args: recorded.append(args))

    with pytest.raises(GaveWay), giving_way(lambda: True):
        engine.searchforissue("11")

    assert not runtime.current().search_lock.locked()
    assert recorded == []
    assert queue._SOMEONE_WAITS.get() is None


def test_a_pause_lasts_as_long_as_before_when_nobody_waits(monkeypatch):
    waits = []
    monkeypatch.setattr(pacing, "wait", waits.append)

    pause_before_request(60)
    with giving_way(lambda: False):
        pause_before_request(2.5)

    assert waits == [60, 1, 1, 0.5]
