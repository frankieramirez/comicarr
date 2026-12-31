#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Series that still point at the place the library was in before it moved.

Every series stores its full folder, and the library folders in Settings only
decide where new series go. After a move, or an import from an install with
other paths, the old folders are gone and new downloads are filed in a place
nobody looks at. This module finds the folder of such a series in the library
folders of today, says how many there are, and changes the stored folders when
a person asks for it. It never touches a file and never acts by itself: a share
that is only away for an hour looks the same as one that is gone.

A folder counts as found when it has the same name and holds a file that
Comicarr knows the series by. A series without files follows the others that
were in the same place.
"""

import os
import re
import stat
import threading
import time
from pathlib import PurePath, PureWindowsPath

from sqlalchemy import or_, select, update

from comicarr.app.common.library_roots import configured_library_roots
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, comics, issues, manga_volumes
from comicarr.app.series import location as series_location

# How long a click waits for the disk, and how long an answer from it is good enough for a click.
WAIT_SECONDS = 25
FRESH_SECONDS = 60
MAX_EXAMPLES = 3

_WINDOWS_PATH = re.compile(r"[A-Za-z]:[\\/]|\\\\")
_COMIC_FILE = re.compile(r"\.(cbz|cbr|cb7|cbt|zip|rar|pdf|epub)$", re.IGNORECASE)


class _Look:
    """One look at the disk. ``found`` stays None until it is complete."""

    def __init__(self, key):
        self.key = key
        self.started = time.monotonic()
        self.finished = None
        self.found = None
        self.worker = None


_lock = threading.Lock()
_last = None


def _roots(config):
    return tuple(
        dict.fromkeys(os.path.normpath(root) for root in configured_library_roots(config) if os.path.isabs(root))
    )


def _series_rows():
    rows = db.select_all(
        select(comics.c.ComicID, comics.c.ComicLocation)
        .where(comics.c.ComicLocation.is_not(None))
        .order_by(comics.c.ComicID)
    )
    return [(row["ComicID"], row["ComicLocation"]) for row in rows if row["ComicLocation"] not in ("", "None")]


class _Disk:
    """Folder listings, each asked for once. ``None`` means the disk gave no clear answer."""

    def __init__(self):
        self._listed = {}

    def entries(self, folder):
        """Return {name: is a folder}; a folder that does not exist has no entries."""
        if folder not in self._listed:
            try:
                with os.scandir(folder) as entries:
                    self._listed[folder] = {entry.name: entry.is_dir() for entry in entries}
            except (FileNotFoundError, NotADirectoryError):
                self._listed[folder] = {}
            except (OSError, ValueError):
                self._listed[folder] = None
        return self._listed[folder]

    def is_gone(self, folder):
        try:
            return not stat.S_ISDIR(os.stat(folder).st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except (OSError, ValueError):
            return False

    def is_same(self, left, right):
        try:
            return os.path.samefile(left, right)
        except (OSError, ValueError):
            return False

    def held(self, folder, files):
        """Return those of ``files`` that are in ``folder``, or None when it cannot be read."""
        entries = self.entries(folder)
        if entries is None:
            return None
        held = {
            name for name in files if name in entries or (os.sep in name and os.path.exists(os.path.join(folder, name)))
        }
        if len(held) < len(files):
            # A manga volume is stored by its bare name, also when it is in a folder of its own.
            for name, is_folder in entries.items():
                if is_folder:
                    held |= files & (self.entries(os.path.join(folder, name)) or {}).keys()
        return held


def _is_foreign(path):
    return os.name != "nt" and _WINDOWS_PATH.match(path) is not None


def _parts(path):
    """Split a stored folder into its drive or root and its names; also a Windows folder read on Linux."""
    pure = PureWindowsPath(path) if _is_foreign(path) else PurePath(os.path.normpath(path))
    return pure.parts if pure.anchor else ()


def _is_inside(path, root):
    return path.startswith(os.path.join(root, ""))


def _known_files(folders):
    """Return {ComicID: the files Comicarr stores for it, as paths inside its folder}."""
    known = {comic_id: set() for comic_id in folders}
    few = list(folders) if len(folders) <= 500 else None
    for table, condition in (
        (issues, None),
        (annuals, or_(annuals.c.Deleted.is_(None), annuals.c.Deleted != 1)),
        (manga_volumes, None),
    ):
        stmt = select(table.c.ComicID, table.c.Location).where(table.c.Location.is_not(None))
        if condition is not None:
            stmt = stmt.where(condition)
        if few is not None:
            stmt = stmt.where(table.c.ComicID.in_(few))
        for row in db.select_all(stmt):
            name, comic_id = row["Location"], row["ComicID"]
            if comic_id not in folders or not name:
                continue
            if os.path.isabs(name):
                if not _is_inside(name, folders[comic_id]):
                    continue
                name = os.path.relpath(name, folders[comic_id])
            known[comic_id].add(name)
    return known


def _find_by_files(disk, roots, parts, files):
    """Find the one folder in ``roots`` with the same name, and as much of the path before it as possible."""
    for length in range(len(parts) - 1, 0, -1):
        hits = {}
        for root in roots:
            folder = os.path.join(root, *parts[-length:])
            if (disk.entries(os.path.dirname(folder)) or {}).get(os.path.basename(folder)):
                held = disk.held(folder, files)
                if held:
                    hits[folder] = (root, held)
        if hits:
            if len(hits) > 1:
                return None
            ((folder, (root, held)),) = hits.items()
            return folder, parts[:-length], root, held
    return None


def _holds_no_comics(disk, folder):
    entries = disk.entries(folder)
    return entries is not None and not any(is_dir or _COMIC_FILE.search(name) for name, is_dir in entries.items())


def _find(roots, rows):
    """Return what a person is asked about. Only reads."""
    disk = _Disk()
    # Two names of one library folder are one place.
    places = list({os.path.realpath(root): root for root in reversed(roots)}.values())
    stale = {}
    for comic_id, folder in rows:
        parts = _parts(folder)
        if len(parts) < 2:
            continue
        in_library = any(_is_inside(os.path.normpath(folder), root) for root in roots)
        # Folders that are where they should be cost one listing for each parent.
        if in_library and (disk.entries(os.path.dirname(os.path.normpath(folder))) or {}).get(parts[-1]):
            continue
        gone = _is_foreign(folder) or disk.is_gone(folder)
        if in_library and not gone:
            continue
        stale[comic_id] = (folder, parts, in_library, gone)
    if not stale:
        return {"changes": [], "lost": 0, "left": 0, "examples": []}

    known = _known_files({comic_id: entry[0] for comic_id, entry in stale.items()})
    targets, moves, lost, left = {}, {}, set(), 0
    for comic_id, (folder, parts, _in_library, gone) in stale.items():
        files = known[comic_id]
        if not files:
            continue
        held_there = set() if gone else disk.held(folder, files)
        if held_there is None:
            continue
        hit = _find_by_files(disk, places, parts, files)
        if hit and not gone and disk.is_same(folder, hit[0]):
            continue
        # The old folder still works: only change to a copy that has everything it has.
        if hit and held_there <= hit[3]:
            targets[comic_id] = hit[0]
            if not held_there:
                lost.add(comic_id)
            moves.setdefault(hit[1], {}).setdefault(hit[2], (folder, hit[0]))
        elif hit or not held_there:
            left += 1

    for comic_id, (folder, parts, in_library, gone) in stale.items():
        if known[comic_id] or in_library or not (gone or _holds_no_comics(disk, folder)):
            continue
        for length in range(len(parts) - 1, 0, -1):
            new_roots = moves.get(parts[:length])
            if new_roots:
                if len(new_roots) == 1:
                    targets[comic_id] = os.path.join(next(iter(new_roots)), *parts[length:])
                break

    targets = _without_conflicts(roots, rows, targets)
    used = set(targets.values())
    examples = [pair for by_root in moves.values() for pair in by_root.values() if pair[1] in used]
    return {
        "changes": [(comic_id, stale[comic_id][0], target) for comic_id, target in targets.items()],
        "lost": len(lost & targets.keys()),
        "left": left,
        "examples": [{"old": old, "new": new} for old, new in examples[:MAX_EXAMPLES]],
    }


def _without_conflicts(roots, rows, targets):
    """Drop a folder that is no place for one series: outside the library, a library itself, or taken."""
    if not targets:
        return {}
    folders = {comic_id: folder for comic_id, folder in rows if not _is_foreign(folder)}
    real = series_location._real_folders([*folders.values(), *targets.values()])
    real_roots = [series_location._real(root) for root in roots]
    wanted_by, taken = {}, set()
    for comic_id, folder in rows:
        if comic_id in targets:
            wanted_by.setdefault(real[targets[comic_id]], set()).add(folder)
        elif comic_id in folders:
            taken.add(real[folder])
    return {
        comic_id: target
        for comic_id, target in targets.items()
        if real[target] not in taken
        and len(wanted_by[real[target]]) == 1
        and any(_is_inside(real[target], root) for root in real_roots)
        and not any(root == real[target] or _is_inside(root, real[target]) for root in real_roots)
    }


def _look(fresh=False):
    """Return the last look and whether it belongs to the settings and series of now; start one when needed."""
    global _last
    roots, rows = _roots(runtime.current().config), _series_rows()
    key = (roots, hash(tuple(rows)))

    with _lock:
        last = _last
        if last is not None:
            # One look at a time: on a share that never answers they would pile up.
            if last.worker.is_alive():
                return last, last.key == key
            too_old = fresh and time.monotonic() - (last.finished or last.started) > FRESH_SECONDS
            if last.key == key and not too_old:
                return last, True
        look = _Look(key)

        def run():
            started = time.monotonic()
            found = _find(roots, rows) if roots else {"changes": [], "lost": 0, "left": 0, "examples": []}
            if found["changes"]:
                logger.info(
                    "[MOVED-LIBRARY] %d series point at an old folder and are in the library folders now, for example "
                    "%s. Settings > Media can change them. (%.1f s)"
                    % (
                        len(found["changes"]),
                        " -> ".join(found["changes"][0][1:]),
                        time.monotonic() - started,
                    )
                )
            look.finished = time.monotonic()
            look.found = found

        # It only reads, so a stop does not wait for a share that never answers.
        look.worker = runtime.current().background_workers.start(run, name="MOVED-LIBRARY", daemon=True, drain=False)
        _last = look
        return look, True


def preview(fresh=False):
    """Say how many series can follow. Never waits for the disk: ``looking`` is True until it answered.

    ``lost`` is how many of them have files that are out of reach today, and
    ``left`` how many more were not found, or have files only in the old folder.
    """
    look, current = _look(fresh)
    found = look.found if current else None
    waiting = found is None and look.worker.is_alive() and time.monotonic() - look.started < FRESH_SECONDS
    return {
        "looking": waiting,
        "count": len(found["changes"]) if found else 0,
        "lost": found["lost"] if found else 0,
        "left": found["left"] if found else 0,
        "examples": found["examples"] if found else [],
    }


def follow():
    """Point every series that ``preview`` counts at its folder in the library. Returns how many changed."""
    look, current = _look(fresh=True)
    look.worker.join(WAIT_SECONDS)
    if not current and look.found is not None:
        look, current = _look(fresh=True)
        look.worker.join(WAIT_SECONDS)
    if look.found is None:
        raise series_location.SeriesLocationError(
            "The folders did not answer in time. Try again in a minute.", status=503
        )
    changed = 0
    with series_location._library_writes_paused():
        if look.key[0] != _roots(runtime.current().config):
            raise series_location.SeriesLocationError("The library folders were just changed. Try again.", status=409)
        with db.get_engine().begin() as conn:
            for comic_id, old, new in look.found["changes"]:
                # A series that is refreshing writes its folder back at the end; it is offered again after that.
                changed += conn.execute(
                    update(comics)
                    .where(
                        comics.c.ComicID == comic_id,
                        comics.c.ComicLocation == old,
                        or_(comics.c.Status.is_(None), comics.c.Status != "Loading"),
                    )
                    .values(ComicLocation=new)
                ).rowcount
    for example in look.found["examples"]:
        logger.info("[MOVED-LIBRARY] %(old)s is now %(new)s, and so are the other series of that place" % example)
    logger.info("[MOVED-LIBRARY] %d series use their folder in the library now. No file was changed." % changed)
    return changed
