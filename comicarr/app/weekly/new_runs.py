#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""New runs of followed series, found in the saved pull lists.

A publisher that restarts a series with a new #1 gives it a new ComicVine
series, so the run in the library gets no more issues. The pull list has the
new run under the same title. This tells about it and asks no provider. A
person adds the run or hides it; nothing is added here by itself.

A run that comes back under another title is not told: the pull list does not
say that it continues the followed one.
"""

import datetime
import os
import re
import threading

from comicarr.app.common.library_roots import additional_library_roots, configured_library_roots
from comicarr.app.core import logger, runtime
from comicarr.app.core.workers import queued_series
from comicarr.app.weekly import queries as weekly_queries

# Releases tells about a new run for this long after its first release, the page of the followed series for longer.
RELEASES_DAYS = 56
SERIES_DAYS = 730
# A title that comes back later than this after the last issue in the library is not offered.
GAP_DAYS = 400
# So many hidden runs are remembered, the newest ones.
HIDDEN_KEPT = 200
_BOOKS = ("TPB", "HC", "GN")

_HIDE_LOCK = threading.Lock()


def _day(value):
    try:
        return datetime.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _year(value):
    match = re.search(r"\d{4}", str(value or ""))
    return int(match.group()) if match else None


def _number(value):
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _publisher(value):
    return re.sub(r"comics|publishing|entertainment|[^a-z0-9]", "", (value or "").lower())


def _is_new_run(row, followed):
    """Whether a pull-list row with the title of a followed series is a later run of it."""
    began, followed_began = _year(row["seriesyear"]), _year(followed["ComicYear"])
    out, last = _day(row["SHIPDATE"]), _day(followed["LatestDate"])
    if None in (began, followed_began, out, last) or (out - last).days > GAP_DAYS or began < followed_began:
        return False
    ours, theirs = _publisher(followed["ComicPublisher"]), _publisher(row["PUBLISHER"])
    if (ours and theirs and ours != theirs) or (row["format"] or "") in _BOOKS:
        return False
    if row["ComicID"] and began > followed_began:
        return True
    # Metron gives no ComicVine id and can date the followed run itself a year later, and ComicVine can list one run
    # twice with the same year. Such a row has to be later and count from the start again.
    number, latest = _number(row["ISSUE"]), _number(followed["LatestIssue"])
    if (began == followed_began and not row["ComicID"]) or out <= last or None in (number, latest):
        return False
    return number <= 3 and number < latest


def _title_key(row):
    """Name a run without a ComicVine id. Plain letters: the settings file gives ``%`` a meaning."""
    return "%s-%s" % (re.sub(r"\W", "", row["DynamicName"]), _year(row["seriesyear"]))


def _hidden():
    return [key for key in (runtime.current().config.HIDDEN_NEW_RUNS or "").split(",") if key]


def _being_added():
    """ComicIDs whose add waits or runs."""
    process = runtime.current()
    return {process.series_being_added, *(item["comicid"] for item in queued_series(process.add_list))}


def find(comic_id=None, today=None):
    """Runs on the saved pull lists that follow an active series in the library, newest first.

    Each has its first release there and the newest run in the library, as ``follows``. ``comic_id``
    limits it to the new runs of one series.
    """
    since = (today or datetime.date.today()) - datetime.timedelta(days=SERIES_DAYS)
    found = weekly_queries.get_same_titles(since.isoformat(), comic_id)
    newest = {}
    for series in found["series"]:
        held = newest.get(series["DynamicComicName"])
        if held is None or (_year(series["ComicYear"]) or 0) > (_year(held["ComicYear"]) or 0):
            newest[series["DynamicComicName"]] = series
    being_added = _being_added() if found["rows"] else ()
    runs = {}
    for row in found["rows"]:
        followed = newest.get(row["DynamicName"])
        if followed is None or followed["Status"] != "Active" or (comic_id and followed["ComicID"] != comic_id):
            continue
        key = row["ComicID"] or _title_key(row)
        if key in runs or key in being_added or not _is_new_run(row, followed):
            continue
        runs[key] = {
            "key": key,
            "title_key": _title_key(row),
            "comic_id": row["ComicID"],
            "name": row["COMIC"],
            "year": str(_year(row["seriesyear"])),
            "issue": row["ISSUE"],
            "date": str(row["SHIPDATE"])[:10],
            "follows": {
                "comic_id": followed["ComicID"],
                "name": followed["ComicName"],
                "year": str(_year(followed["ComicYear"])),
            },
        }
    return sorted(runs.values(), key=lambda run: run["date"], reverse=True)


def told(comic_id=None, today=None):
    """What a page shows: the runs nobody hid, on Releases only those that began lately."""
    today = today or datetime.date.today()
    hidden = set(_hidden())
    runs = [run for run in find(comic_id, today) if hidden.isdisjoint((run["key"], run["title_key"]))]
    if not comic_id:
        begin = (today - datetime.timedelta(days=RELEASES_DAYS)).isoformat()
        runs = [run for run in runs if run["date"] >= begin]
    return {"runs": [{k: v for k, v in run.items() if k != "title_key"} for run in runs], "wants": _wants()}


def hide(key):
    """Never tell about this run again. False when no pull list has it."""
    with _HIDE_LOCK:
        hidden = _hidden()
        if key in hidden:
            return True
        if all(run["key"] != key for run in find()):
            return False
        kept = ",".join([*hidden, key][-HIDDEN_KEPT:])
        if runtime.current().config.writeconfig_values({"hidden_new_runs": kept}) is False:
            raise OSError("the settings file could not be written")
    return True


def _wants():
    """Whether new issues of a followed series become Wanted, and so those of a run that is added here."""
    config = runtime.current().config
    return bool(config.AUTOWANT_UPCOMING or config.AUTOWANT_ALL)


def _folder(run, followed_id):
    """The folder for a run whose followed one is in an additional library root, or None for the automatic folder."""
    from comicarr.app.series import location, queries

    config = runtime.current().config
    followed = queries.get_series_location(followed_id) or {}
    held, main = followed.get("ComicLocation"), config.DESTINATION_DIR
    if not held or not main:
        return None
    roots = [root for root in configured_library_roots(config) if _within(held, root)]
    root = max(roots, key=lambda path: len(os.path.normpath(path)), default=None)
    if root is None or root not in additional_library_roots(config):
        return None
    folder = location.default_series_location(
        {**followed, "ComicYear": run["year"], "ComicVersion": None, "Type": "Print", "Corrected_Type": None}
    )
    if not folder or not _within(folder, main):
        return None
    try:
        return location.validate_series_folder(os.path.join(root, os.path.relpath(folder, main)), config)
    except location.SeriesLocationError as e:
        logger.info("[NEW-RUN] %s (%s) gets the automatic folder: %s" % (run["name"], run["year"], e))
        return None


def _within(path, root):
    return os.path.normpath(path).startswith(os.path.join(os.path.normpath(root), ""))


def add(ctx, key):
    """Add a told run beside the followed one: same library root, and its issues Wanted when new issues are."""
    from comicarr.app.search import service as search_service

    run = next((run for run in find() if run["key"] == key), None)
    if run is None:
        return {"success": False, "status": 409, "error": "This run is already in your library or being added."}
    if not run["comic_id"]:
        return {"success": False, "status": 422, "error": "%s has no ComicVine id. Search for it." % run["name"]}
    folder = _folder(run, run["follows"]["comic_id"])
    result = search_service.add_comic(ctx, run["comic_id"], folder=folder, want=_wants())
    return {**result, "want_queued": _wants()} if result.get("success") else result
