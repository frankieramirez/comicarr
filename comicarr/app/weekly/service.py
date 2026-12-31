#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Week-by-week pull list for the Releases page (#1080).

Weeks use the same Sunday-based ``%U`` numbering as the stored ``weekly``
rows and :func:`comicarr.app.storyarcs.service.get_current_week`. A week that
has never been stored is fetched on demand from the pull-list sources the
scheduled job uses (Walksoftly, then ComicVine), but only its rows are saved:
the watchlist pass that can mark issues Wanted stays with the scheduled job,
so browsing an old week never changes the library.
"""

import datetime
import re
import threading
import time

from comicarr.app.core import logger
from comicarr.app.storyarcs import service as storyarcs_service
from comicarr.app.weekly import queries as weekly_queries

WEEKS_AHEAD = 4
WEEKS_BEHIND = 52
FETCH_RETRY_SECONDS = 15 * 60
# A saved week that has not begun is read again when it is older than this: publishers go on announcing.
FUTURE_WEEK_SECONDS = 6 * 60 * 60
FUTURE_WEEK_TIMEOUT = 60

_FETCH_LOCK = threading.Lock()
_FETCH_ATTEMPTS: dict[tuple[str, str], float] = {}
# Why each unfilled week is empty: the sources tried and their reason codes.
_WEEK_ATTEMPTS: dict[tuple[str, str], list[dict]] = {}
_REREAD_LOCK = threading.Lock()
_REREADS: dict[tuple[str, str], threading.Thread] = {}


WEEK_RANGE_MESSAGE = "Pick a week and year from %s weeks back to %s weeks ahead." % (WEEKS_BEHIND, WEEKS_AHEAD)


class WeekError(ValueError):
    """A requested week is malformed or outside the browsable window."""


def week_sunday(week, year):
    """Return the Sunday that starts ``%U`` week ``week`` of ``year``."""
    jan1 = datetime.date(int(year), 1, 1)
    first_sunday = jan1 + datetime.timedelta(days=(6 - jan1.weekday()) % 7)
    return first_sunday + datetime.timedelta(weeks=int(week) - 1)


def _week_key(sunday):
    week, year = storyarcs_service.get_current_week(today=sunday)
    return str(int(week)), str(year)


def reader_day(day):
    """The date on a reader's own calendar, or None to go by the server's.

    A page in another time zone is in the next or the last week for some hours,
    so it sends its date. Time zones are one day apart at the most, but for a
    few islands: a date further off comes from a wrong clock and does not count.
    """
    if day is None or abs((day - datetime.date.today()).days) > 1:
        return None
    return day


def _current_sunday(today=None):
    return week_sunday(*storyarcs_service.get_current_week(today=today or datetime.date.today()))


def _parse(week, year):
    try:
        week_number, year_number = int(week), int(year)
    except (TypeError, ValueError) as e:
        raise WeekError("week and year must be numbers") from e
    if not 0 <= week_number <= 53 or not 1900 <= year_number <= 2999:
        raise WeekError("week must be 0-53 and year a four-digit year")
    return week_number, year_number


def week_window(week=None, year=None, today=None):
    """Describe one browsable week and its neighbours.

    ``prev``/``next`` are ``None`` at the edges of the window, which runs
    ``WEEKS_BEHIND`` weeks back and ``WEEKS_AHEAD`` weeks ahead of the
    current week.
    """
    current_sunday = _current_sunday(today)
    if week is None and year is None:
        sunday = current_sunday
    else:
        sunday = week_sunday(*_parse(week, year))
    offset = (sunday - current_sunday).days // 7
    if offset > WEEKS_AHEAD or offset < -WEEKS_BEHIND:
        raise WeekError(WEEK_RANGE_MESSAGE)
    week_number, week_year = _week_key(sunday)

    def neighbour(delta):
        if not -WEEKS_BEHIND <= offset + delta <= WEEKS_AHEAD:
            return None
        n_week, n_year = _week_key(sunday + datetime.timedelta(weeks=delta))
        return {"week": n_week, "year": n_year}

    return {
        "week": week_number,
        "year": week_year,
        "start": sunday.isoformat(),
        "end": (sunday + datetime.timedelta(days=6)).isoformat(),
        "offset": offset,
        "prev": neighbour(-1),
        "next": neighbour(1),
    }


def _fetch_week(week, year, start):
    """Store one week's rows from Walksoftly, falling back to Metron, then ComicVine.

    Every source that did not fill the week is recorded in ``_WEEK_ATTEMPTS``
    so Releases can say why the week is empty.
    """
    from comicarr.app.weekly import fallback, locg

    try:
        result = locg.locg(weeknumber=week, year=year)
    except Exception as e:
        logger.warn("[PULL-LIST] Walksoftly fetch for week %s, %s failed: %s" % (week, year, e))
        result = {"status": "failure"}
    if result.get("status") in ("success", "up2date"):
        _WEEK_ATTEMPTS.pop((week, year), None)
        return "walksoftly"
    midweek = (datetime.date.fromisoformat(start) + datetime.timedelta(days=3)).isoformat()
    try:
        backup = fallback.pull_week(week, year, midweek)
    except Exception as e:
        logger.warn("[PULL-LIST] Backup pull-list fetch for week %s, %s failed: %s" % (week, year, e))
        backup = {"status": "failure", "attempts": []}
    if backup.get("status") == "success":
        _WEEK_ATTEMPTS.pop((week, year), None)
        return backup.get("source")
    _WEEK_ATTEMPTS[(week, year)] = [{"source": "walksoftly", "reason": "failed"}] + list(backup.get("attempts") or [])
    return None


def _ensure_week(window):
    """Recheck an empty week under the lock and fetch it at most once per retry window."""
    week, year = window["week"], window["year"]
    key = (week, year)
    with _FETCH_LOCK:
        if weekly_queries.has_week(week, year):
            return "stored"
        last = _FETCH_ATTEMPTS.get(key)
        if last is not None and time.monotonic() - last < FETCH_RETRY_SECONDS:
            return "unavailable"
        _FETCH_ATTEMPTS[key] = time.monotonic()
        logger.info("[PULL-LIST] Fetching the pull list for week %s, %s on demand" % (week, year))
        source = _fetch_week(week, year, window["start"])
    return "fetched" if source else "unavailable"


def _reread_future_week(window, current):
    """Read a saved week that has not begun again when it is due; return whether that is going on.

    ``current`` is the Sunday of this week.

    The scheduled job reads this week and the last one only, so a future week kept the releases
    that were known when someone first opened it. Only Walksoftly is asked: the backup sources
    know few future releases.
    """
    from comicarr.app.core import runtime
    from comicarr.app.weekly import locg

    workers = runtime.current().background_workers
    week, year = key = window["week"], window["year"]
    this_week = tuple(int(value) for value in reversed(_week_key(current)))

    def store(pull, *_week):
        # Shutdown waits for this write, but not for Walksoftly.
        workers.start(locg.update_week, args=(pull, week, year, this_week), name="FUTURE-WEEK-SAVE").join()

    def read():
        try:
            locg.locg(weeknumber=week, year=year, store=store, timeout=FUTURE_WEEK_TIMEOUT)
        except Exception as e:
            logger.warn("[PULL-LIST] Reading week %s, %s again failed: %s" % (week, year, e))

    with _REREAD_LOCK:
        running = _REREADS.get(key)
        if running is not None and running.is_alive():
            return True
        last = _FETCH_ATTEMPTS.get(key)
        if last is not None and time.monotonic() - last < FUTURE_WEEK_SECONDS:
            return False
        if not weekly_queries.has_week(week, year):
            return False
        _FETCH_ATTEMPTS[key] = time.monotonic()
        try:
            _REREADS[key] = workers.start(read, name="FUTURE-WEEK", daemon=True, drain=False)
        except RuntimeError as e:
            logger.fdebug("[PULL-LIST] Week %s, %s is not read again: %s" % (week, year, e))
            return False
    return True


def library_state(series, issue):
    """Collapse a row's library match into one display state."""
    if series is None:
        return "not_in_library"
    if issue is None:
        return "in_library"
    status = (issue.get("Status") or "").strip().lower()
    if status in ("downloaded", "archived"):
        return "downloaded"
    if status in ("wanted", "snatched", "failed"):
        return "wanted"
    return "in_library"


def _annotate(rows):
    comic_ids = [row.get("ComicID") for row in rows]
    series_by_id = weekly_queries.get_library_series(comic_ids)
    issues_by_id = weekly_queries.get_library_issues(series_by_id.keys())
    issues_by_number = {}
    for issue in issues_by_id.values():
        issues_by_number.setdefault((issue["ComicID"], str(issue["Issue_Number"] or "").strip()), issue)

    annotated = []
    for row in rows:
        row = dict(row)
        series = series_by_id.get(row.get("ComicID"))
        issue = None
        if series is not None:
            issue = issues_by_id.get(row.get("IssueID")) or issues_by_number.get(
                (row["ComicID"], str(row.get("ISSUE") or "").strip())
            )
        row["in_library"] = series is not None
        row["library_issue_id"] = issue["IssueID"] if issue else None
        row["issue_status"] = issue["Status"] if issue else None
        row["state"] = library_state(series, issue)
        annotated.append(row)
    return annotated


def _title_key(value):
    return re.sub(r"[^0-9a-z]+", "", (value or "").casefold())


def _number_key(value):
    try:
        return "%g" % float(str(value).strip())
    except (TypeError, ValueError):
        return str(value or "").strip()


def _annotate_manga(rows):
    """Mark manga rows whose title matches a library manga series."""
    if not rows:
        return []

    by_title = {}
    for series in weekly_queries.get_library_manga():
        names = [series.get("ComicName")] + (series.get("AlternateSearch") or "").split("##")
        for name in names:
            key = _title_key(name)
            if key and key != "none":
                by_title.setdefault(key, series)
    matched = {row["key"]: by_title.get(_title_key(row["COMIC"])) for row in rows}
    issues = weekly_queries.get_library_issues({s["ComicID"] for s in matched.values() if s})
    by_number = {}
    for issue in issues.values():
        by_number.setdefault((issue["ComicID"], _number_key(issue["Issue_Number"])), issue)

    annotated = []
    for row in rows:
        row = dict(row)
        series = matched.get(row["key"])
        issue = by_number.get((series["ComicID"], _number_key(row["ISSUE"]))) if series and row["ISSUE"] else None
        row["ComicID"] = series["ComicID"] if series else None
        row["in_library"] = series is not None
        row["library_issue_id"] = issue["IssueID"] if issue else None
        row["issue_status"] = issue["Status"] if issue else None
        row["state"] = library_state(series, issue)
        annotated.append(row)
    return annotated


def _manga_week(window, force=False):
    """The week's manga, manhwa and manhua rows from MangaUpdates."""
    from comicarr.app.weekly import mangaupdates

    if not mangaupdates.is_enabled():
        return {"status": "disabled", "rows": [], "popular_rank": mangaupdates.POPULAR_RANK}
    try:
        status = mangaupdates.ensure_fresh(force=force)
        rows = _annotate_manga(mangaupdates.week_rows(window["start"], window["end"]))
    except Exception as e:
        logger.warn("[PULL-LIST] Manga releases for week %s, %s failed: %s" % (window["week"], window["year"], e))
        return {"status": "unavailable", "rows": [], "popular_rank": mangaupdates.POPULAR_RANK}
    return {
        "status": status,
        "rows": rows,
        "error": mangaupdates.last_error(),
        "popular_rank": mangaupdates.POPULAR_RANK,
    }


def refresh_manga():
    """Ask for a fresh MangaUpdates fetch, as the Refresh button does."""
    from comicarr.app.weekly import mangaupdates

    if mangaupdates.is_enabled():
        mangaupdates.ensure_fresh(force=True)


def get_week(week=None, year=None, today=None, reader_today=None):
    """Return one week's releases with library state and navigation.

    ``reader_today`` is the reader's own date (:func:`reader_day`). It decides which week is
    this week on the page; what is read and stored goes by the server's date.

    ``rows`` are comics from the pull list; ``manga`` holds the week's manga,
    manhwa and manhua from MangaUpdates.
    """
    window = week_window(week, year, today=reader_today or today)
    current = _current_sunday(today)
    # Asked before the rows are read: the last answer with ``refreshing`` false has the new rows.
    refreshing = window["start"] > current.isoformat() and _reread_future_week(window, current)
    rows = weekly_queries.get_weekly_releases(window["week"], window["year"])
    if rows:
        source = "stored"
    else:
        source = _ensure_week(window)
        # Another caller may have filled the week, or a failed fetch stored some rows.
        rows = weekly_queries.get_weekly_releases(window["week"], window["year"]) or []
    week = {**window, "source": source, "refreshing": refreshing, "rows": _annotate(rows), "manga": _manga_week(window)}
    if source == "unavailable":
        week["pull_attempts"] = list(_WEEK_ATTEMPTS.get((window["week"], window["year"]), []))
    return week


def add_from_week(ctx, rowid, want=False, folder=None):
    """Add a pull-list row's series to the library, optionally wanting its issue.

    The add runs on the mass-add worker, which drains every queued series
    before it marks queued issues Wanted, so the issue exists by the time its
    status is set.
    """
    from comicarr.app.search import service as search_service
    from comicarr.app.series import add as series_add

    row = weekly_queries.get_weekly_row(rowid)
    if row is None:
        return {"success": False, "status": 404, "error": "That release is no longer on the pull list."}
    comic_id = row.get("ComicID")
    if not comic_id:
        return {
            "success": False,
            "status": 422,
            "error": "%s has no ComicVine id on the pull list. Search for it to add it." % row["COMIC"],
        }
    if weekly_queries.get_library_series([comic_id]):
        return {"success": False, "status": 409, "error": "%s is already in your library." % row["COMIC"]}

    result = search_service.add_comic(ctx, comic_id, folder=folder)
    if not result.get("success"):
        return result
    want_queued = bool(want and row.get("IssueID"))
    if want_queued:
        series_add.queue_issue_wants([row["IssueID"]])
    return {**result, "want_queued": want_queued}
