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
"""

import datetime
import os
import time

from sqlalchemy import or_, select

from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import issues, pipeline_journal
from comicarr.app.downloads import client_state, folder_watch, journal

# The client was done this long before a scan that still took nothing.
_SURE_SECONDS = 120
# How long a finished download may take to get to a monitored folder, by a script or a sync.
_ARRIVAL_SECONDS = 6 * 3600
# A client that does not answer is left alone this long.
_CLIENT_REST = 3600
# A restart looks at what is older.
_WITHIN = datetime.timedelta(days=7)

_USENET = ("sabnzbd", "nzbget", "nzb")
# Needs you entries that are settled when the issue arrives after all.
_NOT_IMPORTED = ("no_matching_issue", "done_signal_without_library_placement")


class LeftBehind:
    """What the Folder Monitor remembers between two scans."""

    def __init__(self):
        # Release keys, and when a client was first seen to be done with them.
        self._done = {}
        self._rest = {}

    def before_scan(self):
        """The grabs a client is no longer at work on: since when that is known, and if it was a success."""
        ctx = runtime.current()
        if ctx.config.POST_PROCESSING is not True or ctx.acquisition_workers_blocked:
            return {}
        grabs, _hands_off = folder_watch.outstanding(ctx, within=_WITHIN)
        known, self._done = self._done, {}
        finished = {}
        for route in sorted({grab.route for grab in grabs}):
            own = [grab for grab in grabs if grab.route == route]
            states = self._ask(route, sorted({grab.client_id for grab in own}))
            for grab in own:
                key = grab.release_key
                if states is None:
                    if key in known:
                        self._done[key] = known[key]
                elif states[grab.client_id] not in (client_state.WORKING, client_state.BUSY):
                    self._done[key] = known.get(key, time.monotonic())
                    # What a script failed, or a torrent client leaves open, gets the longer wait.
                    sure = states[grab.client_id] == client_state.DONE and route in _USENET
                    finished[key] = self._done[key], sure
        return finished

    def _ask(self, route, client_ids):
        if time.monotonic() < self._rest.get(route, 0):
            return None
        try:
            return client_state.ask(route, client_ids)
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
        _close_arrived()


def _settle(row, overdue):
    """Import a finished download from the monitored folder, or say that it never came."""
    from comicarr.app.downloads import postprocessing, recovery, recovery_classify
    from comicarr.app.downloads._postprocess_completion import obligation_already_fulfilled

    if obligation_already_fulfilled(row):
        # Another grab brought the issue.
        return
    payload = journal.load_payload(row["payload_json"]) or {}
    # The same question a restart asks. It changes nothing in the client.
    details = recovery_classify.classify_details(row, payload=payload, keep_history=True)
    unplaced = details["raw_state"] == "unplaced"
    if details["failed"] or not (unplaced or details["verdict"] == recovery_classify.COMPLETE):
        return
    folder, name = details["location"], details["name"]
    is_comic = _is_comic(folder, name)
    if row["downloader_type"] in _USENET and not _is_monitored(folder, is_comic):
        # The client may know the folder by another path. Its name is that of the job.
        folder, is_comic = _find_job(row["nzbname"]), False
    latest = journal.read_one(row["release_key"])
    if (latest["stage"], latest["payload_json"]) != (row["stage"], row["payload_json"]):
        # Stopped or sent again while the client was asked.
        return
    if _is_monitored(folder, is_comic):
        logger.info("[LEFT-BEHIND] Importing %s as the issue it was grabbed for." % row["nzbname"])
        postprocessing.run(
            {
                "nzb_name": name if is_comic else row["nzbname"],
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
    elif overdue:
        logger.warn("[LEFT-BEHIND] %s finished but was never imported. It is under Needs you." % row["nzbname"])
        recovery.quarantine_unplaced_completion(row, payload, details)


def _find_job(name):
    """The only folder called ``name`` in a monitored folder or in one of its categories."""
    from comicarr.app.downloads.pp_commands import monitored_folders

    found = set()
    for root in monitored_folders(runtime.current().config):
        try:
            with os.scandir(root) as entries:
                places = [root, *(entry.path for entry in entries if entry.is_dir())]
        except OSError:
            continue
        found.update(os.path.realpath(path) for place in places if os.path.isdir(path := os.path.join(place, name)))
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


def _close_arrived():
    """Take a download out of Needs you when its issue is in the library after all, as a restart does."""
    from comicarr.app.downloads import recovery

    row = pipeline_journal.c
    told = db.select_all(
        select(pipeline_journal).where(
            row.stage == journal.MANUAL_REVIEW,
            row.fail_reason.in_(_NOT_IMPORTED),
            or_(row.status.is_(None), row.status.notin_(journal.RESOLVED_STATUSES)),
        )
    )
    if not told:
        return
    ids = {str(entry["issueid"]) for entry in told if entry["issueid"]}
    arrived = db.select_all(select(issues.c.IssueID).where(issues.c.IssueID.in_(ids), issues.c.Status == "Downloaded"))
    arrived = {str(issue["IssueID"]) for issue in arrived}
    for entry in told:
        if str(entry["issueid"]) in arrived:
            recovery.close_fulfilled_band_row(entry)
