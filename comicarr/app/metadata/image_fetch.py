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

import time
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


def forget_failures():
    """Try every image host again."""
    _host_failures.clear()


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
    """Return (content_bytes, content_type), or None when the host's answer is unusable."""
    resp = requests.get(
        request_url,
        timeout=(5, 10),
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
