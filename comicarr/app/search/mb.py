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
    read=None,
):
    """Search the configured provider for a series, or ComicVine for a story arc.

    ``page`` is a ComicVine answer that has already been fetched: its rows are
    returned without the imprint check, and nothing is requested.

    ``strict`` raises ComicVineError when ComicVine gives no usable answer, or
    only a part of it, which otherwise reads as a search without results.

    ``plain`` leaves out the imprint and the cover of the rows that take a request each. It is for
    work in the background, so a search of Metron waits for its request limit.

    ``read`` is for the first page of a search by "relevance": how many of ComicVine's results to
    look through for series that are called ``name``. Without it that is the first 100.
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
            name,
            mode=mode,
            issue=issue,
            limityear=limityear,
            limit=limit,
            offset=offset,
            sort=sort,
            covers=not plain,
            patient=plain,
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
        search = _RelevantSearch(mode, issue, limityear, comicapi, min(limit, _CV_PAGE_SIZE), offset or 0, read or 0)
        return dict(search.answer(originalname, comicquery))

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
        return self.lock.locked() or (not self.complete and now - self.used < _LISTING_IN_USE)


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


# A search by "relevance". ComicVine answers in the order of its IDs, oldest entry first, so of a
# well-known title the series that is meant can be many pages away. Every page has the results
# that ComicVine has there, in its order. The first page has the series called what was typed on top.
_FOUND_KEPT = 5
# As long as the browser keeps an answer.
_FOUND_TTL = 10 * 60
_MOST_READ = 1100
# ComicVine allows 200 requests an hour. A search is repeated in other words only with half of them left.
_REQUESTS_BEFORE_NO_REPEAT = 100
# ComicVine got the series that started before about this year in no order; later ones as they came out.
_ENTERED_AS_PUBLISHED = 2012
_LEFT_OUT_WORDS = ("the", "and")

_found = OrderedDict()
_found_lock = threading.Lock()


class _Found:
    """The first 100 results of one ComicVine search, and the further ones that a person asked to look through."""

    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.total = None
        self.read = 0
        self.first = []  # by place, None for a series of an ignored publisher
        self.further = []
        self.imprints = {}
        self.imprint_locks = {}


def _found_for(key):
    now = time.monotonic()
    with _found_lock:
        for old in [old for old, found in _found.items() if now - found.started > _FOUND_TTL]:
            del _found[old]
        found = _found.setdefault(key, _Found())
        _found.move_to_end(key)
        while len(_found) > _FOUND_KEPT:
            _found.popitem(last=False)
        return found


def _joined_title(text):
    """A title without what people leave out or write otherwise."""
    plain = unicodedata.normalize("NFKD", str(text or "").lower())
    plain = "".join(char for char in plain if char not in "'\u2019" and not unicodedata.combining(char))
    words = re.findall(r"[^\W_]+", plain)
    return "".join([word for word in words if word not in _LEFT_OUT_WORDS] or words)


class _RelevantSearch:
    """One page of a search by relevance."""

    def __init__(self, mode, issue, limityear, comicapi, limit, offset, read):
        self.mode, self.issue, self.limityear, self.comicapi = mode, issue, limityear, comicapi
        self.limit, self.offset = limit, offset
        self.to_read = min(read, _MOST_READ) if offset == 0 else 0

    def answer(self, name, words):
        """The page, or that of the same title in other words when ComicVine has no result at all.

        ComicVine looks for each word inside the title, so "batman 2016", or "and" for "&", finds nothing.
        """
        answer = self._page(name, words)
        if answer["pagination"]["total"]:
            return answer
        title, year = words, None
        if len(words) > 1 and re.fullmatch(r"(?:19[3-9]|20[0-3])\d", words[-1]):
            title, year = words[:-1], words[-1]
        looser = [word for word in title if word.lower() not in _LEFT_OUT_WORDS] or title
        # "spiderman" for "Spider-Man".
        halves = re.sub(r"(?i)\b(\w+?)(man|men|woman|girl|boy)\b", r"\1 \2", " ".join(looser)).split()
        asked = [words]
        for attempt in (looser, halves):
            if attempt in asked:
                continue
            asked.append(attempt)
            try:
                other = self._page(" ".join(title).replace("%2B", "+"), attempt, year, is_repeat=True)
            except ComicVineError as e:
                logger.warn("[SEARCH] Could not repeat the search for %s in other words: %s" % (name, e))
                break
            if other is None:
                break
            if other["pagination"]["total"]:
                return dict(other, loosened={"name": " ".join(attempt).replace("%2B", "+")})
        return answer

    def _ask(self, title, words, sort, offset, size):
        """(rows by ComicVine's place, number of all results). Raises ComicVineError without an answer."""
        dom = pullsearch(self.comicapi, words, offset, "volume", sort=sort, limit=size, strict=True)
        _require_answer(dom)
        rows = findComic(title, self.mode, self.issue, limityear=self.limityear, limit=size, page=dom)["results"]
        kept = {row["comicid"]: row for row in rows}
        ids = [
            child.firstChild.wholeText
            for volume in dom.getElementsByTagName("volume")
            for child in volume.childNodes
            if child.nodeName == "id" and child.firstChild
        ]
        total = _first_text(dom, "number_of_total_results")
        return [kept.get(comicid) for comicid in ids], int(total) if total.isdecimal() else 0

    def _page(self, title, words, year=None, is_repeat=False):
        """Returns None for a repeat that would need a request when too few are left."""
        # The end of the list where ComicVine has the series of that year.
        sort = "id:desc" if year and int(year) >= _ENTERED_AS_PUBLISHED else None
        ignored = str(runtime.current().config.IGNORED_PUBLISHERS)
        found = _found_for(
            (
                tuple(word.lower() for word in words),
                sort,
                bool(year),  # which decides where reading goes on
                str(self.mode),
                str(self.issue),
                str(self.limityear),
                ignored,
                self.comicapi,
            )
        )
        if found.total is None:
            if is_repeat and runtime.current().cv_rate_limiter.used_in_last_hour() > _REQUESTS_BEFORE_NO_REPEAT:
                return None
            if self.offset + self.limit <= _CV_PAGE_SIZE:
                with found.lock:
                    if found.total is None:
                        found.first, total = self._ask(title, words, sort, 0, _CV_PAGE_SIZE)
                        found.read = min(total, _CV_PAGE_SIZE)
                        found.total = total
                        if len(found.first) < found.read:
                            # Not the whole answer: the next search asks again.
                            found.started = float("-inf")
        if found.read < min(self.to_read, found.total or 0):
            self._read_further(found, title, words, sort, year)
        if self.offset + self.limit <= _CV_PAGE_SIZE or found.total == 0:
            rows, total = found.first[self.offset : self.offset + self.limit], found.total
        else:
            rows, total = self._ask(title, words, sort, self.offset, self.limit)
        rows = [row for row in rows if row]
        if not is_repeat:
            # An imprint can cost a request, so only the rows that ComicVine has on this page get theirs.
            rows = [_with_imprint(row, found.imprints, found.imprint_locks) for row in rows]
        if self.offset == 0:
            rows = self._called_so_first(rows, found, _joined_title(title), year)
        library = listLibrary()
        results = [dict(row, haveit=haveit_for_comicvine(row["comicid"], library)) for row in rows]
        answer = {
            "results": results,
            "pagination": {
                "total": total,
                "limit": self.limit,
                "offset": self.offset,
                "returned": len(results),
            },
        }
        if self.offset == 0 and found.read < min(found.total, _MOST_READ):
            answer["looked_through"] = found.read
        return answer

    def _read_further(self, found, title, words, sort, year):
        """Read more for the first page. What was read before an error stays."""
        with found.lock:
            before = found.read
            while found.read < min(self.to_read, found.total):
                size = min(_CV_PAGE_SIZE, found.total - found.read)
                # On from a year's own end, otherwise back from the newest.
                further = (sort, found.read) if year else ("id:desc", found.read - _CV_PAGE_SIZE)
                try:
                    rows, _total = self._ask(title, words, *further, size)
                except ComicVineError as e:
                    if found.read == before:
                        raise
                    logger.warn("[SEARCH] Could not look through more results for %s: %s" % (title, e))
                    return
                found.further += [row for row in rows if row]
                found.read += size

    def _called_so_first(self, rows, found, wanted, year):
        """The rows of the page, those called so on top, with the others called so that were read."""

        def order(row):
            years_off = abs(_sort_number(row, "comicyear") - int(year)) if year else 0
            return (years_off, -_sort_number(row, "issues"), int(row["comicid"]))

        here = {row["comicid"] for row in rows}
        others = {row["comicid"]: row for row in found.first + found.further if row and row["comicid"] not in here}
        called_so = [row for row in rows if wanted and _joined_title(row["name"]) == wanted]
        added = [row for row in others.values() if wanted and _joined_title(row["name"]) == wanted]
        top = sorted(called_so + sorted(added, key=order)[: self.limit], key=order)
        on_top = {row["comicid"] for row in top}
        return top + [row for row in rows if row["comicid"] not in on_top]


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
