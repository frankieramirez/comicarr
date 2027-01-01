#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""What a download client itself says about the grabs it was given.

A file under its final name does not mean that the client is done with it:
SABnzbd and NZBGet run the user's script on the finished folder, and
qBittorrent may still be moving. Only the client knows. Nothing here changes
anything in a client.
"""

from typing import NamedTuple

import requests

from comicarr.app.core import runtime
from comicarr.app.downloads.torrent.contracts import normalize_connection_result

# Not finished. Nothing of it is in the finished folder under its final name.
WORKING = "working"
# Repairing, unpacking, moving or running a script: the finished folder may change.
BUSY = "busy"
# Finished, scripts included.
DONE = "done"
# The client gave up on the download itself.
FAILED = "failed"
# A torrent client reports an error, and does not go on by itself.
STUCK = "stuck"
# Unknown to the client, failed by a script, or finished without a way to tell if a script still runs.
UNCLEAR = "unclear"

_TIMEOUT = 10
# A torrent that waits for its turn or for a person, so that no progress means nothing.
_RESTING = ("queuedDL", "pausedDL", "stoppedDL", "Queued", "Paused", "stopped", "download pending")
# What takes up a place in qBittorrent's queue. One that a person forced does not.
_QBITTORRENT_ACTIVE = ("downloading", "stalledDL", "metaDL")
_NZBGET_WORKING = {"QUEUED", "PAUSED", "DOWNLOADING", "FETCHING"}
# How a torrent client calls a torrent that has all its data.
_COMPLETE = {
    **dict.fromkeys(("uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP"), DONE),
    **dict.fromkeys(("moving", "checkingUP", "checkingResumeData"), BUSY),
    **dict.fromkeys(("Seeding", "Paused", "Queued"), DONE),
    **dict.fromkeys(("Moving", "Checking"), BUSY),
}


class Queued(NamedTuple):
    """A torrent that its client holds back until others are done."""

    # How far the torrents before it are. None when the client has none, or is
    # cut off from the internet: no tracker answers it.
    ahead: frozenset | None


def ask(route, ids, progress=None):
    """The state of each of ``ids``. Raises when the client does not give a usable answer.

    ``progress``, a dict, receives how much there is of each torrent that is
    downloading, and ``Queued`` for one that waits in the queue of qBittorrent
    or Deluge. One that waits for a person is left out. Transmission does not
    count torrents that stand still, so its queue goes on by itself.
    """
    states = dict.fromkeys(ids, UNCLEAR)
    known = [client_id for client_id in ids if client_id]
    if known and route in _CLIENTS:
        states.update(_CLIENTS[route](known, progress))
    return states


def _sabnzbd(ids, _progress):
    config = runtime.current().config
    response = requests.get(
        config.SAB_HOST + "/api",
        # The history also lists the jobs in post-processing. Before 3.2 it takes no ids.
        params={
            "mode": "history",
            "nzo_ids": ",".join(ids),
            "limit": 200,
            "output": "json",
            "apikey": config.SAB_APIKEY,
        },
        verify=config.SAB_VERIFY,
        timeout=_TIMEOUT,
    )
    response.raise_for_status()
    listed = {slot["nzo_id"]: sabnzbd_state(slot) for slot in response.json()["history"]["slots"]}
    return {nzo_id: listed.get(nzo_id, WORKING) for nzo_id in ids}


def sabnzbd_state(slot):
    """The state of one entry of SABnzbd's history."""
    # "loaded" is a job that is still in post-processing.
    if slot["status"] == "Failed" and not slot.get("loaded"):
        # When only the script failed the job, its last line is the message and the file may be good.
        message = str(slot.get("fail_message") or "").strip()
        return FAILED if message and message != str(slot.get("script_line") or "").strip() else UNCLEAR
    return DONE if slot["status"] == "Completed" else BUSY


def _nzbget(ids, _progress):
    from comicarr.app.downloads import nzbget

    server = nzbget.NZBGet(timeout=nzbget.STATUS_TIMEOUT).server
    queued = {str(job["NZBID"]): job["Status"] for job in server.listgroups()}
    states = {i: WORKING if queued[i] in _NZBGET_WORKING else BUSY for i in ids if i in queued}
    if len(states) < len(ids):
        # A job moves here when its scripts have ended.
        ended = {str(job["NZBID"]): job["Status"] for job in server.history(True)}
        for i in ids:
            result = ended.get(i, "").split("/")[0]
            states.setdefault(i, {"SUCCESS": DONE, "FAILURE": FAILED}.get(result, UNCLEAR))
    return states


def _connected(client, *login):
    connection = normalize_connection_result(client.connect(*login))
    if isinstance(connection, dict) and connection.get("status") is False:
        raise ConnectionError(connection["error"])
    return client


def _torrents(hashes, state, script_when_done):
    """Leave finished torrents aside when the client starts a script it does not report on."""
    states = {torrent_hash: state(torrent_hash) for torrent_hash in hashes}
    if DONE in states.values() and script_when_done():
        states = {torrent_hash: UNCLEAR if is_now == DONE else is_now for torrent_hash, is_now in states.items()}
    return states


def _unfinished(torrent_hash, there, state, progress):
    if progress is not None and state not in _RESTING:
        progress[torrent_hash] = there
    return WORKING


def _note_queued(waiting, active, answers, progress):
    """Note the torrents in the client's queue.

    ``active`` is how much there is of each torrent before them, and ``answers``
    says if a tracker of one of these works: then the client is online.
    """
    ahead = frozenset(active.items()) if any(map(answers, active)) else None
    progress.update(dict.fromkeys(waiting, Queued(ahead)))


def _qbittorrent(hashes, progress):
    from comicarr.app.downloads.torrent.clients import qbittorrent

    config = runtime.current().config
    client = _connected(
        qbittorrent.TorrentClient(),
        config.QBITTORRENT_HOST,
        config.QBITTORRENT_USERNAME,
        config.QBITTORRENT_PASSWORD,
    )
    listed = {torrent["hash"].lower(): torrent for torrent in client.list_torrents("|".join(hashes))}

    def state(torrent_hash):
        torrent = listed.get(torrent_hash.lower())
        if torrent is None:
            return UNCLEAR
        if torrent["state"] in ("error", "missingFiles"):
            return STUCK
        if float(torrent["progress"]) < 1:
            return _unfinished(torrent_hash, float(torrent["progress"]), torrent["state"], progress)
        return _COMPLETE.get(torrent["state"], UNCLEAR)

    states = _torrents(hashes, state, lambda: client.client.app_preferences().get("autorun_enabled", True))
    waiting = [h for h in hashes if listed.get(h.lower(), {}).get("state") == "queuedDL"]
    if waiting and progress is not None:
        active = {
            torrent["hash"]: float(torrent["progress"])
            for torrent in client.list_downloading()
            if torrent["state"] in _QBITTORRENT_ACTIVE
        }
        _note_queued(waiting, active, client.a_tracker_works, progress)
    return states


def _transmission(hashes, progress):
    from comicarr.app.downloads.torrent.clients import transmission

    config = runtime.current().config
    client = _connected(
        transmission.TorrentClient(),
        config.TRANSMISSION_HOST,
        config.TRANSMISSION_USERNAME,
        config.TRANSMISSION_PASSWORD,
    )
    listed = {torrent.hashString.lower(): torrent for torrent in client.list_progress(list(hashes))}

    def state(torrent_hash):
        torrent = listed.get(torrent_hash.lower())
        if torrent is None:
            return UNCLEAR
        if torrent.error == 3:
            # On this machine: the disk or the files. 1 and 2 come from a tracker, and another may still answer.
            return STUCK
        if torrent.progress == 100:
            return DONE
        return _unfinished(torrent_hash, torrent.progress, torrent.status, progress)

    return _torrents(hashes, state, lambda: client.conn.get_session().get("script-torrent-done-enabled", True))


def _deluge(hashes, progress):
    from comicarr.app.downloads.torrent.clients import deluge

    config = runtime.current().config
    client = _connected(
        deluge.TorrentClient(), config.DELUGE_HOST, config.DELUGE_USERNAME, config.DELUGE_PASSWORD
    ).client

    waiting = []

    def state(torrent_hash):
        torrent = client.call("core.get_torrent_status", torrent_hash, ["state", "is_finished", "progress"])
        if not torrent:
            return UNCLEAR
        if torrent["state"] == "Queued" and not torrent["is_finished"]:
            waiting.append(torrent_hash)
        if torrent["state"] == "Error":
            return STUCK
        if not torrent["is_finished"]:
            return _unfinished(torrent_hash, torrent["progress"], torrent["state"], progress)
        return _COMPLETE.get(torrent["state"], UNCLEAR)

    states = _torrents(hashes, state, lambda: "Execute" in client.call("core.get_enabled_plugins"))
    if waiting and progress is not None:
        listed = client.call("core.get_torrents_status", {"state": "Downloading"}, ["progress", "tracker_status"])
        active = {torrent_hash: torrent["progress"] for torrent_hash, torrent in listed.items()}
        _note_queued(waiting, active, lambda h: "Announce OK" in str(listed[h].get("tracker_status")), progress)
    return states


# rTorrent and uTorrent do not say if they start a script.
_CLIENTS = {
    "sabnzbd": _sabnzbd,
    "nzbget": _nzbget,
    "qbittorrent": _qbittorrent,
    "transmission": _transmission,
    "deluge": _deluge,
}
