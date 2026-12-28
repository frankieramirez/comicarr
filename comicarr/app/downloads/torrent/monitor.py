#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Read a torrent's state from whichever client is configured.

One normalised shape for all five clients, so callers stop reading
client-specific keys. Every client's own ``get_torrent`` returns something
different -- Deluge speaks libtorrent field names, qBittorrent returns raw Web
API payloads, uTorrent returns a subset -- and only rTorrent and Deluge were
ever wired into the monitor path. A torrent snatched through any of the other
three could not be monitored or recovered at all.

The distinction this module exists to preserve is **unreachable** (the client
did not answer) versus **absent** (the client answered and does not have this
hash). Collapsing them makes recovery abandon live downloads, so every failure
path here is explicit about which one it is.

Note that all five adapters report a connection failure as a *truthy*
``{"status": False, ...}`` mapping, so the common ``if not client.connect(...)``
idiom silently treats a dead client as connected. Everything here routes through
``normalize_connection_result``.
"""

import os

from comicarr.app.core import logger, runtime
from comicarr.app.downloads.torrent.contracts import normalize_connection_result

_TORRENT_FIELDS = (
    "hash",
    "name",
    "folder",
    "completed",
    "files",
    "label",
    "total_filesize",
    "upload_total",
    "download_total",
    "ratio",
    "time_started",
)


def unreachable(reason):
    """The configured client could not be queried. Never means 'not present'."""
    return {"reachable": False, "found": False, "reason": str(reason)}


def absent(torrent_hash):
    """The client answered and does not hold this hash."""
    return {"reachable": True, "found": False, "hash": torrent_hash}


def _found(torrent_hash, finished_waiting=(), **fields):
    result = {"reachable": True, "found": True, "hash": torrent_hash}
    if finished_waiting:
        result["finished_waiting"] = finished_waiting
    for key in _TORRENT_FIELDS:
        result.setdefault(key, fields.get(key))
    return result


_DOWNLOADER_ROUTES = {
    1: "utorrent",
    2: "rtorrent",
    3: "transmission",
    4: "deluge",
    5: "qbittorrent",
}


def route_for_downloader(downloader):
    """Route for a TORRENT_DOWNLOADER value, or None when nothing can be polled."""
    try:
        return _DOWNLOADER_ROUTES.get(int(downloader or 0))
    except (TypeError, ValueError):
        return None


def is_monitorable_downloader(downloader):
    """Whether a TORRENT_DOWNLOADER value yields an identity ``probe()`` can poll.

    The snatched-queue producer (``comicarr/app/search/engine.py``) and the consumer that
    drains it (the ``sn_pool`` worker) must agree on this, or
    releases pile up on a queue nothing reads.
    """
    return route_for_downloader(downloader) is not None


def configured_route():
    """Return the torrent client route in use, or None when none is monitorable."""
    if runtime.current().use_rtorrent:
        return "rtorrent"
    if runtime.current().use_deluge:
        return "deluge"
    if runtime.current().use_qbittorrent:
        return "qbittorrent"
    if runtime.current().use_transmission:
        return "transmission"
    if runtime.current().use_utorrent:
        return "utorrent"
    return None


def _finished_among(waiting, rows, read):
    """Which of ``waiting`` the client's own list shows as finished.

    Good only for choosing what to probe next, so a row that cannot be read
    counts as unfinished. ``read`` returns a row's hash and whether it is done.
    """
    finished = set()
    for row in rows:
        try:
            torrent_hash, done = read(row)
            if done:
                finished.add(torrent_hash.lower())
        except Exception:
            continue
    return finished.intersection(waiting)


def _probe_rtorrent(torrent_hash, waiting):
    from comicarr.app.downloads.torrent.clients import rtorrent

    try:
        info = rtorrent.send_or_check(torrent_hash, check=True)
    except Exception as e:
        return unreachable(e)
    if not info:
        return absent(torrent_hash)
    return _found(
        torrent_hash,
        name=info.get("name"),
        folder=info.get("folder"),
        completed=bool(info.get("completed")),
        files=info.get("files") or [],
        label=info.get("label"),
        total_filesize=info.get("total_filesize"),
        upload_total=info.get("upload_total"),
        download_total=info.get("download_total"),
        ratio=info.get("ratio"),
        time_started=info.get("time_started"),
        finished_waiting=_finished_among(waiting, info.get("listed") or [], lambda row: (row[0], row[1])),
    )


def _probe_deluge(torrent_hash, _waiting):
    from comicarr.app.downloads.torrent.clients import deluge

    client = deluge.TorrentClient()
    conn = normalize_connection_result(
        client.connect(
            runtime.current().config.DELUGE_HOST,
            runtime.current().config.DELUGE_USERNAME,
            runtime.current().config.DELUGE_PASSWORD,
        )
    )
    if isinstance(conn, dict) and conn.get("status") is False:
        return unreachable(conn.get("error", "deluge did not connect"))

    info = client.get_torrent(torrent_hash)
    if not info:
        try:
            client.conn.call("daemon.info")
        except Exception as e:
            return unreachable(e)
        return absent(torrent_hash)

    folder = info.get("save_path")
    files = [f.get("path") for f in (info.get("files") or []) if isinstance(f, dict)]
    return _found(
        torrent_hash,
        name=info.get("name"),
        folder=folder,
        completed=bool(info.get("is_finished")),
        files=[_join(folder, path) for path in files],
        label=info.get("label"),
        total_filesize=info.get("total_size"),
        upload_total=info.get("total_uploaded"),
        download_total=info.get("total_payload_download"),
        ratio=info.get("ratio"),
        time_started=info.get("time_added"),
    )


def _probe_qbittorrent(torrent_hash, waiting):
    from comicarr.app.downloads.torrent.clients import qbittorrent

    client = qbittorrent.TorrentClient()
    conn = normalize_connection_result(
        client.connect(
            runtime.current().config.QBITTORRENT_HOST,
            runtime.current().config.QBITTORRENT_USERNAME,
            runtime.current().config.QBITTORRENT_PASSWORD,
        )
    )
    if isinstance(conn, dict) and conn.get("status") is False:
        return unreachable(conn.get("error", "qbittorrent did not connect"))

    def entry_in(listing):
        return next((t for t in listing or [] if str(t.get("hash", "")).lower() == torrent_hash.lower()), None)

    listing, entry = [], None
    if waiting:
        try:
            listing = client.list_torrents("|".join([torrent_hash, *waiting]))
            entry = entry_in(listing)
        except Exception as e:
            logger.fdebug("[TORRENT-MONITOR] qbittorrent did not list the waiting torrents: %s" % e)
    if entry is None:
        try:
            entry = entry_in(client.list_torrents(torrent_hash))
        except Exception as e:
            return unreachable(e)
    if entry is None:
        return absent(torrent_hash)

    folder = entry.get("save_path") or entry.get("content_path")
    try:
        files = [_join(folder, f.get("name")) for f in client.torrent_files(torrent_hash) or [] if f.get("name")]
    except Exception:
        files = []

    return _found(
        torrent_hash,
        name=entry.get("name"),
        folder=folder,
        completed=float(entry.get("progress") or 0) >= 1,
        files=files,
        label=entry.get("category"),
        total_filesize=entry.get("size"),
        upload_total=entry.get("uploaded"),
        download_total=entry.get("downloaded"),
        ratio=entry.get("ratio"),
        time_started=entry.get("added_on"),
        finished_waiting=_finished_among(waiting, listing, lambda t: (t["hash"], float(t["progress"]) >= 1)),
    )


def _probe_transmission(torrent_hash, waiting):
    from comicarr.app.downloads.torrent.clients import transmission

    client = transmission.TorrentClient()
    conn = normalize_connection_result(
        client.connect(
            runtime.current().config.TRANSMISSION_HOST,
            runtime.current().config.TRANSMISSION_USERNAME,
            runtime.current().config.TRANSMISSION_PASSWORD,
        )
    )
    if isinstance(conn, dict) and conn.get("status") is False:
        return unreachable(conn.get("error", "transmission did not connect"))

    listing, torrent = [], None
    if waiting:
        try:
            listing = client.list_progress([torrent_hash, *waiting])
            torrent = next((t for t in listing if t.hashString == torrent_hash), None)
        except Exception as e:
            logger.fdebug("[TORRENT-MONITOR] transmission did not list the waiting torrents: %s" % e)
    torrent = torrent or client.find_torrent(torrent_hash)
    if not torrent:
        return absent(torrent_hash)
    info = client.get_torrent(torrent)
    if not info:
        return absent(torrent_hash)
    return _found(
        torrent_hash,
        finished_waiting=_finished_among(waiting, listing, lambda t: (t.hashString, t.progress == 100)),
        **{k: info.get(k) for k in _TORRENT_FIELDS if k in info},
    )


def utorrent_base_url(host):
    """Normalise UTORRENT_HOST the way the uTorrent sender does.

    ``UTORRENT_HOST`` is documented as ``URL:PORT`` and may or may not carry a
    scheme or a trailing ``/gui``. The vendored client does
    ``urljoin(base_url, "token.html")`` and ``base_url + "?token="`` with no
    fix-up of its own, so an unnormalised host builds a URL that always fails.
    This mirrors comicarr/utorrent.py, which is the form known to work.
    """
    if not host:
        return host
    if not host.startswith("http"):
        host = "http://" + host
    if host.endswith("/"):
        host = host[:-1]
    if host.endswith("/gui"):
        host = host[:-4]
    return "%s/gui/" % host


def _probe_utorrent(torrent_hash, waiting):
    from comicarr.app.downloads.torrent.clients import utorrent

    client = utorrent.TorrentClient()
    conn = normalize_connection_result(
        client.connect(
            utorrent_base_url(runtime.current().config.UTORRENT_HOST),
            runtime.current().config.UTORRENT_USERNAME,
            runtime.current().config.UTORRENT_PASSWORD,
        )
    )
    if isinstance(conn, dict) and conn.get("status") is False:
        return unreachable(conn.get("error", "utorrent did not connect"))

    torrent = client.find_torrent(torrent_hash)
    if not torrent:
        return absent(torrent_hash)
    info = client.get_torrent(torrent)
    if not info:
        return absent(torrent_hash)
    return _found(
        torrent_hash,
        finished_waiting=_finished_among(waiting, client.listed, lambda row: (row[0], row[4] == 1000)),
        **{k: info.get(k) for k in _TORRENT_FIELDS if k in info},
    )


_PROBES = {
    "rtorrent": _probe_rtorrent,
    "deluge": _probe_deluge,
    "qbittorrent": _probe_qbittorrent,
    "transmission": _probe_transmission,
    "utorrent": _probe_utorrent,
}

PAUSABLE_ROUTES = frozenset({"deluge", "transmission", "utorrent"})


def _join(folder, path):
    if not path:
        return path
    if not folder or os.path.isabs(path):
        return path
    return os.path.join(folder, path)


def _pause_credentials(route):
    """Return (client module, host, user, password) for a pausable route."""
    if route == "deluge":
        from comicarr.app.downloads.torrent.clients import deluge as module

        return (
            module,
            runtime.current().config.DELUGE_HOST,
            runtime.current().config.DELUGE_USERNAME,
            runtime.current().config.DELUGE_PASSWORD,
        )
    if route == "transmission":
        from comicarr.app.downloads.torrent.clients import transmission as module

        return (
            module,
            runtime.current().config.TRANSMISSION_HOST,
            runtime.current().config.TRANSMISSION_USERNAME,
            runtime.current().config.TRANSMISSION_PASSWORD,
        )
    if route == "utorrent":
        from comicarr.app.downloads.torrent.clients import utorrent as module

        return (
            module,
            utorrent_base_url(runtime.current().config.UTORRENT_HOST),
            runtime.current().config.UTORRENT_USERNAME,
            runtime.current().config.UTORRENT_PASSWORD,
        )
    return None


def _pausable_client():
    """Return ``(route, connected client)`` exposing start/stop, or ``(None, None)``."""
    route = configured_route()
    if route not in PAUSABLE_ROUTES:
        return None, None

    credentials = _pause_credentials(route)
    if credentials is None:
        logger.warn("[TORRENT-MONITOR] %s is pausable but has no client wiring" % route)
        return None, None

    module, host, user, password = credentials
    client = module.TorrentClient()
    conn = normalize_connection_result(client.connect(host, user, password))
    if isinstance(conn, dict) and conn.get("status") is False:
        logger.warn("[TORRENT-MONITOR] could not connect to %s to pause/resume" % route)
        return None, None
    return route, client


def _pause_target(route, client, torrent_hash):
    """Resolve what this client's start/stop expects for ``torrent_hash``.

    Deluge and uTorrent take the hash. Transmission's ``stop_torrent``/
    ``start_torrent`` call ``.stop()``/``.start()`` on a vendor torrent object,
    so the hash has to be resolved to a handle first.
    """
    if route != "transmission":
        return torrent_hash
    return client.find_torrent(torrent_hash)


def pause(torrent_hash):
    """Pause a torrent so its files can be copied. False when unsupported."""
    route, client = _pausable_client()
    if client is None:
        return False
    try:
        target = _pause_target(route, client, torrent_hash)
        if not target:
            logger.warn("[TORRENT-MONITOR] %s has no torrent %s to pause" % (route, torrent_hash))
            return False
        return client.stop_torrent(target) is not False
    except Exception as e:
        logger.warn("[TORRENT-MONITOR] could not pause %s: %s" % (torrent_hash, e))
        return False


def resume(torrent_hash):
    """Resume a torrent paused by :func:`pause`."""
    route, client = _pausable_client()
    if client is None:
        return False
    try:
        target = _pause_target(route, client, torrent_hash)
        if not target:
            logger.warn("[TORRENT-MONITOR] %s has no torrent %s to resume" % (route, torrent_hash))
            return False
        return client.start_torrent(target) is not False
    except Exception as e:
        logger.warn("[TORRENT-MONITOR] could not resume %s: %s" % (torrent_hash, e))
        return False


def probe(torrent_hash, waiting=()):
    """Return a normalised view of ``torrent_hash`` from the configured client.

    ``finished_waiting`` holds which of the ``waiting`` hashes (lower case) the
    client showed as finished in the same answer. Deluge's answer holds only
    ``torrent_hash``, so there it is always empty.

    Always returns a mapping carrying ``reachable`` and ``found``. Raises
    nothing: an adapter that throws is reported as unreachable, because a
    thrown exception cannot distinguish a dead client from a missing torrent.
    """
    route = configured_route()
    if route is None:
        return unreachable("no monitorable torrent client is configured")

    try:
        result = _PROBES[route](torrent_hash, waiting)
    except Exception as e:
        logger.warn("[TORRENT-MONITOR] %s probe failed for %s: %s" % (route, torrent_hash, e))
        return unreachable(e)

    result["client"] = route
    return result
