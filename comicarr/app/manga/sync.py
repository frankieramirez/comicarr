#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Scheduled manga ledger refresh and in-place healing.

Selects series with :func:`comicarr.app.common.series_kind.manga_sql_clause` so an
operator-marked classification wins over the ComicID prefix, while unmarked
legacy ``md-``/``mal-`` rows stay in sync. Does not invent live NAS counts.
"""

from sqlalchemy import exists, select

from comicarr.app.common.series_kind import manga_sql_clause
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core.tables import comics as t_comics
from comicarr.app.core.tables import issues as t_issues

JOB_ID = "manga_sync"


def next_interval_run(last_timestamp, interval_minutes, now_ts=None):
    """When the next interval job should fire.

    Overdue or never-run jobs return *now*. Otherwise the remaining wait.
    ``last_timestamp`` is a unix timestamp; interval is minutes.
    """
    import datetime

    from comicarr.app.common.dates import utctimestamp

    now = now_ts if now_ts is not None else utctimestamp()
    interval = max(int(interval_minutes or 0), 1)
    if last_timestamp is None:
        return datetime.datetime.utcfromtimestamp(now)
    elapsed_minutes = (now - float(last_timestamp)) / 60.0
    if elapsed_minutes >= interval:
        return datetime.datetime.utcfromtimestamp(now)
    return datetime.datetime.utcfromtimestamp(now + (interval - elapsed_minutes) * 60.0)


def arm_manga_sync_job(scheduler, status, last_timestamp, interval_minutes):
    """Resume the paused manga_sync job on the DB-update cadence.

    APScheduler ``pause()`` clears ``next_run_time``. ``modify(next_run_time=)``
    is what actually lets updater/search/rss fire after that pause.
    """
    if scheduler is None or status == "Paused":
        return None
    when = next_interval_run(last_timestamp, interval_minutes)
    scheduler.modify(next_run_time=when)
    return when


def active_manga_clause():
    """Active series that are manga under the series_kind SQL rule."""
    return manga_sql_clause(t_comics.c.ComicID, t_comics.c.ContentType, t_comics.c.ContentKindSetBy)


def list_active_manga_series():
    return db.select_all(
        select(t_comics).where(
            active_manga_clause(),
            t_comics.c.Status != "Paused",
        )
    )


def empty_ledger_series():
    """Series with zero issue rows — added but never populated."""
    has_issues = exists(select(1).where(t_comics.c.ComicID == t_issues.c.ComicID))
    return db.select_all(
        select(t_comics).where(
            active_manga_clause(),
            t_comics.c.Status != "Paused",
            ~has_issues,
        )
    )


def heal_empty_ledgers():
    """Re-run add for manga series that have no chapter rows. No re-add from search."""
    from comicarr.app.series import add as series_add

    healed = 0
    for series in empty_ledger_series():
        pacing.leave_if_stopping()
        comic_id = series["ComicID"]
        logger.info("[MANGA-SYNC] Healing empty ledger for %s" % comic_id)
        try:
            series_add.add_manga(comic_id)
            healed += 1
        except Exception as e:
            logger.error("[MANGA-SYNC] Heal failed for %s: %s" % (comic_id, e))
    return healed


def run_manga_sync():
    """Scheduled: heal empty ledgers, poll MangaDex, then search wanted."""
    from comicarr.app.common.dates import utctimestamp
    from comicarr.app.search.rss import check_manga_releases, check_mangadex_new_chapters

    runtime.current().sched_manga_sync_last = utctimestamp()
    try:
        healed = heal_empty_ledgers()
        check_mangadex_new_chapters()
        check_manga_releases()
    except pacing.Stopping:
        return pacing.Stopping
    return {"healed": healed}
