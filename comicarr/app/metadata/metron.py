#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""
Metron API integration for comic search functionality.

Uses mokkari library to interface with Metron's API.
"""

import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed

from comicarr.app.core import logger, pacing, runtime
from comicarr.app.metadata import metron_limit
from comicarr.app.series.service import listLibrary

_IMAGE_CACHE = OrderedDict()
_IMAGE_CACHE_MAXSIZE = 1000
_IMAGE_CACHE_LOCK = threading.Lock()

# A cover takes one of the 20 requests that Metron allows a minute, and the search took one.
# Covers already in the cache don't count.
_BACKFILL_MAX_LOOKUPS = 19 - metron_limit.RESERVE
# Metron lists 100 issues for a request, and mokkari reads them all.
_ISSUES_PER_REQUEST = 100

METRON_ID_PREFIX = "metron-"


def is_metron_id(series_id):
    """Return whether an id carries the Metron search-result prefix."""
    return str(series_id or "").startswith(METRON_ID_PREFIX)


def strip_metron_prefix(series_id):
    """Return a series id with the Metron prefix removed, if present."""
    series_id = str(series_id or "")
    if series_id.startswith(METRON_ID_PREFIX):
        return series_id[len(METRON_ID_PREFIX) :]
    return series_id


def get_cv_id(series_id):
    """
    Resolve a Metron series id to its ComicVine volume id.

    Metron's series list endpoint does not include cv_id, so search results
    can't carry it; this fetches the full series record at add time instead.

    Args:
        series_id: Metron series id, with or without the "metron-" prefix

    Returns:
        str ComicVine volume id, or None if Metron has no mapping or is not set up

    Raises:
        MetronUnavailable: Metron did not answer; the text is for the person who asked
    """
    series_id = strip_metron_prefix(series_id)

    api = runtime.current().metron_api
    if api is None:
        logger.error("[METRON] Metron API not initialized - cannot resolve series %s to ComicVine" % series_id)
        return None

    try:
        series = metron_limit.ask(lambda: api.series(int(series_id)))
    except metron_limit.MetronRefused as e:
        logger.warn("[METRON] Could not look up series %s: %s" % (series_id, e))
        raise
    except Exception as e:
        logger.error("[METRON] Failed to fetch series %s while resolving ComicVine id: %s" % (series_id, e))
        raise metron_limit.MetronUnavailable(
            "Metron could not look up this series. Check the connection and your Metron login, then try again."
        ) from e

    cv_id = getattr(series, "cv_id", None)
    if not cv_id:
        logger.warn("[METRON] Series %s has no ComicVine id on Metron" % series_id)
        return None
    return str(cv_id)


def initialize_metron_api():
    """
    Initialize the Metron API client using mokkari.

    Returns:
        mokkari.api instance or None if credentials are not configured
    """
    try:
        import mokkari
    except ImportError:
        logger.warn("[METRON] mokkari library not installed. Run: pip install mokkari")
        return None

    username = runtime.current().config.METRON_USERNAME
    password = runtime.current().config.METRON_PASSWORD

    if not username or not password:
        logger.warn("[METRON] Metron credentials not configured")
        return None

    try:
        api = metron_limit.watch(mokkari.api(username, password))
        logger.info("[METRON] Metron API client initialized successfully")
        return api
    except Exception as e:
        logger.error("[METRON] Failed to initialize Metron API: %s" % e)
        return None


def search_series(
    name, mode="series", issue=None, limityear=None, limit=None, offset=None, sort=None, covers=True, patient=False
):
    """
    Search for comic series using Metron API.

    Args:
        name: Series name to search for
        mode: Search mode (series, pullseries, want)
        issue: Issue number (not used for series search)
        limit: Number of results per page
        offset: Offset for pagination
        sort: Sort order (year_desc, year_asc, issues_desc, issues_asc, name_asc, name_desc)
        covers: Whether to look up covers, which takes a request each
        patient: Whether to wait for Metron's request limit, for work in the background

    Returns:
        dict with 'results' list and 'pagination' metadata, or list for legacy mode.
        The dict also has an 'error' for the person when Metron did not answer.
    """
    search_start_time = time.time()
    logger.info("[METRON] Starting search for: %s (limit=%s, offset=%s, sort=%s)" % (name, limit, offset, sort))

    api = runtime.current().metron_api
    if api is None:
        logger.error("[METRON] Metron API not initialized")
        return {"results": [], "pagination": {"total": 0, "limit": limit or 50, "offset": offset or 0, "returned": 0}}

    comicLibrary = listLibrary()

    page_limit = limit if limit else 50
    page_offset = offset if offset else 0

    try:
        # mokkari follows Metron's own pages, so this is every match; take our page out of it.
        ask = metron_limit.ask_in_background if patient else metron_limit.ask
        results_list = list(ask(lambda: api.series_list({"name": name})))
        total_results = len(results_list)
        comiclist = []

        for series in results_list[page_offset : page_offset + limit if limit else None]:
            metron_id = str(series.id) if hasattr(series, "id") else None

            if metron_id is None:
                continue

            display_name = series.display_name if hasattr(series, "display_name") else "Unknown"
            series_name = display_name
            if display_name and "(" in display_name:
                series_name = display_name.rsplit("(", 1)[0].strip()

            start_year = str(series.year_began) if hasattr(series, "year_began") and series.year_began else "0000"
            issue_count = series.issue_count if hasattr(series, "issue_count") and series.issue_count else 0
            volume = series.volume if hasattr(series, "volume") and series.volume else None

            publisher = "Unknown"
            cover_url = None
            cv_id = None

            haveit = "No"
            if metron_id in comicLibrary:
                haveit = comicLibrary[metron_id]
            else:
                if series_name and start_year:
                    name_key = "name:" + series_name.lower().strip() + ":" + start_year.strip()
                    if name_key in comicLibrary:
                        haveit = comicLibrary[name_key]

            yearRange = [start_year]
            if start_year.isdigit():
                possible_years = int(start_year) + (issue_count // 12) + 1
                for year in range(int(start_year), int(possible_years)):
                    if str(year) not in yearRange:
                        yearRange.append(str(year))

            if limityear and limityear != "None":
                if not any(v in limityear for v in yearRange):
                    continue

            comiclist.append(
                {
                    "name": series_name,
                    "comicyear": start_year,
                    "comicid": METRON_ID_PREFIX + metron_id,
                    "cv_comicid": cv_id,
                    "url": "https://metron.cloud/series/%s/" % metron_id,
                    "issues": str(issue_count),
                    "comicimage": cover_url,
                    "comicthumb": cover_url,
                    "publisher": publisher,
                    "description": None,
                    "deck": None,
                    "type": None,
                    "haveit": haveit,
                    "lastissueid": None,
                    "firstissueid": None,
                    "volume": volume,
                    "imprint": None,
                    "seriesrange": yearRange,
                    "metadata_source": "metron",
                }
            )

        if sort:
            if sort in ["year_desc", "date_last_updated:desc"]:
                comiclist.sort(key=lambda x: (x["comicyear"] or "0000", x["issues"] or "0"), reverse=True)
            elif sort == "year_asc":
                comiclist.sort(key=lambda x: (x["comicyear"] or "9999", x["issues"] or "0"), reverse=False)
            elif sort == "issues_desc":
                comiclist.sort(
                    key=lambda x: int(x["issues"]) if x["issues"] and x["issues"].isdigit() else 0, reverse=True
                )
            elif sort == "issues_asc":
                comiclist.sort(
                    key=lambda x: int(x["issues"]) if x["issues"] and x["issues"].isdigit() else 0, reverse=False
                )
            elif sort == "name_asc":
                comiclist.sort(key=lambda x: x["name"].lower() if x["name"] else "", reverse=False)
            elif sort == "name_desc":
                comiclist.sort(key=lambda x: x["name"].lower() if x["name"] else "", reverse=True)

        # After sorting, so that the covers go to the first rows of the page.
        if covers:
            _backfill_images(comiclist)

        search_duration = time.time() - search_start_time
        logger.info("[METRON] Search completed in %.2f seconds (%d results)" % (search_duration, len(comiclist)))

        if limit is not None:
            result = {
                "results": comiclist,
                "pagination": {
                    "total": total_results,
                    "limit": page_limit,
                    "offset": page_offset,
                    "returned": len(comiclist),
                },
            }
        else:
            result = comiclist

        return result

    except pacing.Stopping:
        raise
    except Exception as e:
        if isinstance(e, metron_limit.MetronRefused):
            error = str(e)
            logger.warn("[METRON] Search failed: %s" % e)
        else:
            error = "Metron did not answer the search. Check the connection and your Metron login, then try again."
            logger.error("[METRON] Search failed: %s" % e)
            import traceback

            logger.error("[METRON] Traceback: %s" % traceback.format_exc())

        if limit is not None:
            return {
                "results": [],
                "pagination": {"total": 0, "limit": page_limit, "offset": page_offset, "returned": 0},
                "error": error,
            }
        else:
            return []


def _backfill_images(comiclist):
    """Fetch cover images in parallel, for at most _BACKFILL_MAX_LOOKUPS uncached results, updating in-place."""
    needs_image = [(i, strip_metron_prefix(c["comicid"])) for i, c in enumerate(comiclist) if not c.get("comicimage")]
    if not needs_image:
        return

    with _IMAGE_CACHE_LOCK:
        uncached = [sid for _idx, sid in needs_image if sid not in _IMAGE_CACHE]
    skipped = set(uncached[_BACKFILL_MAX_LOOKUPS:])
    if skipped:
        logger.fdebug("[METRON] Leaving %d covers for a later search" % len(skipped))
        needs_image = [(idx, sid) for idx, sid in needs_image if sid not in skipped]

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            pool.submit(get_series_image, sid, int(comiclist[idx]["issues"]) > _ISSUES_PER_REQUEST): idx
            for idx, sid in needs_image
        }
        for future in as_completed(futures):
            idx = futures[future]
            try:
                image_url = future.result()
                if image_url:
                    comiclist[idx]["comicimage"] = image_url
                    comiclist[idx]["comicthumb"] = image_url
            except Exception:
                pass


def _cache_image(series_id, value):
    with _IMAGE_CACHE_LOCK:
        _IMAGE_CACHE[series_id] = value
        _IMAGE_CACHE.move_to_end(series_id)
        while len(_IMAGE_CACHE) > _IMAGE_CACHE_MAXSIZE:
            _IMAGE_CACHE.popitem(last=False)


def get_series_image(series_id, is_long=False):
    """
    Fetch cover image URL for a series by getting its first issue.

    Args:
        series_id: Metron series ID
        is_long: The series has more issues than one request lists, so ask for its #1 only

    Returns:
        Image URL string, or None if not available, or not now
    """
    with _IMAGE_CACHE_LOCK:
        if series_id in _IMAGE_CACHE:
            _IMAGE_CACHE.move_to_end(series_id)
            logger.fdebug("[METRON] Image cache hit for series %s" % series_id)
            return _IMAGE_CACHE[series_id]

    api = runtime.current().metron_api
    if api is None:
        logger.warn("[METRON] Metron API not initialized")
        return None

    try:
        query = {"series_id": series_id, "number": "1"} if is_long else {"series_id": series_id, "page": 1}
        with metron_limit.spare() as is_free:
            if not is_free:
                logger.fdebug("[METRON] Leaving the cover of series %s for a later search" % series_id)
                return None
            issues = metron_limit.ask(lambda: api.issues_list(query))
        first_issue = next(iter(issues), None)

        if first_issue:
            image_url = first_issue.image if hasattr(first_issue, "image") else None

            if image_url:
                image_url_str = str(image_url)
                _cache_image(series_id, image_url_str)
                logger.fdebug("[METRON] Fetched and cached image for series %s: %s" % (series_id, image_url_str))
                return image_url_str

        logger.fdebug("[METRON] No image found for series %s" % series_id)
        _cache_image(series_id, None)
        return None

    except Exception as e:
        logger.warn("[METRON] Failed to fetch series image for %s: %s" % (series_id, e))
        return None
