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

import calendar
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
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.jobs import JOB_ID_FOR_NAME, JOBS
from comicarr.app.core.tables import jobhistory

_weekly_refresh_lock = threading.Lock()


def weekly_refresh_lock():
    """Return the process-wide lock that serializes weekly refresh requests."""
    return _weekly_refresh_lock


def read(job_name):
    """Read one durable scheduler outcome without making diagnostics fail."""
    try:
        return (
            db.select_one(
                select(
                    jobhistory.c.status,
                    jobhistory.c.prev_run_timestamp,
                    jobhistory.c.last_success_timestamp,
                    jobhistory.c.last_failure_timestamp,
                    jobhistory.c.last_error,
                ).where(jobhistory.c.JobName == str(job_name))
            )
            or {}
        )
    except Exception as e:
        logger.warn("[SCHEDULER] Could not read durable status for %s: %s" % (job_name, e))
        return {}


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


def persist_scheduler_event(event):
    """Persist APScheduler dispatch outcome without claiming acquisition completion."""
    job_id = str(getattr(event, "job_id", "unknown"))
    job_name = JOBS[job_id].name if job_id in JOBS else job_id
    timestamp = _event_timestamp(event)
    event_code = getattr(event, "code", None)
    values = {
        "prev_run_timestamp": timestamp,
        "prev_run_datetime": datetime.datetime.fromtimestamp(timestamp, tz=datetime.timezone.utc).isoformat(),
        "last_run_completed": "True",
    }
    if event_code == EVENT_JOB_EXECUTED:
        values.update(
            {
                "status": DispatchState.ACCEPTED.value,
                "last_success_timestamp": timestamp,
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


def job_management(
    write=False,
    job=None,
    last_run_completed=None,
    current_run=None,
    status=None,
    failure=False,
    failure_message=None,
    startup=False,
):
    jobresults = []

    if startup is True:
        job_info = db.select_all(
            select(
                jobhistory.c.JobName,
                jobhistory.c.status,
                jobhistory.c.prev_run_timestamp,
                jobhistory.c.last_success_timestamp,
            ).distinct()
        )
        for ji in job_info:
            job_id = JOB_ID_FOR_NAME.get(ji["JobName"])
            jstatus = ji["status"]
            if jstatus is None:
                jstatus = "Waiting"
            elif jstatus == "Running" or (jstatus == "Queued" and job_id == "weekly"):
                was_running = jstatus == "Running"
                jstatus = "Waiting"
                recovery_values = {"status": jstatus}
                if was_running:
                    if job_id == "weekly":
                        interrupted_error = "Previous weekly refresh was interrupted by restart."
                    else:
                        interrupted_error = "Previous %s run was interrupted by restart." % ji["JobName"]
                    recovery_values.update(
                        {
                            "status": "Interrupted",
                            "last_failure_timestamp": ji["prev_run_timestamp"],
                            "last_error": interrupted_error,
                        }
                    )
                db.upsert("jobhistory", recovery_values, {"JobName": ji["JobName"]})
            if job_id == "dbupdater":
                if runtime.current().sched_dbupdate_last is None:
                    runtime.current().sched_dbupdate_last = ji["prev_run_timestamp"]
                if jstatus is None:
                    jstatus = "Waiting"
                runtime.current().updater_status = jstatus
            elif job_id == "search":
                if runtime.current().sched_search_last is None:
                    runtime.current().sched_search_last = ji["prev_run_timestamp"]
                if jstatus is None:
                    jstatus = "Waiting"
                runtime.current().search_status = jstatus
            elif job_id == "rss":
                if runtime.current().sched_rss_last is None:
                    runtime.current().sched_rss_last = ji["prev_run_timestamp"]
                if jstatus is None or jstatus == "Paused":
                    if runtime.current().config.ENABLE_RSS:
                        jstatus = "Waiting"
                if any([jstatus == "Waiting", jstatus == "Running"]) and runtime.current().config.ENABLE_RSS is False:
                    jstatus = "Paused"
                runtime.current().rss_status = jstatus
            elif job_id == "weekly":
                if runtime.current().sched_weekly_last is None:
                    runtime.current().sched_weekly_last = ji["last_success_timestamp"] or ji["prev_run_timestamp"]
                if jstatus is None:
                    jstatus = "Waiting"
                runtime.current().weekly_status = jstatus
            elif job_id == "version":
                if runtime.current().sched_version_last is None:
                    runtime.current().sched_version_last = ji["prev_run_timestamp"]
                if jstatus is None or jstatus == "Paused":
                    if runtime.current().config.CHECK_GITHUB:
                        jstatus = "Waiting"
                if any([jstatus == "Waiting", jstatus == "Running"]) and runtime.current().config.CHECK_GITHUB is False:
                    jstatus = "Paused"
                runtime.current().version_status = jstatus
            elif job_id == "monitor":
                if runtime.current().sched_monitor_last is None:
                    runtime.current().sched_monitor_last = ji["prev_run_timestamp"]
                if jstatus is None or jstatus == "Paused":
                    if runtime.current().config.CHECK_FOLDER:
                        jstatus = "Waiting"
                if any([jstatus == "Waiting", jstatus == "Running"]) and runtime.current().config.CHECK_FOLDER is False:
                    jstatus = "Paused"
                runtime.current().monitor_status = jstatus
            elif job_id == "manga_sync":
                if runtime.current().sched_manga_sync_last is None:
                    runtime.current().sched_manga_sync_last = ji["prev_run_timestamp"]
                if jstatus is None:
                    jstatus = "Waiting"
                runtime.current().manga_sync_status = jstatus

        return {
            "weekly": {"last": runtime.current().sched_weekly_last, "status": runtime.current().weekly_status},
            "monitor": {"last": runtime.current().sched_monitor_last, "status": runtime.current().monitor_status},
            "search": {"last": runtime.current().sched_search_last, "status": runtime.current().search_status},
            "updater": {"last": runtime.current().sched_dbupdate_last, "status": runtime.current().updater_status},
            "version": {"last": runtime.current().sched_version_last, "status": runtime.current().version_status},
            "rss": {"last": runtime.current().sched_rss_last, "status": runtime.current().rss_status},
            "manga_sync": {
                "last": runtime.current().sched_manga_sync_last,
                "status": runtime.current().manga_sync_status,
            },
        }

    for jb in runtime.current().scheduler.get_jobs():
        jobinfo = str(jb)
        jobname = jobinfo[: jobinfo.find("(") - 1].strip()
        jobstatus = jobinfo[jobinfo.find("],") + 2 : len(jobinfo) - 1].strip()
        next_the_run = False
        prev_run_timestamp = None
        sched_status = "Waiting" if "next run" in jobstatus else "Paused"

        if jobname == "DB Updater":
            prev_run_timestamp = runtime.current().sched_dbupdate_last
            if "next run" in jobstatus:
                runtime.current().updater_status = "Waiting"
                if any(ky == "updater" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().updater_status = runtime.current().force_status["updater"]
                    next_the_run = True
            else:
                runtime.current().updater_status = "Paused"
            sched_status = runtime.current().updater_status
        elif jobname == "Auto-Search":
            prev_run_timestamp = runtime.current().sched_search_last
            if "next run" in jobstatus:
                runtime.current().search_status = "Waiting"
                if any(ky == "search" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().search_status = runtime.current().force_status["search"]
                    next_the_run = True
            else:
                runtime.current().search_status = "Paused"
            sched_status = runtime.current().search_status
        elif jobname == "RSS Feeds":
            prev_run_timestamp = runtime.current().sched_rss_last
            if "next run" in jobstatus:
                runtime.current().rss_status = "Waiting"
                if any(ky == "rss" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().rss_status = runtime.current().force_status["rss"]
                    next_the_run = True
            else:
                runtime.current().rss_status = "Paused"
            sched_status = runtime.current().rss_status
        elif jobname == "Weekly Pullist":
            prev_run_timestamp = runtime.current().sched_weekly_last
            if "next run" in jobstatus:
                if runtime.current().weekly_status not in {"Error", "Running", "Queued"}:
                    runtime.current().weekly_status = "Waiting"
                if any(ky == "weekly" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().weekly_status = runtime.current().force_status["weekly"]
                    next_the_run = True
            else:
                runtime.current().weekly_status = "Paused"
            sched_status = runtime.current().weekly_status
        elif jobname == "Check Version":
            prev_run_timestamp = runtime.current().sched_version_last
            if "next run" in jobstatus:
                runtime.current().version_status = "Waiting"
                if any(ky == "version" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().version_status = runtime.current().force_status["version"]
                    next_the_run = True
            else:
                runtime.current().version_status = "Paused"
            sched_status = runtime.current().version_status
        elif jobname == "Folder Monitor":
            prev_run_timestamp = runtime.current().sched_monitor_last
            if "next run" in jobstatus:
                runtime.current().monitor_status = "Waiting"
                if any(ky == "monitor" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().monitor_status = runtime.current().force_status["monitor"]
                    next_the_run = True
            else:
                runtime.current().monitor_status = "Paused"
            sched_status = runtime.current().monitor_status
        elif jobname == "Manga ledger sync":
            prev_run_timestamp = runtime.current().sched_manga_sync_last
            if "next run" in jobstatus:
                runtime.current().manga_sync_status = "Waiting"
                if any(ky == "manga_sync" for ky, vl in runtime.current().force_status.items()):
                    runtime.current().manga_sync_status = runtime.current().force_status["manga_sync"]
                    next_the_run = True
            else:
                runtime.current().manga_sync_status = "Paused"
            sched_status = runtime.current().manga_sync_status

        jtime = None
        try:
            jobtimetmp = jobinfo.split("at: ")[1].split(".")[0].strip()
        except Exception:
            jobtime = None
        else:
            if next_the_run is False:
                jtime = float(
                    calendar.timegm(datetime.datetime.strptime(jobtimetmp[:-1], "%Y-%m-%d %H:%M:%S %Z").timetuple())
                )
                jobtime = datetime.datetime.utcfromtimestamp(jtime)
            else:
                jobtime = None

        if prev_run_timestamp is not None:
            prev_run_time_utc = datetime.datetime.utcfromtimestamp(float(prev_run_timestamp))
            prev_run_time_utc = prev_run_time_utc.replace(microsecond=0)
        else:
            prev_run_time_utc = None

        jobresults.append(
            {
                "jobname": jobname,
                "next_run_datetime": jobtime,
                "prev_run_datetime": prev_run_time_utc,
                "next_run_timestamp": jtime,
                "prev_run_timestamp": prev_run_timestamp,
                "status": sched_status,
            }
        )

    if not write:
        return jobresults
    else:
        if job is None:
            for x in jobresults:
                updateCtrl = {"JobName": x["jobname"]}
                updateVals = {
                    "next_run_timestamp": x["next_run_timestamp"],
                    "prev_run_timestamp": x["prev_run_timestamp"],
                    "next_run_datetime": x["next_run_datetime"],
                    "prev_run_datetime": x["prev_run_datetime"],
                    "status": x["status"],
                }

                db.upsert("jobhistory", updateVals, updateCtrl)
        else:
            updateCtrl = {"JobName": job}
            if current_run is not None:
                pr_datetime = datetime.datetime.fromtimestamp(current_run, tz=datetime.timezone.utc)
                pr_datetime = pr_datetime.replace(microsecond=0)
                updateVals = {
                    "prev_run_timestamp": current_run,
                    "prev_run_datetime": pr_datetime.isoformat(),
                    "status": status,
                }
            elif last_run_completed is not None:
                terminal_datetime = datetime.datetime.fromtimestamp(
                    last_run_completed, tz=datetime.timezone.utc
                ).replace(microsecond=0)
                terminal_values = {
                    "prev_run_timestamp": last_run_completed,
                    "prev_run_datetime": terminal_datetime.isoformat(),
                    "last_run_completed": "True",
                    "status": status,
                }
                if failure:
                    terminal_values.update(
                        {
                            "last_failure_timestamp": last_run_completed,
                            "last_error": sanitize_job_error(failure_message),
                        }
                    )
                else:
                    terminal_values.update(
                        {
                            "last_success_timestamp": last_run_completed,
                            "last_error": None,
                        }
                    )
                db.upsert("jobhistory", terminal_values, updateCtrl)
                if any(
                    [
                        job == "DB Updater",
                        job == "Auto-Search",
                        job == "RSS Feeds",
                        job == "Weekly Pullist",
                        job == "Check Version",
                        job == "Folder Monitor",
                    ]
                ):
                    jobstore = None
                    nextrun_stamp = None
                    nextrun_date = None
                    for jbst in runtime.current().scheduler.get_jobs():
                        if jbst.id != JOB_ID_FOR_NAME[job]:
                            continue
                        elif job == "DB Updater":
                            if any(ky == "updater" for ky, vl in runtime.current().force_status.items()):
                                runtime.current().updater_status = runtime.current().force_status["updater"]
                                runtime.current().force_status.pop("updater")

                            if runtime.current().updater_status != "Paused":
                                if runtime.current().db_backfill is True:
                                    nextrun_stamp = common_dates.utctimestamp() + (
                                        runtime.current().config.BACKFILL_TIMESPAN * 60
                                    )
                                    logger.fdebug(
                                        "[BACKFILL-UPDATER] Will fire off every %s"
                                        " minutes until backlog is decimated."
                                        % (runtime.current().config.BACKFILL_TIMESPAN)
                                    )
                                else:
                                    nextrun_stamp = common_dates.utctimestamp() + (
                                        int(runtime.current().config.DBUPDATE_INTERVAL) * 60
                                    )
                            else:
                                runtime.current().scheduler.pause_job("dbupdater")
                            jobstore = jbst
                            break
                        elif job == "Auto-Search":
                            if any(ky == "search" for ky, vl in runtime.current().force_status.items()):
                                runtime.current().search_status = runtime.current().force_status["search"]
                                runtime.current().force_status.pop("search")

                            if runtime.current().search_status != "Paused":
                                if failure is True:
                                    logger.info(
                                        "Previous job could not run due to other jobs. Scheduling Auto-Search for 10 minutes from now."
                                    )
                                    s_interval = 10 * 60
                                else:
                                    s_interval = runtime.current().config.SEARCH_INTERVAL * 60
                                nextrun_stamp = common_dates.utctimestamp() + s_interval
                            else:
                                runtime.current().scheduler.pause_job("search")
                            jobstore = jbst
                            break
                        elif job == "RSS Feeds":
                            if any(ky == "rss" for ky, vl in runtime.current().force_status.items()):
                                runtime.current().rss_status = runtime.current().force_status["rss"]
                                runtime.current().force_status.pop("rss")

                            if runtime.current().rss_status != "Paused":
                                nextrun_stamp = common_dates.utctimestamp() + (
                                    int(runtime.current().config.RSS_CHECKINTERVAL) * 60
                                )
                            else:
                                runtime.current().scheduler.pause_job("rss")
                            runtime.current().sched_rss_last = last_run_completed
                            jobstore = jbst
                            break
                        elif job == "Weekly Pullist":
                            if any(ky == "weekly" for ky, vl in runtime.current().force_status.items()):
                                runtime.current().weekly_status = runtime.current().force_status["weekly"]
                                runtime.current().force_status.pop("weekly")

                            if runtime.current().weekly_status != "Paused":
                                nextrun_date = getattr(jbst, "next_run_time", None)
                                if nextrun_date is not None:
                                    nextrun_stamp = nextrun_date.timestamp()
                            else:
                                runtime.current().scheduler.pause_job("weekly")
                            runtime.current().sched_weekly_last = last_run_completed
                            jobstore = jbst
                            break
                        elif job == "Check Version":
                            if any(ky == "version" for ky, vl in runtime.current().force_status.items()):
                                runtime.current().version_status = runtime.current().force_status["version"]
                                runtime.current().force_status.pop("version")

                            if runtime.current().version_status != "Paused":
                                nextrun_stamp = common_dates.utctimestamp() + (
                                    runtime.current().config.CHECK_GITHUB_INTERVAL * 60
                                )
                            else:
                                runtime.current().scheduler.pause_job("version")
                            jobstore = jbst
                            break
                        elif job == "Folder Monitor":
                            if any(ky == "monitor" for ky, vl in runtime.current().force_status.items()):
                                runtime.current().monitor_status = runtime.current().force_status["monitor"]
                                runtime.current().force_status.pop("monitor")

                            if runtime.current().monitor_status != "Paused":
                                nextrun_stamp = common_dates.utctimestamp() + (
                                    int(runtime.current().config.DOWNLOAD_SCAN_INTERVAL) * 60
                                )
                            else:
                                runtime.current().scheduler.pause_job("monitor")
                            jobstore = jbst
                            break

                    if jobstore is not None:
                        if nextrun_stamp is not None:
                            if job == "Weekly Pullist":
                                nextrun_date = getattr(jobstore, "next_run_time", None)
                            else:
                                nextrun_date = datetime.datetime.fromtimestamp(nextrun_stamp, tz=datetime.timezone.utc)
                                jobstore.modify(next_run_time=nextrun_date)
                            if nextrun_date is not None:
                                nextrun_date = nextrun_date.replace(microsecond=0)
                    else:
                        nextrun_stamp = common_dates.utctimestamp() + (
                            int(runtime.current().config.RSS_CHECKINTERVAL) * 60
                        )
                        nextrun_date = datetime.datetime.fromtimestamp(nextrun_stamp, tz=datetime.timezone.utc)
                        runtime.current().sched_rss_last = last_run_completed

                if nextrun_date is not None:
                    logger.fdebug("ReScheduled job: %s to %s" % (job, common_dates.utc_date_to_local(nextrun_date)))
                lastrun_comp = datetime.datetime.fromtimestamp(last_run_completed, tz=datetime.timezone.utc)
                lastrun_comp = lastrun_comp.replace(microsecond=0)
                updateVals = {
                    "prev_run_timestamp": last_run_completed,
                    "prev_run_datetime": lastrun_comp.isoformat(),
                    "last_run_completed": "True",
                    "next_run_timestamp": nextrun_stamp,
                    "next_run_datetime": nextrun_date.isoformat() if nextrun_date is not None else None,
                    "status": status,
                }
                if failure:
                    updateVals.update(
                        {
                            "last_failure_timestamp": last_run_completed,
                            "last_error": sanitize_job_error(failure_message),
                        }
                    )
                else:
                    updateVals.update(
                        {
                            "last_success_timestamp": last_run_completed,
                            "last_error": None,
                        }
                    )

            logger.fdebug("Job update for %s: %s" % (updateCtrl, updateVals))
            db.upsert("jobhistory", updateVals, updateCtrl)
