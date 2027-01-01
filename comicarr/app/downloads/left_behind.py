#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Finish the grabs that the Folder Monitor left behind.

The Folder Monitor goes by file names alone. A download whose file is not
called after its issue stays in the folder, and its issue stays Snatched, until
a restart asks the client about it. This asks after every scan instead. What
the client calls finished and the scans did not take is imported as the issue
it was grabbed for, or shown under Needs you.

A torrent can also stop for good without an end: the client reports an error,
nobody shares it any more, or somebody removed it. That is shown under Needs
you too. Nothing is changed in the client, and the entry goes away if the comic
arrives after all. So is one that waits in a queue which such torrents fill:
qBittorrent and Deluge start a few at a time and may count the dead ones.
"""

import datetime
import os
import time

from sqlalchemy import or_, select

from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, issues, pipeline_journal
from comicarr.app.downloads import client_state, folder_watch, journal
from comicarr.app.downloads.failed import (
    FAIL_REASON_TORRENT_ERROR,
    FAIL_REASON_TORRENT_QUEUED,
    FAIL_REASON_TORRENT_REMOVED,
    FAIL_REASON_TORRENT_STILL,
    FAIL_REASONS_TORRENT,
)

# The client was done this long before a scan that still took nothing.
_SURE_SECONDS = 120
# How long a finished download may take to get to a monitored folder, by a script or a sync.
_ARRIVAL_SECONDS = 6 * 3600
# An error in a torrent client may be cleared by a person before it is told.
_ERROR_SECONDS = 3600
# A torrent that was sent this long ago, and that did not move for this long while Comicarr was running.
_SENT_SECONDS = 24 * 3600
_STILL_SECONDS = 12 * 3600
# One in the client's queue was sent this long ago, and nothing before it moved for ``_STILL_SECONDS``.
_QUEUED_SECONDS = 48 * 3600
# A client that does not answer is left alone this long.
_CLIENT_REST = 3600
# A restart looks at what is older.
_WITHIN = datetime.timedelta(days=7)

_USENET = ("sabnzbd", "nzbget", "nzb")
# A grab sent to a watch folder goes to a client Comicarr knows nothing about.
_CLIENTS = {"nzb": _USENET, "torrent": ("qbittorrent", "transmission", "deluge", "rtorrent", "utorrent")}
# With a folder, a download that is done would be imported within the monitor's default interval.
_NO_FOLDER_GRACE = datetime.timedelta(minutes=5)
# Needs you entries that are settled when the issue arrives after all.
_NOT_IMPORTED = (
    "no_matching_issue",
    "download_unreadable",
    "done_signal_without_library_placement",
    # A restart found that the client had forgotten the download.
    "invalid_recovered_postprocess_command",
    "route_not_restart_safe",
    # A disk that was full, or a share that was gone, for too long.
    "recovery_attempts_exhausted",
    *FAIL_REASONS_TORRENT,
)


class LeftBehind:
    """What the Folder Monitor remembers between two scans."""

    def __init__(self):
        # Release keys, and when a client was first seen to be done with them.
        self._done = {}
        self._rest = {}
        # How much there was of a torrent that is not finished, and since when.
        self._there = {}
        # The torrents that do not go on, and what a person is told about them.
        self._stopped = {}
        self._looked = time.monotonic()
        # How far the torrents before the told ones were in each client's queue.
        self._ahead = {}

    def before_scan(self):
        """The grabs a client is no longer at work on: since when that is known, and if it was a success."""
        ctx = runtime.current()
        self._stopped = {}
        if ctx.config.POST_PROCESSING is not True or ctx.acquisition_workers_blocked:
            return {}
        self._reopen_started()
        grabs, _hands_off = folder_watch.outstanding(ctx, within=_WITHIN)
        passed, self._looked = time.monotonic() - self._looked, time.monotonic()
        known, self._done = self._done, {}
        there, self._there = self._there, {}
        finished = {}
        for route in sorted({grab.route for grab in grabs}):
            own = [grab for grab in grabs if grab.route == route]
            progress = {}
            states = self._ask(route, sorted({grab.client_id for grab in own}), progress)
            for grab in own:
                key = grab.release_key
                if states is None:
                    if key in known:
                        self._done[key] = known[key]
                    if key in there:
                        self._there[key] = _wait_on(there[key], passed)
                elif progress.get(grab.client_id) == client_state.Queued(None):
                    if key in there:
                        self._there[key] = _wait_on(there[key], passed)
                elif states[grab.client_id] == client_state.STUCK or grab.client_id in progress:
                    # A torrent without a figure is one with an error.
                    self._note_progress(grab, progress.get(grab.client_id), there.get(key))
                elif states[grab.client_id] not in (client_state.WORKING, client_state.BUSY):
                    self._done[key] = known.get(key, time.monotonic())
                    # What a script failed, or a torrent client leaves open, gets the longer wait.
                    sure = states[grab.client_id] == client_state.DONE
                    finished[key] = self._done[key], sure
        return finished

    def _note_progress(self, grab, amount, before):
        now = time.monotonic()
        since = before[1] if before and before[0] == amount else now
        self._there[grab.release_key] = amount, since
        if amount is None and now - since >= _ERROR_SECONDS:
            self._stopped[grab] = FAIL_REASON_TORRENT_ERROR
        elif now - since >= _STILL_SECONDS:
            queued = isinstance(amount, client_state.Queued)
            if time.time() - grab.sent >= (_QUEUED_SECONDS if queued else _SENT_SECONDS):
                self._stopped[grab] = FAIL_REASON_TORRENT_QUEUED if queued else FAIL_REASON_TORRENT_STILL

    def _reopen_started(self):
        """Take the torrents that waited in a client's queue out of Needs you when they start, or the queue moves on."""
        row = pipeline_journal.c
        told = db.select_all(
            select(pipeline_journal).where(
                row.stage == journal.FAILED, row.fail_reason == FAIL_REASON_TORRENT_QUEUED, row.status.is_(None)
            )
        )
        routes = {entry["downloader_type"] for entry in told}
        # With nobody told, the queue moves on unseen. What was noted then says nothing later.
        self._ahead = {route: ahead for route, ahead in self._ahead.items() if route in routes}
        for route in sorted(routes):
            own = [(folder_watch.client_id(entry), entry) for entry in told if entry["downloader_type"] == route]
            progress = {}
            states = self._ask(route, sorted({client_id for client_id, _entry in own}), progress) or {}
            queued = {client_id for client_id, amount in progress.items() if isinstance(amount, client_state.Queued)}
            ahead = next((progress[client_id].ahead for client_id in queued), None)
            goes_on = ahead is not None and ahead != self._ahead.get(route, ahead)
            if ahead is not None:
                self._ahead[route] = ahead
            for client_id, entry in own:
                # One that a person paused is not in ``progress``. One that is gone, or finished with a script of
                # its own, is ``UNCLEAR``: it does not wait any more, and ``_settle_torrent`` tells these apart.
                started = client_id in progress and client_id not in queued
                if (
                    started
                    or (goes_on and client_id in queued)
                    or states.get(client_id, client_state.WORKING) != client_state.WORKING
                ):
                    journal.reopen_queued(entry["release_key"], FAIL_REASON_TORRENT_QUEUED)

    def _ask(self, route, client_ids, progress):
        if time.monotonic() < self._rest.get(route, 0):
            return None
        try:
            return client_state.ask(route, client_ids, progress)
        except Exception as e:
            logger.fdebug("[LEFT-BEHIND] %s did not say how far it is: %s" % (route, type(e).__name__))
            self._rest[route] = time.monotonic() + _CLIENT_REST
            return None

    def after_scan(self, finished):
        """Settle what the scan left behind of ``finished``."""
        ctx = runtime.current()
        for key, (since, sure) in finished.items():
            overdue = time.monotonic() - since >= _ARRIVAL_SECONDS
            if ctx.stopping.is_set() or not (overdue or sure and time.monotonic() - since >= _SURE_SECONDS):
                continue
            if overdue:
                # Whatever comes of it, not again at every scan.
                self._done[key] = time.monotonic()
            # Read each time: settling another one takes a while.
            grabs, _hands_off = folder_watch.outstanding(ctx, within=_WITHIN)
            if any(grab.release_key == key for grab in grabs):
                try:
                    _settle(journal.read_one(key), overdue)
                except Exception as e:
                    logger.warn("[LEFT-BEHIND] Could not settle %s: %s" % (key, type(e).__name__))
        if self._stopped:
            grabs, _hands_off = folder_watch.outstanding(ctx, within=_WITHIN)
            for grab in self._stopped.keys() & set(grabs):
                _tell(journal.read_one(grab.release_key), self._stopped[grab])
        close_arrived()
        self._close_imported()

    def _close_imported(self):
        """Close the grabs whose comic is in the library, as a restart does.

        A scan does not know the grab and closes a record of its own. An open
        grab refuses every release of its indexer, so an issue that is wanted
        again would get none. Only the client can say that the grab is over: the
        comic may be another copy, with this one still on its way.
        """
        from comicarr.app.downloads._postprocess_completion import obligation_already_fulfilled

        ctx = runtime.current()
        if ctx.acquisition_workers_blocked:
            return
        rows = folder_watch.imported_but_open(ctx, within=_WITHIN)
        for route in sorted({row["downloader_type"] for row in rows}):
            own = [(folder_watch.client_id(row), row) for row in rows if row["downloader_type"] == route]
            states = self._ask(route, sorted({client_id for client_id, _row in own}), None) or {}
            for client_id, row in own:
                if states.get(client_id) == client_state.DONE and obligation_already_fulfilled(row):
                    journal.close_imported(row)


def _wait_on(noted, passed):
    """``noted`` of a torrent in a queue, without the time in which its client was away or offline."""
    amount, since = noted
    return amount, since + passed if isinstance(amount, client_state.Queued) else since


def _settle(row, overdue):
    """Import a finished download from the monitored folder, or say that it never came."""
    from comicarr.app.downloads import recovery, recovery_classify
    from comicarr.app.downloads._postprocess_completion import obligation_already_fulfilled

    if obligation_already_fulfilled(row):
        # Another grab brought the issue.
        return
    if row["downloader_type"] not in _USENET:
        _settle_torrent(row, overdue)
        return
    payload = journal.load_payload(row["payload_json"]) or {}
    # The same question a restart asks. It changes nothing in the client.
    details = recovery_classify.classify_details(row, payload=payload, keep_history=True)
    unplaced = details["raw_state"] == "unplaced"
    if details["failed"] or not (unplaced or details["verdict"] == recovery_classify.COMPLETE):
        return
    folder, name = details["location"], details["name"]
    is_comic = _is_comic(folder, name)
    if not _is_monitored(folder, is_comic):
        # The client may know the folder by another path. Its name is that of the job.
        folder, is_comic = _find_job(row["nzbname"]), False
    latest = journal.read_one(row["release_key"])
    if (latest["stage"], latest["payload_json"]) != (row["stage"], row["payload_json"]):
        # Stopped or sent again while the client was asked.
        return
    if _is_monitored(folder, is_comic):
        _import(row, payload, folder, name if is_comic else row["nzbname"])
    elif overdue:
        logger.warn("[LEFT-BEHIND] %s finished but was never imported. It is under Needs you." % row["nzbname"])
        recovery.quarantine_unplaced_completion(row, payload, details)


def _import(row, payload, folder, name):
    from comicarr.app.downloads import postprocessing

    logger.info("[LEFT-BEHIND] Importing %s as the issue it was grabbed for." % row["nzbname"])
    postprocessing.run(
        {
            "nzb_name": name,
            "nzb_folder": folder,
            "failed": False,
            "issueid": row["issueid"],
            "comicid": payload.get("comicid"),
            "provider": row["provider"],
            "apicall": True,
            "ddl": False,
            "download_info": payload.get("download_info"),
            "journal_release_key": row["release_key"],
        }
    )


def _settle_torrent(row, overdue):
    """The same for a torrent. Its client names every file, and a restart does not ask about it."""
    from comicarr.app.common.torrent_hash import hex_info_hash
    from comicarr.app.downloads import recovery
    from comicarr.app.downloads.torrent import monitor

    torrent_hash = str(row["hash"] or "")
    if monitor.configured_route() != row["downloader_type"] or not torrent_hash:
        return
    torrent = monitor.probe(hex_info_hash(torrent_hash) if len(torrent_hash) == 32 else torrent_hash)
    if not torrent["reachable"] or (torrent["found"] and not torrent["completed"]):
        return
    latest = journal.read_one(row["release_key"])
    if (latest["stage"], latest["payload_json"]) != (row["stage"], row["payload_json"]):
        # Stopped or sent again while the client was asked.
        return
    if not torrent["found"]:
        if overdue:
            _tell(row, FAIL_REASON_TORRENT_REMOVED)
        return
    payload = journal.load_payload(row["payload_json"]) or {}
    # What a torrent with a folder of its own puts there.
    files = [path for path in torrent["files"] or [] if path]
    inside = [os.path.relpath(path, torrent["folder"]) for path in files if torrent["folder"]]
    tops = {path.split(os.sep)[0] if os.sep in path else None for path in inside}
    own = tops.pop() if len(tops) == 1 else None
    comic = _only_comic(files, inside if own not in (None, os.pardir) else [])
    if comic:
        _import(row, payload, *os.path.split(comic))
    elif overdue:
        logger.warn("[LEFT-BEHIND] %s finished but was never imported. It is under Needs you." % row["nzbname"])
        folder = os.path.join(torrent["folder"], own) if own not in (None, os.pardir) else None
        # Without a folder of its own, Import would look at everybody's files.
        details = {"location": folder if folder and os.path.isdir(folder) else None}
        recovery.quarantine_unplaced_completion(row, payload, details)


def _only_comic(files, inside):
    """The one comic of a finished torrent, where a monitored folder has it, or None.

    The client may know the folder by another path. Then it is looked for by
    ``inside``, the path that starts with the torrent's own folder.
    """
    from comicarr.app.downloads.postprocess_pipeline import DEFAULT_EXTENSIONS
    from comicarr.app.downloads.release_evidence import _NOT_THE_COMIC

    def comics(paths):
        return [p for p in paths if p.lower().endswith(DEFAULT_EXTENSIONS) and not _NOT_THE_COMIC.search(p)]

    found = comics(files)
    if len(found) != 1:
        return None
    if os.path.isfile(found[0]):
        return found[0] if _is_monitored(os.path.dirname(found[0]), True) else None
    return _find_job(comics(inside)[0], os.path.isfile) if inside else None


def _tell(row, reason):
    """Show a torrent that will not arrive under Needs you."""
    from comicarr.app.downloads._postprocess_completion import obligation_already_fulfilled
    from comicarr.app.downloads.failed import terminalize_failed_download

    if obligation_already_fulfilled(row):
        return
    logger.warn("[LEFT-BEHIND] %s: %s. It is under Needs you." % (row["nzbname"], reason))
    terminalize_failed_download(
        row["release_key"],
        reason,
        issueid=row["issueid"],
        provider=row["provider"],
        nzbname=row["nzbname"],
        hash=row["hash"],
        payload=journal.load_payload(row["payload_json"]),
        downloader_type=row["downloader_type"],
    )


def _find_job(name, there=os.path.isdir):
    """The only folder called ``name`` in a monitored folder or in one of its categories."""
    from comicarr.app.downloads.pp_commands import monitored_folders

    found = set()
    for root in monitored_folders(runtime.current().config):
        try:
            with os.scandir(root) as entries:
                places = [root, *(entry.path for entry in entries if entry.is_dir())]
        except OSError:
            continue
        found.update(os.path.realpath(path) for place in places if there(path := os.path.join(place, name)))
    return found.pop() if len(found) == 1 else None


def _is_comic(folder, name):
    """True when the client named the one comic of the job, not just the job."""
    from comicarr.app.downloads.postprocess_pipeline import DEFAULT_EXTENSIONS

    return bool(folder and name) and name.lower().endswith(DEFAULT_EXTENSIONS) and os.path.isfile(f"{folder}/{name}")


def _is_monitored(folder, is_comic):
    """True for a job folder inside a monitored folder.

    The monitored folder itself holds other downloads too, so there it takes
    the file that the client named.
    """
    from comicarr.app.downloads.pp_commands import monitored_folders

    if not folder or not os.path.isdir(folder):
        return False
    folder = os.path.realpath(folder)
    roots = [os.path.realpath(root) for root in monitored_folders(runtime.current().config)]
    return any(folder.startswith(os.path.join(root, "")) or (is_comic and folder == root) for root in roots)


def close_arrived():
    """Take a download out of Needs you when its issue is in the library after all, as a restart does."""
    from comicarr.app.downloads import recovery

    row = pipeline_journal.c
    told = db.select_all(
        select(pipeline_journal).where(
            row.stage.in_(journal.BAND_STAGES),
            or_(*map(row.fail_reason.startswith, _NOT_IMPORTED)),
            or_(row.status.is_(None), row.status.notin_(journal.RESOLVED_STATUSES)),
        )
    )
    if not told:
        return
    ids = {str(entry["issueid"]) for entry in told if entry["issueid"]}
    arrived = {
        str(found["IssueID"])
        for table in (issues, annuals)
        for found in db.select_all(
            select(table.c.IssueID).where(table.c.IssueID.in_(ids), table.c.Status == "Downloaded")
        )
    }
    for entry in told:
        if str(entry["issueid"]) in arrived:
            recovery.close_fulfilled_band_row(entry)


def waits_for_a_folder(config, routes):
    """True when a client was given a download that Comicarr cannot fetch, as no monitored folder is set.

    ``routes`` is the route part of the health answer. Someone who gets the
    downloads into the library another way, with a script of their own or a
    library scan, looks the same until the first one is there. From then on
    this stays False.
    """
    from comicarr.app.downloads.pp_commands import monitored_folders

    clients = [
        client
        for route, names in _CLIENTS.items()
        if routes[route]["enabled"] and routes[route]["imports_finished"] is False
        for client in names
    ]
    if not clients or monitored_folders(config):
        return False
    row = pipeline_journal.c
    grabs = select(row.release_key).join(issues, issues.c.IssueID == row.issueid)
    sent_before = (datetime.datetime.now() - _NO_FOLDER_GRACE).strftime("%Y-%m-%d %H:%M:%S")
    waiting = grabs.where(
        row.stage == journal.SNATCHED,
        row.downloader_type.in_(clients),
        row.updated_date < sent_before,
        issues.c.Status == "Snatched",
    )
    arrived = grabs.where(
        row.downloader_type.in_(sum(_CLIENTS.values(), ())),
        issues.c.Status.in_(("Downloaded", "Archived")),
    )
    return bool(db.select_all(waiting.limit(1))) and not db.select_all(arrived.limit(1))
