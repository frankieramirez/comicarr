#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The ``jobhistory`` table: what each scheduled job last did and does next.

``persist_scheduler_event`` records APScheduler's own outcome for every job.
``job_management`` is what the jobs call to report their status themselves.
"""

import datetime
import re
import threading

from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MAX_INSTANCES,
    EVENT_JOB_MISSED,
)
from sqlalchemy import select

from comicarr.app.acquisition.models import DispatchState
from comicarr.app.common import dates as common_dates
from comicarr.app.common.dates import normalize_utc_datetime
from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core.jobs import JOB_ID_FOR_NAME, JOBS
from comicarr.app.core.tables import jobhistory

# Job id to the runtime fields holding its last run and its status.
_RUNTIME_FIELDS = {
    "dbupdater": ("sched_dbupdate_last", "updater_status"),
    "search": ("sched_search_last", "search_status"),
    "weekly": ("sched_weekly_last", "weekly_status"),
    "rss": ("sched_rss_last", "rss_status"),
    "version": ("sched_version_last", "version_status"),
    "monitor": ("sched_monitor_last", "monitor_status"),
    "manga_sync": ("sched_manga_sync_last", "manga_sync_status"),
}
# Config that turns a job off. A job left Paused by it must not outlive it.
SWITCHES = {"rss": "ENABLE_RSS", "version": "CHECK_GITHUB", "monitor": "CHECK_FOLDER"}
SEARCH_RETRY_MINUTES = 10
# ComicVine counts its request limit by the hour.
UPDATER_RETRY_MINUTES = 60
# What a job returns when it recorded its own failure with ``job_management``.
FAILED = object()
# A run that is still going after this long may hang.
_LONG_RUN_SECONDS = 43200

_weekly_refresh_lock = threading.Lock()


def weekly_refresh_lock():
    """Return the process-wide lock that serializes weekly refresh requests."""
    return _weekly_refresh_lock


def read_many(job_names):
    """Read durable outcomes by job name without making diagnostics fail."""
    names = {str(name) for name in job_names}
    if not names:
        return {}
    try:
        rows = db.select_all(
            select(
                jobhistory.c.JobName,
                jobhistory.c.status,
                jobhistory.c.prev_run_timestamp,
                jobhistory.c.last_success_timestamp,
                jobhistory.c.last_failure_timestamp,
                jobhistory.c.last_error,
            ).where(jobhistory.c.JobName.in_(names))
        )
    except Exception as e:
        logger.warn("[SCHEDULER] Could not read durable job statuses: %s" % e)
        return {}
    return {row["JobName"]: row for row in rows}


def _outcomes(job_name):
    """The job's last start, success and failure in epoch seconds, 0 for none."""
    row = read_many([job_name]).get(job_name, {})
    return tuple(row.get("%s_timestamp" % key) or 0 for key in ("prev_run", "last_success", "last_failure"))


def sanitize_job_error(error):
    """Keep operational errors useful without persisting credentials or large tracebacks."""
    message = re.sub(r"\s+", " ", str(error or "")).strip()
    message = redact_sensitive_text(message)
    return message[:500] or "Scheduled job failed; check server logs for details."


def _event_timestamp(event):
    scheduled = getattr(event, "scheduled_run_time", None)
    if scheduled is None:
        scheduled_runs = getattr(event, "scheduled_run_times", None) or []
        scheduled = scheduled_runs[-1] if scheduled_runs else None
    if isinstance(scheduled, datetime.datetime):
        return normalize_utc_datetime(scheduled).timestamp()
    return datetime.datetime.now(datetime.timezone.utc).timestamp()


def persist_scheduler_event(event, ran_at=None):
    """Persist APScheduler dispatch outcome without claiming acquisition completion.

    ``ran_at`` is when the run started, if that was much later than it was due.
    """
    job_id = str(getattr(event, "job_id", "unknown"))
    job_name = JOBS[job_id].name if job_id in JOBS else job_id
    if getattr(event, "retval", None) is pacing.Stopping:
        logger.info("[SCHEDULER] %s was left for the stop and is due again at the next start" % job_name)
        return False
    timestamp = _event_timestamp(event) if ran_at is None else ran_at.timestamp()
    event_code = getattr(event, "code", None)
    values = {
        "prev_run_timestamp": timestamp,
        "prev_run_datetime": datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc).isoformat(),
        "last_run_completed": "True",
    }
    if event_code == EVENT_JOB_EXECUTED and getattr(event, "retval", None) is FAILED:
        values["status"] = DispatchState.ERROR.value
    elif event_code == EVENT_JOB_EXECUTED:
        _, _, blocked_at = _outcomes(job_name)
        if timestamp < blocked_at <= common_dates.utctimestamp():
            # A second run was due during this one. That is no failure after a good run.
            succeeded_at = blocked_at
        else:
            succeeded_at = timestamp
        values.update(
            {
                "status": DispatchState.ACCEPTED.value,
                "last_success_timestamp": succeeded_at,
                "last_error": None,
            }
        )
    elif event_code == EVENT_JOB_ERROR:
        logger.error(
            "[SCHEDULER] Job %s failed: %s\n%s"
            % (
                job_name,
                sanitize_job_error(getattr(event, "exception", None)),
                redact_sensitive_text(getattr(event, "traceback", None) or ""),
            )
        )
        values.update(
            {
                "status": DispatchState.ERROR.value,
                "last_failure_timestamp": timestamp,
                "last_error": sanitize_job_error(getattr(event, "exception", None)),
            }
        )
    elif event_code == EVENT_JOB_MISSED:
        values.update(
            {
                "status": DispatchState.MISSED.value,
                "last_failure_timestamp": timestamp,
                "last_error": "Scheduled run was missed.",
            }
        )
    elif event_code == EVENT_JOB_MAX_INSTANCES:
        started, _, _ = _outcomes(job_name)
        if timestamp - started < _LONG_RUN_SECONDS:
            logger.info("[SCHEDULER] %s is still running, so it was not started again" % job_name)
            return False
        values.update(
            {
                "status": DispatchState.MAX_INSTANCES.value,
                "last_failure_timestamp": timestamp,
                "last_error": "Scheduled run was blocked by the max-instance limit.",
            }
        )
    else:
        return False
    db.upsert("jobhistory", values, {"JobName": job_name})
    return True


def restore_at_startup():
    """Load each job's last run and status from the previous process into the runtime."""
    ctx = runtime.current()
    rows = db.select_all(
        select(
            jobhistory.c.JobName,
            jobhistory.c.status,
            jobhistory.c.prev_run_timestamp,
            jobhistory.c.last_success_timestamp,
        )
    )
    for row in rows:
        name, status, last_run = row["JobName"], row["status"] or "Waiting", row["prev_run_timestamp"]
        job_id = JOB_ID_FOR_NAME.get(name)
        if status == "Running":
            status = "Waiting"
            db.upsert(
                "jobhistory",
                {
                    "status": "Interrupted",
                    "last_failure_timestamp": last_run,
                    "last_error": "Previous %s run was interrupted by restart." % name,
                },
                {"JobName": name},
            )
        elif status == "Queued" and job_id == "weekly":
            status = "Waiting"
            db.upsert("jobhistory", {"status": status}, {"JobName": name})
        if job_id not in _RUNTIME_FIELDS:
            continue

        switch = SWITCHES.get(job_id)
        if switch is not None:
            enabled = getattr(ctx.config, switch)
            if not enabled:
                # Whatever the last run left behind: "accepted", "error", "missed", ...
                status = "Paused"
            elif status == "Paused":
                status = "Waiting"

        last_field, status_field = _RUNTIME_FIELDS[job_id]
        if getattr(ctx, last_field) is None:
            if job_id == "weekly":
                last_run = row["last_success_timestamp"] or last_run
            setattr(ctx, last_field, last_run)
        setattr(ctx, status_field, status)


def planned_from(job_id, interval_minutes):
    """The timestamp to plan the first run of a job that never ran from.

    The first run is due one interval after the first start. It is stored, so
    a restart before then does not start the wait again.
    """
    name = JOBS[job_id].name
    interval = int(interval_minutes) * 60
    latest = common_dates.utctimestamp() + interval
    row = db.select_one(select(jobhistory.c.next_run_timestamp).where(jobhistory.c.JobName == name))
    due = (row or {}).get("next_run_timestamp")
    if due is None or due > latest:
        due = latest
        db.upsert("jobhistory", {"next_run_timestamp": due, "next_run_datetime": _isoformat(due)}, {"JobName": name})
    return due - interval


def job_management(job, status, current_run=None, last_run_completed=None, failure=False, failure_message=None):
    """Record that *job* (its display name) started, finished, or changed status.

    ``current_run`` and ``last_run_completed`` are epoch seconds. A finished
    job's next run moves to one interval from now.
    """
    refresh_statuses()

    retry = False
    if failure and job == JOBS["dbupdater"].name:
        # One retry: not when the run before this one failed too.
        _, last_success, last_failure = _outcomes(job)
        retry = last_failure <= last_success
    values = {"status": status}
    ran_at = current_run if current_run is not None else last_run_completed
    if ran_at is not None:
        values["prev_run_timestamp"] = ran_at
        values["prev_run_datetime"] = _isoformat(ran_at)
    if last_run_completed is not None:
        values["last_run_completed"] = "True"
        if failure:
            values["last_failure_timestamp"] = last_run_completed
            values["last_error"] = sanitize_job_error(failure_message)
        else:
            values["last_success_timestamp"] = last_run_completed
            values["last_error"] = None
    logger.fdebug("Job update for %s: %s" % (job, values))
    db.upsert("jobhistory", values, {"JobName": job})
    if last_run_completed is None:
        return

    # The outcome above is saved first: nothing below may lose it.
    job_id = JOB_ID_FOR_NAME[job]
    last_field, _ = _RUNTIME_FIELDS[job_id]
    setattr(runtime.current(), last_field, last_run_completed)
    next_run = _schedule_next_run(job_id, failure, retry)
    if next_run is not None:
        logger.fdebug("ReScheduled job: %s to %s" % (job, common_dates.utc_date_to_local(next_run)))
    db.upsert(
        "jobhistory",
        {
            "next_run_timestamp": next_run.timestamp() if next_run is not None else None,
            "next_run_datetime": next_run.replace(microsecond=0).isoformat() if next_run is not None else None,
        },
        {"JobName": job},
    )


def refresh_statuses():
    """Read each job's status back from the scheduler, where a job with no next run is paused."""
    ctx = runtime.current()
    for job in ctx.scheduler.get_jobs():
        if job.id not in _RUNTIME_FIELDS:
            continue
        _, status_field = _RUNTIME_FIELDS[job.id]
        if getattr(job, "next_run_time", None) is None:
            setattr(ctx, status_field, "Paused")
        elif job.id != "weekly" or ctx.weekly_status not in {"Error", "Running", "Queued"}:
            setattr(ctx, status_field, "Waiting")


def _schedule_next_run(job_id, failed, retry=False):
    """Move a finished job's next run and return it, or None while the job is paused.

    The weekly pull keeps the scheduler's own cadence, so a manual refresh
    does not shift it.
    """
    ctx = runtime.current()
    job = ctx.scheduler.get_job(job_id)
    next_run = getattr(job, "next_run_time", None)
    if next_run is None or job_id == "weekly":
        return next_run

    if job_id == "search" and failed:
        logger.info("Auto-Search failed. Trying again in %s minutes." % SEARCH_RETRY_MINUTES)
        minutes = SEARCH_RETRY_MINUTES
    elif job_id == "dbupdater" and ctx.db_backfill:
        minutes = ctx.config.BACKFILL_TIMESPAN
        logger.fdebug("[BACKFILL-UPDATER] Will fire off every %s minutes until backlog is decimated." % minutes)
    else:
        minutes = int(getattr(ctx.config, JOBS[job_id].interval_key))
        if retry and minutes > UPDATER_RETRY_MINUTES:
            minutes = UPDATER_RETRY_MINUTES
            logger.info("%s failed. Trying again in %s minutes." % (JOBS[job_id].name, minutes))
    next_run = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=int(minutes))
    job.modify(next_run_time=next_run)
    return next_run


def _isoformat(timestamp):
    when = datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc)
    return when.replace(microsecond=0).isoformat()
