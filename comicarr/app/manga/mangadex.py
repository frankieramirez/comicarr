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
MangaDex API integration for manga search and metadata functionality.

Uses the MangaDex API v5 to search for manga series and retrieve chapter information.
Provides chapter-level tracking which aligns with Comicarr's issue-level tracking model.

API Documentation: https://api.mangadex.org/docs/
"""

import re
import threading
import time
from datetime import date, datetime
from itertools import zip_longest

import requests

from comicarr.app.common import series_kind
from comicarr.app.common.user_agent import app_user_agent
from comicarr.app.core import logger, runtime
from comicarr.app.manga import manga_parser
from comicarr.app.series.service import listLibrary

MANGADEX_API_BASE = "https://api.mangadex.org"

_IMAGE_CACHE = {}
_MANGA_CACHE = {}
_CHAPTER_CACHE = {}

CACHE_TTL = 3600

_last_request_time = 0
# MangaDex allows about five requests a second for everything behind one address.
_rate_limit_interval = 0.25
_rate_limit_lock = threading.Lock()

# https://api.mangadex.org/docs/2-limitations/: going on after HTTP 429 leads to
# a ban of the address, which answers HTTP 403, and going on after that to no
# answer at all. Each further request makes that last longer.
_PAUSE_SECONDS = {429: 2, 403: 60}
_LONGEST_PAUSE = 600
# Requests wait for a shorter pause than this and fail at once in a longer one.
_LONGEST_WAIT = 5
# Each refusal doubles the interval, at most twice, until this long after the last one.
_SLOW_SECONDS = 600
_MOST_SLOWDOWNS = 2
# An import does not wait any more after this many refusals without an answer in between.
_MOST_REFUSALS = 4
_refusal_lock = threading.Lock()


class _Refusals:
    """What MangaDex's refusals ask of every thread. Times are ``time.monotonic()``."""

    def __init__(self):
        self.last = None
        self.banned = False
        self.in_a_row = 0
        self.slowdowns = 0
        self.paused_until = 0


_refusals = _Refusals()

# Answers read before the add that a thread runs, see mangadex_ahead.
_ahead = threading.local()

CONTENT_RATING_MAP = {"safe": "safe", "suggestive": "suggestive", "erotica": "erotica", "pornographic": "pornographic"}


def _rate_limit():
    """
    Wait for the next slot of the pace that all threads share.

    False, without a wait, while MangaDex wants no requests for longer than that.
    """
    global _last_request_time
    with _rate_limit_lock:
        while pause_left() <= _LONGEST_WAIT:
            ready = max(_last_request_time + _interval(), _refusals.paused_until)
            wait = ready - time.monotonic()
            if wait <= 0:
                _last_request_time = time.monotonic()
                return True
            time.sleep(wait)
    return False


def _interval():
    if _refusals.last is None or time.monotonic() - _refusals.last > _SLOW_SECONDS:
        return _rate_limit_interval
    return _rate_limit_interval * 2**_refusals.slowdowns


def pause_left():
    """For how many seconds MangaDex wants no requests."""
    return max(0, _refusals.paused_until - time.monotonic())


def import_pause():
    """How long an import should wait before its next series. 0 when waiting has not helped."""
    return pause_left() if _refusals.in_a_row <= _MOST_REFUSALS else 0


def _asked_pause(headers):
    """The pause in seconds that a refusal's headers ask for, or 0."""
    try:
        if headers.get("Retry-After"):
            return float(headers["Retry-After"])
        # The end of the current period, as a UNIX timestamp.
        return float(headers.get("X-RateLimit-Retry-After") or 0) - time.time()
    except (TypeError, ValueError):
        return 0


def _is_refusal(response):
    """Whether MangaDex wants fewer requests. Its API explains any other HTTP 403 in JSON."""
    if response.status_code != 403:
        return response.status_code == 429
    try:
        return response.json().get("result") != "error"
    except Exception:
        return True


def _refused(status_code, headers, sent):
    """Pause all requests after one that was sent at ``sent``, and slow down those that follow."""
    with _refusal_lock:
        now = time.monotonic()
        if _refusals.last is None or now - _refusals.last > _SLOW_SECONDS:
            _refusals.slowdowns = 0
        # Requests on their way together are refused together, which counts once.
        if _refusals.last is None or sent > _refusals.last:
            _refusals.in_a_row += 1
            _refusals.slowdowns = min(_refusals.slowdowns + 1, _MOST_SLOWDOWNS)
        _refusals.last = now
        _refusals.banned = status_code == 403
        pause = _PAUSE_SECONDS[status_code] * 2 ** min(_refusals.in_a_row - 1, 9)
        pause = min(max(pause, _asked_pause(headers)), _LONGEST_PAUSE)
        _refusals.paused_until = max(_refusals.paused_until, now + pause)
        logger.warn("[MANGADEX] MangaDex refuses requests (HTTP %s). Pausing %d s." % (status_code, pause))


def _answered():
    _refusals.in_a_row, _refusals.banned = 0, False


def _not_answered(sent):
    """A request got no answer. During a ban that is a refusal, too."""
    if _refusals.banned:
        _refused(403, {}, sent)


def request_key(endpoint, params):
    """What an answer read ahead is kept under."""
    return endpoint, repr(params)


def use_answers(answers):
    """Let this thread's requests take these answers, by ``request_key``. None ends it."""
    _ahead.answers = answers


def cover_wait():
    """The pause before a cover when this thread's add was read ahead, else None for the usual one."""
    return _rate_limit if getattr(_ahead, "answers", None) is not None else None


def _make_request(endpoint, params=None, method="GET"):
    """
    Make a rate-limited request to the MangaDex API.

    Args:
        endpoint: API endpoint (without base URL)
        params: Query parameters
        method: HTTP method (GET, POST, etc.)

    Returns:
        JSON response data or None on error
    """
    answer = (getattr(_ahead, "answers", None) or {}).pop(request_key(endpoint, params), None)
    if answer is not None:
        return answer

    if _rate_limit() is False:
        logger.warn("[MANGADEX] Not asking for %s: MangaDex wants no requests for %d s" % (endpoint, pause_left()))
        return None

    sent = time.monotonic()
    url = f"{MANGADEX_API_BASE}{endpoint}"
    headers = {"User-Agent": app_user_agent()}

    try:
        if method == "GET":
            response = requests.get(url, params=params, headers=headers, timeout=30)
        else:
            response = requests.request(method, url, params=params, headers=headers, timeout=30)

        response.raise_for_status()
        _answered()
        return response.json()

    except requests.exceptions.Timeout:
        logger.error("[MANGADEX] Request timeout for %s" % endpoint)
        _not_answered(sent)
        return None
    except requests.exceptions.HTTPError as e:
        response = e.response
        status_code = response.status_code if response is not None else "unknown"
        request_id = response.headers.get("x-request-id", "unknown") if response is not None else "unknown"
        detail = response.text if response is not None else str(e)
        detail = " ".join(str(detail).split())[:400]
        logger.error(
            "[MANGADEX] HTTP %s for %s (request-id: %s): %s"
            % (status_code, endpoint, request_id, detail or "No response body")
        )
        if response is not None and _is_refusal(response):
            _refused(response.status_code, response.headers, sent)
        return None
    except requests.exceptions.RequestException as e:
        logger.error("[MANGADEX] Request failed: %s" % e)
        _not_answered(sent)
        return None
    except Exception as e:
        logger.error("[MANGADEX] Unexpected error: %s" % e)
        return None


def _get_content_ratings():
    """
    Get the list of content ratings to include based on config.

    Returns:
        List of content rating strings for the API
    """
    if not runtime.current().config or not runtime.current().config.MANGADEX_CONTENT_RATING:
        return ["safe", "suggestive"]

    ratings = runtime.current().config.MANGADEX_CONTENT_RATING.split(",")
    return [r.strip().lower() for r in ratings if r.strip().lower() in CONTENT_RATING_MAP]


def _get_languages():
    """
    Get the list of languages to filter by from config.

    Returns:
        List of language codes (ISO 639-1)
    """
    if not runtime.current().config or not runtime.current().config.MANGADEX_LANGUAGES:
        return ["en"]

    languages = runtime.current().config.MANGADEX_LANGUAGES.split(",")
    return [lang.strip().lower() for lang in languages if lang.strip()]


# MangaDex lists most Spanish and Portuguese chapters under the code of Latin America and of Brazil only.
_AMERICAN = {"es": "es-la", "pt": "pt-br"}


def _chapter_languages():
    """The languages somebody chose. Last come the American codes of "es" and "pt", for chapters that have no other."""
    chosen = _get_languages()
    return list(dict.fromkeys(chosen + [_AMERICAN[language] for language in chosen if language in _AMERICAN]))


def _extract_cover_url(manga_data):
    """
    Extract cover image URL from manga data.

    Args:
        manga_data: Manga object from API response

    Returns:
        Cover URL string or default placeholder
    """
    manga_id = manga_data.get("id")
    relationships = manga_data.get("relationships", [])

    for rel in relationships:
        if rel.get("type") == "cover_art":
            cover_filename = rel.get("attributes", {}).get("fileName")
            if cover_filename:
                return f"https://uploads.mangadex.org/covers/{manga_id}/{cover_filename}.256.jpg"

    return None


def _extract_author(manga_data):
    """
    Extract author name from manga relationships.

    Args:
        manga_data: Manga object from API response

    Returns:
        Author name string or 'Unknown'
    """
    relationships = manga_data.get("relationships", [])

    for rel in relationships:
        if rel.get("type") == "author":
            return rel.get("attributes", {}).get("name", "Unknown")

    return "Unknown"


def _extract_artist(manga_data):
    """
    Extract artist name from manga relationships.

    Args:
        manga_data: Manga object from API response

    Returns:
        Artist name string or 'Unknown'
    """
    relationships = manga_data.get("relationships", [])

    for rel in relationships:
        if rel.get("type") == "artist":
            return rel.get("attributes", {}).get("name", "Unknown")

    return "Unknown"


def _links(attributes):
    """Return a manga's external links as a dict.

    MangaDex sends ``"links": null`` for an entry with no links, so a
    ``.get("links", {})`` default never applies and the null reaches the
    caller (#1619).
    """
    links = (attributes or {}).get("links")
    return links if isinstance(links, dict) else {}


def _get_localized_string(localized_dict, preferred_languages=None):
    """
    Get a string from a localized dictionary, preferring certain languages.

    Args:
        localized_dict: Dictionary with language codes as keys
        preferred_languages: List of preferred language codes

    Returns:
        String value in preferred language or first available
    """
    if not localized_dict:
        return None

    if preferred_languages is None:
        preferred_languages = _get_languages() + ["en", "ja", "ja-ro"]

    for lang in preferred_languages:
        if lang in localized_dict:
            return localized_dict[lang]

    if localized_dict:
        return next(iter(localized_dict.values()))

    return None


SEARCH_FAILED_ERROR = "MangaDex could not be reached or returned an error. Try again."


def _search_failed(page_limit, page_offset):
    """The search_manga answer for a failed request: empty results plus ``error``."""
    return {
        "results": [],
        "pagination": {"total": 0, "limit": page_limit, "offset": page_offset, "returned": 0},
        "error": SEARCH_FAILED_ERROR,
    }


_TITLE_ID = re.compile(
    r"(?:(?:https?://)?(?:www\.)?mangadex\.org/(?:title|manga)/|md-)?"
    r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:[/?#].*)?",
    re.IGNORECASE,
)


def id_from(text):
    """The MangaDex ID when ``text`` is one, or the link of a series; None otherwise."""
    found = _TITLE_ID.fullmatch(str(text or "").strip())
    return found.group(1).lower() if found else None


def search_manga(name, limit=None, offset=None, sort=None):
    """
    Search for manga series using MangaDex API.

    Args:
        name: Manga name to search for
        limit: Number of results per page
        offset: Offset for pagination
        sort: Sort order (relevance, latestUploadedChapter, followedCount, etc.)

    Returns:
        dict with 'results' list and 'pagination' metadata. A failed request
        also carries ``error``; a genuine no-match does not.
    """
    search_start_time = time.time()
    logger.info("[MANGADEX] Starting search for: %s (limit=%s, offset=%s, sort=%s)" % (name, limit, offset, sort))

    if not runtime.current().config.MANGADEX_ENABLED:
        logger.warn("[MANGADEX] MangaDex integration is not enabled")
        return {"results": [], "pagination": {"total": 0, "limit": limit or 50, "offset": offset or 0, "returned": 0}}

    comicLibrary = listLibrary()

    page_limit = min(limit, 100) if limit else 50
    page_offset = offset if offset else 0

    manga_id = id_from(name)
    params = {
        **({"ids[]": [manga_id]} if manga_id else {"title": name}),
        "limit": page_limit,
        "offset": page_offset,
        "includes[]": ["cover_art", "author", "artist"],
        "contentRating[]": _get_content_ratings(),
        "order[relevance]": "desc",
    }

    if sort:
        params.pop("order[relevance]", None)
        sort_mapping = {
            "relevance": {"order[relevance]": "desc"},
            "latest": {"order[latestUploadedChapter]": "desc"},
            "oldest": {"order[latestUploadedChapter]": "asc"},
            "title_asc": {"order[title]": "asc"},
            "title_desc": {"order[title]": "desc"},
            "year_desc": {"order[year]": "desc"},
            "year_asc": {"order[year]": "asc"},
            "follows": {"order[followedCount]": "desc"},
        }
        if sort in sort_mapping:
            params.update(sort_mapping[sort])
        else:
            params["order[relevance]"] = "desc"

    try:
        data = _make_request("/manga", params=params)

        if not data or data.get("result") != "ok":
            # A failed request is not a no-match: a real no-match comes back
            # "ok" with an empty data list. Say so, so callers can retry.
            logger.error("[MANGADEX] Search failed for: %s" % name)
            return _search_failed(page_limit, page_offset)

        manga_list = data.get("data", [])
        total_results = data.get("total", 0)
        comiclist = []

        for manga in manga_list:
            manga_id = manga.get("id")
            attributes = manga.get("attributes", {})

            title = _get_localized_string(attributes.get("title", {}))
            if not title:
                alt_titles = attributes.get("altTitles", [])
                for alt in alt_titles:
                    title = _get_localized_string(alt)
                    if title:
                        break
            if not title:
                title = "Unknown"

            year = attributes.get("year") or "0000"
            status = attributes.get("status", "unknown")
            content_rating = attributes.get("contentRating", "safe")
            description = _get_localized_string(attributes.get("description", {})) or "No description available"

            cover_url = _extract_cover_url(manga)

            alt_titles = []
            for alt in attributes.get("altTitles", []):
                for lang_val in alt.values():
                    if lang_val and lang_val != title:
                        alt_titles.append(lang_val)

            author = _extract_author(manga)

            links = _links(attributes)
            mal_id = str(links.get("mal")) if links.get("mal") else None

            haveit = "No"
            mangadex_id = series_kind.add_prefix(manga_id, series_kind.SeriesProvider.MANGADEX)
            mal_key = series_kind.add_prefix(mal_id, series_kind.SeriesProvider.MYANIMELIST)
            if mangadex_id in comicLibrary:
                haveit = comicLibrary[mangadex_id]
            elif mal_key and mal_key in comicLibrary:
                haveit = comicLibrary[mal_key]
            elif title and year:
                name_key = "name:" + title.lower().strip() + ":" + str(year).strip()
                if name_key in comicLibrary:
                    haveit = comicLibrary[name_key]

            yearRange = [str(year)]
            if str(year).isdigit():
                current_year = datetime.now().year
                for y in range(int(year), min(int(year) + 30, current_year + 1)):
                    if str(y) not in yearRange:
                        yearRange.append(str(y))

            comiclist.append(
                {
                    "name": title,
                    "comicyear": str(year) if year else "0000",
                    "comicid": mangadex_id,
                    "cv_comicid": None,
                    "url": f"https://mangadex.org/title/{manga_id}",
                    "issues": "0",
                    "comicimage": cover_url,
                    "comicthumb": cover_url,
                    "publisher": author,
                    "description": description[:500] if description else None,
                    "deck": None,
                    "type": "Manga",
                    "haveit": haveit,
                    "lastissueid": None,
                    "firstissueid": None,
                    "volume": None,
                    "imprint": None,
                    "seriesrange": yearRange,
                    "status": status,
                    "content_rating": content_rating,
                    "content_type": "manga",
                    "alt_titles": alt_titles,
                    "reading_direction": "rtl",
                    "metadata_source": "mangadex",
                    "external_id": manga_id,
                    "mal_id": mal_id,
                }
            )

        search_duration = time.time() - search_start_time
        logger.info("[MANGADEX] Search completed in %.2f seconds (%d results)" % (search_duration, len(comiclist)))

        return {
            "results": comiclist,
            "pagination": {
                "total": total_results,
                "limit": page_limit,
                "offset": page_offset,
                "returned": len(comiclist),
            },
        }

    except Exception as e:
        logger.error("[MANGADEX] Search failed: %s" % e)
        import traceback

        logger.error("[MANGADEX] Traceback: %s" % traceback.format_exc())
        return _search_failed(page_limit, page_offset)


def _titles_for_search(attributes, title):
    """The alternate titles that release names use: in your languages, English and romaji, and last the original one.

    MangaDex lists them in every language and no useful order, and only the
    first few are searched. So each language gives its first title before any
    gives its second. Titles in other languages are left out: a release under
    one of them is in that language too.
    """
    found = {}
    known = {_title_key(title)}
    for alt in attributes.get("altTitles") or []:
        for language, text in alt.items():
            # "!" and "#" separate the stored titles.
            text = " ".join(re.sub("[!#]", " ", text or "").split())
            key = _title_key(text)
            if key and key not in known:
                known.add(key)
                found.setdefault("romaji" if language.endswith("-ro") else language, []).append(text)
    order = dict.fromkeys([*_get_languages(), "en", "romaji"])
    turns = zip_longest(*(found.get(language, ()) for language in order))
    original = attributes.get("originalLanguage") or "ja"
    last = () if original in order else found.get(original, ())
    return [text for turn in turns for text in turn if text] + list(last)


def _title_key(title):
    return re.sub(r"[\W_]", "", manga_parser.plain_letters(title or "")).lower()


def details_request(manga_id):
    """The request for the details of one manga."""
    return f"/manga/{manga_id}", {"includes[]": ["cover_art", "author", "artist", "tag"]}


def get_manga_details(manga_id):
    """
    Get detailed information about a specific manga.

    Args:
        manga_id: MangaDex manga UUID (without md- prefix)

    Returns:
        dict with manga details or None on error
    """
    manga_id = series_kind.strip_prefix(manga_id)

    cache_key = manga_id
    if cache_key in _MANGA_CACHE:
        cache_entry = _MANGA_CACHE[cache_key]
        if time.time() - cache_entry["timestamp"] < CACHE_TTL:
            logger.fdebug("[MANGADEX] Cache hit for manga %s" % manga_id)
            return cache_entry["data"]

    logger.info("[MANGADEX] Fetching details for manga: %s" % manga_id)

    data = _make_request(*details_request(manga_id))

    if not data or data.get("result") != "ok":
        logger.error("[MANGADEX] Failed to fetch manga details for %s" % manga_id)
        return None

    manga = data.get("data", {})
    attributes = manga.get("attributes", {})

    title = _get_localized_string(attributes.get("title", {}))
    alt_titles = _titles_for_search(attributes, title)

    description = _get_localized_string(attributes.get("description", {}))

    tags = []
    for tag in attributes.get("tags", []):
        tag_name = _get_localized_string(tag.get("attributes", {}).get("name", {}))
        if tag_name:
            tags.append(tag_name)

    links = _links(attributes)

    details = {
        "id": series_kind.add_prefix(manga_id, series_kind.SeriesProvider.MANGADEX),
        "mangadex_id": manga_id,
        "name": title,
        "alt_titles": alt_titles,
        "description": description,
        "year": attributes.get("year"),
        "status": attributes.get("status", "unknown"),
        "content_rating": attributes.get("contentRating", "safe"),
        "original_language": attributes.get("originalLanguage", "ja"),
        "last_chapter": attributes.get("lastChapter"),
        "last_volume": attributes.get("lastVolume"),
        "tags": tags,
        "author": _extract_author(manga),
        "artist": _extract_artist(manga),
        "cover_url": _extract_cover_url(manga),
        "url": f"https://mangadex.org/title/{manga_id}",
        "content_type": "manga",
        "reading_direction": "rtl",
        "metadata_source": "mangadex",
        "created_at": attributes.get("createdAt"),
        "updated_at": attributes.get("updatedAt"),
        "mal_id": str(links.get("mal")) if links.get("mal") else None,
        "links": links,
    }

    _MANGA_CACHE[cache_key] = {"data": details, "timestamp": time.time()}

    return details


def find_by_mal_id(mal_id, title_hint=None, alternate_titles=None, *, allow_title_match=True):
    """Find MangaDex manga UUID by its MyAnimeList ID.

    Searches MangaDex by the primary and alternate MAL titles, then checks
    each result's links.mal field to find the matching entry.

    Args:
        mal_id: MAL numeric ID (string or int, without mal- prefix)
        title_hint: Manga title to search MangaDex with
        alternate_titles: Optional alternate titles to try if the primary
            lookup fails or does not return an exact MAL link match
        allow_title_match: When True (default), fall back to a >=60% title
            similarity if no result has links.mal equal to ``mal_id``. Duplicate
            guards must pass False so a sequel or spin-off cannot block a MAL add.

    Returns:
        MangaDex manga UUID (string) or None if not found
    """
    mal_id_str = series_kind.strip_prefix(mal_id)

    raw_titles = [title_hint]
    if alternate_titles:
        if isinstance(alternate_titles, str):
            raw_titles.append(alternate_titles)
        else:
            raw_titles.extend(alternate_titles)

    title_hints = []
    seen_titles = set()
    for title in raw_titles:
        title = str(title).strip() if title else ""
        normalized = title.casefold()
        if not title or normalized in seen_titles:
            continue
        seen_titles.add(normalized)
        title_hints.append(title)

    title_hints = title_hints[:6]
    if not title_hints:
        logger.warn("[MANGADEX] find_by_mal_id called without title_hint for MAL %s" % mal_id_str)
        return None

    logger.info("[MANGADEX] Looking up MangaDex UUID for MAL ID %s using %d title(s)" % (mal_id_str, len(title_hints)))

    from comicarr.app.imports.scanutil import name_similarity

    best_uuid = None
    best_score = 0.0
    for search_title in title_hints:
        params = {
            "title": search_title,
            "limit": 10,
            "contentRating[]": _get_content_ratings(),
            "order[relevance]": "desc",
        }
        data = _make_request("/manga", params=params)
        if not data or data.get("result") != "ok":
            logger.warn(
                "[MANGADEX] MAL %s lookup failed for title '%s'; trying remaining titles" % (mal_id_str, search_title)
            )
            continue

        for manga in data.get("data", []):
            links = _links(manga.get("attributes"))
            if str(links.get("mal", "")) == mal_id_str:
                manga_uuid = manga.get("id")
                logger.info("[MANGADEX] Found MAL %s -> MangaDex %s (via links.mal)" % (mal_id_str, manga_uuid))
                return manga_uuid

        for manga in data.get("data", []):
            attributes = manga.get("attributes", {})
            candidate_titles = [_get_localized_string(attributes.get("title", {}))]
            candidate_titles.extend(_get_localized_string(alt) for alt in attributes.get("altTitles", []))

            score = 0.0
            for hint in title_hints:
                for candidate_title in candidate_titles:
                    if candidate_title:
                        score = max(score, name_similarity(hint, candidate_title))

            if score > best_score:
                best_score = score
                best_uuid = manga.get("id")

    if allow_title_match and best_uuid and best_score >= 0.6:
        logger.info(
            "[MANGADEX] Found MAL %s -> MangaDex %s (via title match, %.1f%%)"
            % (mal_id_str, best_uuid, best_score * 100)
        )
        return best_uuid

    logger.info("[MANGADEX] No MangaDex match found for MAL %s" % mal_id_str)
    return None


def include_unavailable_metadata():
    """Whether manga adds and refreshes should ask for unavailable uploads."""
    return getattr(runtime.current().config, "MANGADEX_INCLUDE_UNAVAILABLE", False)


def _publication_date(publish_at):
    try:
        return date.fromisoformat((publish_at or "")[:10]).isoformat()
    except ValueError:
        return None


def get_fallback_chapter_dates(manga_id, chapter_numbers):
    """Look up dates across all languages, returning results from completed batches."""
    numbers = sorted(set(chapter_numbers))
    priority = {language: index for index, language in enumerate(_chapter_languages())}
    dates = {}
    limit = 100
    for start in range(0, len(numbers), limit):
        batch = numbers[start : start + limit]
        best_dates = {}
        offset = 0
        while True:
            data = _make_request(
                "/chapter",
                {
                    "manga": manga_id,
                    "chapter[]": batch,
                    "includeUnavailable": 1,
                    "limit": limit,
                    "offset": offset,
                    "order[publishAt]": "asc",
                },
            )
            if not data or data.get("result") != "ok":
                return dates

            entries = data.get("data", [])
            total = data.get("total", 0)
            if not entries and offset < total:
                return dates

            for entry in entries:
                attributes = entry.get("attributes", {})
                number = attributes.get("chapter")
                publication = _publication_date(attributes.get("publishAt"))
                if number not in batch or publication is None:
                    continue
                rank = (priority.get(attributes.get("translatedLanguage"), len(priority)), publication)
                if number not in best_dates or rank < best_dates[number]:
                    best_dates[number] = rank

            offset += limit
            if offset >= total:
                break
        dates.update((number, rank[1]) for number, rank in best_dates.items())
    return dates


def chapters_request(manga_id, languages=None, limit=100, offset=0, *, include_unavailable_metadata=False):
    """The request for one page of a manga's chapter list."""
    params = {
        "manga": manga_id,
        "translatedLanguage[]": _chapter_languages() if languages is None else languages,
        "limit": min(limit, 100),
        "offset": offset,
        "order[chapter]": "asc",
        "includes[]": ["scanlation_group"],
    }
    if include_unavailable_metadata:
        params["includeUnavailable"] = 1
    return "/chapter", params


class ChaptersUnanswered(Exception):
    """MangaDex did not answer a request for a chapter list. ``chapters`` is what it did list."""

    def __init__(self, chapters):
        super().__init__("MangaDex did not send the whole chapter list")
        self.chapters = chapters


def get_manga_chapters(manga_id, languages=None, limit=100, offset=0, *, include_unavailable_metadata=False):
    """
    Get chapter list for a manga.

    Args:
        manga_id: MangaDex manga UUID (without md- prefix)
        languages: List of language codes to filter by (defaults to config)
        limit: Number of chapters per request (max 100)
        offset: Offset for pagination
        include_unavailable_metadata: Request metadata for uploads MangaDex cannot serve

    Returns:
        dict with 'chapters' list and 'pagination' metadata, and 'unanswered'
        when the request failed
    """
    manga_id = series_kind.strip_prefix(manga_id)

    logger.info("[MANGADEX] Fetching chapters for manga: %s (offset=%s, limit=%s)" % (manga_id, offset, limit))

    data = _make_request(
        *chapters_request(manga_id, languages, limit, offset, include_unavailable_metadata=include_unavailable_metadata)
    )

    if not data or data.get("result") != "ok":
        logger.error("[MANGADEX] Failed to fetch chapters for manga %s" % manga_id)
        pagination = {"total": 0, "limit": limit, "offset": offset, "returned": 0}
        return {"chapters": [], "pagination": pagination, "unanswered": True}

    chapter_list = data.get("data", [])
    total_chapters = data.get("total", 0)
    chapters = []

    for chapter in chapter_list:
        chapter_id = chapter.get("id")
        attributes = chapter.get("attributes", {})

        group_name = None
        for rel in chapter.get("relationships", []):
            if rel.get("type") == "scanlation_group":
                group_name = rel.get("attributes", {}).get("name")
                break

        chapter_num = attributes.get("chapter")
        volume_num = attributes.get("volume")

        chapters.append(
            {
                "id": chapter_id,
                "chapter": chapter_num,
                "volume": volume_num,
                "title": attributes.get("title"),
                "language": attributes.get("translatedLanguage"),
                "pages": attributes.get("pages", 0),
                "publish_at": attributes.get("publishAt"),
                "created_at": attributes.get("createdAt"),
                "updated_at": attributes.get("updatedAt"),
                "scanlation_group": group_name,
                "external_url": attributes.get("externalUrl"),
                "unavailable": attributes.get("isUnavailable", False),
                "issue_number": chapter_num,
                "issue_name": attributes.get("title") or f"Chapter {chapter_num}",
                "release_date": attributes.get("publishAt", "")[:10] if attributes.get("publishAt") else None,
            }
        )

    logger.info("[MANGADEX] Found %d chapters for manga %s" % (len(chapters), manga_id))

    return {
        "chapters": chapters,
        "pagination": {"total": total_chapters, "limit": limit, "offset": offset, "returned": len(chapters)},
    }


def _aggregate_values(container):
    """Iterate a MangaDex aggregate mapping that may arrive as a list.

    The aggregate endpoint returns "volumes" (and sometimes "chapters") as a
    keyed object normally, but as a bare JSON array when empty - calling
    .items() on that crashed manga import for chapterless series (#765).
    """
    if isinstance(container, dict):
        return container.values()
    if isinstance(container, list):
        return container
    return []


def aggregate_request(manga_id):
    """The request for a manga's volumes and chapter numbers, in every language."""
    return "/manga/%s/aggregate" % manga_id, {}


def get_highest_chapter_number(manga_id):
    """
    Get the highest whole chapter number a manga has reached, in any language.

    Calls the MangaDex aggregate endpoint WITHOUT any translatedLanguage
    filter, so English fan translations that were DMCA'd still count.

    This is the last chapter's number, not how many chapters there are: a
    series that splits chapters into parts ("1.1", "1.2", ...) lists far
    more chapter numbers than its last chapter, and counting them generated
    chapters that do not exist (#1607). Decimal parts round down, so "86.1"
    means the series has reached chapter 86. Non-numeric chapter labels
    (extras, oneshots) are ignored.

    Args:
        manga_id: MangaDex manga UUID (with or without md- prefix)

    Returns:
        int: Highest whole chapter number, or 0 if the API call fails or no
        chapter is numbered
    """
    manga_id = series_kind.strip_prefix(manga_id)

    logger.info("[MANGADEX] Fetching language-unfiltered aggregate for manga: %s" % manga_id)

    data = _make_request(*aggregate_request(manga_id))

    if not data or data.get("result") != "ok":
        logger.error("[MANGADEX] Failed to fetch unfiltered aggregate for manga %s" % manga_id)
        return 0

    highest = 0
    for volume_data in _aggregate_values(data.get("volumes")):
        if not isinstance(volume_data, dict):
            continue
        for ch_data in _aggregate_values(volume_data.get("chapters")):
            if not isinstance(ch_data, dict):
                continue
            highest = max(highest, whole_chapter_number(ch_data.get("chapter")))

    logger.info("[MANGADEX] Unfiltered aggregate: highest chapter %d for manga %s" % (highest, manga_id))
    return highest


def whole_chapter_number(chapter):
    """The whole chapter a chapter label belongs to ("86.1" -> 86), or 0 when it has none."""
    try:
        number = float(str(chapter).strip())
    except (TypeError, ValueError):
        return 0
    if number != number or number in (float("inf"), float("-inf")) or number < 0:
        return 0
    return int(number)


def get_all_chapters(
    manga_id, languages=None, include_unavailable=True, *, include_unavailable_metadata=False, fill_missing_dates=False
):
    """
    Get all chapters for a manga (handles pagination automatically).

    When include_unavailable=True, generates entries for ALL chapters up to
    lastChapter from manga metadata, even if they don't have uploads.

    Args:
        manga_id: MangaDex manga UUID (without md- prefix)
        languages: List of language codes to filter by
        include_unavailable: If True, include chapters without uploads
        include_unavailable_metadata: Request metadata for uploads MangaDex cannot serve
        fill_missing_dates: Use another configured upload's date when the preferred entry has none

    Returns:
        List of all chapters

    Raises:
        ChaptersUnanswered: when a request failed. That list is not cached, so
        the next call asks again.
    """
    manga_id = series_kind.strip_prefix(manga_id)

    priority = languages if languages is not None else _chapter_languages()
    cache_key = (manga_id, tuple(priority), include_unavailable, include_unavailable_metadata, fill_missing_dates)
    if cache_key in _CHAPTER_CACHE:
        cache_entry = _CHAPTER_CACHE[cache_key]
        if time.time() - cache_entry["timestamp"] < CACHE_TTL:
            logger.fdebug("[MANGADEX] Cache hit for chapters of manga %s" % manga_id)
            return cache_entry["data"]

    fetched_chapters = []
    unanswered = False
    offset = 0
    limit = 100

    while True:
        result = get_manga_chapters(
            manga_id,
            languages=priority,
            limit=limit,
            offset=offset,
            include_unavailable_metadata=include_unavailable_metadata,
        )
        chapters = result.get("chapters", [])
        fetched_chapters.extend(chapters)
        unanswered = bool(result.get("unanswered"))

        pagination = result.get("pagination", {})
        total = pagination.get("total", 0)

        if unanswered or offset + limit >= total or not chapters:
            break

        offset += limit

    # A chapter number can arrive once per translated language. Collapse those
    # duplicates to a single entry, preferring the earliest language in the
    # configured priority order (config order is the priority order). Without
    # this the importer keys issues by chapter number alone and upserts
    # last-wins, so an enabled fallback language silently overwrites the
    # preferred one and the chapter surfaces in the UI in a language the
    # operator never chose to read. Within that language prefer an available
    # upload when one exists.
    def _chapter_rank(chapter):
        language = (chapter.get("language") or "").lower()
        try:
            language_rank = priority.index(language)
        except ValueError:
            language_rank = len(priority)
        return language_rank, bool(chapter.get("unavailable"))

    preferred_by_number = {}
    dated_by_number = {}
    unnumbered = []
    for ch in fetched_chapters:
        ch_num = ch.get("chapter")
        if ch_num is None:
            unnumbered.append(ch)
            continue
        key = str(ch_num)
        incumbent = preferred_by_number.get(key)
        if incumbent is None or _chapter_rank(ch) < _chapter_rank(incumbent):
            preferred_by_number[key] = ch
        if fill_missing_dates:
            publication = _publication_date(ch.get("publish_at"))
            if publication:
                rank = (_chapter_rank(ch), publication)
                if key not in dated_by_number or rank < dated_by_number[key]:
                    dated_by_number[key] = rank

    for key, (_, publication) in dated_by_number.items():
        preferred = preferred_by_number[key]
        if _publication_date(preferred.get("publish_at")) is None:
            preferred_by_number[key] = {**preferred, "release_date": publication, "date_from_fallback": True}

    all_chapters = list(preferred_by_number.values()) + unnumbered

    if include_unavailable:
        manga_details = get_manga_details(manga_id)
        unanswered = unanswered or manga_details is None
        last_chapter_str = (manga_details or {}).get("last_chapter")

        if last_chapter_str:
            try:
                last_chapter = int(float(last_chapter_str))
                logger.info("[MANGADEX] Manga has %d total chapters (lastChapter from metadata)" % last_chapter)

                for ch_num in range(1, last_chapter + 1):
                    ch_num_str = str(ch_num)
                    if ch_num_str in preferred_by_number:
                        continue

                    all_chapters.append(
                        {
                            "id": f"unavailable-{manga_id}-{ch_num}",
                            "chapter": ch_num_str,
                            "volume": None,
                            "title": None,
                            "language": "en",
                            "pages": 0,
                            "publish_at": None,
                            "created_at": None,
                            "updated_at": None,
                            "scanlation_group": None,
                            "external_url": None,
                            "unavailable": True,
                            "placeholder": True,
                        }
                    )
            except (ValueError, TypeError) as e:
                logger.warning('[MANGADEX] Could not parse lastChapter "%s": %s' % (last_chapter_str, e))

    def sort_key(ch):
        ch_num = ch.get("chapter")
        if ch_num is None:
            return float("inf")
        try:
            return float(ch_num)
        except (ValueError, TypeError):
            return float("inf")

    all_chapters.sort(key=sort_key)

    if unanswered:
        raise ChaptersUnanswered(all_chapters)

    _CHAPTER_CACHE[cache_key] = {"data": all_chapters, "timestamp": time.time()}

    unavailable_count = sum(bool(ch.get("unavailable")) for ch in all_chapters)
    logger.info(
        "[MANGADEX] Retrieved total of %d chapters (%d available, %d unavailable) for manga %s"
        % (len(all_chapters), len(all_chapters) - unavailable_count, unavailable_count, manga_id)
    )
    return all_chapters


def clear_cache():
    """Clear all in-memory caches."""
    global _IMAGE_CACHE, _MANGA_CACHE, _CHAPTER_CACHE
    _IMAGE_CACHE = {}
    _MANGA_CACHE = {}
    _CHAPTER_CACHE = {}
    logger.info("[MANGADEX] Caches cleared")
