#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Prowlarr's aggregated search, run as one provider per protocol (#1078, #1140).

Prowlarr searches every indexer it manages in one request and skips the ones
it knows are failing. Comicarr treats that endpoint as up to two providers:

* ``Prowlarr`` keeps the torrent results. It is a Torznab-shaped provider and
  runs whenever torrent search is on, as it always has.
* ``Prowlarr (Usenet)`` keeps the Usenet results. It is a Newznab-shaped
  provider, so its NZBs go to the configured Usenet client the same way a
  Newznab indexer's do. It runs only when ``PROWLARR_USENET`` is on, so an
  install that already searches the same indexers directly does not start
  asking them twice after an upgrade.

Both carry a provider tuple whose host is the ``/api/v1/search`` endpoint, and
the JSON response is turned into feedparser-shaped entries so release
evaluation and the handoff run unchanged.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import parse_qs, quote, urlsplit

import feedparser
import requests

PROWLARR_NAME = "Prowlarr"
PROWLARR_PROVIDER_ID = 202
PROWLARR_USENET_NAME = "Prowlarr (Usenet)"
PROWLARR_USENET_PROVIDER_ID = 203
TORRENT = "torrent"
USENET = "usenet"
SEARCH_PATH = "/api/v1/search"
DEFAULT_CATEGORIES = "7030"
COMICS = 7030
# Prowlarr lists everything from Nyaa, the main torrent site for manga, here and not under Comics.
BOOKS = 7000
RESULT_LIMIT = 100
# What Prowlarr takes as "all Usenet indexers" and "all torrent indexers".
INDEXER_IDS = {USENET: "-1", TORRENT: "-2"}


def _text(value) -> str:
    text = str(value or "").strip()
    return "" if text == "None" else text


def base_url(host) -> str:
    """Prowlarr's base URL without a trailing slash or a pasted API path."""
    host = _text(host).rstrip("/")
    for suffix in (SEARCH_PATH, "/api/v1", "/api"):
        if host.lower().endswith(suffix):
            host = host[: -len(suffix)].rstrip("/")
            break
    return host


def categories(raw) -> list[str]:
    """Numeric category ids from a comma, space or ``#`` separated list."""
    values = [part.strip() for part in _text(raw).replace("#", ",").replace(" ", ",").split(",")]
    kept = [value for value in values if value.isdigit()]
    return kept or [DEFAULT_CATEGORIES]


def configured(config) -> bool:
    return bool(
        getattr(config, "ENABLE_PROWLARR", False) is True
        and base_url(getattr(config, "PROWLARR_HOST", None))
        and _text(getattr(config, "PROWLARR_APIKEY", None))
    )


def enabled(config) -> bool:
    """Prowlarr searches only when torrent search is on, like Torznab."""
    return bool(getattr(config, "ENABLE_TORRENT_SEARCH", False) and configured(config))


def usenet_enabled(config) -> bool:
    """Prowlarr's Usenet results are searched only when the operator opts in."""
    return bool(getattr(config, "PROWLARR_USENET", False) is True and configured(config))


def provider_entry(config) -> tuple:
    """The Torznab-width tuple the search loop runs Prowlarr through."""
    return (
        PROWLARR_NAME,
        base_url(config.PROWLARR_HOST) + SEARCH_PATH,
        "1" if getattr(config, "PROWLARR_VERIFY", True) else "0",
        _text(config.PROWLARR_APIKEY),
        "#".join(categories(getattr(config, "PROWLARR_CATEGORIES", None))),
        "1",
        PROWLARR_PROVIDER_ID,
    )


def usenet_provider_entry(config) -> tuple:
    """The Newznab-width tuple the search loop runs Prowlarr's Usenet side through.

    Field 5 of a Newznab tuple is ``uid#categories``; Prowlarr has no RSS uid,
    so the uid half is left empty.
    """
    return (
        PROWLARR_USENET_NAME,
        base_url(config.PROWLARR_HOST) + SEARCH_PATH,
        "1" if getattr(config, "PROWLARR_VERIFY", True) else "0",
        _text(config.PROWLARR_APIKEY),
        "#" + "#".join(categories(getattr(config, "PROWLARR_CATEGORIES", None))),
        "1",
        PROWLARR_USENET_PROVIDER_ID,
    )


def is_download_link(link) -> bool:
    """Whether ``link`` is a Prowlarr download proxy URL (``/<id>/download?apikey=&link=``)."""
    parts = urlsplit(_text(link))
    if not parts.path.rstrip("/").lower().endswith("/download"):
        return False
    query = parse_qs(parts.query)
    return "link" in query and "apikey" in query


def release_id(link, guid=None) -> str:
    """A stable identity for a Prowlarr result that never holds the API key.

    The proxy URL starts with ``apikey=``, so the generic Newznab and Torznab
    id parsers took the key itself as the release id: every Prowlarr result
    then shared one id, and that id was a secret. Prowlarr encrypts the
    ``link`` parameter anew for every response, so the id is built from the
    indexer's number in the URL path and the release's GUID, which stay the
    same from one search to the next. Without a GUID the ``link`` parameter
    is all there is.
    """
    parts = urlsplit(_text(link))
    guid = _text(guid)
    if guid:
        identity = parts.path.rstrip("/").split("/")[-2] + "\n" + guid
    else:
        identity = parse_qs(parts.query).get("link", [""])[0]
    return "prowlarr-" + hashlib.sha1(identity.encode("utf-8")).hexdigest()[:20]


def is_search_endpoint(host) -> bool:
    return urlsplit(_text(host)).path.rstrip("/").lower().endswith(SEARCH_PATH)


def _only_a_book(result) -> bool:
    """Whether Prowlarr lists ``result`` under Books but not under Comics."""
    found = result.get("categories")
    ids = {item.get("id") for item in found if isinstance(item, dict)} if isinstance(found, list) else set()
    return COMICS not in ids and any(isinstance(n, int) and BOOKS <= n < BOOKS + 1000 for n in ids)


def search_url(endpoint, query, category_field, protocol) -> str:
    """The aggregated search URL; the caller appends ``&apikey=``.

    ``query`` arrives already %20-encoded by the search loop. Only the indexers
    of ``protocol`` are asked: results of the others would be dropped, and each
    search counts toward an indexer's daily limit.
    """
    url = "%s?type=search&limit=%s&query=%s&indexerIds=%s" % (
        endpoint.rstrip("/"),
        RESULT_LIMIT,
        query,
        INDEXER_IDS[protocol],
    )
    for category in categories(category_field):
        url += "&categories=" + quote(category)
    return url


def has_no_indexer(response) -> bool:
    """Whether Prowlarr says that it has no indexer of the wanted kind to ask.

    It answers HTTP 400 with this message when there is none, or when all of
    them are off or rest after failures. Without ``indexerIds`` that is an empty list.
    """
    return response.status_code == 400 and b"all selected indexers being unavailable" in response.content


def _rfc2822(value) -> str | None:
    text = _text(value)
    if not text:
        return None
    try:
        return format_datetime(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        return None


def entries_from_response(content, protocol=TORRENT, *, books_added=False) -> list:
    """Turn Prowlarr's JSON results for one ``protocol`` into feedparser-shaped entries.

    ``protocol`` is ``torrent`` or ``usenet``; results for the other protocol
    are dropped, because each one is handed off to a different client.
    With ``books_added``, what is listed under Books alone is marked as ``only_a_book``.
    Raises ``ValueError`` when the body is not a JSON list of results.
    """
    try:
        results = json.loads(content)
    except (TypeError, ValueError) as e:
        raise ValueError("Prowlarr returned a response that is not JSON") from e
    if not isinstance(results, list):
        raise ValueError("Prowlarr returned an unexpected response")

    entries = []
    for result in results:
        if not isinstance(result, dict):
            continue
        if _text(result.get("protocol")).lower() != protocol:
            continue
        title = _text(result.get("title"))
        link = _text(result.get("downloadUrl"))
        if protocol == TORRENT:
            link = link or _text(result.get("magnetUrl"))
        pubdate = _rfc2822(result.get("publishDate"))
        if not title or not link or pubdate is None:
            continue
        size = result.get("size") or 0
        entry = feedparser.FeedParserDict(
            title=title,
            link=link,
            id=_text(result.get("guid")) or link,
            updated=pubdate,
            pubdate=pubdate,
            length=str(size),
            size=str(size),
            # feedparser derives ``enclosures`` from enclosure links.
            links=[feedparser.FeedParserDict(rel="enclosure", length=str(size), href=link)],
            indexer=_text(result.get("indexer")),
        )
        if books_added and _only_a_book(result):
            entry["only_a_book"] = True
        if protocol == USENET:
            # Prowlarr asks each indexer for the day of the post, and uses it as the date.
            entry["newznab"] = {"usenetdate": pubdate}
        for key in ("seeders", "leechers", "grabs", "files"):
            if result.get(key) is not None:
                entry[key] = result[key]
        entries.append(entry)
    return entries


def within_retention(entries, retention_days, now=None) -> list:
    """Drop entries posted longer ago than ``retention_days``; no limit keeps all.

    An entry whose date cannot be read is kept. ``entries_from_response``
    already drops results with no publish date, as it does for torrents.
    """
    try:
        days = int(retention_days)
    except (TypeError, ValueError):
        return list(entries)
    if days <= 0:
        return list(entries)
    # timedelta can't hold more days than this; larger values just keep everything dated.
    days = min(days, timedelta.max.days)
    now = now or datetime.now(timezone.utc)
    kept = []
    for entry in entries:
        try:
            posted = parsedate_to_datetime(entry["pubdate"])
        except (KeyError, TypeError, ValueError):
            kept.append(entry)
            continue
        if posted.tzinfo is None:
            posted = posted.replace(tzinfo=timezone.utc)
        if now - posted <= timedelta(days=days):
            kept.append(entry)
    return kept


def check_connection(host, api_key, verify=True, timeout=15) -> dict:
    """Check the URL and API key against Prowlarr's indexer list."""
    url = base_url(host)
    if not url or not _text(api_key):
        return {"success": False, "error": "Enter the Prowlarr URL and API key"}
    try:
        response = requests.get(
            url + "/api/v1/indexer",
            headers={"X-Api-Key": _text(api_key)},
            allow_redirects=False,
            verify=bool(verify),
            timeout=timeout,
        )
    except requests.exceptions.RequestException as e:
        return {"success": False, "error": "Could not reach Prowlarr: %s" % type(e).__name__}
    if response.status_code in (401, 403):
        return {"success": False, "error": "Prowlarr rejected the API key"}
    if response.status_code != 200:
        return {"success": False, "error": "Prowlarr answered with HTTP %s" % response.status_code}
    try:
        indexers = response.json()
    except ValueError:
        return {"success": False, "error": "That URL did not answer like Prowlarr"}
    if not isinstance(indexers, list):
        return {"success": False, "error": "That URL did not answer like Prowlarr"}
    enabled = [indexer for indexer in indexers if isinstance(indexer, dict) and indexer.get("enable", True)]
    return {
        "success": True,
        "torrent_indexers": sum(1 for indexer in enabled if indexer.get("protocol") == TORRENT),
        "usenet_indexers": sum(1 for indexer in enabled if indexer.get("protocol") == USENET),
        "indexers": len(indexers),
    }
