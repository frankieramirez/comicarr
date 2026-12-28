#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Bring the Folder Monitor forward when a download it waits for has landed.

While a grab sent to a download client is not imported yet, this lists the
monitored folders every few seconds. It imports nothing itself: once a new
comic has stopped changing it moves the next run of the ``monitor`` job to now.
Everything it is not sure about waits for the job's own interval, and with no
grab outstanding nothing here runs at all.
"""

import datetime
import os
import re
import threading
import time

from sqlalchemy import or_, select

from comicarr.app.common.filesystem import without_torrent_copies
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import nzblog, pipeline_journal
from comicarr.app.downloads import journal

# Also how long a file must keep still, like postprocess_match.wait_until_settled.
LOOK_SECONDS = 10
# After this long, the few minutes the interval adds are a small part of the wait.
WAIT_LIMIT = datetime.timedelta(hours=2)
# The release link that marks a grab as outstanding is written just after the handoff.
_LINK_GRACE = datetime.timedelta(minutes=1)
# The default interval. A longer one was chosen by the user, who wants fewer looks.
_LONGEST_INTERVAL = 5
# Pause this many times as long as the look took, so a slow folder is not kept busy.
_PAUSE_PER_LOOK = 20
_MAX_OLD_FOLDERS = 50
_MAX_RUNS_PER_FILE = 3

# The scan reads these to the end and leaves a half-written one alone.
_CHECKED = (".cbz", ".cbr")
# It cannot tell with these, so they get no early run and hold up the others'.
_UNCHECKED = (".pdf", ".cb7")
# Folders in which a client is still at work.
_HALF_DONE = re.compile(r"^_unpack|incomplete|^__admin__$|^(inter|te?mp)$", re.IGNORECASE)

_USENET = {"sabnzbd", "nzbget", "nzb"}
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def grab_sent():
    """Look closely from now on. A failure here must not fail the grab."""
    watch = runtime.current().folder_watch
    if watch is None:
        return
    try:
        watch.start()
    except Exception as e:
        logger.warn("[FOLDER-WATCH] Could not start; the Folder Monitor's interval applies: %s" % e)


class FolderWatch:
    """One thread that lives as long as a grab is outstanding.

    It is a thread of its own, not a scheduled job: every job run is written to
    the database, and a share that stopped answering would keep a job slot. The
    share can only ever hold up this thread, which shutdown does not wait for.
    """

    def __init__(self, monitor):
        self._monitor = monitor
        self._lock = threading.Lock()
        self._thread = None
        self._asked = False

    def start(self):
        with self._lock:
            self._asked = True
            if self._thread is None or not self._thread.is_alive():
                self._thread = runtime.current().background_workers.start(
                    self._run, name="FOLDER-WATCH", daemon=True, drain=False
                )

    def _run(self):
        ctx = runtime.current()
        folders = {}
        pause = 0
        while not ctx.stopping.wait(pause):
            with self._lock:
                self._asked = False
            since, hands_off = outstanding(ctx)
            if since is None:
                with self._lock:
                    if not self._asked:
                        self._thread = None
                        return
                pause = 0
                continue
            began = time.monotonic()
            if not hands_off:
                self.look(ctx, folders, since)
            pause = max(LOOK_SECONDS, _PAUSE_PER_LOOK * (time.monotonic() - began))

    def look(self, ctx, folders, since):
        """List each folder once, and start the monitor if a new comic is ready."""
        from comicarr.app.downloads.pp_commands import monitored_folders

        job = ctx.scheduler.get_job("monitor")
        if getattr(job, "next_run_time", None) is None or ctx.import_lock or ctx.acquisition_workers_blocked:
            return
        if not 0 < int(ctx.config.DOWNLOAD_SCAN_INTERVAL or 0) <= _LONGEST_INTERVAL:
            return
        files = []
        for path in monitored_folders(ctx.config):
            files.extend(folders.setdefault(path, _Folder(path)).new_files(since))
        if not _ready(files):
            return
        monitor = self._monitor
        if monitor.running or time.monotonic() < monitor.rest_until or ctx.api_lock.locked():
            return
        for file in files:
            file.scanned = file.state
            file.runs += 1
        logger.info("[FOLDER-WATCH] A finished download has landed. Running the Folder Monitor now.")
        job.modify(next_run_time=datetime.datetime.now(datetime.timezone.utc))


class _File:
    """A file that landed while a grab was outstanding."""

    def __init__(self, path, half_done):
        self.kind = os.path.splitext(path)[1].lower()
        self.half_done = half_done
        self.state = None
        self.still_since = None
        self.scanned = None
        self.runs = 0

    def note(self, info):
        state = info.st_size, info.st_mtime_ns, info.st_ctime_ns
        if state != self.state:
            self.state, self.still_since = state, time.monotonic()


def _ready(files):
    """True when a new comic can be imported and no other new file is still on its way."""
    now = time.monotonic()
    ready = False
    for file in files:
        if file.scanned == file.state:
            continue
        still = now - file.still_since
        if file.half_done or still < (_LONGEST_INTERVAL * 60 if file.kind in _UNCHECKED else LOOK_SECONDS):
            return False
        if file.kind in _CHECKED and file.state[0] and file.runs < _MAX_RUNS_PER_FILE:
            ready = True
    return ready


class _Folder:
    """What one monitored folder held before the grab (``old``) and what is new."""

    def __init__(self, path):
        self.path = path
        self.old = None
        self.old_folders = 0
        self.fresh = {}

    def new_files(self, since):
        """List the names, and read the size and times of the new files only.

        The first listing asks each file when it last changed, so that one that
        landed since the grab counts as new after a restart too.
        """
        first = self.old is None
        old, old_folders, fresh = set(), 0, {}
        pending = [(self.path, False)]
        while pending:
            folder, half_done = pending.pop()
            try:
                with os.scandir(folder) as entries:
                    entries = list(entries)
            except OSError:
                if folder == self.path:
                    return []
                continue
            for entry in entries:
                try:
                    known = not first and entry.path in self.old
                    if entry.is_dir(follow_symlinks=False):
                        if not without_torrent_copies([entry.name]):
                            continue
                        if first or known:
                            old.add(entry.path)
                            old_folders += 1
                        in_work = half_done or bool(_HALF_DONE.search(entry.name))
                        if not known or in_work or self.old_folders <= _MAX_OLD_FOLDERS:
                            pending.append((entry.path, in_work))
                    elif known:
                        old.add(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        if first and max(info.st_mtime, info.st_ctime) < since:
                            old.add(entry.path)
                            continue
                        file = self.fresh.get(entry.path) or _File(entry.path, half_done)
                        file.note(info)
                        fresh[entry.path] = file
                except OSError:
                    continue
        self.old, self.old_folders, self.fresh = old, old_folders, fresh
        return list(fresh.values())


def outstanding(ctx, now=None):
    """``(since, hands_off)`` for the grabs that are sent and not imported.

    ``since`` is a moment just before the oldest one that only the Folder
    Monitor can pick up, or None. ``hands_off`` is True while another download
    is open that Comicarr imports itself, as its own code follows it.
    """
    now = now or datetime.datetime.now()
    row = pipeline_journal.c
    rows = db.select_all(
        select(row.downloader_type, row.stage, row.issueid, row.updated_date).where(
            row.stage.in_(journal.OPEN_STAGES),
            or_(row.downloader_type == "ddl", row.updated_date >= (now - WAIT_LIMIT).strftime(_DATE_FORMAT)),
        )
    )
    sent = [grab for grab in rows if grab["downloader_type"] not in (None, "", "ddl")]
    if not sent:
        return None, False
    ids = [str(grab["issueid"]) for grab in sent]
    links = db.select_all(select(nzblog.c.IssueID).where(nzblog.c.IssueID.in_(ids + ["S" + i for i in ids])))
    linked = {str(link["IssueID"]) for link in links}
    grace = (now - _LINK_GRACE).strftime(_DATE_FORMAT)

    waiting = []
    hands_off = len(sent) < len(rows) and _direct_downloads_land_here(ctx.config)
    for grab, issue_id in zip(sent, ids, strict=True):
        if not {issue_id, "S" + issue_id} & linked and grab["updated_date"] < grace:
            # Imported by the Folder Monitor, which removes the link but does not close the row.
            continue
        pool = ctx.nzb_pool if grab["downloader_type"] in _USENET else ctx.sn_pool
        if pool is not None and pool.is_alive():
            hands_off = True
        elif grab["stage"] == journal.SNATCHED:
            waiting.append(grab["updated_date"])
    if not waiting:
        return None, hands_off
    oldest = datetime.datetime.strptime(min(waiting), _DATE_FORMAT)
    return (oldest - _LINK_GRACE).timestamp(), hands_off


def _direct_downloads_land_here(config):
    """True when a direct download can be written inside a monitored folder."""
    from comicarr.app.downloads.pp_commands import monitored_folders

    location = getattr(config, "DDL_LOCATION", None)
    if not location or str(location) == "None":
        return False
    location = os.path.join(os.path.normpath(str(location)), "")
    folders = [os.path.join(os.path.normpath(folder), "") for folder in monitored_folders(config)]
    return any(location.startswith(folder) or folder.startswith(location) for folder in folders)
