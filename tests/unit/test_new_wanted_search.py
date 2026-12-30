#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The search for new issues between two daily runs of Auto-Search."""

import datetime
import types

import pytest
from sqlalchemy import insert, select, update

from comicarr.app.acquisition.maintenance import set_reconciliation_state
from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import lifecycle, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import acquisition_run_items, acquisition_runs, comics, issues, metadata
from comicarr.app.search import new_wanted
from comicarr.app.search.queue import FairSearchQueue

UTC = datetime.timezone.utc


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    set_reconciliation_state("ready", "test", get_engine())
    search_job = types.SimpleNamespace(next_run_time=datetime.datetime.now(UTC))
    monkeypatch.setattr(ctx, "scheduler", types.SimpleNamespace(get_job={"search": search_job}.get, search=search_job))
    monkeypatch.setattr(ctx, "config", types.SimpleNamespace(ENABLE_RSS=False))
    monkeypatch.setattr(ctx, "acquisition_workers_blocked", False)
    monkeypatch.setattr(ctx, "search_queue", FairSearchQueue())
    monkeypatch.setattr("comicarr.app.search.engine.search_providers_available", lambda config: True)
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID="1", ComicName="Saga", ComicYear="2026", Status="Active"))
        conn.execute(insert(comics).values(ComicID="2", ComicName="Quiet", ComicYear="2026", Status="Paused"))
    yield ctx
    shutdown_engine()


def _day(ago):
    return (datetime.date.today() - datetime.timedelta(days=ago)).isoformat()


def _issue(issue_id, ago=0, status="Wanted", comic_id="1", **values):
    row = {"IssueID": issue_id, "ComicID": comic_id, "ComicName": "Saga", "Issue_Number": issue_id, "Status": status}
    with get_engine().begin() as conn:
        conn.execute(insert(issues).values(**row, **{"ReleaseDate": _day(ago), "DateAdded": _day(0), **values}))


def _queued(ctx):
    """The issues in the search queue, which this empties."""
    found = []
    while ctx.search_queue.qsize():
        found.append(ctx.search_queue.get()["issueid"])
    return found


def _searched(hours_ago, outcome=ItemOutcome.NO_MATCH):
    """Finish every open search as of some hours ago."""
    at = (datetime.datetime.now(UTC) - datetime.timedelta(hours=hours_ago)).isoformat()
    with get_engine().begin() as conn:
        conn.execute(update(acquisition_run_items).values(state=outcome.value, updated_at=at))


def test_a_new_wanted_issue_is_searched_once(ctx):
    _issue("10")
    _issue("11", ago=13)

    assert new_wanted.run() == 2
    assert sorted(_queued(ctx)) == ["10", "11"]
    _searched(0)
    assert new_wanted.run() == 0


def test_a_search_that_still_waits_is_not_queued_again(ctx):
    _issue("10")
    new_wanted.run()
    with get_engine().begin() as conn:
        conn.execute(update(acquisition_run_items).values(updated_at="2026-01-01T00:00:00+00:00"))

    assert new_wanted.run() == 0
    assert _queued(ctx) == ["10"]


@pytest.mark.parametrize(
    ("ago", "hours", "again"), [(0, 9, True), (1, 9, True), (0, 7, False), (2, 9, False), (13, 200, False)]
)
def test_only_the_newest_issues_are_searched_again(ctx, ago, hours, again):
    _issue("10", ago=ago)
    new_wanted.run()
    _queued(ctx)
    _searched(hours)

    assert new_wanted.run() == int(again)


def test_a_search_by_auto_search_or_a_person_counts(ctx):
    _issue("10")
    ledger = RunLedger()
    ledger.create_run("daily", command_kind="search", trigger="wanted_scan")
    ledger.accept_item("daily", entity_type="issue", entity_id="10")
    _searched(1)

    assert new_wanted.run() == 0


def test_other_issues_are_left_alone(ctx):
    _issue("future", ago=-1)
    _issue("old", ago=20)
    _issue("undated", ReleaseDate=None)
    _issue("skipped", status="Skipped")
    _issue("snatched", status="Snatched")
    _issue("downloaded", status="Downloaded")
    _issue("intent", AcquisitionIntent="skipped")
    _issue("paused series", comic_id="2")
    _issue("no series", comic_id="3")

    assert new_wanted.run() == 0


def test_a_shorter_tier_cutoff_holds_here_too(ctx):
    ctx.config.SEARCH_TIER_CUTOFF = 3
    _issue("10", ago=5)

    assert new_wanted.run() == 0


@pytest.mark.parametrize("off", ["auto_search", "maintenance", "rss", "providers"])
def test_nothing_is_queued_while_searching_is_off(ctx, monkeypatch, off):
    _issue("10")
    if off == "auto_search":
        ctx.scheduler.search.next_run_time = None
    elif off == "maintenance":
        ctx.acquisition_workers_blocked = True
    elif off == "rss":
        ctx.config.ENABLE_RSS = True
    else:
        monkeypatch.setattr("comicarr.app.search.engine.search_providers_available", lambda config: False)

    assert new_wanted.run() == 0
    with get_engine().connect() as conn:
        assert conn.execute(select(acquisition_runs)).first() is None


def test_a_first_import_queues_the_newest_issues_only(ctx):
    """300 series of 40 issues, all Wanted, one issue a week."""
    with get_engine().begin() as conn:
        for series in range(300):
            comic_id = "c%d" % series
            conn.execute(insert(comics).values(ComicID=comic_id, ComicName="Series %d" % series, Status="Active"))
            conn.execute(
                insert(issues),
                [
                    {
                        "IssueID": "%s-%d" % (comic_id, week),
                        "ComicID": comic_id,
                        "ComicName": "Series %d" % series,
                        "Issue_Number": str(week),
                        "Status": "Wanted",
                        "ReleaseDate": _day(week * 7),
                        "DateAdded": _day(0),
                    }
                    for week in range(40)
                ],
            )

    assert new_wanted.run() == new_wanted.MOST_ISSUES
    assert {issue_id.rpartition("-")[2] for issue_id in _queued(ctx)} == {"0"}
    _searched(0)
    assert new_wanted.run() == 0


def test_the_job_is_scheduled(monkeypatch):
    added = {}
    scheduler = types.SimpleNamespace(add_job=lambda **kwargs: added.update(kwargs))
    monkeypatch.setattr(runtime.current(), "scheduler", scheduler)

    lifecycle._add_new_wanted_search()

    assert (added["func"], added["id"], added["max_instances"]) == (new_wanted.run, "new_wanted", 1)


def test_a_new_issue_goes_before_a_waiting_backlog(ctx):
    for n in range(3):
        ctx.search_queue.put({"issueid": "old%s" % n, "queue_priority": "routine", "run_id": "scan"})
    _issue("10")

    assert new_wanted.run() == 1
    assert _queued(ctx) == ["10", "old0", "old1", "old2"]
