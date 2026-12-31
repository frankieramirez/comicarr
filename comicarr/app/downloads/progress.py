#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""How far along each in-flight download is, for Releases and the issue page.

The pipeline journal knows which client each open release went to and the
client's own id for it (SABnzbd ``nzo_id``, NZBGet ``NZBID``, a torrent
hash). This maps what those clients last said back to issue ids. Clients
without a cheap queue read (watch folders, blackhole, rTorrent, uTorrent, DDL)
report no percent rather than a guess.

No page waits for a client. A look at a page starts the next question in the
background and shows the last answer, and the page asks again while something
is downloading. However many pages are open, a client gets one question at a
time, a few seconds apart, and is left alone for a while when it fails.
"""

from __future__ import annotations

import threading
import time

import requests
from sqlalchemy import select

from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import pipeline_journal
from comicarr.app.downloads import journal

_TIMEOUT = 5
_CACHE_SECONDS = 15
_cache_lock = threading.Lock()
_cache: dict = {"at": 0.0, "key": None, "value": None}

_ASK_SECONDS = 10
# After a failure the pause doubles, up to this: qBittorrent bans an address after a few failed logins.
_FAILED_SECONDS = 30
_LEAVE_ALONE_SECONDS = 300
# An answer older than this is not shown.
_OLD_SECONDS = 120


class _Told:
    """What one client said last, and when it may be asked again."""

    def __init__(self):
        self.asking = False
        self.failures = 0
        self.not_before = 0.0
        self.at = 0.0
        self.value: dict = {}


_told_lock = threading.Lock()
_told: dict[str, _Told] = {}

# Journal stages after the client finished: Comicarr is importing the file.
_IMPORTING = (journal.DOWNLOADED, journal.POST_PROCESSING, journal.MOVED)


def _text(value) -> str:
    return "" if value in (None, "None") else str(value).strip()


def _open_rows(issue_ids):
    wanted = sorted({str(i) for i in issue_ids if i})
    if not wanted:
        return {}
    try:
        rows = db.select_all(
            select(
                pipeline_journal.c.issueid,
                pipeline_journal.c.downloader_type,
                pipeline_journal.c.hash,
                pipeline_journal.c.stage,
                pipeline_journal.c.payload_json,
                pipeline_journal.c.updated_date,
            )
            .where(pipeline_journal.c.issueid.in_(wanted))
            .where(pipeline_journal.c.stage.in_(journal.OPEN_STAGES))
            .order_by(pipeline_journal.c.updated_date.desc())
        )
    except Exception as e:
        logger.fdebug("[DOWNLOAD-PROGRESS] Unable to read the journal: %s" % e)
        return {}
    latest = {}
    for row in rows or []:
        latest.setdefault(str(row["issueid"]), row)
    return latest


def _sab_queue(config):
    host = _text(getattr(config, "SAB_HOST", None)).rstrip("/")
    apikey = _text(getattr(config, "SAB_APIKEY", None))
    if not host or not apikey:
        return {}
    response = requests.get(
        host + "/api",
        params={"mode": "queue", "output": "json", "limit": 500, "apikey": apikey},
        timeout=_TIMEOUT,
        verify=bool(getattr(config, "SAB_VERIFY", False)),
        allow_redirects=False,
    )
    slots = ((response.json() or {}).get("queue") or {}).get("slots") or []
    found = {}
    for slot in slots:
        try:
            percent = float(slot.get("percentage"))
        except (TypeError, ValueError):
            continue
        found[str(slot.get("nzo_id"))] = {"percent": percent, "time_left": slot.get("timeleft") or None}
    return found


def _nzbget_queue(config):
    host = _text(getattr(config, "NZBGET_HOST", None)).rstrip("/")
    if not host.startswith(("http://", "https://")):
        return {}
    port = _text(getattr(config, "NZBGET_PORT", None))
    sub = _text(getattr(config, "NZBGET_SUB", None)).strip("/")
    base = "%s:%s" % (host, port) if port else host
    if sub:
        base = "%s/%s" % (base, sub)
    username = _text(getattr(config, "NZBGET_USERNAME", None))
    password = _text(getattr(config, "NZBGET_PASSWORD", None))
    response = requests.get(
        base + "/jsonrpc/listgroups",
        auth=(username, password) if username or password else None,
        timeout=_TIMEOUT,
        allow_redirects=False,
    )
    found = {}
    for group in (response.json() or {}).get("result") or []:
        try:
            total = float(group.get("FileSizeMB") or 0)
            left = float(group.get("RemainingSizeMB") or 0)
        except (TypeError, ValueError):
            continue
        if total > 0:
            found[str(group.get("NZBID"))] = {"percent": max(0.0, min(100.0, (total - left) * 100 / total))}
    return found


def _qbittorrent(config, hashes):
    from comicarr.app.downloads.torrent.clients.qbittorrent import TorrentClient

    client = _connected(TorrentClient(), config, "QBITTORRENT")
    found = {}
    for torrent in client.list_torrents("|".join(sorted(hashes))) or []:
        try:
            progress = float(torrent.get("progress"))
        except (TypeError, ValueError):
            continue
        eta = torrent.get("eta")
        found[str(torrent.get("hash") or "").lower()] = {
            "percent": max(0.0, min(100.0, progress * 100)),
            "time_left": "%ds" % eta if isinstance(eta, int) and 0 < eta < 8640000 else None,
        }
    return found


def _transmission(config, hashes):
    from comicarr.app.downloads.torrent.clients.transmission import TorrentClient

    client = TorrentClient()
    _connected(client, config, "TRANSMISSION")
    return {
        torrent.hashString.lower(): {"percent": float(torrent.progress)}
        for torrent in client.list_progress(sorted(hashes))
    }


def _deluge(config, hashes):
    from comicarr.app.downloads.torrent.clients.deluge import TorrentClient

    connection = _connected(TorrentClient(), config, "DELUGE")
    try:
        listed = connection.call("core.get_torrents_status", {"id": sorted(hashes)}, ["progress"])
    finally:
        connection.disconnect()
    return {key.lower(): {"percent": float(torrent["progress"])} for key, torrent in listed.items() if torrent}


def _connected(client, config, prefix):
    """The adapter's connection; raises when it reports a failure."""
    connection = client.connect(
        *(_text(getattr(config, "%s_%s" % (prefix, name), None)) for name in ("HOST", "USERNAME", "PASSWORD"))
    )
    if isinstance(connection, dict):
        raise ConnectionError(connection.get("error"))
    return connection


# The clients that can say how far a download is, by the name ``handoff.record_acceptance`` saves with a grab.
# A row that a restart rebuilt holds the family alone.
_USENET = {"sabnzbd": "nzo_id", "nzbget": "NZBID"}
_TORRENTS = {"qbittorrent": "hash", "transmission": "hash", "deluge": "hash"}


def _client_of(kind):
    """The client in use that holds a grab of this ``downloader_type``, or None."""
    ctx = runtime.current()
    for family, names in (("nzb", _USENET), ("torrent", _TORRENTS)):
        for name in names:
            if kind in (name, family) and getattr(ctx, "use_%s" % name, False):
                return name
    return None


def _read(client, refs, config):
    if client == "sabnzbd":
        return _sab_queue(config)
    if client == "nzbget":
        return _nzbget_queue(config)
    return {"qbittorrent": _qbittorrent, "transmission": _transmission, "deluge": _deluge}[client](config, refs)


def _last_answer(client, refs, config):
    """What ``client`` said last, and a new question on its way when that is due."""

    def ask():
        value = None
        try:
            value = _read(client, refs, config)
        except Exception as e:
            logger.fdebug("[DOWNLOAD-PROGRESS] %s queue unavailable: %s" % (client, e))
        with _told_lock:
            now = time.monotonic()
            told.asking = False
            if value is None:
                told.not_before = now + min(_FAILED_SECONDS * 2**told.failures, _LEAVE_ALONE_SECONDS)
                told.failures = min(told.failures + 1, 10)
            else:
                told.not_before = now + _ASK_SECONDS
                told.failures, told.at, told.value = 0, now, value

    with _told_lock:
        told = _told.setdefault(client, _Told())
        now = time.monotonic()
        value = told.value if now - told.at < _OLD_SECONDS else {}
        due = not told.asking and now >= told.not_before
        if due:
            told.asking = True
    if due:
        try:
            runtime.current().background_workers.start(ask, name="DOWNLOAD-PROGRESS", daemon=True, drain=False)
        except RuntimeError as e:
            # Shutting down, or no thread to be had: the page does without.
            logger.fdebug("[DOWNLOAD-PROGRESS] %s not asked: %s" % (client, e))
            with _told_lock:
                told.asking = False
    return value


def _client_id(row, payload, *keys):
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return str(value)
        info = payload.get("download_info")
        if isinstance(info, dict) and info.get(key) not in (None, ""):
            return str(info[key])
    return None


def _plans(issue_ids):
    """Which client to ask for each issue, and the client's own id for it."""
    rows = _open_rows(issue_ids)
    plans = {}
    for issue_id, row in rows.items():
        payload = journal.load_payload(row.get("payload_json")) or {}
        kind = _text(row.get("downloader_type")).lower()
        if row.get("stage") in _IMPORTING:
            plans[issue_id] = ("importing", None)
        else:
            client = _client_of(kind)
            ref = None
            if client in _USENET:
                ref = _client_id(row, payload, _USENET[client])
            elif client:
                ref = (_text(row.get("hash")) or _client_id(row, payload, _TORRENTS[client]) or "").lower() or None
            plans[issue_id] = (client, ref)
    return plans


def _compute(plans, config):
    refs = {}
    for client, ref in plans.values():
        if ref:
            refs.setdefault(client, set()).add(ref)
    queues = {client: _last_answer(client, wanted, config) for client, wanted in refs.items()}

    out = {}
    for issue_id, (kind, ref) in plans.items():
        if kind == "importing":
            out[issue_id] = {"phase": "importing", "percent": None, "time_left": None}
            continue
        hit = queues.get(kind, {}).get(ref) if ref else None
        out[issue_id] = {
            "phase": "downloading",
            "percent": round(hit["percent"]) if hit else None,
            "time_left": (hit or {}).get("time_left"),
        }
    return out


def progress_by_issue(issue_ids, *, config=None):
    """``{issue_id: {phase, percent, time_left}}`` for issues with an open download."""
    config = config if config is not None else runtime.current().config
    key = tuple(sorted({str(i) for i in issue_ids or [] if i}))
    if not key or config is None:
        return {}
    now = time.monotonic()
    with _cache_lock:
        plans = _cache["value"] if _cache["key"] == key and now - _cache["at"] < _CACHE_SECONDS else None
    if plans is None:
        plans = _plans(key)
        with _cache_lock:
            _cache.update(at=now, key=key, value=plans)
    return _compute(plans, config)


def reset_cache():
    with _cache_lock:
        _cache.update(at=0.0, key=None, value=None)
    with _told_lock:
        _told.clear()
