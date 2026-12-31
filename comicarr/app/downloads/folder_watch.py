#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Bring the Folder Monitor forward when a download it waits for has landed.

While a grab sent to a download client is not imported yet, this asks the client
how far it is. Once the client is done, its own scripts included, this lists the
monitored folders every few seconds for a few minutes. It imports nothing
itself: when a new comic has stopped changing it moves the next run of the
``monitor`` job to now. Everything it is not sure about waits for the job's own
interval, and with no grab outstanding nothing here runs at all.

A download that the client gave up on is not waited for: it goes to Needs you.
"""

import datetime
import os
import re
import threading
import time
from dataclasses import dataclass

from sqlalchemy import or_, select

from comicarr.app.common.filesystem import without_torrent_copies
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import issues, nzblog, pipeline_journal
from comicarr.app.downloads import client_state, journal
from comicarr.app.downloads.failed import FAIL_REASON_NEXT_RELEASE

# Also how long a file must keep still, like postprocess_match.wait_until_settled.
LOOK_SECONDS = 10
# After this long, the few minutes the interval adds are a small part of the wait.
WAIT_LIMIT = datetime.timedelta(hours=2)
# The release link that marks a grab as outstanding is written just after the handoff.
_LINK_GRACE = datetime.timedelta(minutes=1)
# The default interval. A longer one was chosen by the user, who wants fewer looks.
_LONGEST_INTERVAL = 5
# The pause between two questions to a client: this share of the newest grab's wait, up to so many seconds.
_ASK_SHARE = 0.05
_ASK_SECONDS = 30
# A client that does not answer gets a rest: qBittorrent bans an address that keeps failing to log in.
_CLIENT_REST = 300
_CLIENT_TRIES = 3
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
        # When a client was first seen to be done with a grab, and the grabs that wait for the interval.
        self._done = {}
        self._left = set()
        # Grabs that a client called failed the last time it was asked.
        self._failed = set()
        # Clients that did not answer: how often in a row, and when to ask again.
        self._silent = {}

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
            grabs, hands_off = outstanding(ctx)
            grabs = self._still_watched(grabs)
            if not grabs:
                with self._lock:
                    if not self._asked:
                        self._thread = None
                        return
                pause = 0
                continue
            began = time.monotonic()
            pause = min(_ASK_SECONDS, _ASK_SHARE * (time.time() - max(grab.sent for grab in grabs)))
            if not hands_off:
                # The first look comes before the clients are done, so what lies there by then is old.
                if not folders or self._clients_done(grabs):
                    self.look(ctx, folders, min(grab.sent for grab in grabs))
                    if not folders:
                        # The Folder Monitor is off or slowed down. A failed download is still worth telling.
                        self._clients_done(grabs)
                if self._done:
                    pause = 0
            pause = max(LOOK_SECONDS, pause, _PAUSE_PER_LOOK * (time.monotonic() - began))

    def _still_watched(self, grabs):
        """Without the grabs that are left to the interval."""
        now = time.monotonic()
        self._left.update(grab for grab, since in self._done.items() if now - since >= _LONGEST_INTERVAL * 60)
        self._left.intersection_update(grabs)
        self._failed.intersection_update(grabs)
        grabs = [grab for grab in grabs if grab not in self._left]
        self._done = {grab: since for grab, since in self._done.items() if grab in grabs}
        return grabs

    def _clients_done(self, grabs):
        """True when a client is done with a grab, and none is at work on another in the finished folder."""
        quiet = True
        for route in sorted({grab.route for grab in grabs}):
            waiting = [grab for grab in grabs if grab.route == route and grab not in self._done]
            if not waiting:
                continue
            tries, rest_until = self._silent.get(route, (0, 0))
            if time.monotonic() < rest_until:
                quiet = False
                continue
            try:
                states = client_state.ask(route, sorted({grab.client_id for grab in waiting}))
            except Exception as e:
                logger.fdebug("[FOLDER-WATCH] %s did not say how far it is: %s" % (route, type(e).__name__))
                quiet = False
                self._silent[route] = tries + 1, time.monotonic() + _CLIENT_REST
                if tries + 1 >= _CLIENT_TRIES:
                    del self._silent[route]
                    self._left.update(waiting)
                continue
            self._silent.pop(route, None)
            for grab in waiting:
                state = states[grab.client_id]
                if state == client_state.FAILED:
                    self._note_failure(grab)
                    continue
                self._failed.discard(grab)
                if state == client_state.DONE:
                    self._done[grab] = time.monotonic()
                elif state == client_state.UNCLEAR:
                    self._left.add(grab)
                elif state == client_state.BUSY:
                    quiet = False
        return quiet and bool(self._done)

    def _note_failure(self, grab):
        """Send a download that failed to Needs you, once the client has said so twice in a row."""
        ctx = runtime.current()
        if ctx.config.FAILED_DOWNLOAD_HANDLING:
            # Failed-download handling takes it from here, as before.
            self._left.add(grab)
        elif grab not in self._failed or ctx.acquisition_workers_blocked:
            self._failed.add(grab)
        else:
            self._left.add(grab)
            _record_failure(grab)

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
            files.extend(folders.setdefault(path, Folder(path)).new_files(since))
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


def _record_failure(grab):
    """Close a failed download the way startup recovery does, unless it was stopped or sent again meanwhile."""
    from comicarr.app.downloads import recovery

    try:
        row = journal.read_one(grab.release_key)
        if not row or row["stage"] != journal.SNATCHED or client_id(row) != grab.client_id:
            return
        payload = journal.load_payload(row["payload_json"])
        reason = recovery.terminalize_failed_completion(row, payload, {"client_gave_up": True})
        then = "Searching for another release" if reason == FAIL_REASON_NEXT_RELEASE else "It is under Needs you"
        if grab.route == "sabnzbd":
            recovery.release_sab_history(grab.client_id, True)
        logger.warn("[FOLDER-WATCH] %s gave up on %s. %s." % (grab.route, row["nzbname"], then))
    except Exception as e:
        logger.error("[FOLDER-WATCH] Could not record that %s failed: %s" % (grab.release_key, type(e).__name__))


@dataclass(frozen=True)
class Grab:
    """A grab that only the Folder Monitor can pick up. ``sent`` is just before it was sent."""

    release_key: str
    route: str
    client_id: str
    sent: float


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


class Folder:
    """What one monitored folder held before the grab (``old``) and what is new. ``folders`` are those it listed."""

    def __init__(self, path):
        self.path = path
        self.old = None
        self.old_folders = 0
        self.fresh = {}
        self.folders = []

    def new_files(self, since):
        """List the names, and read the size and times of the new files only.

        The first listing asks each file when it last changed, so that one that
        landed since the grab counts as new after a restart too.
        """
        first = self.old is None
        old, old_folders, fresh, folders = set(), 0, {}, []
        pending = [(self.path, False)]
        while pending:
            folder, half_done = pending.pop()
            folders.append(folder)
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
        self.old, self.old_folders, self.fresh, self.folders = old, old_folders, fresh, folders
        return list(fresh.values())


def outstanding(ctx, now=None, within=WAIT_LIMIT):
    """``(grabs, hands_off)`` for the grabs that are sent and not imported.

    ``grabs`` are those that only the Folder Monitor can pick up. ``hands_off``
    is True while another download is open that Comicarr imports itself, as its
    own code follows it. A grab older than ``within`` is left out.
    """
    now = now or datetime.datetime.now()
    row = pipeline_journal.c
    rows = db.select_all(
        select(
            row.release_key, row.downloader_type, row.stage, row.issueid, row.updated_date, row.hash, row.payload_json
        ).where(
            row.stage.in_(journal.OPEN_STAGES),
            or_(row.downloader_type == "ddl", row.updated_date >= (now - within).strftime(_DATE_FORMAT)),
        )
    )
    sent = [grab for grab in rows if grab["downloader_type"] not in (None, "", "ddl")]
    if not sent:
        return [], False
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
        if _followed(ctx, grab):
            hands_off = True
        elif grab["stage"] == journal.SNATCHED:
            sent_at = datetime.datetime.strptime(grab["updated_date"], _DATE_FORMAT) - _LINK_GRACE
            waiting.append(Grab(grab["release_key"], grab["downloader_type"], client_id(grab), sent_at.timestamp()))
    return waiting, hands_off


def imported_but_open(ctx, within):
    """The grabs that only the Folder Monitor could pick up, still open though their issue is Downloaded."""
    row = pipeline_journal.c
    since = (datetime.datetime.now() - within).strftime(_DATE_FORMAT)
    grabs = db.select_all(
        select(pipeline_journal).where(
            row.stage == journal.SNATCHED,
            row.downloader_type != "ddl",
            row.issueid != "",
            row.updated_date >= since,
        )
    )
    grabs = [grab for grab in grabs if client_id(grab) and not _followed(ctx, grab)]
    if not grabs:
        return []
    ids = [str(grab["issueid"]) for grab in grabs]
    downloaded = db.select_all(
        select(issues.c.IssueID).where(issues.c.IssueID.in_(ids), issues.c.Status == "Downloaded")
    )
    downloaded = {str(issue["IssueID"]) for issue in downloaded}
    return [grab for grab, issue_id in zip(grabs, ids, strict=True) if issue_id in downloaded]


def _followed(ctx, grab):
    """True while Comicarr itself waits for this download and imports it."""
    pool = ctx.nzb_pool if grab["downloader_type"] in _USENET else ctx.sn_pool
    return pool is not None and pool.is_alive()


def client_id(grab):
    """What the client calls this grab: ``handoff.record_acceptance`` saved it."""
    payload = journal.load_payload(grab["payload_json"]) or {}
    return str(payload.get("nzo_id") or payload.get("NZBID") or payload.get("hash") or grab["hash"] or "")


def _direct_downloads_land_here(config):
    """True when a direct download can be written inside a monitored folder."""
    from comicarr.app.downloads.pp_commands import monitored_folders

    location = getattr(config, "DDL_LOCATION", None)
    if not location or str(location) == "None":
        return False
    location = os.path.join(os.path.normpath(str(location)), "")
    folders = [os.path.join(os.path.normpath(folder), "") for folder in monitored_folders(config)]
    return any(location.startswith(folder) or folder.startswith(location) for folder in folders)
