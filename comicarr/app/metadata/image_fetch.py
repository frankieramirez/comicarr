#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Safe cover/image URL fetching for the metadata domain.

Shared allowlists and fetch helpers used by get_artwork and /image-proxy
to prevent SSRF and oversized downloads.
"""

import threading
import time
from http.cookiejar import DefaultCookiePolicy
from urllib.parse import urlsplit

import requests

from comicarr.app.core import logger
from comicarr.app.core.image_hosts import ALLOWED_IMAGE_DOMAINS

ALLOWED_IMAGE_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
}

MAX_IMAGE_BYTES = 10 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024

# One page can ask for dozens of covers from a host that does not answer, and
# each try takes seconds, so an unreachable host is left alone for a short while.
UNREACHABLE_HOST_SECONDS = 60
_HOST_FAILURES_TO_SKIP = 3
_host_failures = {}

# Covers come in bursts, and a new connection costs several round trips before
# the first byte. After a cover its connection waits here for the next one, with
# a session of its own, so no two threads ever share a session. It is not used
# again this long after it was opened, and closed soon after that.
KEPT_CONNECTION_SECONDS = 20
MAX_KEPT_PER_HOST = 6
_TIMEOUT = (5, 10)
# A kept connection can be dead without a sign, so it gets less time to answer
# before a new one is tried. A host where that happens is given new connections
# only for a while: it may just be slow.
_KEPT_TIMEOUT = (5, 3)
NO_REUSE_SECONDS = 60
_kept = {}
_no_reuse_until = {}
_kept_lock = threading.Lock()
_closer = None


def forget_failures():
    """Try every image host again, on new connections."""
    _host_failures.clear()
    _no_reuse_until.clear()
    for origin in list(_kept):
        _close_kept(origin)


def _new_session():
    session = requests.Session()
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    return session


def _take_kept(origin):
    """Return (opened_at, session) for this caller alone, or None."""
    with _kept_lock:
        waiting = _kept.get(origin)
        if waiting and time.monotonic() - waiting[-1][0] < KEPT_CONNECTION_SECONDS:
            return waiting.pop()
    return None


def _keep(origin, opened_at, session):
    """Let the next cover from this host use the connection, or close it."""
    now = time.monotonic()
    if now < _no_reuse_until.get(origin, now):
        session.close()
        return
    with _kept_lock:
        waiting = _kept.setdefault(origin, [])
        waiting.append((opened_at, session))
        waiting.sort(key=lambda connection: connection[0])
        surplus = _take_surplus(waiting, now)
        _start_closer()
    _close(surplus)


def _take_surplus(waiting, now):
    """Take out the connections that are too old or too many, oldest first."""
    surplus = []
    while waiting and (len(waiting) > MAX_KEPT_PER_HOST or now - waiting[0][0] >= KEPT_CONNECTION_SECONDS):
        surplus.append(waiting.pop(0))
    return surplus


def _close(connections):
    for _opened_at, session in connections:
        session.close()


def _close_kept(origin):
    with _kept_lock:
        waiting = _kept.pop(origin, [])
    _close(waiting)


def _start_closer():
    """Plan the next closing, unless one is planned. The caller holds the lock."""
    global _closer
    if _closer is None:
        _closer = threading.Timer(KEPT_CONNECTION_SECONDS, _close_expired)
        _closer.daemon = True
        _closer.name = "cover-connections"
        _closer.start()


def _close_expired():
    global _closer
    expired = []
    with _kept_lock:
        now = time.monotonic()
        for waiting in _kept.values():
            expired += _take_surplus(waiting, now)
        _closer = None
        if any(_kept.values()):
            _start_closer()
    _close(expired)


def _is_unreachable(host):
    """Return whether this host failed too often and too recently to try again."""
    failures, failed_at = _host_failures.get(host, (0, 0))
    return failures >= _HOST_FAILURES_TO_SKIP and time.monotonic() - failed_at < UNREACHABLE_HOST_SECONDS


def normalize_allowed_image_url(url):
    """Return a normalized allowlisted image URL, or None when unsafe."""
    if not url or not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except Exception as e:
        logger.fdebug("[METADATA-artwork] Invalid URL parse: %s" % e)
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if parsed.username or parsed.password:
        return None
    if not parsed.hostname:
        return None
    host = next((domain for domain in ALLOWED_IMAGE_DOMAINS if domain == parsed.hostname), None)
    if host is None:
        return None

    scheme = parsed.scheme
    if host == "myanimelist.net" and parsed.path.startswith("/images/"):
        scheme, host = "https", "cdn.myanimelist.net"

    # The host comes from the allowlist and the port is the scheme's own, so
    # the caller's URL only chooses the path.
    origin = "https://" + host if scheme == "https" else "http://" + host
    path = parsed.path + ("?" + parsed.query if parsed.query else "")
    return origin + "/" + path.removeprefix("/")


def is_allowed_image_url(url):
    """Return True if url is http(s), no userinfo, and host is allowlisted."""
    return normalize_allowed_image_url(url) is not None


def fetch_allowed_image(url):
    """Fetch image bytes from an allowlisted URL.

    Returns (content_bytes, content_type) or None on any failure.
    Streams the body and aborts once MAX_IMAGE_BYTES would be exceeded.
    A host that keeps failing to answer is skipped for a minute.
    """
    request_url = normalize_allowed_image_url(url)
    if request_url is None:
        logger.fdebug("[METADATA-artwork] Rejected non-allowlisted image URL: %s" % url)
        return None

    host = urlsplit(request_url).hostname
    if _is_unreachable(host):
        logger.fdebug("[METADATA-artwork] Skipping image, its host is not answering: %s" % url)
        return None

    try:
        image = _download(url, request_url)
    except Exception as e:
        logger.error("[METADATA-artwork] Failed to fetch image %s: %s" % (url, e))
        _host_failures[host] = (_host_failures.get(host, (0, 0))[0] + 1, time.monotonic())
        return None

    _host_failures.pop(host, None)
    return image


def _download(url, request_url):
    """Fetch on a kept connection when there is one, and on a new one when there is none or it fails."""
    origin = request_url[: request_url.index("/", len("https://"))]
    kept = _take_kept(origin)
    if kept is not None:
        try:
            return _download_on(kept, _KEPT_TIMEOUT, origin, url, request_url)
        except Exception as e:
            logger.fdebug("[METADATA-artwork] Kept connection failed, trying a new one for %s: %s" % (url, e))
            _no_reuse_until[origin] = time.monotonic() + NO_REUSE_SECONDS
            _close_kept(origin)
    return _download_on((time.monotonic(), _new_session()), _TIMEOUT, origin, url, request_url)


def _download_on(connection, timeout, origin, url, request_url):
    opened_at, session = connection
    image = None
    try:
        image = _read_image(session, timeout, url, request_url)
    finally:
        # Only an answer that was read to its end leaves the connection ready for another.
        if image is None:
            session.close()
        else:
            _keep(origin, opened_at, session)
    return image


def _read_image(session, timeout, url, request_url):
    """Return (content_bytes, content_type), or None when the host's answer is unusable."""
    resp = session.get(
        request_url,
        timeout=timeout,
        headers={"User-Agent": "Comicarr/1.0"},
        allow_redirects=False,
        stream=True,
    )

    try:
        if resp.status_code != 200:
            logger.error("[METADATA-artwork] Unexpected HTTP %s for image %s" % (resp.status_code, url))
            return None

        content_length = resp.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > MAX_IMAGE_BYTES:
                    logger.error("[METADATA-artwork] Image Content-Length exceeds cap (%s): %s" % (content_length, url))
                    return None
            except (ValueError, TypeError):
                pass

        raw_ct = resp.headers.get("Content-Type")
        if not raw_ct:
            logger.error("[METADATA-artwork] Missing Content-Type for %s" % url)
            return None
        content_type = raw_ct.split(";")[0].strip().lower()
        if content_type not in ALLOWED_IMAGE_CONTENT_TYPES:
            logger.error("[METADATA-artwork] Invalid content type %s for %s" % (content_type, url))
            return None

        chunks = []
        total = 0
        for chunk in resp.iter_content(chunk_size=_CHUNK_SIZE):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                logger.error("[METADATA-artwork] Image body exceeds size cap: %s" % url)
                return None
            chunks.append(chunk)

        content = b"".join(chunks)
        if not content:
            logger.error("[METADATA-artwork] Empty image body for %s" % url)
            return None

        return content, content_type
    finally:
        try:
            resp.close()
        except Exception:
            pass
