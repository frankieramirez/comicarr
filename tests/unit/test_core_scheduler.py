#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The process scheduler is built with the bootstrap runtime context."""

import datetime
import threading
import time
from types import SimpleNamespace

import pytest
from apscheduler.events import (
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MISSED,
    EVENT_JOB_SUBMITTED,
    JobExecutionEvent,
    JobSubmissionEvent,
)
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from comicarr.app.core import job_history, runtime
from comicarr.app.core import scheduler as scheduler_module
from comicarr.app.core.scheduler import build_scheduler


def test_build_scheduler_can_run_more_than_once():
    """APScheduler consumes the executor settings; a second build must still work."""
    first = build_scheduler()
    second = build_scheduler()

    assert first is not second
    assert isinstance(second, BackgroundScheduler)
    assert not second.running


def test_the_bootstrap_context_owns_a_real_unstarted_scheduler():
    bootstrap = runtime.new_bootstrap()

    assert isinstance(bootstrap.scheduler, BackgroundScheduler)
    assert not bootstrap.scheduler.running
    assert runtime.new_bootstrap().scheduler is not bootstrap.scheduler


def test_a_daily_job_runs_once_when_the_computer_wakes_up(monkeypatch):
    """Asleep for three days and the hour the job was due: one run, recorded at the time it ran."""
    runs, recorded, finished = [], [], threading.Event()
    monkeypatch.setattr(job_history.db, "upsert", lambda table, values, key: recorded.append(values))
    scheduler = build_scheduler()
    # Listeners run in the order they were added, so the outcome is recorded by now.
    scheduler.add_listener(lambda _event: finished.set(), EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)
    due = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3, hours=5)
    scheduler.add_job(
        lambda: runs.append(time.time()), IntervalTrigger(days=1, timezone="UTC"), id="search", next_run_time=due
    )
    scheduler.start()
    try:
        assert finished.wait(5)
        next_run = scheduler.get_job("search").next_run_time
    finally:
        scheduler.shutdown(wait=True)

    assert len(runs) == 1
    assert [values["status"] for values in recorded] == ["accepted"]
    assert recorded[0]["prev_run_timestamp"] == pytest.approx(runs[0], abs=2)
    assert recorded[0]["last_success_timestamp"] == recorded[0]["prev_run_timestamp"]
    assert next_run == due + datetime.timedelta(days=4)


def test_a_long_run_is_recorded_at_its_start(monkeypatch):
    """What a job found is counted from there, so its end would hide it on Health. Both runs end now."""
    recorded = []
    monkeypatch.setattr(job_history.db, "upsert", lambda table, values, key: recorded.append(values))
    scheduler = build_scheduler()
    started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
    asleep, busy = started - datetime.timedelta(hours=8), started - datetime.timedelta(minutes=2)

    for due in (asleep, busy):
        with monkeypatch.context() as patch:
            clock = SimpleNamespace(datetime=SimpleNamespace(now=lambda tz: started), timezone=datetime.timezone)
            patch.setattr(scheduler_module, "datetime", clock)
            scheduler._dispatch_event(JobSubmissionEvent(EVENT_JOB_SUBMITTED, "search", "default", [due]))
        scheduler._dispatch_event(JobExecutionEvent(EVENT_JOB_EXECUTED, "search", "default", due))

    # A run that was only a little late keeps the time it was due.
    assert [values["prev_run_timestamp"] for values in recorded] == [started.timestamp(), busy.timestamp()]
