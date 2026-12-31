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


import decimal
import http.client
import math
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from xml.dom.minidom import parseString
from xml.parsers.expat import ExpatError

from comicarr.app.core import logger, runtime
from comicarr.app.metadata import cv
from comicarr.app.search.service import ignored_publisher_check
from comicarr.app.series.service import haveit_for_series_id, listLibrary
from comicarr.app.storyarcs.service import listStoryArcs


def patch_http_response_read(func):
    def inner(*args):
        try:
            return func(*args)
        except http.client.IncompleteRead as e:
            return e.partial

    return inner


http.client.HTTPResponse.read = patch_http_response_read(http.client.HTTPResponse.read)


class ComicVineError(Exception):
    """ComicVine gave no usable answer to a search."""


class ComicVineRefused(ComicVineError):
    """ComicVine refused a search because it got too many requests."""


class ComicVineKeyRejected(ComicVineError):
    """ComicVine did not accept the API key."""


_KEY_REJECTED = "100"
_KEY_REJECTED_TEXT = "Comic Vine rejected the API key. Check it in Settings → Sources and keys."


def _is_refused(response):
    """True for ComicVine's rate limit: HTTP 420 or 429, status 107 in the body, or the page for a banned address."""
    return (
        response.status_code in (420, 429)
        or re.search(rb"<status_code>\s*107\s*</status_code>", response.content) is not None
        or b"Abnormal Traffic Detected" in response.content
    )


def _require_answer(dom):
    status = None if dom is None else _first_text(dom, "status_code")
    if status == _KEY_REJECTED:
        raise ComicVineKeyRejected(_first_text(dom, "error"))
    if status != "1":
        raise ComicVineError("no answer" if dom is None else _first_text(dom, "error"))


def search_error_text(error):
    """What to tell the person whose search ended in this ComicVineError."""
    if isinstance(error, ComicVineRefused):
        return "Comic Vine's request limit is used up. Try again in an hour."
    if isinstance(error, ComicVineKeyRejected):
        return _KEY_REJECTED_TEXT
    return "Comic Vine did not answer the search. Try again in a minute."


def pullsearch(comicapi, comicquery, offset, search_type, sort=None, limit=None, strict=False):

    cnt = 1
    for x in comicquery:
        if cnt == 1:
            filterline = "%s" % x
        else:
            filterline += ",name:%s" % x
        cnt += 1

    sort_param = sort if (sort and sort != "relevance") else None

    limit_param = limit if limit else 100

    sort_segment = "&sort=" + sort_param if sort_param else ""
    PULLURL = (
        runtime.current().cv_url
        + str(search_type)
        + "s?api_key="
        + str(comicapi)
        + "&filter=name:"
        + filterline
        + "&field_list=id,name,start_year,site_detail_url,count_of_issues,image,publisher,deck,description,first_issue,last_issue&format=xml&limit="
        + str(limit_param)
        + sort_segment
        + "&offset="
        + str(offset)
    )

    runtime.current().cv_rate_limiter.acquire()

    payload = None

    try:
        r = runtime.current().cv_session.get(
            PULLURL, params=payload, verify=runtime.current().config.CV_VERIFY, timeout=runtime.current().cv_timeout
        )
    except Exception as e:
        logger.warn("Error fetching data from ComicVine: %s" % e)
        return

    if strict and _is_refused(r):
        raise ComicVineRefused("too many requests (HTTP %s)" % r.status_code)

    try:
        dom = parseString(r.content)
    except ExpatError:
        if "Abnormal Traffic Detected" in r.content.decode("utf-8"):
            logger.error("ComicVine has banned this server's IP address because it exceeded the API rate limit.")
        else:
            logger.warn(
                "[WARNING] ComicVine is not responding correctly at the moment. This is usually due to some problems on their end. If you re-try things again in a few moments, it might work properly."
            )
            runtime.current().backend_status_cv = "down"
        return
    except Exception as e:
        logger.warn("[ERROR] Error returned from CV: %s" % e)
        return
    else:
        return dom


def haveit_for_comicvine(xmlid, comic_library):
    """Return library membership for one ComicVine series ID.

    Distinct ComicVine series can share a display title and year (collected
    editions, translations, alternate publications). Add Series must treat
    each ComicVine ID as its own library member; name/year is not identity.
    """
    return haveit_for_series_id(comic_library, xmlid)


def provider_of_series_search():
    """Which one of the two a search for a series asks: "metron" or "comicvine"."""
    ctx = runtime.current()
    return "metron" if getattr(ctx.config, "USE_METRON_SEARCH", False) and ctx.metron_api else "comicvine"


def findComic(
    name,
    mode,
    issue,
    limityear=None,
    search_type=None,
    annual_check=False,
    limit=None,
    offset=None,
    sort=None,
    content_type=None,
    page=None,
    strict=False,
    plain=False,
    asks_once=False,
):
    """Search the configured provider for a series, or ComicVine for a story arc.

    ``page`` is a ComicVine answer that has already been fetched: its rows are
    returned without the imprint check, and nothing is requested.

    ``strict`` raises ComicVineError when ComicVine gives no usable answer, or
    only a part of it, which otherwise reads as a search without results.

    ``plain`` leaves out the imprint and the cover of the rows that take a request each.

    ``asks_once`` is for a caller that does not ask again while a search by "relevance" answers with
    ``sorting``. It gets the order of the first 100 results, or waits for the series of the year it names.
    """
    search_start_time = time.time()
    search_name = name
    logger.info(
        "[SEARCH PERFORMANCE] Starting search for: %s (limit=%s, offset=%s, sort=%s, content_type=%s)"
        % (name, limit, offset, sort, content_type)
    )

    if content_type == "manga" and runtime.current().config.MANGADEX_ENABLED:
        logger.info("[MANGADEX] Using MangaDex API for manga search")
        from comicarr.app.manga import mangadex

        return mangadex.search_manga(name, limit=limit, offset=offset, sort=sort)

    if search_type != "story_arc" and not annual_check and page is None and provider_of_series_search() == "metron":
        logger.info("[METRON] Using Metron API for search")
        from comicarr.app.metadata import metron

        return metron.search_series(
            name, mode=mode, issue=issue, limityear=limityear, limit=limit, offset=offset, sort=sort, covers=not plain
        )

    comicLibrary = listLibrary()
    comiclist = []

    originalname = name
    if "+" in name:
        name = re.sub(r"\+", "PLUS", name)

    pattern = re.compile(r"\w+", re.UNICODE)
    name = pattern.findall(name)

    if "+" in originalname:
        y = []
        for x in name:
            y.append(re.sub("PLUS", "%2B", x))
        name = y

    if limityear is None:
        limityear = "None"

    comicquery = name

    if runtime.current().config.COMICVINE_API == "None" or runtime.current().config.COMICVINE_API is None:
        logger.warn(
            "You have not specified your own ComicVine API key - this is a requirement. Get your own @ http://api.comicvine.com."
        )
        return
    else:
        comicapi = runtime.current().config.COMICVINE_API

    if search_type is None:
        search_type = "volume"

    if (
        page is None
        and isinstance(sort, str)
        and sort in _WHOLE_LIST_SORTS
        and search_type == "volume"
        and limit is not None
        and limit > 0
        and (offset or 0) >= 0
    ):
        return _sorted_search(search_name, mode, issue, limityear, comicapi, comicquery, limit, offset or 0, sort)

    if page is None and sort == "relevance" and search_type == "volume" and (limit or 0) > 0 and (offset or 0) >= 0:

        def ask(title, words, year=None):
            series = _Wanted(title, comicquery, words, year)
            return _relevant_page(
                series, asks_once, mode, issue, limityear, comicapi, min(limit, _CV_PAGE_SIZE), offset or 0
            )

        return _relevant_search(originalname, comicquery, ask)

    if limit is not None:
        page_offset = offset if offset is not None else 0
        page_limit = min(limit, 100)

        if page is None:
            logger.info("[PAGINATION] Fetching single page: limit=%d, offset=%d" % (page_limit, page_offset))
            searched = pullsearch(
                comicapi, comicquery, page_offset, search_type, sort=sort, limit=page_limit, strict=strict
            )
            if strict:
                _require_answer(searched)
        else:
            searched = page
        if searched is None:
            return {
                "results": [],
                "pagination": {"total": 0, "limit": page_limit, "offset": page_offset, "returned": 0},
            }

        totalResults = searched.getElementsByTagName("number_of_total_results")[0].firstChild.wholeText
        logger.fdebug("there are " + str(totalResults) + " total search results")

        if not totalResults:
            return {
                "results": [],
                "pagination": {"total": 0, "limit": page_limit, "offset": page_offset, "returned": 0},
            }

        all_pages = [(0, searched)]
        totalResults_int = int(totalResults)

    else:
        logger.info("[LEGACY] Fetching all results (no pagination parameters)")
        searched = pullsearch(comicapi, comicquery, 0, search_type, sort=sort, strict=strict)
        if strict:
            _require_answer(searched)
        if searched is None:
            return False

        totalResults = searched.getElementsByTagName("number_of_total_results")[0].firstChild.wholeText
        logger.fdebug("there are " + str(totalResults) + " search results...")
        if not totalResults:
            return False
        if int(totalResults) > 1000:
            logger.warn(
                "Search returned more than 1000 hits ["
                + str(totalResults)
                + "]. Only displaying first 1000 results - use more specifics or the exact ComicID if required."
            )
            totalResults = 1000

        totalResults_int = int(totalResults)

        pages_needed = (totalResults_int + 99) // 100

        all_pages = []
        if runtime.current().config.CV_PARALLEL_PAGINATION and pages_needed > 1:
            parallel_start = time.time()
            logger.info(
                "[PARALLEL] Fetching %d pages in parallel (max %d workers)"
                % (pages_needed, runtime.current().config.CV_MAX_PARALLEL_REQUESTS)
            )
            from concurrent.futures import ThreadPoolExecutor, as_completed

            all_pages = [(0, searched)]

            with ThreadPoolExecutor(
                max_workers=min(runtime.current().config.CV_MAX_PARALLEL_REQUESTS, pages_needed - 1)
            ) as executor:
                futures = {
                    executor.submit(
                        pullsearch, comicapi, comicquery, offset_val * 100, search_type, sort=sort
                    ): offset_val
                    for offset_val in range(1, pages_needed)
                }

                for future in as_completed(futures):
                    offset_val = futures[future]
                    try:
                        result = future.result()
                        if result:
                            all_pages.append((offset_val, result))
                    except Exception as e:
                        logger.error("[PARALLEL] Error fetching page %d: %s" % (offset_val, e))

            all_pages.sort(key=lambda x: x[0])
            parallel_duration = time.time() - parallel_start
            logger.info(
                "[PARALLEL] Fetched %d/%d pages successfully in %.2f seconds"
                % (len(all_pages), pages_needed, parallel_duration)
            )
        else:
            countResults = 0
            while countResults < totalResults_int:
                if countResults > 0:
                    searched = pullsearch(comicapi, comicquery, countResults, search_type, sort=sort)
                if searched:
                    all_pages.append((countResults // 100, searched))
                countResults = countResults + 100

        answered = [page for _offset, page in all_pages if _first_text(page, "status_code") == "1"]
        if strict and len(answered) < pages_needed:
            raise ComicVineError("read %d of %d pages" % (len(answered), pages_needed))

    for offset, searched in all_pages:
        comicResults = searched.getElementsByTagName(search_type)
        if not comicResults:
            break
        for result in comicResults:
            if search_type == "story_arc":
                try:
                    logger.fdebug("story_arc ascension")
                    names = len(result.getElementsByTagName("name"))
                    n = 0
                    logger.fdebug("length: " + str(names))
                    xmlpub = None
                    while n < names:
                        logger.fdebug(result.getElementsByTagName("name")[n].parentNode.nodeName)
                        if result.getElementsByTagName("name")[n].parentNode.nodeName == "story_arc":
                            logger.fdebug("yes")
                            try:
                                xmlTag = result.getElementsByTagName("name")[n].firstChild.wholeText
                                xmlTag = xmlTag.strip()
                                logger.fdebug("name: " + xmlTag)
                            except Exception:
                                logger.error(
                                    "There was a problem retrieving the given data from ComicVine. Ensure that www.comicvine.com is accessible."
                                )
                                return

                        elif result.getElementsByTagName("name")[n].parentNode.nodeName == "publisher":
                            logger.fdebug("publisher check.")
                            xmlpub = result.getElementsByTagName("name")[n].firstChild.wholeText

                        n += 1
                except Exception:
                    logger.warn("error retrieving story arc search results.")
                    return

                siteurl = len(result.getElementsByTagName("site_detail_url"))
                s = 0
                logger.fdebug("length: " + str(names))
                xmlurl = None
                while s < siteurl:
                    logger.fdebug(result.getElementsByTagName("site_detail_url")[s].parentNode.nodeName)
                    if result.getElementsByTagName("site_detail_url")[s].parentNode.nodeName == "story_arc":
                        try:
                            xmlurl = result.getElementsByTagName("site_detail_url")[s].firstChild.wholeText
                        except Exception:
                            logger.error(
                                "There was a problem retrieving the given data from ComicVine. Ensure that www.comicvine.com is accessible."
                            )
                            return
                    s += 1

                xmlid = result.getElementsByTagName("id")[0].firstChild.wholeText

                arcinfolist = {
                    "comicyear": None,
                    "issues": "?",
                    "arclist": None,
                    "comicimage": "",
                    "comicthumb": "",
                    "description": "Story Arc - Click to load details",
                    "deck": None,
                    "haveit": "No",
                }
                logger.info("[LAZY LOAD] Story arc %s - details deferred" % xmlid)
                comiclist.append(
                    {
                        "name": xmlTag,
                        "comicyear": arcinfolist["comicyear"],
                        "comicid": xmlid,
                        "cvarcid": xmlid,
                        "url": xmlurl,
                        "issues": arcinfolist["issues"],
                        "comicimage": arcinfolist["comicimage"],
                        "comicthumb": arcinfolist["comicthumb"],
                        "publisher": xmlpub,
                        "description": arcinfolist["description"],
                        "deck": arcinfolist["deck"],
                        "arclist": arcinfolist["arclist"],
                        "haveit": arcinfolist["haveit"],
                    }
                )
            else:
                xmlcnt = result.getElementsByTagName("count_of_issues")[0].firstChild.wholeText
                if issue is not None and str(issue).isdigit():
                    limiter = int(issue) - 1
                else:
                    limiter = 0

                iss_len = len(result.getElementsByTagName("name"))
                i = 0
                xmlfirst = "1"
                xmllast = None
                try:
                    while i < iss_len:
                        if result.getElementsByTagName("name")[i].parentNode.nodeName == "first_issue":
                            xmlfirst = result.getElementsByTagName("issue_number")[i].firstChild.wholeText
                            if "\xbd" in xmlfirst:
                                xmlfirst = "1"
                        elif result.getElementsByTagName("name")[i].parentNode.nodeName == "last_issue":
                            xmllast = result.getElementsByTagName("issue_number")[i].firstChild.wholeText
                        if all([xmllast is not None, xmlfirst is not None]):
                            break
                        i += 1
                except Exception:
                    xmlfirst = "1"

                if all([xmlfirst == xmllast, xmlfirst.isdigit(), xmlcnt == "0"]):
                    xmlcnt = "1"

                try:
                    d = decimal.Decimal(xmlfirst)
                except Exception:
                    d = 1
                if d < 1:
                    cnt_numerical = int(xmlcnt) + 1
                else:
                    cnt_numerical = int(xmlcnt) + int(math.ceil(d))

                if cnt_numerical >= limiter:
                    cnl = len(result.getElementsByTagName("name"))
                    cl = 0
                    xmlTag = "None"
                    xml_lastissueid = "None"
                    xml_firstissueid = "None"
                    while cl < cnl:
                        if result.getElementsByTagName("name")[cl].parentNode.nodeName == "volume":
                            xmlTag = result.getElementsByTagName("name")[cl].firstChild.wholeText
                            xmlTag = xmlTag.strip()

                        if result.getElementsByTagName("name")[cl].parentNode.nodeName == "last_issue":
                            xml_lastissueid = result.getElementsByTagName("id")[cl].firstChild.wholeText
                        if result.getElementsByTagName("name")[cl].parentNode.nodeName == "first_issue":
                            xml_firstissueid = result.getElementsByTagName("id")[cl].firstChild.wholeText
                        cl += 1

                    try:
                        xmlimage = result.getElementsByTagName("super_url")[0].firstChild.wholeText
                    except Exception:
                        try:
                            xmlimage = result.getElementsByTagName("small_url")[0].firstChild.wholeText
                        except Exception:
                            xmlimage = None

                    try:
                        xmlthumb = result.getElementsByTagName("thumb_url")[0].firstChild.wholeText
                    except Exception:
                        xmlthumb = None

                    if (result.getElementsByTagName("start_year")[0].firstChild) is not None:
                        xmlYr = result.getElementsByTagName("start_year")[0].firstChild.wholeText
                    else:
                        xmlYr = "0000"

                    yearRange = []
                    tmpYr = re.sub(r"\?", "", xmlYr)

                    if tmpYr.isdigit():
                        yearRange.append(tmpYr)
                        tmpyearRange = int(xmlcnt) / 12
                        possible_years = int(tmpYr) + tmpyearRange

                        for i in range(int(tmpYr), int(possible_years), 1):
                            if not any(int(x) == int(i) for x in yearRange):
                                yearRange.append(str(i))

                    logger.fdebug(
                        "[RESULT]["
                        + str(limityear)
                        + "] ComicName:"
                        + xmlTag
                        + " -- "
                        + str(xmlYr)
                        + " [Series years: "
                        + str(yearRange)
                        + "]"
                    )
                    if tmpYr != xmlYr:
                        xmlYr = tmpYr

                    if any(v in limityear for v in yearRange) or limityear == "None":
                        xmlurl = result.getElementsByTagName("site_detail_url")[0].firstChild.wholeText
                        idl = len(result.getElementsByTagName("id"))
                        idt = 0
                        xmlid = None
                        while idt < idl:
                            if result.getElementsByTagName("id")[idt].parentNode.nodeName == "volume":
                                xmlid = result.getElementsByTagName("id")[idt].firstChild.wholeText
                                break
                            idt += 1

                        if xmlid is None:
                            logger.error("Unable to figure out the comicid - skipping this : " + str(xmlurl))
                            continue

                        publishers = result.getElementsByTagName("publisher")
                        if len(publishers) > 0:
                            pubnames = publishers[0].getElementsByTagName("name")
                            if len(pubnames) > 0:
                                xmlpub = pubnames[0].firstChild.wholeText
                            else:
                                xmlpub = "Unknown"
                        else:
                            xmlpub = "Unknown"

                        if ignored_publisher_check(xmlpub):
                            continue

                        try:
                            xmldesc = result.getElementsByTagName("description")[0].firstChild.wholeText
                        except Exception:
                            xmldesc = "None"

                        try:
                            xmldeck = result.getElementsByTagName("deck")[0].firstChild.wholeText
                        except Exception:
                            xmldeck = "None"

                        # A fetched page skips this: _sorted_search checks the rows it returns.
                        if page is None and not plain and _checks_imprint(xmlpub):
                            givb = cv.get_imprint_volume_and_booktype(
                                True,
                                xmlYr,
                                xmlpub,
                                xml_firstissueid,
                                xmldesc,
                                xmldeck,
                                annual_check,
                                issue_count=xmlcnt,
                                series_name=xmlTag,
                            )
                            logger.fdebug("givb: %s" % (givb,))
                        else:
                            givb = None
                            logger.fdebug("[SKIP IMPRINT] Skipping imprint validation for publisher: %s" % xmlpub)

                        if givb:
                            if givb["Type"] == "None":
                                xmltype = None
                            else:
                                xmltype = givb["Type"]
                            if givb["ComicDescription"] == "None":
                                pass
                            else:
                                xmldesc = givb["ComicDescription"]
                            if givb["ComicVersion"] == "None":
                                xmlvol = None
                            else:
                                xmlvol = givb["ComicVersion"]
                            if givb["ComicPublisher"] == "None":
                                xmlpub = None
                            else:
                                xmlpub = givb["ComicPublisher"]
                            if givb["PublisherImprint"] == "None":
                                xmlimprint = None
                            else:
                                xmlimprint = givb["PublisherImprint"]
                        else:
                            xmltype = None
                            xmlvol = None
                            xmlimprint = None

                        haveit = haveit_for_comicvine(xmlid, comicLibrary)
                        comiclist.append(
                            {
                                "name": xmlTag,
                                "comicyear": xmlYr,
                                "comicid": xmlid,
                                "url": xmlurl,
                                "issues": xmlcnt,
                                "comicimage": xmlimage,
                                "comicthumb": xmlthumb,
                                "publisher": xmlpub,
                                "description": xmldesc,
                                "deck": xmldeck,
                                "type": xmltype,
                                "haveit": haveit,
                                "lastissueid": xml_lastissueid,
                                "lastissue": xmllast,
                                "firstissueid": xml_firstissueid,
                                "volume": xmlvol,
                                "imprint": xmlimprint,
                                "seriesrange": yearRange,
                                "metadata_source": "comicvine",
                            }
                        )

    search_duration = time.time() - search_start_time
    logger.info(
        "[SEARCH PERFORMANCE] Search completed in %.2f seconds (%d results)" % (search_duration, len(comiclist))
    )

    if limit is not None:
        return {
            "results": comiclist,
            "pagination": {
                "total": totalResults_int,
                "limit": limit,
                "offset": page_offset,
                "returned": len(comiclist),
            },
        }
    else:
        return comiclist


# ComicVine ignores sort=start_year and sort=count_of_issues, so for these the
# results are read here, one ComicVine page per request, and sorted.
# (row field, highest value first, ComicVine's newest entries first). ComicVine's
# newest entries have the latest years and the fewest issues: reading from that
# end, the first page of those two sorts is soon right.
_WHOLE_LIST_SORTS = {
    "start_year:desc": ("comicyear", True, True),
    "start_year:asc": ("comicyear", False, False),
    "count_of_issues:desc": ("issues", True, False),
    "count_of_issues:asc": ("issues", False, True),
}
_CV_PAGE_SIZE = 100
# ComicVine allows 200 requests an hour; the longest list takes about 50 of them.
_LISTING_MAX_RESULTS = 5000
_LISTINGS_KEPT = 3
_LISTING_TTL = 60 * 60
# The browser asks again right after each answer, so a list that was not asked for
# in this many seconds has been left.
_LISTING_IN_USE = 10
_LISTING_ERROR_HOLD = 60
_IMPRINT_PUBLISHERS = ("Marvel", "DC Comics", "Image Comics")

_PAGE_MISSING = (
    "Comic Vine did not answer. Reload this page in a minute to try again, "
    "or later if Comic Vine's hourly request limit is used up."
)
_PAGE_UNREADABLE = "Comicarr could not read Comic Vine's answer. Reload this page in a minute to try again."
_TOO_MANY = "Comic Vine has %d results for this search and Comicarr reads at most %d: add a word to narrow the search."

_listings = OrderedDict()
_listings_lock = threading.Lock()


class _Listing:
    """The results of one ComicVine search, filled one page at a time."""

    def __init__(self, newest_first):
        self.lock = threading.Lock()
        self.newest_first = newest_first
        self.started = time.monotonic()
        self.error = None
        self.error_at = 0
        self.answered = set()  # sorts that this list was shown in
        self.changed = False
        self.ids = set()
        # The rows, how many ComicVine results they come from, how many there are,
        # and the rows whose imprint was checked. Replaced as one, so it can be used
        # while a page is being read.
        self.seen = ([], 0, None, {})
        self.imprint_locks = {}  # one for each checked row
        # Only for a search by relevance, which need not read every page.
        self.settled = False
        self.years_read = {}

    def __enter__(self):
        self.lock.acquire()

    def __exit__(self, *_exc):
        self.used = time.monotonic()
        self.lock.release()

    @property
    def complete(self):
        _rows, read, total, _imprints = self.seen
        return total is not None and read >= total

    @property
    def held_error(self):
        """Why reading stopped, until it may be tried again."""
        return self.error if time.monotonic() - self.error_at < _LISTING_ERROR_HOLD else None

    def being_read(self, now):
        return self.lock.locked() or (not (self.complete or self.settled) and now - self.used < _LISTING_IN_USE)


def _listing_for(key, newest_first):
    """The list for this search. Lists that are being read are never dropped."""
    now = time.monotonic()
    with _listings_lock:
        idle = [old for old, kept in _listings.items() if not kept.being_read(now)]
        for old in list(idle):
            if now - _listings[old].started > _LISTING_TTL:
                idle.remove(old)
                del _listings[old]
        listing = _listings.get(key)
        if listing is None:
            # Least recently used first.
            for old in idle[: max(0, len(_listings) - _LISTINGS_KEPT + 1)]:
                del _listings[old]
            listing = _listings[key] = _Listing(newest_first)
        listing.used = now
        _listings.move_to_end(key)
        return listing


def _first_text(dom, tag):
    nodes = dom.getElementsByTagName(tag)
    return nodes[0].firstChild.wholeText.strip() if nodes and nodes[0].firstChild else ""


def series_by_id(comicids):
    """The rows a ComicVine search gives for up to 100 series, by ComicVine ID.

    Empty when ComicVine does not answer.
    """
    dom = cv.pulldetails(None, "volumes", offset=0, comicidlist="|".join(comicids))
    if dom is None:
        return {}
    rows = findComic("", "series", None, limit=_CV_PAGE_SIZE, page=dom)["results"]
    return {row["comicid"]: row for row in rows}


def _read_more(listing, limit, name, mode, issue, limityear, comicapi, comicquery):
    """Read more results into the listing. Returns an error text, or None."""
    seen_ids = listing.ids
    rows, read, expected, imprints = listing.seen
    if listing.changed:
        # Start again. What was read before stays until the new first page is here.
        seen_ids = set()
        rows, read, expected, imprints = [], 0, None, {}
    if read and expected > _LISTING_MAX_RESULTS:
        return _TOO_MANY % (expected, _LISTING_MAX_RESULTS)
    # The first read is the page any other sort would ask for, so it takes as long.
    size = _CV_PAGE_SIZE if read else min(limit, _CV_PAGE_SIZE)
    sort = "id:desc" if listing.newest_first else None
    dom = pullsearch(comicapi, comicquery, read, "volume", sort=sort, limit=size)
    if dom is None:
        return _PAGE_MISSING
    status = _first_text(dom, "status_code")
    total = _first_text(dom, "number_of_total_results")
    if status == _KEY_REJECTED:
        return _KEY_REJECTED_TEXT
    if status != "1" or not total.isdecimal():
        return _PAGE_MISSING
    total = int(total)
    # Checked on ComicVine's own rows: findComic leaves out ignored publishers.
    ids = [
        child.firstChild.wholeText
        for volume in dom.getElementsByTagName("volume")
        for child in volume.childNodes
        if child.nodeName == "id" and child.firstChild
    ]
    if expected not in (None, total) or len(set(ids)) != len(ids) or not seen_ids.isdisjoint(ids):
        listing.changed = True
        return (
            "Comic Vine's results changed while they were being read. Reload this page in a minute to read them again."
        )
    if len(ids) != min(size, total - read):
        return _PAGE_MISSING
    found = findComic(name, mode, issue, limityear=limityear, limit=size, offset=read, page=dom)
    listing.changed = False
    listing.ids = seen_ids.union(ids)
    listing.seen = (rows + found["results"], read + len(ids), total, imprints)
    return None


def _sort_number(row, field):
    """The row's year or issue count, or 0 when it is unknown."""
    value = str(row[field] or "")
    if field == "comicyear" and len(value) != 4:
        # "198?" reaches here as "198".
        return 0
    return int(value) if value.isdecimal() else 0


def _checks_imprint(publisher):
    return not runtime.current().config.CV_SKIP_IMPRINT_VALIDATION and publisher in _IMPRINT_PUBLISHERS


def _with_imprint(row, checked_rows, locks):
    """The row with the publisher's imprint, volume and book type, as findComic fills them in.

    A check can cost a ComicVine request, so each row is checked once and kept in ``checked_rows``.
    """
    if not _checks_imprint(row["publisher"]):
        return row
    comicid = row["comicid"]
    with locks.setdefault(comicid, threading.Lock()):
        if comicid not in checked_rows:
            checked_rows[comicid] = _check_imprint(row)
        return checked_rows[comicid]


def _check_imprint(row):
    givb = cv.get_imprint_volume_and_booktype(
        True,
        row["comicyear"],
        row["publisher"],
        row["firstissueid"],
        row["description"],
        row["deck"],
        False,
        issue_count=row["issues"],
        series_name=row["name"],
    )
    checked = {
        "type": givb["Type"],
        "volume": givb["ComicVersion"],
        "publisher": givb["ComicPublisher"],
        "imprint": givb["PublisherImprint"],
    }
    checked = {field: None if value == "None" else value for field, value in checked.items()}
    if givb["ComicDescription"] != "None":
        checked["description"] = givb["ComicDescription"]
    return dict(row, **checked)


def _sorted_search(name, mode, issue, limityear, comicapi, comicquery, limit, offset, sort):
    """One page of a ComicVine search sorted by year or issue count over every result.

    Reads at most one ComicVine page. Until everything is read the answer is the
    best of what was read, and says in ``sorting`` how much that is; the caller
    asks again.
    """
    key = (
        tuple(comicquery),
        str(issue),
        str(limityear),
        str(runtime.current().config.IGNORED_PUBLISHERS),
        comicapi,
    )
    field, descending, newest_first = _WHOLE_LIST_SORTS[sort]
    listing = _listing_for(key, newest_first)

    def can_answer():
        # Another sort of this search read some results: the first answer uses those,
        # without waiting for ComicVine.
        return listing.complete or (sort not in listing.answered and listing.seen[1])

    if not can_answer():
        with listing:
            if not can_answer() and not listing.held_error:
                try:
                    listing.error = _read_more(listing, limit, name, mode, issue, limityear, comicapi, comicquery)
                except Exception as e:
                    logger.error("[SEARCH] Could not read the results for %s: %s" % (name, e))
                    listing.error = _PAGE_UNREADABLE
                if listing.error:
                    listing.error_at = time.monotonic()
                    logger.warn("[SEARCH] %s" % listing.error)
    rows, read, total, imprints = listing.seen
    if total is None:
        return {"error": listing.error or _PAGE_MISSING}
    listing.answered.add(sort)
    progress = None
    if read < total:
        # Only the best of what was read: no paging until the list is whole.
        offset = 0
        progress = {"read": read, "total": total}
        if listing.held_error:
            progress["error"] = listing.held_error

    def order(row):
        value, rowid = _sort_number(row, field), int(row["comicid"])
        # Unknown values last. Equal ones from the end this sort is read from.
        return (not value, -value if descending else value, -rowid if newest_first else rowid)

    library = listLibrary()
    results = [
        dict(_with_imprint(row, imprints, listing.imprint_locks), haveit=haveit_for_comicvine(row["comicid"], library))
        for row in sorted(rows, key=order)[offset : offset + min(limit, _CV_PAGE_SIZE)]
    ]
    answer = {
        "results": results,
        "pagination": {
            "total": total if progress else len(rows),
            "limit": limit,
            "offset": offset,
            "returned": len(results),
        },
    }
    if progress:
        answer["sorting"] = progress
    return answer


# ComicVine answers a search in the order of its IDs, oldest entry first. Of a well-known title these
# many pages are read to find the series called so: the oldest entries, the newest, and the next newest.
_RELEVANT_READS = 3
# With a year each further page is chosen by it, and reading stops at the series of that year.
_RELEVANT_READS_WITH_YEAR = 5
_LEFT_OUT_WORDS = ("the", "and")


def _title_words(text):
    """The words of a title without what people leave out or write otherwise."""
    plain = unicodedata.normalize("NFKD", str(text or "").lower())
    plain = "".join(char for char in plain if char not in "'\u2019" and not unicodedata.combining(char))
    words = re.findall(r"[^\W_]+", plain)
    return [word for word in words if word not in _LEFT_OUT_WORDS] or words


class _Wanted:
    """The series a search is for: its title and year, the words that were typed, and those to ask ComicVine for."""

    def __init__(self, title, typed, words, year):
        self.title = title
        self.joined = "".join(_title_words(title))
        self.typed = [word.replace("%2B", "+").lower() for word in typed]
        self.words = words
        self.year = year

    def distance(self, row):
        """0 for a series called so, 1 for a title that begins so, 2 for any other."""
        name = "".join(_title_words(row["name"]))
        return 0 if name == self.joined else 1 if name.startswith(self.joined) else 2

    def order(self, row):
        """The series called so first, the longest first. The others as ComicVine has them."""
        distance, comicid = self.distance(row), int(row["comicid"])
        years_off = abs(_sort_number(row, "comicyear") - int(self.year)) if self.year else 0
        if distance == 0:
            return (distance, years_off, -_sort_number(row, "issues"), comicid)
        is_missing_words = not all(word in row["name"].lower() for word in self.typed)
        return (distance, years_off > 0, is_missing_words, comicid)

    def is_found(self, rows):
        return bool(self.year) and any(row["comicyear"] == self.year and not self.distance(row) for row in rows)


def _pages_by_relevance(total):
    """(offset, count) of the pages of a search: the oldest entries, the newest, then back from there."""
    pages = [(0, min(total, _CV_PAGE_SIZE))]
    end = total
    while end > _CV_PAGE_SIZE:
        start = max(_CV_PAGE_SIZE, end - _CV_PAGE_SIZE)
        pages.append((start, end - start))
        end = start
    return pages


def _next_page(count, years_read, year):
    """Which of ``count`` pages to read next, or None.

    ``years_read`` has the year in which ComicVine got the entries of each page that was read. The
    pages after the first go back in time, so a year halves the ones that are left each time.
    """
    if not year or len(years_read) < 2:
        return len(years_read) if len(years_read) < count else None
    newest, oldest = 2, count - 1
    while newest <= oldest:
        page = (newest + oldest) // 2
        if page not in years_read:
            return page
        if years_read[page] < int(year):
            oldest = page - 1
        else:
            newest = page + 1
    return None


def _entry_year(rows):
    """About the year in which ComicVine got these series. A few can have a later year by mistake."""
    years = sorted((_sort_number(row, "comicyear") for row in rows), reverse=True)
    return years[min(4, len(years) - 1)] if years else 0


def _read_relevant(listing, series, reads, mode, issue, limityear, comicapi):
    """Read one page into the listing. Raises ComicVineError when ComicVine does not answer."""
    rows, read, total, imprints = listing.seen
    index = _next_page(len(_pages_by_relevance(total)), listing.years_read, series.year) if read else 0
    offset, size = _pages_by_relevance(total)[index] if read else (0, _CV_PAGE_SIZE)
    dom = pullsearch(comicapi, series.words, offset, "volume", limit=size, strict=True)
    _require_answer(dom)
    if total is None:
        number = _first_text(dom, "number_of_total_results")
        total = int(number) if number.isdecimal() else 0
        size = min(size, total)
    found = findComic(series.title, mode, issue, limityear=limityear, limit=size, offset=offset, page=dom)["results"]
    new = [row for row in found if row["comicid"] not in listing.ids]
    listing.ids = listing.ids.union(row["comicid"] for row in new)
    listing.years_read[index] = _entry_year(found)
    listing.seen = (rows + new, read + size, total, imprints)
    listing.settled = (
        listing.complete
        or len(listing.years_read) >= reads
        or series.is_found(listing.seen[0])
        or _next_page(len(_pages_by_relevance(total)), listing.years_read, series.year) is None
    )


def _relevant_page(series, asks_once, mode, issue, limityear, comicapi, limit, offset):
    """One page of a ComicVine search, the most likely series first.

    Reads at most one ComicVine page for the order, and says in ``sorting`` when the caller should ask
    again for the next. The results that are not read follow in ComicVine's order, one request a page.
    Returns the answer, and the least distance of a result, or None when some were not read.
    """
    key = (
        "relevance",
        asks_once,
        series.year,
        tuple(word.lower() for word in series.words),
        str(issue),
        str(limityear),
        str(runtime.current().config.IGNORED_PUBLISHERS),
        comicapi,
    )
    listing = _listing_for(key, False)
    if not listing.settled:
        reads = _RELEVANT_READS_WITH_YEAR if series.year else 1 if asks_once else _RELEVANT_READS
        with listing:
            while not listing.settled:
                try:
                    _read_relevant(listing, series, reads, mode, issue, limityear, comicapi)
                except Exception as e:
                    if not listing.seen[1]:
                        raise
                    # The rest is there page by page, as after the last read.
                    logger.warn("[SEARCH] Could not read more results for %s: %s" % (series.title, e))
                    listing.settled = True
                if not asks_once:
                    break
    rows, read, total, imprints = listing.seen
    if not listing.settled:
        offset = 0
    page = sorted(rows, key=series.order)[offset : offset + limit]
    if listing.settled and offset + limit > len(rows):
        place = len(rows)
        for index, (start, count) in enumerate(_pages_by_relevance(total)):
            if index in listing.years_read:
                continue
            first, last = max(offset - place, 0), min(offset + limit - place, count)
            if first < last:
                # From the end of the page: the newest entry is the next.
                size = last - first
                dom = pullsearch(comicapi, series.words, start + count - last, "volume", limit=size, strict=True)
                _require_answer(dom)
                page += findComic(series.title, mode, issue, limityear=limityear, limit=size, page=dom)["results"][::-1]
            place += count
    library = listLibrary()
    results = [
        dict(_with_imprint(row, imprints, listing.imprint_locks), haveit=haveit_for_comicvine(row["comicid"], library))
        for row in page
    ]
    answer = {
        "results": results,
        "pagination": {
            "total": total - read + len(rows),  # without the ignored publishers, as far as they are known
            "limit": limit,
            "offset": offset,
            "returned": len(results),
        },
    }
    if not listing.settled:
        answer["sorting"] = {"read": read, "total": total}
    return answer, min(map(series.distance, rows), default=3) if listing.complete else None


def _relevant_search(name, words, ask):
    """Search by title, and without the year, "the" and "and" when no series is called ``name``.

    ComicVine looks for each word inside the title, so "batman 2016", or "and" for "&", finds nothing.
    """
    answer, distance = ask(name, words)
    if not distance:
        return answer
    year, title = None, words
    if len(words) > 1 and re.fullmatch(r"(?:19[3-9]|20[0-3])\d", words[-1]):
        if distance == 1:
            # The year is a part of these titles.
            return answer
        year, title = words[-1], words[:-1]
    looser = [word for word in title if word.lower() not in _LEFT_OUT_WORDS] or title
    # "spiderman" for "Spider-Man", when nothing has it as one word.
    halves = re.sub(r"(?i)\b(\w+?)(man|men|woman|girl|boy)\b", r"\1 \2", " ".join(looser)).split()
    asked = [words]
    for attempt in [looser, halves] if distance == 3 else [looser]:
        if attempt in asked:
            continue
        asked.append(attempt)
        try:
            found, _distance = ask(" ".join(title).replace("%2B", "+"), attempt, year)
        except ComicVineError:
            if distance == 3:
                raise
            return answer
        if found["pagination"]["total"]:
            return dict(found, loosened={"name": " ".join(attempt).replace("%2B", "+"), "year": year})
    return answer


def storyarcinfo(xmlid):

    comicLibrary = listStoryArcs()

    if runtime.current().config.COMICVINE_API == "None" or runtime.current().config.COMICVINE_API is None:
        logger.warn(
            "You have not specified your own ComicVine API key - this is a requirement. Get your own @ http://api.comicvine.com."
        )
        return
    else:
        comicapi = runtime.current().config.COMICVINE_API

    ARCPULL_URL = (
        runtime.current().cv_url
        + "story_arc/4045-"
        + str(xmlid)
        + "/?api_key="
        + str(comicapi)
        + "&field_list=issues,publisher,name,first_appeared_in_issue,deck,image&format=xml&offset=0"
    )

    runtime.current().cv_rate_limiter.acquire()

    payload = None

    try:
        r = runtime.current().cv_session.get(
            ARCPULL_URL, params=payload, verify=runtime.current().config.CV_VERIFY, timeout=runtime.current().cv_timeout
        )
    except Exception as e:
        logger.warn("While parsing data from ComicVine, got exception: %s" % e)
        return

    try:
        arcdom = parseString(r.content)
    except ExpatError as e:
        if b"<title>Abnormal Traffic Detected" in r.content:
            logger.error("ComicVine has banned this server's IP address because it exceeded the API rate limit.")
        else:
            logger.warn("While parsing data from ComicVine, got exception: %s for data: %s" % (e, r.content))
        return
    except Exception as e:
        logger.warn("While parsing data from ComicVine, got exception: %s for data: %s" % (e, r.content))
        return

    error = cv._error_in(arcdom)
    if error is not None:
        logger.warn("[COMICVINE] ComicVine answered the story arc request with an error: %s" % error)
        return

    try:
        logger.fdebug("story_arc ascension")
        issuedom = arcdom.getElementsByTagName("issue")
        issuecount = len(issuedom)
        isc = 0
        arclist = ""
        ordernum = 1
        for isd in issuedom:
            zeline = isd.getElementsByTagName("id")
            isdlen = len(zeline)
            isb = 0
            while isb < isdlen:
                if isc == 0:
                    arclist = str(zeline[isb].firstChild.wholeText).strip() + "," + str(ordernum)
                else:
                    arclist += "|" + str(zeline[isb].firstChild.wholeText).strip() + "," + str(ordernum)
                ordernum += 1
                isb += 1

            isc += 1

    except Exception:
        logger.fdebug("unable to retrive issue count - nullifying value.")
        issuecount = 0

    try:
        firstid = None
        arcyear = None
        id_nodes = arcdom.getElementsByTagName("id")
        fid = len(id_nodes)
        fi = 0
        while fi < fid:
            if id_nodes[fi].parentNode.nodeName == "first_appeared_in_issue":
                if not id_nodes[fi].firstChild.wholeText == xmlid:
                    logger.fdebug("hit it.")
                    firstid = id_nodes[fi].firstChild.wholeText
                    break
            fi += 1
        logger.fdebug("firstid: " + str(firstid))
        if firstid is not None:
            firstdom = cv.pulldetails(comicid=None, rtype="firstissue", issueid=firstid)
            logger.fdebug("success")
            arcyear = cv.Getissue(firstid, firstdom, "firstissue")
    except Exception:
        logger.fdebug("Unable to retrieve first issue details. Not caclulating at this time.")

    # Inherited behavior, kept while story arcs are frozen: the image lookups
    # read an undefined name, so an arc never had an image or thumbnail here.
    xmlimage = None
    xmlthumb = None

    try:
        xmldesc = arcdom.getElementsByTagName("desc")[0].firstChild.wholeText
    except Exception:
        xmldesc = "None"

    try:
        xmlpub = arcdom.getElementsByTagName("publisher")[0].firstChild.wholeText
    except Exception:
        xmlpub = "None"

    try:
        xmldeck = arcdom.getElementsByTagName("deck")[0].firstChild.wholeText
    except Exception:
        xmldeck = "None"

    haveit = haveit_for_comicvine(xmlid, comicLibrary)

    arcinfo = {
        "comicyear": arcyear,
        "comicid": xmlid,
        "issues": issuecount,
        "comicimage": xmlimage,
        "comicthumb": xmlthumb,
        "description": xmldesc,
        "deck": xmldeck,
        "arclist": arclist,
        "haveit": haveit,
        "publisher": xmlpub,
    }

    return arcinfo
