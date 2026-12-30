#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Run the import inbox scan soon after new files have landed, not at its next interval.

It imports nothing itself. When new comics have stopped changing it moves the
next run of the ``importinbox`` job to now, and the scan decides what to take.
"""

import datetime
import os
import time

from comicarr.app.core import job_history, logger, runtime
from comicarr.app.core.jobs import JOBS
from comicarr.app.downloads.folder_watch import Folder
from comicarr.app.imports import importinbox
from comicarr.app.imports.arriving import SETTLE_SECONDS, UNFINISHED_SECONDS, changed_just_now
from comicarr.app.imports.scanutil import COMIC_EXTENSIONS

_JOB = "importinbox"
LOOK_SECONDS = 30
# A look asks the folders when they changed, which leaves a sleeping disk alone. Some systems that
# join several disks answer for one of them only, so the names are listed this often in any case.
_LIST_SECONDS = 300
# Files that landed wait this long for others that are still changing, so that a batch is one scan.
_BATCH_SECONDS = 300
# Pause this many times as long as the look took, so a slow share is not kept busy.
_PAUSE_PER_LOOK = 20
_MAX_RUNS_PER_FILE = 3


def watch():
    """Look at the inbox until Comicarr stops. Runs in a thread that shutdown does not wait for."""
    ctx = runtime.current()
    inbox = _Inbox(_last_run())
    pause = LOOK_SECONDS
    while not ctx.stopping.wait(pause):
        began = time.monotonic()
        pause = LOOK_SECONDS
        try:
            if inbox.look(ctx):
                pause = SETTLE_SECONDS
        except Exception as e:
            logger.fdebug("[INBOX-WATCH] Could not look: %s" % e)
        pause = max(pause, _PAUSE_PER_LOOK * (time.monotonic() - began))


def _last_run():
    name = JOBS[_JOB].name
    return (job_history.read_many([name]).get(name) or {}).get("prev_run_timestamp")


class _Inbox:
    """``since``: what changed later than this counts as new in the first look after a start."""

    def __init__(self, since=None):
        self._since = float(since) - SETTLE_SECONDS if since else None
        self._folder = None
        self._times = None
        self._list_at = 0

    def look(self, ctx):
        """Start the scan if new comics are ready. True when some are not yet, so look again soon."""
        path = ctx.config.IMPORT_DIR
        if not path or int(ctx.config.IMPORT_SCAN_INTERVAL or 0) <= 0 or ctx.acquisition_workers_blocked:
            self._folder = self._since = None
            return False
        job = ctx.scheduler.get_job(_JOB)
        if job is None:
            return False
        if job.next_run_time is None:
            # The folder was set while Comicarr runs. The job is paused at a start without one.
            job.resume()
        if self._folder is None or self._folder.path != path:
            if self._folder is not None or self._since is None:
                # What was on its way when the folder was set, or at a first start, is new too.
                self._since = time.time() - LOOK_SECONDS - SETTLE_SECONDS
            self._folder, self._times = Folder(path), None
        self._list()

        new = self._new_files()
        now = time.monotonic()
        moving, landed = [], []
        for file in new:
            if now - file.still_since < SETTLE_SECONDS or _just_changed(file):
                moving.append(file)
            elif file.kind in COMIC_EXTENSIONS and file.state[0]:
                landed.append(file)
        if not landed or (moving and now - min(file.still_since for file in landed) < _BATCH_SECONDS):
            return bool(moving)
        if importinbox.is_scanning():
            return False
        for file in landed:
            file.scanned = file.state
            file.runs += 1
        logger.info("[INBOX-WATCH] %s new file(s) have landed in the import inbox. Scanning it now." % len(landed))
        job.modify(next_run_time=datetime.datetime.now(datetime.timezone.utc))
        return bool(moving)

    def _list(self):
        """List the names, unless no folder changed and no new file is waited for."""
        folder = self._folder
        times = {path: _changed(path) for path in folder.folders}
        waiting = folder.old is None or folder.fresh
        if times == self._times and not waiting and time.monotonic() < self._list_at:
            return
        folder.new_files(self._since)
        self._times = times if times.keys() == set(folder.folders) else None
        self._list_at = time.monotonic() + _LIST_SECONDS

    def _new_files(self):
        """The new files that no scan has seen as they are now. Those that will not matter again become old."""
        folder = self._folder
        new = []
        for path, file in list(folder.fresh.items()):
            still = time.monotonic() - file.still_since
            seen = file.scanned == file.state or file.runs >= _MAX_RUNS_PER_FILE
            if (
                file.half_done
                or (file.kind not in COMIC_EXTENSIONS and still >= SETTLE_SECONDS)
                or ((seen or not file.state[0]) and still >= UNFINISHED_SECONDS)
            ):
                folder.old.add(path)
                del folder.fresh[path]
            elif not seen:
                new.append(file)
        return new


def _just_changed(file):
    _size, mtime, ctime = file.state
    return changed_just_now(mtime / 1e9, ctime / 1e9)


def _changed(folder):
    try:
        return os.stat(folder).st_mtime_ns
    except OSError:
        return None
