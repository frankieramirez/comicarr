#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tell the enabled notifiers what needs a person (``NOTIFY_NEEDS_YOU``).

``tell`` runs after the hourly connection check. It looks for downloads under
Needs you, for an indexer or download client that keeps failing, and for a
library folder that is gone, and sends one message for all that is new. What
goes away within the hour is never told. What was told is kept in a file, so
that a restart does not tell it again.

The text holds names and fixed phrases only: no paths, addresses or errors.
"""

import json
import os
import re
import threading
import time

from sqlalchemy import select

from comicarr.app.common.library_roots import configured_library_roots
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics
from comicarr.app.notifications import service

TOLD_FILE = "told_trouble.json"
# A little less than the time between two checks, so that the second one tells.
WAIT = 55 * 60
# How long something that is over is remembered. A connection that comes and
# goes is told once a day at most, and a download that failed again not twice.
KEEP_OUTAGE = 24 * 60 * 60
KEEP_DOWNLOAD = 30 * KEEP_OUTAGE
LINES = 5
# Seconds a library folder may take to answer. A dead share can hang for good.
LOOK_TIMEOUT = 60

_DOWNLOAD = "download:"
# One thing to put right, however many downloads wait for it. They come under Needs you one
# by one over weeks, so it is told once, until none is left.
_ONE_CAUSE = ("torrent_queue_stands_still",)
_lock = threading.Lock()
_first_seen: dict = {}
_look = None


def tell(connections) -> None:
    """Send one message about everything new that has been wrong for an hour. ``connections`` are the checked rows."""
    context = runtime.current()
    if context.stopping.is_set():
        return
    try:
        with _lock:
            if not _wanted(context.config):
                _forget()
                return
            text = _news(connections)
        if text:
            values = ("Comicarr needs you", text)
            service.send_later(service.broadcast, *values, keep=("notice", values))
    except Exception as e:
        logger.warn("[NOTIFICATION] Unable to tell what needs a person: %s" % e)


def _wanted(config) -> bool:
    return getattr(config, "NOTIFY_NEEDS_YOU", False) is True and any(
        getattr(config, "%s_ENABLED" % name, False) for name in service.SERVICES
    )


def _news(connections):
    from comicarr.app import attention

    outages = _outages(connections)
    groups = attention.read().groups
    downloads = {_mark(group, member) for group in groups for member in group.members}
    found = downloads.union(outages)
    now = time.time()
    told = _read_told()
    if told is None:
        # What waited before this was switched on is not news.
        told = dict.fromkeys(downloads, now)
    for mark in _first_seen.keys() - found:
        del _first_seen[mark]
    due = {mark for mark in found if mark not in told and now - _first_seen.setdefault(mark, now) >= WAIT}

    lines = [(line, 1) for mark, line in outages.items() if mark in due]
    news: dict = {}
    for group in groups:
        # Downloads without a known series would each be a group of their own.
        series = None if group.base_reason in _ONE_CAUSE else group.comic_id
        new = news.setdefault((series, group.reason_phrase), (group.series_label, []))[1]
        new += [member.issue_label for member in group.members if _mark(group, member) in due]
    for (comic_id, reason), (series, new) in news.items():
        if len(new) == 1:
            lines.append(("%s: %s" % (_name(new[0]), reason), 1))
        elif new:
            series = "%s, " % _name(series) if comic_id else ""
            lines.append(("%s%s downloads: %s" % (series, len(new), reason), len(new)))

    told.update(dict.fromkeys(due, now))
    # Saved before the message goes out: better one lost than the same one every hour.
    _save_told({mark: at for mark, at in told.items() if mark in found or now - at < _keep_for(mark)})
    text = [line for line, _count in lines[:LINES]]
    if more := sum(count for _line, count in lines[LINES:]):
        text.append("and %s more" % more)
    return "\n".join(text)


def _mark(group, member) -> str:
    return "cause:" + group.base_reason if group.base_reason in _ONE_CAUSE else _DOWNLOAD + member.release_key


def _outages(connections):
    found = {}
    for row in connections:
        if row["kind"] not in ("client", "indexers") or row["ok"] is not False:
            continue
        mark, label = "connection:%s" % row["key"], row["label"]
        if row.get("responding"):
            # One row stands for every indexer. One that is away must not hide that all are, later on.
            mark, label = mark + ":some", "%s of %s indexers" % (row["count"] - row["responding"], row["count"])
        found[mark] = "%s: the connection has failed for an hour or more" % label
    if _library_is_gone():
        found["library"] = "A library folder is empty or does not answer. Is its disk connected?"
    return found


def _library_is_gone() -> bool:
    """Whether a library folder that should hold comics holds nothing. An unmounted disk leaves it empty."""
    global _look
    roots = [root for root in configured_library_roots(runtime.current().config) if _lists_files(root)]
    if not roots:
        return False
    if _look is not None and _look.is_alive():
        return True
    empty = []
    _look = runtime.current().background_workers.start(
        lambda: empty.append(any(_is_empty(root) for root in roots)), name="LIBRARY-LOOK", daemon=True, drain=False
    )
    _look.join(LOOK_TIMEOUT)
    return empty[0] if empty else True


def _lists_files(root) -> bool:
    inside = comics.c.ComicLocation.startswith(os.path.join(root, ""), autoescape=True)
    return db.select_one(select(comics.c.ComicID).where(comics.c.Have > 0, inside).limit(1)) is not None


def _is_empty(root) -> bool:
    try:
        with os.scandir(root) as entries:
            return all(entry.name.startswith(".") for entry in entries)
    except PermissionError:
        return False
    except OSError:
        return True


def _name(label) -> str:
    """A label without the folders of a path, when a download was only known by where it is."""
    label = str(label)
    if re.match(r"/|\\\\|[A-Za-z]:[\\/]", label):
        label = re.split(r"[\\/]", label.rstrip("\\/"))[-1]
    return label if len(label) <= 100 else label[:99] + "…"


def _keep_for(mark) -> int:
    return KEEP_DOWNLOAD if mark.startswith(_DOWNLOAD) else KEEP_OUTAGE


def _told_path() -> str:
    return os.path.join(runtime.current().data_dir, TOLD_FILE)


def _read_told():
    """What was told, and when. None before the first look."""
    try:
        with open(_told_path(), encoding="utf-8") as f:
            return {str(mark): float(at) for mark, at in json.load(f).items()}
    except (FileNotFoundError, ValueError, TypeError, AttributeError):
        return None


def _save_told(told) -> None:
    path = _told_path()
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(told, f)
    os.replace(path + ".tmp", path)


def _forget() -> None:
    """While this is off, start over: what comes up now is not news when it is switched on."""
    _first_seen.clear()
    try:
        os.remove(_told_path())
    except FileNotFoundError:
        pass
