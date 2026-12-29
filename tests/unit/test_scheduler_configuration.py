#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import ast
import datetime
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MAX_INSTANCES,
    EVENT_JOB_MISSED,
)
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

import comicarr
from comicarr.app.common import dates as common_dates
from comicarr.app.common.dates import normalize_utc_datetime, utc_date_to_local
from comicarr.app.core import db, job_history, lifecycle, runtime
from comicarr.app.core.jobs import JOBS
from comicarr.app.core.scheduler import build_scheduler
from comicarr.app.core.tables import jobhistory, metadata
from comicarr.app.search import service as search_service
from comicarr.app.system import service as system_service

_LIFECYCLE_PATH = Path(__file__).resolve().parents[2] / "comicarr" / "app" / "core" / "lifecycle.py"
_RECURRING_JOB_IDS = {
    "dbupdater",
    "search",
    "weekly",
    "rss",
    "version",
    "monitor",
    "importinbox",
    "ddl_health",
    "ledger_retention",
    "activity_retention",
    "interactive_search_retention",
    "manga_sync",
}


class _FakeScheduler:
    def __init__(self):
        self.calls = []

    def add_job(self, **kwargs):
        self.calls.append(kwargs)
        return kwargs


def test_add_recurring_job_sets_single_instance_options(monkeypatch):
    scheduler = _FakeScheduler()
    job_func = object()
    trigger = object()
    monkeypatch.setattr(runtime.current(), "scheduler", scheduler)

    result = lifecycle._add_recurring_job(func=job_func, id="weekly", trigger=trigger)

    assert result is scheduler.calls[0]
    assert scheduler.calls[0]["func"] is job_func
    assert scheduler.calls[0]["id"] == "weekly"
    assert scheduler.calls[0]["name"] == "Weekly Pullist"
    assert scheduler.calls[0]["trigger"] is trigger
    assert scheduler.calls[0]["max_instances"] == 1
    assert scheduler.calls[0]["coalesce"] is True


def test_listed_recurring_jobs_use_recurring_helper():
    tree = ast.parse(_LIFECYCLE_PATH.read_text(encoding="utf-8"))
    helper_job_ids = set()
    direct_interval_job_ids = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "_add_recurring_job":
            continue

        for keyword in node.keywords:
            if keyword.arg == "id" and isinstance(keyword.value, ast.Constant):
                helper_job_ids.add(keyword.value.value)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute) or node.func.attr != "add_job":
            continue
        receiver = node.func.value
        # The scheduler is reached as runtime.current().scheduler or a local `scheduler`.
        if not (
            (isinstance(receiver, ast.Attribute) and receiver.attr == "scheduler")
            or (isinstance(receiver, ast.Name) and receiver.id == "scheduler")
        ):
            continue

        has_interval_trigger = False
        job_id = "<unknown>"
        for keyword in node.keywords:
            if keyword.arg == "trigger" and isinstance(keyword.value, ast.Call):
                if isinstance(keyword.value.func, ast.Name) and keyword.value.func.id == "IntervalTrigger":
                    has_interval_trigger = True
            if keyword.arg == "id" and isinstance(keyword.value, ast.Constant):
                job_id = keyword.value.value

        if has_interval_trigger:
            direct_interval_job_ids.append(job_id)

    missing_job_ids = _RECURRING_JOB_IDS - helper_job_ids

    assert not missing_job_ids
    assert not direct_interval_job_ids


def test_datetime_normalization_accepts_aware_and_legacy_naive_values():
    utc = datetime.timezone.utc
    eastern = datetime.timezone(datetime.timedelta(hours=-4))

    assert normalize_utc_datetime(datetime.datetime(2026, 7, 10, 20, tzinfo=utc)) == datetime.datetime(
        2026, 7, 10, 20, tzinfo=utc
    )
    assert normalize_utc_datetime(datetime.datetime(2026, 7, 10, 16, tzinfo=eastern)) == datetime.datetime(
        2026, 7, 10, 20, tzinfo=utc
    )
    assert normalize_utc_datetime(datetime.datetime(2026, 7, 10, 20)) == datetime.datetime(2026, 7, 10, 20, tzinfo=utc)
    assert utc_date_to_local(datetime.datetime(2026, 7, 10, 20, tzinfo=utc)).tzinfo is not None


def test_scheduler_events_persist_distinct_terminal_dispatch_states(monkeypatch):
    upsert = MagicMock()
    monkeypatch.setattr(system_service.db, "upsert", upsert)
    scheduled = datetime.datetime(2026, 7, 10, 20, tzinfo=datetime.timezone.utc)

    cases = [
        (EVENT_JOB_EXECUTED, {}, "accepted"),
        (EVENT_JOB_ERROR, {"exception": RuntimeError("token=secret upstream failed")}, "error"),
        (EVENT_JOB_MISSED, {}, "missed"),
        (EVENT_JOB_MAX_INSTANCES, {"scheduled_run_times": [scheduled]}, "max_instances"),
    ]
    for code, extra, expected in cases:
        event = SimpleNamespace(code=code, job_id="search", scheduled_run_time=scheduled, **extra)
        job_history.persist_scheduler_event(event)
        assert upsert.call_args.args[0] == "jobhistory"
        assert upsert.call_args.args[2] == {"JobName": "Auto-Search"}
        assert upsert.call_args.args[1]["status"] == expected

    error_values = upsert.call_args_list[1].args[1]
    assert error_values["last_error"] == "token=[redacted] upstream failed"
    assert "secret" not in str(upsert.call_args_list)


@pytest.mark.parametrize(
    "error, status, last_error", [(None, "accepted", None), (RuntimeError("feed is down"), "error", "feed is down")]
)
def test_a_job_run_by_the_real_scheduler_leaves_a_history_row(tmp_path, monkeypatch, error, status, last_error):
    """APScheduler swallows a listener's exception, so only the missing row shows that one failed."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    scheduler = build_scheduler()
    finished = threading.Event()
    # Listeners run in the order they were added, so the history row is due by now.
    scheduler.add_listener(lambda _event: finished.set(), EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    scheduler.add_job(MagicMock(side_effect=error), id="search", name=JOBS["search"].name)
    try:
        scheduler.start()
        assert finished.wait(10)
        with db.get_engine().connect() as conn:
            rows = conn.execute(select(jobhistory.c.JobName, jobhistory.c.status, jobhistory.c.last_error)).all()
    finally:
        scheduler.shutdown()
        db.shutdown_engine()

    assert [tuple(row) for row in rows] == [("Auto-Search", status, last_error)]


def test_scheduled_search_failure_is_supervised_and_propagated(monkeypatch):
    job_management = MagicMock()
    monkeypatch.setattr(job_history, "job_management", job_management)
    monkeypatch.setattr(common_dates, "utctimestamp", lambda: 123.0)
    failure = RuntimeError("provider down")
    monkeypatch.setattr(comicarr.app.search.engine, "searchforissue", MagicMock(side_effect=failure))

    with pytest.raises(RuntimeError, match="provider down"):
        search_service.run_scheduled_search()

    assert runtime.current().search_status == "Error"
    assert job_management.call_args_list[-1].kwargs == {
        "job": "Auto-Search",
        "last_run_completed": 123.0,
        "status": "Error",
        "failure": True,
        "failure_message": failure,
    }


def test_a_finished_search_reschedules_the_search_not_the_retention_sweep(monkeypatch):
    """ "Interactive Search Retention" also contains "search", and used to be picked when it was due first."""
    scheduler = BackgroundScheduler(timezone="UTC")
    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=1)
    for job_id, due in (("interactive_search_retention", soon), ("search", soon + datetime.timedelta(days=1))):
        scheduler.add_job(
            lambda: None, id=job_id, name=JOBS[job_id].name, trigger=IntervalTrigger(days=1), next_run_time=due
        )
    # Jobs of a stopped scheduler are listed as added, so the sweep comes first here too.
    monkeypatch.setattr(runtime.current(), "scheduler", scheduler)
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(SEARCH_INTERVAL=1440))
    monkeypatch.setattr(runtime.current(), "search_status", "Waiting")
    monkeypatch.setattr(job_history.db, "upsert", MagicMock())

    finished = common_dates.utctimestamp()
    job_history.job_management(job="Auto-Search", last_run_completed=finished, status="Waiting", failure=True)

    assert scheduler.get_job("interactive_search_retention").next_run_time == soon
    assert scheduler.get_job("search").next_run_time.timestamp() == pytest.approx(finished + 600, abs=5)


def test_a_status_change_alone_writes_only_the_status(monkeypatch):
    """The folder monitor does this when post-processing is busy."""
    monkeypatch.setattr(runtime.current(), "scheduler", BackgroundScheduler(timezone="UTC"))
    upsert = MagicMock()
    monkeypatch.setattr(job_history.db, "upsert", upsert)

    job_history.job_management(job="Folder Monitor", status="Waiting")

    upsert.assert_called_once_with("jobhistory", {"status": "Waiting"}, {"JobName": "Folder Monitor"})


@pytest.mark.parametrize(
    "module",
    ["core.scheduler", "core.job_history", "core.lifecycle", "common.configured", "common.user_agent"],
)
def test_shared_code_does_not_load_the_system_service(module):
    """Core and common sit below the domains; importing the service from them is how the old import cycle began."""
    code = "import sys, comicarr.app.%s; sys.exit('comicarr.app.system.service' in sys.modules)" % module
    assert subprocess.run([sys.executable, "-c", code], cwd=_LIFECYCLE_PATH.parents[3]).returncode == 0


@pytest.mark.parametrize(
    ("minutes_ago", "wait_minutes"),
    [(None, 0), (600, 0), (15, 0), (5, 10), (0, 15), (-600, 15)],
    ids=["never", "long ago", "at the limit", "recent", "just now", "clock moved back"],
)
def test_the_release_check_runs_at_start_but_not_twice_in_15_minutes(monkeypatch, minutes_ago, wait_minutes):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CHECK_GITHUB=True))
    job = MagicMock()
    last_run = None if minutes_ago is None else common_dates.utctimestamp() - minutes_ago * 60

    lifecycle._arm_release_check(job, last_run)

    due = job.modify.call_args.kwargs["next_run_time"]
    assert (due - datetime.datetime.utcnow()).total_seconds() == pytest.approx(wait_minutes * 60, abs=5)


def test_the_release_check_stays_paused_while_it_is_off(monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CHECK_GITHUB=False))
    job = MagicMock()

    lifecycle._arm_release_check(job, None)

    assert job.mock_calls == []


@pytest.mark.parametrize(
    ("hours_ago", "wait_minutes"),
    [(None, 10), (48, 10), (24, 10), (23, 60), (1, 23 * 60), (-48, 24 * 60)],
    ids=["never", "long ago", "a day ago", "nearly a day ago", "recent", "clock moved back"],
)
def test_the_ledger_sweep_runs_soon_after_a_start_but_once_a_day(monkeypatch, hours_ago, wait_minutes):
    last_success = None if hours_ago is None else common_dates.utctimestamp() - hours_ago * 3600
    rows = {} if hours_ago is None else {"Ledger Retention": {"last_success_timestamp": last_success}}
    monkeypatch.setattr(job_history, "read_many", lambda names: {name: rows[name] for name in names if name in rows})
    job = MagicMock()
    job.name = "Ledger Retention"

    lifecycle._arm_ledger_sweep(job)

    due = job.modify.call_args.kwargs["next_run_time"]
    assert (due - datetime.datetime.utcnow()).total_seconds() == pytest.approx(wait_minutes * 60, abs=5)


def test_only_a_start_that_is_not_blocked_arms_the_ledger_sweep():
    """A blocked start may still need old journal rows as evidence, so it waits its day."""
    tree = ast.parse(_LIFECYCLE_PATH.read_text(encoding="utf-8"))
    (start,) = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "start"]
    calls = [node for node in ast.walk(start) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)]
    (armed,) = [call.lineno for call in calls if call.func.id == "_arm_ledger_sweep"]
    blocked_returns = [node.lineno for node in ast.walk(start) if isinstance(node, ast.Return)]
    assert armed > max(blocked_returns)


def test_a_restart_does_not_postpone_a_first_run(tmp_path, monkeypatch):
    """#1799: the first run was planned two intervals ahead, again on every restart."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    clock = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(job_history.common_dates, "utctimestamp", lambda: clock.now)
    try:
        # A job planned from "now" runs one interval from now.
        assert job_history.planned_from("search", 60) == clock.now
        clock.now += 1800
        assert job_history.planned_from("search", 60) == 1_000_000.0
        clock.now += 3600
        assert clock.now - job_history.planned_from("search", 60) > 3600  # overdue: runs at once
        assert job_history.planned_from("search", 10) <= clock.now
        assert db.select_one(select(jobhistory))["prev_run_timestamp"] is None
    finally:
        db.shutdown_engine()


def test_startup_never_plans_a_first_run_from_the_future():
    source = _LIFECYCLE_PATH.read_text(encoding="utf-8")

    for job_id in ("dbupdater", "search", "rss"):
        assert re.search(r'job_history\.planned_from\(\s*"%s"' % job_id, source), job_id
