#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import re
from urllib.parse import urlsplit

from mokkari.exceptions import ApiError
from requests.exceptions import HTTPError

from comicarr.app.core import logger, runtime
from comicarr.app.metadata import metron_limit
from comicarr.app.search import mb

# ComicVine puts the resource type in front of the ID.
_COMICVINE_PROVIDERS = {"4050": "comicvine", "4000": "comicvine-issue"}


class _ComicVineRefused(Exception):
    """ComicVine answered, but with an error of its own."""


def parse_identifier(query):
    query = query.strip()
    match = re.fullmatch(r"(4050|4000)-([1-9][0-9]*)", query)
    if match:
        return _COMICVINE_PROVIDERS[match[1]], match[2]
    try:
        url = urlsplit(query)
        if url.scheme not in ("https", "http") or url.username or url.password or url.port:
            return None
        if url.hostname in ("comicvine.gamespot.com", "www.comicvine.gamespot.com"):
            match = re.fullmatch(r"/(?:[^/]+/)?(4050|4000)-([1-9][0-9]*)/?", url.path)
            if match:
                return _COMICVINE_PROVIDERS[match[1]], match[2]
        elif url.hostname in ("metron.cloud", "www.metron.cloud"):
            match = re.fullmatch(r"/series/([1-9][0-9]*)/?", url.path)
            if match:
                return "metron", match[1]
    except ValueError:
        return None
    return None


def _comicvine_resource(ctx, key, path, field_list):
    """Return one ComicVine resource, or None when it doesn't exist."""
    limiter = getattr(ctx, "cv_rate_limiter", None) or runtime.current().cv_rate_limiter
    session = getattr(ctx, "cv_session", None) or runtime.current().cv_session
    limiter.acquire()
    response = session.get(
        runtime.current().cv_url + path,
        params={"api_key": key, "format": "json", "field_list": field_list},
        verify=ctx.config.CV_VERIFY,
        timeout=runtime.current().cv_timeout,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json()
    if data.get("status_code") == 101:
        return None
    if data.get("status_code") != 1:
        raise _ComicVineRefused()
    return data.get("results") or None


def lookup(ctx, provider, identifier):
    if provider == "metron":
        api = getattr(ctx, "metron_api", None) or runtime.current().metron_api
        if not getattr(ctx.config, "USE_METRON_SEARCH", False) or api is None:
            return {"error": "Metron integration is not configured"}
        try:
            series = metron_limit.ask(lambda: api.series(int(identifier)))
        except metron_limit.MetronRefused as e:
            return {"error": str(e)}
        except ApiError as e:
            # Mokkari wraps HTTP failures and API detail strings in ApiError.
            cause = e.__cause__
            if isinstance(cause, HTTPError) and cause.response is not None and cause.response.status_code == 404:
                return {"results": []}
            if str(e) in ("Not found.", "No Series matches the given query."):
                return {"results": []}
            return {"error": "Metron could not look up this series. Check credentials and try again."}
        except Exception as e:
            logger.warn("[METRON] Exact series lookup failed (%s)" % type(e).__name__)
            return {"error": "Metron could not look up this series. Check the connection and try again."}
        if series is None:
            return {"results": []}
        if str(series.id) != identifier:
            return {"error": "Metron returned a different series"}
        comic_id = "metron-" + identifier
        candidate = {
            "comicid": comic_id,
            "name": series.name,
            "comicyear": str(series.year_began or "0000"),
            "publisher": getattr(series.publisher, "name", "Unknown"),
            "issues": str(series.issue_count or 0),
            "count_of_issues": series.issue_count or 0,
            "comicimage": None,
            "url": "https://metron.cloud/series/%s/" % identifier,
            "metadata_source": "metron",
            "cv_comicid": str(series.cv_id) if series.cv_id else None,
        }
    else:
        key = getattr(ctx.config, "COMICVINE_API", None)
        if not key or key == "None":
            return {"error": "ComicVine API key is not configured"}
        failure = "ComicVine could not look up this %s." % ("issue" if provider == "comicvine-issue" else "volume")
        try:
            if provider == "comicvine-issue":
                # An issue's ID says nothing about its series' ID, so ask for the series first.
                issue = _comicvine_resource(ctx, key, "issue/4000-%s/" % identifier, "id,volume")
                if issue is None:
                    return {"results": []}
                if str(issue.get("id")) != identifier:
                    return {"error": "ComicVine returned a different issue"}
                volume_id = (issue.get("volume") or {}).get("id")
                if not re.fullmatch(r"[1-9][0-9]*", str(volume_id)):
                    return {"results": []}
                identifier = str(volume_id)
            series = _comicvine_resource(
                ctx,
                key,
                "volume/4050-%s/" % identifier,
                "id,name,start_year,publisher,count_of_issues,image,site_detail_url",
            )
            if series is None:
                return {"results": []}
            if str(series.get("id")) != identifier:
                return {"error": "ComicVine returned a different volume"}
            comic_id = identifier
            image = series.get("image") or {}
            candidate = {
                "comicid": comic_id,
                "name": series["name"],
                "comicyear": str(series.get("start_year") or "0000"),
                "publisher": (series.get("publisher") or {}).get("name", "Unknown"),
                "issues": str(series.get("count_of_issues") or 0),
                "count_of_issues": series.get("count_of_issues") or 0,
                "comicimage": image.get("super_url"),
                "comicthumb": image.get("thumb_url"),
                "url": series.get("site_detail_url"),
                "metadata_source": "comicvine",
            }
        except _ComicVineRefused:
            return {"error": failure + " Check the API key and try again."}
        except Exception as e:
            logger.warn("[COMICVINE] Exact volume lookup failed (%s)" % type(e).__name__)
            return {"error": failure + " Check the connection and try again."}

    library = mb.listLibrary()
    library_id = candidate.get("cv_comicid") or comic_id
    candidate["haveit"] = mb.haveit_for_comicvine(library_id, library)
    candidate["in_library"] = candidate["haveit"] != "No"
    return {"results": [candidate]}
