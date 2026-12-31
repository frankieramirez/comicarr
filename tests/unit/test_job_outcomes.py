#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""``jobhistory`` says how each run really ended, and a failed series update gets one early retry."""

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MAX_INSTANCES
from sqlalchemy import create_engine, select

from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, job_history, runtime
from comicarr.app.core.tables import jobhistory, metadata
from comicarr.app.metadata import cv
from comicarr.app.series import watchlist_refresh

NOW = 1790000000.0
HOUR = 3600


@pytest.fixture
def history(monkeypatch):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    clock = [NOW]
    planned = []
    job = SimpleNamespace(
        id="dbupdater",
        next_run_time=datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc),
        modify=lambda next_run_time: planned.append(next_run_time),
    )
    ctx = runtime.current()
    config = SimpleNamespace(DBUPDATE_INTERVAL=1440, BACKFILL_TIMESPAN=10, ANNUALS_ON=False)
    monkeypatch.setattr(ctx, "config", config)
    monkeypatch.setattr(ctx, "db_backfill", False)
    monkeypatch.setattr(ctx, "scheduler", MagicMock(get_job=lambda _id: job, get_jobs=lambda: []))
    monkeypatch.setattr(ctx, "updater_status", "Waiting")
    monkeypatch.setattr(ctx, "sched_dbupdate_last", None)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(common_dates, "utctimestamp", lambda: clock[0])
    monkeypatch.setattr(watchlist_refresh.time, "time", lambda: clock[0])

    def event(code, job_id, due, retval=None):
        due = datetime.datetime.fromtimestamp(due, datetime.timezone.utc)
        job_history.persist_scheduler_event(
            SimpleNamespace(code=code, job_id=job_id, scheduled_run_time=due, scheduled_run_times=[due], retval=retval)
        )

    def update(at, answer):
        """One scheduled run of the series update. Returns the minutes until the next, or None if it asked nothing."""
        clock[0] = at + 5
        asked = MagicMock(return_value=answer)
        monkeypatch.setattr(cv, "getComic", asked)
        planned.clear()
        started = datetime.datetime.now(datetime.timezone.utc)
        retval = watchlist_refresh.run_scheduled_refresh()
        event(EVENT_JOB_EXECUTED, "dbupdater", at, retval)
        if not asked.called:
            return None
        return round((planned[-1] - started).total_seconds() / 60)

    def row():
        with engine.connect() as conn:
            return dict(conn.execute(select(jobhistory)).mappings().one())

    def failing():
        """The rule of frontend/src/lib/healthRows.ts."""
        saved = row()
        failure = saved["last_failure_timestamp"]
        return saved["status"] == "error" or (failure is not None and failure > (saved["last_success_timestamp"] or 0))

    return SimpleNamespace(event=event, update=update, row=row, failing=failing, clock=clock)


NOTHING_NEW = {"count": 0, "totalcount": 0, "results": []}


def test_a_failed_series_update_is_stored_as_failed_with_its_reason(history):
    history.update(NOW, False)

    assert history.row()["status"] == "error"
    assert "ComicVine gave no usable answer" in history.row()["last_error"]
    assert history.row()["last_success_timestamp"] is None


def test_a_failed_series_update_is_tried_again_once_in_an_hour(history):
    day = 24 * HOUR
    assert history.update(NOW, NOTHING_NEW) == 1440
    assert history.update(NOW + day, False) == 60
    assert history.update(NOW + day + HOUR, False) == 1440, "the retry failed too"
    assert history.update(NOW + 2 * day + HOUR, False) == 1440, "a wrong key is not asked twice each day"
    assert history.update(NOW + 3 * day + HOUR, NOTHING_NEW) == 1440
    assert not history.failing()
    assert history.update(NOW + 4 * day + HOUR, False) == 60

    assert history.update(NOW + 5 * day, NOTHING_NEW) == 1440
    runtime.current().config.DBUPDATE_INTERVAL = 30
    assert history.update(NOW + 6 * day, False) == 30, "never later than the chosen interval"


def test_run_now_right_after_a_failed_series_update_asks_again(history):
    history.update(NOW, False)
    assert history.update(NOW + 60, NOTHING_NEW) is not None
    assert not history.failing()

    assert history.update(NOW + 120, NOTHING_NEW) is None, "a good run is not repeated within 15 minutes"


@pytest.mark.parametrize("reports_itself", [True, False])
def test_a_second_run_due_during_a_good_run_is_no_failure(history, reports_itself):
    history.event(EVENT_JOB_EXECUTED, "search", NOW - HOUR)
    if reports_itself:
        job_history.job_management("Auto-Search", "Running", current_run=NOW)
    history.clock[0] = NOW + 300

    history.event(EVENT_JOB_MAX_INSTANCES, "search", NOW + 300)
    assert not history.failing()
    if reports_itself:
        assert history.row()["status"] == "Running"

    history.clock[0] = NOW + 600
    history.event(EVENT_JOB_EXECUTED, "search", NOW)
    assert not history.failing()
    assert (history.row()["status"], history.row()["last_error"]) == ("accepted", None)


def test_a_run_that_hangs_is_told_until_it_ends_well(history):
    job_history.job_management("Auto-Search", "Running", current_run=NOW)
    history.event(EVENT_JOB_MAX_INSTANCES, "search", NOW + 24 * HOUR)
    assert history.failing()
    assert "max-instance" in history.row()["last_error"]

    history.clock[0] = NOW + 25 * HOUR
    history.event(EVENT_JOB_EXECUTED, "search", NOW)
    assert not history.failing()
