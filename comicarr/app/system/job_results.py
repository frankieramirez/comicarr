#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""One-line answers to "what did this background job do last time?".

Activity > Health shows a result beside each job ("1 grabbed", "Nothing to
import"). The jobs themselves are legacy loops that return nothing useful, so
the answer is read back from what they leave behind: acquisition runs, the
activity log, the weekly table and the import queue. Each summary covers the
window that starts when the job last ran, so a search that grabs an issue in
the queue after its scheduler slot returned still counts toward that run.

A summary is ``None`` when there is nothing honest to say; the UI then says
the job finished with nothing to report. A summary of a run that only partly
worked (some grabs or imports failed, a connection did not answer) is a
``Summary`` with ``partial`` set, so Health shows it as a warning and not as
a plain success (#1506).
"""

from __future__ import annotations

import datetime

from sqlalchemy import and_, case, func, or_, select

from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import (
    acquisition_run_items,
    acquisition_runs,
    activity_events,
    comics,
    importresults,
    weekly,
)


class Summary(str):
    """A one-line result that can also say the run only partly worked."""

    partial: bool = False


def _partial(text) -> Summary:
    summary = Summary(text)
    summary.partial = True
    return summary


def _iso(timestamp) -> str | None:
    try:
        return datetime.datetime.fromtimestamp(float(timestamp), tz=datetime.timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _plural(count, noun, plural=None) -> str:
    return "%s %s" % (count, noun if count == 1 else (plural or noun + "s"))


def _run_totals(command_kind, since):
    clauses = [acquisition_runs.c.command_kind == command_kind, acquisition_runs.c.created_at >= since]
    row = db.select_one(
        select(
            func.count().label("runs"),
            func.coalesce(func.sum(acquisition_runs.c.accepted_count), 0).label("accepted"),
            func.coalesce(func.sum(acquisition_runs.c.succeeded_count), 0).label("succeeded"),
            func.coalesce(func.sum(acquisition_runs.c.failed_count), 0).label("failed"),
        ).where(and_(*clauses))
    )
    return row or {"runs": 0, "accepted": 0, "succeeded": 0, "failed": 0}


def _event_counts(activity, since):
    row = db.select_one(
        select(
            func.count(case((activity_events.c.status == "succeeded", 1))).label("succeeded"),
            func.count(case((activity_events.c.status == "failed", 1))).label("failed"),
        ).where(activity_events.c.activity == activity, activity_events.c.created_at >= since)
    )
    return row["succeeded"], row["failed"]


def _search(since):
    # A scan leaves issues that still wait from an earlier one where they are,
    # so its work is every item that was open at some point since it started.
    item = acquisition_run_items.c
    still_open = item.state.in_([outcome.value for outcome in ItemOutcome if not outcome.terminal])
    # Both halves name their states so that they can use the index on (state, completed_at).
    closed_since = and_(
        item.state.in_([outcome.value for outcome in ItemOutcome if outcome.terminal]), item.completed_at >= since
    )
    failures = [ItemOutcome.FAILED.value, ItemOutcome.QUARANTINED.value, ItemOutcome.CANCELLED.value]
    totals = db.select_one(
        select(
            func.count(item.entity_id.distinct()).label("searched"),
            func.count(case((item.state == ItemOutcome.SUCCEEDED.value, 1))).label("grabbed"),
            func.count(case((item.state.in_(failures), 1))).label("failed"),
        )
        .select_from(acquisition_run_items.join(acquisition_runs, acquisition_runs.c.run_id == item.run_id))
        .where(or_(still_open, closed_since))
        .where(acquisition_runs.c.command_kind == "search", acquisition_runs.c.trigger == "wanted_scan")
    )
    searched, grabbed, failed = totals["searched"], totals["grabbed"], totals["failed"]
    if searched == 0:
        waiting = db.select_one(select(func.count().label("n")).where(item.command_kind == "search", still_open))["n"]
        return "%s already waiting" % _plural(waiting, "search", "searches") if waiting else "Nothing wanted to search"
    if failed:
        return _partial("%s grabbed of %s searched, %s failed" % (grabbed, searched, failed))
    if grabbed:
        return "%s grabbed of %s searched" % (grabbed, searched)
    return "%s searched, nothing grabbed yet" % searched


def _rss(since):
    grabbed, failed = _event_counts("grab", since)
    if failed:
        if grabbed:
            return _partial("%s, %s failed" % (_plural(grabbed, "grab"), failed))
        return _partial("%s failed" % _plural(failed, "grab"))
    return _plural(grabbed, "grab") if grabbed else "No new matches"


def _monitor(since):
    imported, failed = _event_counts("import", since)
    if imported and failed:
        return _partial("%s imported, %s failed" % (imported, failed))
    if failed:
        return _partial("%s failed to import" % failed)
    return "%s imported" % imported if imported else "Nothing to import"


def _library_refresh(since):
    totals = _run_totals("refresh", since)
    refreshed = int(totals["succeeded"] or 0)
    failed = int(totals["failed"] or 0)
    if not totals["runs"]:
        return None
    if failed:
        return _partial("%s refreshed, %s failed" % (_plural(refreshed, "series", "series"), failed))
    return "%s up to date" % _plural(refreshed, "series", "series")


def _weekly(_since):
    week = runtime.current().current_weeknumber
    year = runtime.current().current_year
    if week in (None, "") or year in (None, ""):
        return None
    row = db.select_one(
        select(func.count().label("n")).where(
            and_(
                weekly.c.weeknumber == str(int(week)),
                weekly.c.year == str(int(year)),
                weekly.c.ComicID.in_(select(comics.c.ComicID)),
            )
        )
    )
    count = int((row or {}).get("n") or 0)
    if not count:
        return "No new issues for your series"
    return "%s for your series" % _plural(count, "new issue")


def _import_inbox(_since):
    row = db.select_one(
        select(func.count().label("n")).where(
            and_(
                importresults.c.Status != "Imported",
                func.coalesce(importresults.c.IgnoreFile, 0) == 0,
            )
        )
    )
    waiting = int((row or {}).get("n") or 0)
    return "%s waiting for a pick" % _plural(waiting, "file") if waiting else "Nothing new to place"


def _version(_since):
    current = runtime.current().current_version
    latest = runtime.current().latest_version
    if not latest or not current:
        return None
    if str(latest) == str(current):
        return "Up to date"
    return "Version %s is out" % str(latest).lstrip("v")


def _connection_check(_since):
    from comicarr.app.system import connections

    rows = connections.snapshot()
    text = connections.summarize(rows)
    if any(row.get("ok") is False for row in rows):
        return _partial(text)
    return text


_SUMMARIES = {
    "search": _search,
    "rss": _rss,
    "monitor": _monitor,
    "dbupdater": _library_refresh,
    "weekly": _weekly,
    "importinbox": _import_inbox,
    "version": _version,
    "connection_check": _connection_check,
}


def summarize(job_id, last_attempt) -> str | None:
    """The one-line result for ``job_id`` since ``last_attempt`` (epoch seconds)."""
    summary = _SUMMARIES.get(str(job_id))
    if summary is None or last_attempt in (None, ""):
        return None
    since = _iso(last_attempt)
    if since is None:
        return None
    try:
        return summary(since)
    except Exception as e:
        logger.fdebug("[SCHEDULER] Could not summarize %s: %s" % (job_id, e))
        return None
