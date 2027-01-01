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
#  Comicarr is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the
#  implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public
#  License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

import contextlib
import contextvars
import datetime
import re
import time
from operator import itemgetter
from xml.parsers.expat import ExpatError

import pytz
from bs4 import BeautifulSoup as Soup

from comicarr.app.common import dates as common_dates
from comicarr.app.common.text_dates import parse_text_date
from comicarr.app.core import logger, runtime
from comicarr.app.metadata.series_type import resolve_series_edition

IMPRINT_WAIT_SECONDS = 15

# Publisher names ComicVine reports for an imprint, and the name to file under.
IMPRINT_MAPPING = {
    "Homage Comics": "Homage",
    "Max Comics": "MAX",
    "Mailbu": "Malibu Comics",
    "Milestone": "Milestone Comics",
    "Skybound": "Skybound Entertainment",
    "Top Cow": "Top Cow Productions",
}


# Request types whose responses are JSON rather than XML.
# The status_code of a JSON answer when the request limit is reached.
_RATE_LIMITED = 107
_NOT_FOUND = 101

_JSON_RTYPES = frozenset({"single_issue", "db_updater", "weekly_releases", "weekly_volumes"})

# Answers about several series at once. cv_shared caches what it keeps of them.
_SHARED_RTYPES = frozenset({"shared_series", "shared_issues"})

# ComicVine fills in store dates as a week goes on, so a cached answer for the
# current week has to expire before the next four-hourly pull-list run (#919).
WEEKLY_RELEASES_CACHE_TTL = 3600


def get_cache_ttl_for_rtype(rtype):
    """Get cache TTL based on request type"""
    if rtype == "weekly_releases":
        return min(WEEKLY_RELEASES_CACHE_TTL, runtime.current().config.CV_CACHE_TTL_SEARCH)
    if rtype in ["comic", "comicyears", "import", "image", "firstissue", "imprints_first", "weekly_volumes"]:
        return runtime.current().config.CV_CACHE_TTL_METADATA
    elif rtype == "storyarc":
        return runtime.current().config.CV_CACHE_TTL_ARC
    else:
        return runtime.current().config.CV_CACHE_TTL_SEARCH


def _first_text(dom, tag):
    """Text of the first ``tag`` element, or None when it is missing or empty."""
    nodes = dom.getElementsByTagName(tag)
    if not nodes or nodes[0].firstChild is None:
        return None
    return nodes[0].firstChild.nodeValue


def _error_in(dom):
    """The error an XML answer carries instead of data, or None.

    ComicVine reports a rate limit or a missing object in a well-formed
    document with no results, which would otherwise read as an empty list.
    """
    error = _first_text(dom, "error")
    return None if error in (None, "OK") else error


def limit_reached_since(started):
    """Whether ComicVine refused a request for its limit after ``started``, a ``time.monotonic()`` value."""
    reached = runtime.current().cv_limit_reached_at
    return reached is not None and reached >= started


def updated_at(value):
    """The epoch seconds of a ``date_last_updated``, which ComicVine writes in US Pacific time."""
    stamp = datetime.datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    return int(pytz.timezone("US/Pacific").localize(stamp).timestamp())


# Epoch time. A cached answer from before it is not used in this context.
_NOT_BEFORE = contextvars.ContextVar("comicvine_answers_not_before", default=None)


@contextlib.contextmanager
def fresh_answers(max_age=0):
    """Ask ComicVine again for what was cached more than ``max_age`` seconds before the block.

    New answers are cached as usual, so the block asks for each only once.
    Inside another such block the stricter one counts.
    """
    not_before = time.time() - max_age
    outer = _NOT_BEFORE.get()
    token = _NOT_BEFORE.set(not_before if outer is None else max(outer, not_before))
    try:
        yield
    finally:
        _NOT_BEFORE.reset(token)


def details_url(comicapi, comicid, rtype, issueid=None, offset=1, arclist=None, comicidlist=None, dateinfo=None):
    """The address ``pulldetails`` reads, which is also the key of the cached answer."""
    if rtype == "comic":
        if not comicid.startswith("4050-"):
            comicid = "4050-" + comicid
        PULLURL = (
            runtime.current().cv_url
            + "volume/"
            + str(comicid)
            + "/?api_key="
            + str(comicapi)
            + "&format=xml&field_list=name,count_of_issues,issues,start_year,site_detail_url,image,publisher,description,first_issue,deck,aliases"
        )
    elif rtype == "issue":
        if runtime.current().config.CV_ONLY:
            cv_rtype = "issues"
            if arclist is None:
                searchset = (
                    "filter=volume:"
                    + str(comicid)
                    + "&field_list=cover_date,description,id,image,issue_number,name,date_last_updated,store_date"
                )
            else:
                searchset = (
                    "filter=id:"
                    + (arclist)
                    + "&field_list=cover_date,id,issue_number,name,date_last_updated,store_date,volume"
                )
        else:
            cv_rtype = "volume/" + str(comicid)
            searchset = "name,count_of_issues,issues,start_year,site_detail_url,image,publisher,description,store_date"
        PULLURL = (
            runtime.current().cv_url
            + str(cv_rtype)
            + "/?api_key="
            + str(comicapi)
            + "&format=xml&"
            + str(searchset)
            + "&offset="
            + str(offset)
        )
    elif any([rtype == "image", rtype == "firstissue", rtype == "imprints_first"]):
        if issueid:
            PULLURL = (
                runtime.current().cv_url
                + "issues/?api_key="
                + str(comicapi)
                + "&format=xml&filter=id:"
                + str(issueid)
                + "&field_list=cover_date,store_date,image"
            )
        else:
            PULLURL = (
                runtime.current().cv_url
                + "volume/"
                + str(comicid)
                + "/?api_key="
                + str(comicapi)
                + "&format=xml"
                + "&field_list=image"
            )
    elif rtype == "storyarc":
        PULLURL = (
            runtime.current().cv_url
            + "story_arcs/?api_key="
            + str(comicapi)
            + "&format=xml&filter=name:"
            + str(issueid)
            + "&field_list=cover_date"
        )
    elif rtype == "comicyears":
        PULLURL = (
            runtime.current().cv_url
            + "volumes/?api_key="
            + str(comicapi)
            + "&format=xml&filter=id:"
            + str(comicidlist)
            + "&field_list=name,id,start_year,publisher,description,deck,aliases,count_of_issues&offset="
            + str(offset)
        )
    elif rtype == "volumes":
        # The fields of a search result, see mb.pullsearch.
        PULLURL = (
            runtime.current().cv_url
            + "volumes/?api_key="
            + str(comicapi)
            + "&format=xml&filter=id:"
            + str(comicidlist)
            + "&field_list=id,name,start_year,site_detail_url,count_of_issues,image,publisher,deck,description,first_issue,last_issue"
            + "&offset="
            + str(offset)
        )
    elif rtype == "import":
        PULLURL = (
            runtime.current().cv_url
            + "issues/?api_key="
            + str(comicapi)
            + "&format=xml&filter=id:"
            + (comicidlist)
            + "&field_list=cover_date,id,issue_number,name,date_last_updated,store_date,volume"
            + "&offset="
            + str(offset)
        )
    elif rtype == "single_issue":
        PULLURL = runtime.current().cv_url + "issue/4000-" + str(issueid) + "?api_key=" + str(comicapi) + "&format=json"
    elif rtype == "db_updater":
        PULLURL = (
            runtime.current().cv_url
            + "issues/?api_key="
            + str(comicapi)
            + "&format=json&filter=date_last_updated:"
            + dateinfo["start_date"]
            + "|"
            + dateinfo["end_date"]
            + "&field_list=date_last_updated,id,volume,issue_number&sort=date_last_updated:asc&offset="
            + str(offset)
        )
    elif rtype == "weekly_releases":
        PULLURL = (
            runtime.current().cv_url
            + "issues/?api_key="
            + str(comicapi)
            + "&format=json&filter=store_date:"
            + dateinfo["start_date"]
            + "|"
            + dateinfo["end_date"]
            + "&field_list=id,issue_number,name,volume,store_date,cover_date&sort=id:asc&offset="
            + str(offset)
        )
    elif rtype == "weekly_volumes":
        PULLURL = (
            runtime.current().cv_url
            + "volumes/?api_key="
            + str(comicapi)
            + "&format=json&filter=id:"
            + str(comicidlist)
            + "&field_list=id,name,start_year,publisher&offset="
            + str(offset)
        )
    elif rtype == "shared_series":
        # The fields of "comic" without the issues, see cv_shared.
        PULLURL = (
            runtime.current().cv_url
            + "volumes/?api_key="
            + str(comicapi)
            + "&format=xml&filter=id:"
            + str(comicidlist)
            + "&field_list=id,name,count_of_issues,start_year,site_detail_url,image,publisher,description,first_issue,deck,aliases"
            + "&offset="
            + str(offset)
        )
    elif rtype == "shared_issues":
        # The fields of "issue" and the series each one belongs to, see cv_shared.
        PULLURL = (
            runtime.current().cv_url
            + "issues/?api_key="
            + str(comicapi)
            + "&format=xml&filter=volume:"
            + str(comicidlist)
            + "&field_list=cover_date,description,id,image,issue_number,name,date_last_updated,store_date,volume"
            + "&offset="
            + str(offset)
        )
    return PULLURL


def pulldetails(comicid, rtype, issueid=None, offset=1, arclist=None, comicidlist=None, dateinfo=None):
    import json
    from xml.dom.minidom import parseString

    if runtime.current().config.COMICVINE_API == "None" or runtime.current().config.COMICVINE_API is None:
        logger.warn(
            "You have not specified your own ComicVine API key - it's a requirement. Get your own @ http://api.comicvine.com."
        )
        return
    else:
        comicapi = runtime.current().config.COMICVINE_API

    PULLURL = details_url(comicapi, comicid, rtype, issueid, offset, arclist, comicidlist, dateinfo)

    if runtime.current().config.CV_CACHE_ENABLED and runtime.current().cv_cache:
        cached_response = runtime.current().cv_cache.get(PULLURL, not_before=_NOT_BEFORE.get())
        if cached_response:
            logger.fdebug("[CACHE HIT] %s" % rtype)
            try:
                if rtype in _JSON_RTYPES:
                    return json.loads(cached_response)
                dom = parseString(cached_response)
                if _error_in(dom) is None:
                    return dom
            except Exception as e:
                logger.warn("[CACHE] Error parsing cached response: %s" % e)

    runtime.current().cv_rate_limiter.acquire()

    try:
        r = runtime.current().cv_session.get(
            PULLURL, verify=runtime.current().config.CV_VERIFY, timeout=runtime.current().cv_timeout
        )
    except Exception as e:
        logger.warn("Error fetching data from ComicVine: %s" % (e))
        if all(["Expecting value: line 1 column 1" not in str(e), rtype != "db_updater"]):
            runtime.current().backend_status_cv = "down"
            return
        else:
            return False

    runtime.current().backend_status_cv = "up"

    cacheable = (
        runtime.current().config.CV_CACHE_ENABLED
        and runtime.current().cv_cache
        and r.status_code == 200
        and rtype not in _SHARED_RTYPES
    )

    try:
        if rtype in _JSON_RTYPES:
            dom = r.json()
            status = dom.get("status_code") if isinstance(dom, dict) else None
            if status not in (None, 1):
                if status == _RATE_LIMITED:
                    runtime.current().cv_limit_reached_at = time.monotonic()
                logger.warn(
                    "[COMICVINE] ComicVine answered the %s request with an error: %s"
                    % (rtype, dom.get("error") or status)
                )
                return False if rtype == "db_updater" else None
            if "results" not in dom:
                raise ValueError("HTTP %s and not ComicVine's answer" % r.status_code)
            if cacheable:
                runtime.current().cv_cache.set(PULLURL, r.text.encode("utf-8"), get_cache_ttl_for_rtype(rtype))
        else:
            dom = parseString(r.content)
            error = _error_in(dom)
            if error is not None:
                if _first_text(dom, "status_code") == str(_RATE_LIMITED):
                    runtime.current().cv_limit_reached_at = time.monotonic()
                elif rtype == "comic" and _first_text(dom, "status_code") == str(_NOT_FOUND):
                    runtime.current().cv_not_found = str(comicid)
                logger.warn("[COMICVINE] ComicVine answered the %s request with an error: %s" % (rtype, error))
                return
            if dom.documentElement.tagName != "response":
                # Some error and login pages can be read. Taken for a page of a list, one would end that list early.
                raise ValueError("HTTP %s and not ComicVine's answer" % r.status_code)
            if cacheable:
                runtime.current().cv_cache.set(PULLURL, r.content, get_cache_ttl_for_rtype(rtype))
    except ExpatError:
        if "<title>Abnormal Traffic Detected" in r.content.decode("utf-8"):
            logger.error("ComicVine has banned this server's IP address because it exceeded the API rate limit.")
        else:
            logger.warn(
                "[WARNING] ComicVine is not responding correctly at the moment. This is usually due to some problems on their end. If you re-try things again in a few moments, things might work"
            )
            runtime.current().backend_status_cv = "down"
        return
    except Exception as e:
        if all(["Expecting value: line 1 column 1" in str(e), rtype == "db_updater"]):
            return False
        else:
            logger.warn("[ERROR] Error returned from CV: %s [%s]" % (e, r.content))
            runtime.current().backend_status_cv = "down"
            return
    else:
        return dom


def getComic(
    comicid, rtype, issueid=None, arc=None, arcid=None, arclist=None, comicidlist=None, dateinfo=None, series=False
):
    if rtype == "issue":
        issue = {}
        ndic = []
        firstdate = "2099-00-00"
        if comicid is None:
            id = arcid
            aclist = ""
            if arclist.startswith("M"):
                islist = arclist[1:]
            else:
                for ac in arclist.split("|"):
                    aclist += ac[: ac.find(",")] + "|"
                if aclist.endswith("|"):
                    aclist = aclist[:-1]
                islist = aclist
        else:
            id = comicid
            islist = None
        searched = pulldetails(id, "issue", None, 0, islist)
        if searched is None:
            return False
        totalResults = searched.getElementsByTagName("number_of_total_results")[0].firstChild.wholeText
        logger.fdebug("there are " + str(totalResults) + " search results...")
        if not totalResults:
            return False
        countResults = 0
        while countResults < int(totalResults):
            logger.fdebug(
                "Querying & compiling from %s - %s out of %s results" % (countResults, countResults + 100, totalResults)
            )
            if countResults > 0:
                offsetcount = countResults
                searched = pulldetails(id, "issue", None, offsetcount, islist)
            if not searched:
                logger.warn(
                    "[COMICVINE] Only the first %s of %s issues for %s could be read. Discarding the incomplete list."
                    % (countResults, totalResults, id)
                )
                return False
            issuechoice, tmpdate = GetIssuesInfo(id, searched, arcid)
            # An empty page is the end only if ComicVine's own count, which can
            # have shrunk since an earlier page was cached, says so.
            if not issuechoice and int(_first_text(searched, "number_of_total_results") or 0) > countResults:
                logger.warn(
                    "[COMICVINE] No issues came back after the first %s of %s for %s. Discarding the incomplete list."
                    % (countResults, totalResults, id)
                )
                return False
            if tmpdate < firstdate:
                firstdate = tmpdate
            ndic = ndic + issuechoice
            countResults = countResults + 100

        issue["issuechoice"] = ndic
        issue["firstdate"] = firstdate
        return issue

    elif rtype == "comic":
        dom = pulldetails(comicid, "comic", None, 1)
        return GetComicInfo(comicid, dom, series=series)
    elif any([rtype == "image", rtype == "firstissue", rtype == "imprints_first"]):
        dom = pulldetails(comicid, rtype, issueid, 1)
        return Getissue(issueid, dom, rtype)
    elif rtype == "storyarc":
        dom = pulldetails(arc, "storyarc", None, 1)
        return GetComicInfo(issueid, dom)
    elif rtype == "comicyears":
        dom = pulldetails(arcid, "comicyears", offset=0, comicidlist=comicidlist)
        return GetSeriesYears(dom)
    elif rtype == "import":
        id_count = 0
        import_list = []
        logger.fdebug("comicidlist:" + str(comicidlist))

        while id_count < len(comicidlist):
            in_cnt = 0
            if id_count + 100 <= len(comicidlist):
                endcnt = id_count + 100
            else:
                endcnt = len(comicidlist)

            for i in range(id_count, endcnt):
                if in_cnt == 0:
                    tmpidlist = str(comicidlist[i])
                else:
                    tmpidlist += "|" + str(comicidlist[i])
                in_cnt += 1
            logger.fdebug("tmpidlist: " + str(tmpidlist))

            searched = pulldetails(None, "import", offset=0, comicidlist=tmpidlist)

            if searched is None:
                break
            else:
                tGIL = GetImportList(searched)
                import_list += tGIL

            id_count += 100

        return import_list
    elif rtype == "single_issue":
        dom = pulldetails(comicid, "single_issue", issueid=issueid, offset=1, arclist=None, comicidlist=None)
        return singleIssue(dom)
    elif rtype == "db_updater":
        dtchk1 = datetime.datetime.strptime(dateinfo, "%Y-%m-%d %H:%M:%S")
        dtnow = datetime.datetime.now(tz=datetime.timezone.utc)
        dtnow = dtnow.strftime("%Y-%m-%d %H:%M:%S")
        dtnow = datetime.datetime.strptime(dtnow, "%Y-%m-%d %H:%M:%S")
        dateline_range = []
        for x in runtime.current().config.PROBLEM_DATES:
            bline = datetime.datetime.strptime(x, "%Y-%m-%d %H:%M:%S")
            if bline > dtchk1:
                if bline < dtnow:
                    dateline_range.append(
                        {
                            "start_date": dateinfo,
                            "end_date": (
                                bline
                                - datetime.timedelta(
                                    seconds=round((runtime.current().config.PROBLEM_DATES_SECONDS / 60), 2)
                                )
                            ).strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )
                    dateline_range.append(
                        {
                            "start_date": (
                                bline
                                + datetime.timedelta(
                                    seconds=round((runtime.current().config.PROBLEM_DATES_SECONDS / 60), 2)
                                )
                            ).strftime("%Y-%m-%d %H:%M:%S"),
                            "end_date": common_dates.now(),
                        }
                    )

        if not dateline_range:
            p_zone = pytz.timezone("US/Pacific")
            p_aware = pytz.utc.localize(dtchk1)
            p_start = p_aware.astimezone(p_zone)

            p_now = pytz.utc.localize(dtnow).astimezone(p_zone)
            dateline_range.append(
                {
                    "start_date": datetime.datetime.strftime(p_start, "%Y-%m-%d %H:%M:%S"),
                    "end_date": datetime.datetime.strftime(p_now, "%Y-%m-%d %H:%M:%S"),
                }
            )

        theResults = []
        innerbreak = False
        complete = True
        for dateline in dateline_range:
            resultlist = pulldetails(None, "db_updater", offset=0, dateinfo=dateline)
            if not resultlist:
                return False

            totalResults = resultlist["number_of_total_results"]
            logger.fdebug("There are %s total results" % totalResults)

            if not totalResults:
                if len(dateline_range) == 1:
                    return {"count": 0, "results": [], "totalcount": 0}
                else:
                    continue

            overallResults = totalResults
            if totalResults > 1500:
                totalResults = 1500
                innerbreak = True

            countResults = 0
            while countResults < int(totalResults):
                logger.fdebug(
                    "Querying & compiling from %s - %s out of %s results"
                    % (countResults, countResults + 100, totalResults)
                )
                if countResults > 0:
                    offsetcount = countResults
                    resultlist = pulldetails(None, "db_updater", offset=offsetcount, dateinfo=dateline)
                    if not resultlist:
                        complete = False
                        logger.info(
                            "reached as far as (%s) of (%s) and CV has returned an error. Stopping here unfortunately..."
                            % (offsetcount, totalResults)
                        )
                        break
                resultlist = db_updates(resultlist)
                theResults = theResults + resultlist
                countResults = countResults + 100

            if innerbreak is True or not complete:
                break

        return {
            "count": len(theResults),
            "results": theResults,
            "totalcount": overallResults,
            "complete": complete,
        }


def GetComicInfo(comicid, dom, safechk=None, series=False):
    if safechk is None:
        safechk = 1
    elif safechk > 4:
        logger.error(
            "Unable to add / refresh the series due to inablity to retrieve data from ComicVine. You might want to try abit later and/or make sure ComicVine is up."
        )
        return
    try:
        tracks = dom.getElementsByTagName("issue")
    except (AttributeError, IndexError) as e:
        logger.error(
            "Unable to add / refresh the series due to inablity to retrieve data from ComicVine. You might want to try abit later and/or make sure ComicVine is up: %s"
            % e
        )
        return
    try:
        cntit = dom.getElementsByTagName("count_of_issues")[0].firstChild.wholeText
    except (AttributeError, IndexError):
        cntit = len(tracks)
    trackcnt = len(tracks)
    logger.fdebug("number of issues I counted: " + str(trackcnt))
    logger.fdebug("number of issues CV says it has: " + str(cntit))
    if int(trackcnt) != int(cntit):
        cntit = trackcnt
        vari = "yes"
    else:
        vari = "no"
    logger.fdebug("vari is set to: " + str(vari))
    comic = {}
    cntit = int(cntit)
    try:
        name_nodes = dom.getElementsByTagName("name")
        names = len(name_nodes)
        n = 0
        comic["ComicPublisher"] = "Unknown"
        while n < names:
            if name_nodes[n].parentNode.nodeName == "results":
                try:
                    comic["ComicName"] = name_nodes[n].firstChild.wholeText
                    comic["ComicName"] = comic["ComicName"].strip()
                except (AttributeError, IndexError) as e:
                    logger.error(
                        "There was a problem retrieving the given data from ComicVine. Ensure that www.comicvine.com is accessible AND that you have provided your OWN ComicVine API key: %s"
                        % e
                    )
                    return

            elif name_nodes[n].parentNode.nodeName == "publisher":
                try:
                    comic["ComicPublisher"] = name_nodes[n].firstChild.wholeText
                except Exception as e:
                    logger.error("error encountered: %s" % e)
                    comic["ComicPublisher"] = "Unknown"
            n += 1
    except (AttributeError, IndexError) as e:
        logger.warn(
            "Something went wrong retrieving from ComicVine. Ensure your API is up-to-date and that comicvine is accessible: %s"
            % e
        )
        return

    # A volume with no issues and no publisher holds no id at all.
    comic["FirstIssueID"] = _first_text(dom, "id")

    try:
        comic["ComicYear"] = dom.getElementsByTagName("start_year")[0].firstChild.wholeText
    except (AttributeError, IndexError):
        comic["ComicYear"] = "0000"

    if any([comic["ComicYear"][-1:] == "-", comic["ComicYear"][-1:] == "?"]):
        comic["ComicYear"] = comic["ComicYear"][:-1]

    desc_soup = None
    try:
        descchunk = dom.getElementsByTagName("description")[0].firstChild.wholeText
        desc_soup = Soup(descchunk, "html.parser")
        desclinks = desc_soup.findAll("a")
        comic_desc = drophtml(descchunk)
    except (AttributeError, IndexError):
        comic_desc = "None"

    try:
        deckchunk = dom.getElementsByTagName("deck")[0].firstChild.wholeText
        comic_deck = deckchunk
    except (AttributeError, IndexError):
        comic_deck = "None"

    givb = get_imprint_volume_and_booktype(
        series,
        comic["ComicYear"],
        comic["ComicPublisher"],
        comic["FirstIssueID"],
        comic_desc,
        comic_deck,
        issue_count=cntit,
        series_name=comic.get("ComicName"),
        first_issue_name=_first_text(tracks[0], "name") if tracks else None,
    )
    if givb:
        comic["ComicPublisher"] = givb["ComicPublisher"]
        comic["PublisherImprint"] = givb["PublisherImprint"]
        comic["ComicDescription"] = givb["ComicDescription"]
        comic["ComicVersion"] = givb["ComicVersion"]
        comic["Type"] = givb["Type"]
        comic["incorrect_volume"] = givb["incorrect_volume"]

    try:
        comic["ComicURL"] = dom.getElementsByTagName("site_detail_url")[trackcnt].firstChild.wholeText
    except (AttributeError, IndexError):
        logger.warn(
            "Unable to retrieve URL for volume. This is usually due to a timeout to CV, or going over the API. Retrying again in 10s."
        )
        time.sleep(10)
        safechk += 1
        GetComicInfo(comicid, dom, safechk)

    try:
        comic["Aliases"] = dom.getElementsByTagName("aliases")[0].firstChild.wholeText
        comic["Aliases"] = re.sub("\n", "##", comic["Aliases"]).strip()
        if comic["Aliases"][-2:] == "##":
            comic["Aliases"] = comic["Aliases"][:-2]
    except (AttributeError, IndexError):
        comic["Aliases"] = "None"

    if all(
        [comic_desc != "None", "trade paperback" in comic_desc[:30].lower(), "collecting" in comic_desc[:40].lower()]
    ):
        issue_list = []
        micdrop = []
        if desc_soup is not None:
            test_it = desc_soup.find("ul")
            if test_it:
                for x in test_it.findAll("li"):
                    if any(["Next" in x.findNext(text=True), "Previous" in x.findNext(text=True)]):
                        mic_check = x.find("a")
                        micdrop.append(mic_check["data-ref-id"])

        for fc in desclinks:
            try:
                fc_id = fc["data-ref-id"]
            except Exception:
                continue

            if fc_id in micdrop:
                continue

            fc_name = fc.findNext(text=True)

            if fc_id.startswith("4000"):
                fc_cid = None
                fc_isid = fc_id
                iss_start = fc_name.find("#")
                issuerun = fc_name[iss_start:].strip()
                fc_name = fc_name[:iss_start].strip()
            elif fc_id.startswith("4050"):
                fc_cid = fc_id
                fc_isid = None
                issuerun = fc.next_sibling
                if issuerun is not None:
                    lines = re.sub("[^0-9]", " ", issuerun).strip().split(" ")
                    if len(lines) > 0:
                        for x in sorted(lines, reverse=True):
                            srchline = issuerun.rfind(x)
                            if srchline != -1:
                                try:
                                    if (
                                        issuerun[srchline + len(x)] == ","
                                        or issuerun[srchline + len(x)] == "."
                                        or issuerun[srchline + len(x)] == " "
                                    ):
                                        issuerun = issuerun[: srchline + len(x)]
                                        break
                                except Exception:
                                    continue
                else:
                    iss_start = fc_name.find("#")
                    issuerun = fc_name[iss_start:].strip()
                    fc_name = fc_name[:iss_start].strip()

                if issuerun.strip().endswith(".") or issuerun.strip().endswith(","):
                    issuerun = issuerun.strip()[:-1]
                if issuerun.endswith(" and "):
                    issuerun = issuerun[:-4].strip()
                elif issuerun.endswith(" and"):
                    issuerun = issuerun[:-3].strip()
            else:
                continue
            issue_list.append({"series": fc_name, "comicid": fc_cid, "issueid": fc_isid, "issues": issuerun})

        logger.info("Collected issues in volume: %s" % issue_list)
        if len(issue_list) == 0:
            comic["Issue_List"] = "None"
        else:
            comic["Issue_List"] = issue_list
    else:
        comic["Issue_List"] = "None"

    if vari == "yes":
        comic["ComicIssues"] = str(cntit)
    else:
        comic["ComicIssues"] = dom.getElementsByTagName("count_of_issues")[0].firstChild.wholeText

    try:
        comic["ComicImage"] = dom.getElementsByTagName("super_url")[0].firstChild.wholeText
    except (AttributeError, IndexError):
        try:
            comic["ComicImage"] = dom.getElementByTagName("original_url")[0].firstChild.wholeText
        except (AttributeError, IndexError):
            comic["ComicImage"] = "None"

    try:
        comic["ComicImageALT"] = dom.getElementsByTagName("small_url")[0].firstChild.wholeText
    except (AttributeError, IndexError):
        comic["ComicImageALT"] = "None"

    try:
        comic["ComicImageThumbnail"] = dom.getElementsByTagName("icon_url")[0].firstChild.wholeText
    except (AttributeError, IndexError):
        comic["ComicImageThumbnail"] = "None"

    try:
        comic["ComicThumbURL"] = dom.getElementsByTagName("thumb_url")[0].firstChild.wholeText
    except (AttributeError, IndexError):
        comic["ComicThumbURL"] = "None"

    return comic


def GetIssuesInfo(comicid, dom, arcid=None):
    subtracks = dom.getElementsByTagName("issue")
    if not runtime.current().config.CV_ONLY:
        cntiss = dom.getElementsByTagName("count_of_issues")[0].firstChild.wholeText
        logger.fdebug("issues I've counted: " + str(len(subtracks)))
        logger.fdebug("issues CV says it has: " + str(int(cntiss)))

        if int(len(subtracks)) != int(cntiss):
            logger.fdebug(
                "CV's count is wrong, I counted different...going with my count for physicals" + str(len(subtracks))
            )
            cntiss = len(subtracks)
        cntiss = int(cntiss)
        n = cntiss - 1
    else:
        n = int(len(subtracks))
    issue = {}
    tempissue = {}
    issuech = []
    firstdate = "2099-00-00"
    for subtrack in subtracks:
        if not runtime.current().config.CV_ONLY:
            if (dom.getElementsByTagName("name")[n].firstChild) is not None:
                issue["Issue_Name"] = dom.getElementsByTagName("name")[n].firstChild.wholeText
            else:
                issue["Issue_Name"] = "None"

            issue["Issue_ID"] = dom.getElementsByTagName("id")[n].firstChild.wholeText
            issue["Issue_Number"] = dom.getElementsByTagName("issue_number")[n].firstChild.wholeText

            issuech.append(
                {
                    "Issue_ID": issue["Issue_ID"],
                    "Issue_Number": issue["Issue_Number"],
                    "Issue_Name": issue["Issue_Name"],
                }
            )
        else:
            try:
                totnames = len(subtrack.getElementsByTagName("name"))
                tot = 0
                while tot < totnames:
                    if subtrack.getElementsByTagName("name")[tot].parentNode.nodeName == "volume":
                        tempissue["ComicName"] = subtrack.getElementsByTagName("name")[tot].firstChild.wholeText
                        tempissue["ComicName"] = tempissue["ComicName"].strip()
                    elif subtrack.getElementsByTagName("name")[tot].parentNode.nodeName == "issue":
                        try:
                            tempissue["Issue_Name"] = subtrack.getElementsByTagName("name")[tot].firstChild.wholeText
                        except (AttributeError, IndexError):
                            tempissue["Issue_Name"] = None
                    tot += 1
            except (AttributeError, IndexError):
                tempissue["ComicName"] = "None"

            try:
                totids = len(subtrack.getElementsByTagName("id"))
                idt = 0
                while idt < totids:
                    if subtrack.getElementsByTagName("id")[idt].parentNode.nodeName == "volume":
                        tempissue["Comic_ID"] = subtrack.getElementsByTagName("id")[idt].firstChild.wholeText
                    elif subtrack.getElementsByTagName("id")[idt].parentNode.nodeName == "issue":
                        tempissue["Issue_ID"] = subtrack.getElementsByTagName("id")[idt].firstChild.wholeText
                    idt += 1
            except (AttributeError, IndexError):
                tempissue["Issue_Name"] = "None"

            try:
                tempissue["CoverDate"] = subtrack.getElementsByTagName("cover_date")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                tempissue["CoverDate"] = "0000-00-00"
            try:
                tempissue["StoreDate"] = subtrack.getElementsByTagName("store_date")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                tempissue["StoreDate"] = "0000-00-00"
            try:
                digital_desc = subtrack.getElementsByTagName("description")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                tempissue["DigitalDate"] = "0000-00-00"
            else:
                tempissue["DigitalDate"] = "0000-00-00"
                if all(["digital" in digital_desc.lower()[-90:], "print" in digital_desc.lower()[-90:]]):
                    vlddate = parse_text_date(digital_desc[-90:], fulldate=True)
                    if vlddate:
                        tempissue["DigitalDate"] = vlddate
            try:
                tempissue["Issue_Number"] = subtrack.getElementsByTagName("issue_number")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                logger.fdebug(
                    "No Issue Number available - Trade Paperbacks, Graphic Novels and Compendiums are not supported as of yet."
                )
            else:
                tempissue["Issue_Number"] = tempissue["Issue_Number"].strip()
                if "Issue #" in tempissue["Issue_Number"]:
                    tempissue["Issue_Number"] = re.sub("Issue #", "", tempissue["Issue_Number"]).strip()
            try:
                tempissue["ComicImage"] = subtrack.getElementsByTagName("small_url")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                tempissue["ComicImage"] = "None"

            try:
                tempissue["ComicImageALT"] = subtrack.getElementsByTagName("medium_url")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                tempissue["ComicImageALT"] = "None"

            if arcid is None:
                issuech.append(
                    {
                        "Comic_ID": comicid,
                        "Issue_ID": tempissue["Issue_ID"],
                        "Issue_Number": tempissue["Issue_Number"],
                        "Issue_Date": tempissue["CoverDate"],
                        "Store_Date": tempissue["StoreDate"],
                        "Digital_Date": tempissue["DigitalDate"],
                        "Issue_Name": tempissue["Issue_Name"],
                        "Image": tempissue["ComicImage"],
                        "ImageALT": tempissue["ComicImageALT"],
                    }
                )

            else:
                issuech.append(
                    {
                        "ArcID": arcid,
                        "ComicName": tempissue["ComicName"],
                        "ComicID": tempissue["Comic_ID"],
                        "IssueID": tempissue["Issue_ID"],
                        "Issue_Number": tempissue["Issue_Number"],
                        "Issue_Date": tempissue["CoverDate"],
                        "Store_Date": tempissue["StoreDate"],
                        "Digital_Date": tempissue["DigitalDate"],
                        "Issue_Name": tempissue["Issue_Name"],
                    }
                )

            if tempissue["CoverDate"] < firstdate and tempissue["CoverDate"] != "0000-00-00":
                firstdate = tempissue["CoverDate"]
        n -= 1

    return issuech, firstdate


def Getissue(issueid, dom, rtype):
    if any([rtype == "firstissue", rtype == "imprints_first"]):
        try:
            first_year = dom.getElementsByTagName("cover_date")[0].firstChild.wholeText
        except (AttributeError, IndexError):
            first_year = "0000"
            if rtype == "firstissue":
                return first_year

        if first_year != "0000":
            the_year = first_year[:4]
            the_month = first_year[5:7]
            the_date = the_year + "-" + the_month

        if rtype == "firstissue":
            return the_year
        else:
            try:
                store_year = dom.getElementsByTagName("store_date")[0].firstChild.wholeText
            except (AttributeError, IndexError):
                store_year = "0000"
                return {"store_date": store_year, "cover_date": first_year}

            storeyear = store_year[:4]
            store_month = store_year[5:7]
            store_date = storeyear + "-" + store_month
            return {"store_date": store_date, "cover_date": the_date}
    else:
        try:
            image = dom.getElementsByTagName("super_url")[0].firstChild.wholeText
        except (AttributeError, IndexError):
            image = None
        try:
            image_alt = dom.getElementsByTagName("small_url")[0].firstChild.wholeText
        except (AttributeError, IndexError):
            image_alt = None

        return {"image": image, "image_alt": image_alt}


def GetSeriesYears(dom):
    series = dom.getElementsByTagName("volume")
    tempseries = {}
    serieslist = []
    for dm in series:
        number_issues = dm.getElementsByTagName("count_of_issues")[0].firstChild.wholeText
        try:
            totids = len(dm.getElementsByTagName("id"))
            idc = 0
            while idc < totids:
                if dm.getElementsByTagName("id")[idc].parentNode.nodeName == "volume":
                    tempseries["ComicID"] = dm.getElementsByTagName("id")[idc].firstChild.wholeText
                idc += 1
        except (AttributeError, IndexError) as e:
            logger.warn(
                "There was a problem retrieving a comicid for a series within the arc. This will have to manually corrected most likely: %s"
                % e
            )
            tempseries["ComicID"] = "None"

        tempseries["Series"] = "None"
        tempseries["Publisher"] = "None"
        try:
            totnames = len(dm.getElementsByTagName("name"))
            namesc = 0
            while namesc < totnames:
                if dm.getElementsByTagName("name")[namesc].parentNode.nodeName == "volume":
                    tempseries["Series"] = dm.getElementsByTagName("name")[namesc].firstChild.wholeText
                    tempseries["Series"] = tempseries["Series"].strip()
                elif dm.getElementsByTagName("name")[namesc].parentNode.nodeName == "publisher":
                    tempseries["Publisher"] = dm.getElementsByTagName("name")[namesc].firstChild.wholeText
                namesc += 1
        except (AttributeError, IndexError) as e:
            logger.warn(
                "There was a problem retrieving a Series Name or Publisher for a series within the arc. This will have to manually corrected: %s"
                % e
            )

        try:
            tempseries["SeriesYear"] = dm.getElementsByTagName("start_year")[0].firstChild.wholeText
        except (AttributeError, IndexError) as e:
            logger.warn(
                "There was a problem retrieving the start year for a particular series within the story arc: %s" % e
            )
            tempseries["SeriesYear"] = "0000"

        if tempseries["SeriesYear"][-1:] == "-":
            tempseries["SeriesYear"] = tempseries["SeriesYear"][:-1]

        desdeck = 0
        desc_soup = None
        try:
            descchunk = dm.getElementsByTagName("description")[0].firstChild.wholeText
            desc_soup = Soup(descchunk, "html.parser")
            desclinks = desc_soup.findAll("a")
            comic_desc = drophtml(descchunk)
            desdeck += 1
        except (AttributeError, IndexError):
            comic_desc = "None"

        try:
            deckchunk = dm.getElementsByTagName("deck")[0].firstChild.wholeText
            comic_deck = deckchunk
            desdeck += 1
        except (AttributeError, IndexError):
            comic_deck = "None"

        try:
            tempseries["Aliases"] = dm.getElementsByTagName("aliases")[0].firstChild.wholeText
            tempseries["Aliases"] = re.sub("\n", "##", tempseries["Aliases"]).strip()
            if tempseries["Aliases"][-2:] == "##":
                tempseries["Aliases"] = tempseries["Aliases"][:-2]
        except (AttributeError, IndexError):
            tempseries["Aliases"] = "None"

        tempseries["Volume"] = "None"

        tempseries["Type"] = "None"
        if comic_deck != "None":
            if any(
                [
                    "print" in comic_deck.lower(),
                    "digital" in comic_deck.lower(),
                    "paperback" in comic_deck.lower(),
                    "one shot" in re.sub("-", "", comic_deck.lower()).strip(),
                    "hardcover" in comic_deck.lower(),
                ]
            ):
                if all(["print" in comic_deck.lower(), "reprint" not in comic_deck.lower()]):
                    tempseries["Type"] = "Print"
                elif "digital" in comic_deck.lower():
                    tempseries["Type"] = "Digital"
                elif "paperback" in comic_deck.lower():
                    tempseries["Type"] = "TPB"
                elif "graphic novel" in comic_deck.lower():
                    tempseries["Type"] = "GN"
                elif "hardcover" in comic_deck.lower():
                    tempseries["Type"] = "HC"
                elif "oneshot" in re.sub("-", "", comic_deck.lower()).strip():
                    tempseries["Type"] = "One-Shot"
                else:
                    tempseries["Type"] = "Print"

        if comic_desc != "None" and tempseries["Type"] == "None":
            if "print" in comic_desc[:60].lower() and all(
                [
                    "also available as a print" not in comic_desc.lower(),
                    "for the printed edition" not in comic_desc.lower(),
                    "print edition can be found" not in comic_desc.lower(),
                    "reprints" not in comic_desc.lower(),
                ]
            ):
                tempseries["Type"] = "Print"
            elif all(
                [
                    "digital" in comic_desc[:60].lower(),
                    "graphic novel" not in comic_desc[:60].lower(),
                    "digital edition can be found" not in comic_desc.lower(),
                ]
            ):
                tempseries["Type"] = "Digital"
            elif all(
                ["paperback" in comic_desc[:60].lower(), "paperback can be found" not in comic_desc.lower()]
            ) or all(["hardcover" not in comic_desc[:60].lower(), "collects" in comic_desc[:60].lower()]):
                tempseries["Type"] = "TPB"
            elif all(
                ["graphic novel" in comic_desc[:60].lower(), "graphic novel can be found" not in comic_desc.lower()]
            ):
                tempseries["Type"] = "GN"
            elif "hardcover" in comic_desc[:60].lower() and "hardcover can be found" not in comic_desc.lower():
                tempseries["Type"] = "HC"
            elif any(["one-shot" in comic_desc[:60].lower(), "one shot" in comic_desc[:60].lower()]) and any(
                ["can be found" not in comic_desc.lower(), "following the" not in comic_desc.lower()]
            ):
                i = 0
                tempseries["Type"] = "One-Shot"
                avoidwords = ["preceding", "after the special", "following the", "continued from"]
                while i < 2:
                    if i == 0:
                        cbd = "one-shot"
                    elif i == 1:
                        cbd = "one shot"
                    tmp1 = comic_desc[:60].lower().find(cbd)
                    if tmp1 != -1:
                        for x in avoidwords:
                            tmp2 = comic_desc[:tmp1].lower().find(x)
                            if tmp2 != -1:
                                logger.fdebug("FAKE NEWS: caught incorrect reference to one-shot. Forcing to Print")
                                tempseries["Type"] = "Print"
                                i = 3
                                break
                    i += 1
            else:
                tempseries["Type"] = "Print"

        if all(
            [
                comic_desc != "None",
                "trade paperback" in comic_desc[:30].lower(),
                "collecting" in comic_desc[:40].lower(),
            ]
        ):
            issue_list = []
            micdrop = []
            if desc_soup is not None:
                test_it = desc_soup.find("ul")
                if test_it:
                    for x in test_it.findAll("li"):
                        if any(["Next" in x.findNext(text=True), "Previous" in x.findNext(text=True)]):
                            mic_check = x.find("a")
                            micdrop.append(mic_check["data-ref-id"])

            for fc in desclinks:
                try:
                    fc_id = fc["data-ref-id"]
                except Exception:
                    continue

                if fc_id in micdrop:
                    continue
                fc_name = fc.findNext(text=True)
                if fc_id.startswith("4000"):
                    fc_cid = None
                    fc_isid = fc_id
                    iss_start = fc_name.find("#")
                    issuerun = fc_name[iss_start:].strip()
                    fc_name = fc_name[:iss_start].strip()
                elif fc_id.startswith("4050"):
                    fc_cid = fc_id
                    fc_isid = None
                    issuerun = fc.next_sibling
                    if issuerun is not None:
                        lines = re.sub("[^0-9]", " ", issuerun).strip().split(" ")
                        if len(lines) > 0:
                            for x in sorted(lines, reverse=True):
                                srchline = issuerun.rfind(x)
                                if srchline != -1:
                                    try:
                                        if (
                                            issuerun[srchline + len(x)] == ","
                                            or issuerun[srchline + len(x)] == "."
                                            or issuerun[srchline + len(x)] == " "
                                        ):
                                            issuerun = issuerun[: srchline + len(x)]
                                            break
                                    except Exception as e:
                                        logger.warn("[ERROR] %s" % e)
                                        continue
                    else:
                        iss_start = fc_name.find("#")
                        issuerun = fc_name[iss_start:].strip()
                        fc_name = fc_name[:iss_start].strip()

                    if issuerun.endswith(".") or issuerun.endswith(","):
                        issuerun = issuerun[:-1]
                    if issuerun.endswith(" and "):
                        issuerun = issuerun[:-4].strip()
                    elif issuerun.endswith(" and"):
                        issuerun = issuerun[:-3].strip()
                else:
                    continue
                issue_list.append({"series": fc_name, "comicid": fc_cid, "issueid": fc_isid, "issues": issuerun})

            logger.info("Collected issues in volume: %s" % issue_list)
            tempseries["Issue_List"] = issue_list
        else:
            tempseries["Issue_List"] = "None"

        volume_found = None
        while desdeck > 0:
            if desdeck == 1:
                if comic_desc == "None":
                    comicDes = comic_deck[:30]
                else:
                    comicDes = comic_desc[:60].replace("New 52", "")
            elif desdeck == 2:
                comicDes = comic_deck[:30].replace("New 52", "")
            else:
                break

            i = 0
            looped_once = False
            while i < 2:
                if "volume" in comicDes.lower():
                    v_find = comicDes.lower().find("volume")

                    if all(
                        [comicDes.lower().find("annual issue from") > 0, volume_found is not None, looped_once is False]
                    ):
                        logger.fdebug("wrong annual declaration found previously. Attempting to correct")
                        cd_find = comic_desc.lower().find("annual issue from") + 17
                        comicDes = comic_desc[cd_find : cd_find + 30]
                        if "volume" in comicDes.lower():
                            v_find = comicDes.lower().find("volume")
                            if i == 1:
                                i = 0
                            looped_once = True
                            volume_found = None

                    if i == 0:
                        vfind = comicDes[v_find : v_find + 15]
                        basenums = basenum_mapping(ordinal=False)
                        logger.fdebug("volume X format - %s: %s" % (i, vfind))
                    else:
                        vfind = comicDes[:v_find]
                        basenums = basenum_mapping(ordinal=True)
                        logger.fdebug("X volume format - %s: %s" % (i, vfind))
                    for nums in basenums:
                        if nums in vfind.lower():
                            sconv = basenums[nums]
                            vfind = re.sub(nums, sconv, vfind.lower())
                            break

                    if i == 0:
                        volthis = vfind.lower().find("volume")
                        volthis = volthis + 6
                        vfind = vfind[volthis : volthis + 4]
                    elif i == 1:
                        volthis = vfind.lower().find("volume")
                        vfind = vfind[volthis - 4 : volthis]

                    if "(" in vfind:
                        vfindit = re.findall("[^()]+", vfind)
                        vfind = vfindit[0]
                    vf = re.findall("[^<>]+", vfind)
                    try:
                        ledigit = re.sub("[^0-9]", "", vf[0])
                        if ledigit != "" and volume_found is None:
                            volume_found = ledigit
                            logger.fdebug(
                                "Volume information found! Adding to series record : volume %s" % volume_found
                            )
                    except (IndexError, ValueError):
                        pass

                    i += 1
                else:
                    i += 1
            tempseries["Volume"] = volume_found

            if tempseries["Volume"] == "None":
                logger.fdebug("tempseries[Volume]: %s" % tempseries["Volume"])
                desdeck -= 1
            else:
                break

        booktype = resolve_series_edition(
            series_type=tempseries["Type"],
            issue_count=number_issues,
            series_year=tempseries["SeriesYear"],
            current_year=common_dates.today()[:4],
            volume=tempseries.get("Volume"),
            description=comic_desc,
            deck=comic_deck,
            series_name=tempseries.get("Series"),
        )

        serieslist.append(
            {
                "ComicID": tempseries["ComicID"],
                "ComicName": tempseries["Series"],
                "SeriesYear": tempseries["SeriesYear"],
                "Publisher": tempseries["Publisher"],
                "Volume": tempseries["Volume"],
                "Aliases": tempseries["Aliases"],
                "Type": booktype,
            }
        )

    return serieslist


def singleIssue(results):
    data = results["results"]
    issue_info = {}
    issuecredits = []
    if results["number_of_total_results"] == 1:
        issue_info["series"] = data["volume"]["name"]
        issue_info["title"] = data["name"]
        issue_info["comicid"] = data["volume"]["id"]
        issue_info["coverdate"] = data["cover_date"]
        issue_info["storedate"] = data["store_date"]
        issue_info["date_added"] = data["date_added"]
        issue_info["date_updated"] = data["date_last_updated"]
        issue_info["deck"] = data["deck"]
        issue_info["description"] = drophtml(data["description"])
        issue_info["issueid"] = data["id"]
        issue_info["image"] = data["image"]["medium_url"]
        issue_info["issue_number"] = data["issue_number"]
        try:
            if "Issue #" in issue_info["issue_number"]:
                issue_info["issue_number"] = re.sub("Issue #", "", issue_info["issue_number"]).strip()
        except Exception:
            pass
        for x in data["person_credits"]:
            issuecredits.append({"role": x["role"], "name": x["name"]})
        issue_info["credits"] = issuecredits
        return issue_info


def GetImportList(results):
    importlist = results.getElementsByTagName("issue")
    serieslist = []
    tempseries = {}
    for implist in importlist:
        try:
            totids = len(implist.getElementsByTagName("id"))
            idt = 0
            while idt < totids:
                if implist.getElementsByTagName("id")[idt].parentNode.nodeName == "volume":
                    tempseries["ComicID"] = implist.getElementsByTagName("id")[idt].firstChild.wholeText
                elif implist.getElementsByTagName("id")[idt].parentNode.nodeName == "issue":
                    tempseries["IssueID"] = implist.getElementsByTagName("id")[idt].firstChild.wholeText
                idt += 1
        except (AttributeError, IndexError):
            tempseries["ComicID"] = None

        try:
            totnames = len(implist.getElementsByTagName("name"))
            tot = 0
            while tot < totnames:
                if implist.getElementsByTagName("name")[tot].parentNode.nodeName == "volume":
                    tempseries["ComicName"] = implist.getElementsByTagName("name")[tot].firstChild.wholeText
                    tempseries["ComicName"] = tempseries["ComicName"].strip()
                elif implist.getElementsByTagName("name")[tot].parentNode.nodeName == "issue":
                    try:
                        tempseries["Issue_Name"] = implist.getElementsByTagName("name")[tot].firstChild.wholeText
                    except (AttributeError, IndexError):
                        tempseries["Issue_Name"] = None
                tot += 1
        except (AttributeError, IndexError):
            tempseries["ComicName"] = "None"

        try:
            tempseries["Issue_Number"] = implist.getElementsByTagName("issue_number")[0].firstChild.wholeText
        except (AttributeError, IndexError):
            logger.fdebug(
                "No Issue Number available - Trade Paperbacks, Graphic Novels and Compendiums are not supported as of yet."
            )
        else:
            if "Issue #" in tempseries["Issue_Number"]:
                tempseries["Issue_Number"] = re.sub("Issue #", "", tempseries["Issue_Number"]).strip()

        logger.info("tempseries:" + str(tempseries))
        serieslist.append(
            {
                "ComicID": tempseries["ComicID"],
                "IssueID": tempseries["IssueID"],
                "ComicName": tempseries["ComicName"],
                "Issue_Name": tempseries["Issue_Name"],
                "Issue_Number": tempseries["Issue_Number"],
            }
        )

    return serieslist


def db_updates(results, rtype="issueid"):
    dataset = []
    data = results["results"]
    for x in sorted(data, key=itemgetter("date_last_updated"), reverse=False):
        if rtype == "comicid":
            xlastissue = None
            if x["last_issue"] is not None:
                xlastissue = {"issueid": x["last_issue"], "issue_number": x["last_issue"]["issue_number"]}

            dataset.append(
                {
                    "comicid": x["id"],
                    "count_of_issues": x["count_of_issues"],
                    "last_updated": x["date_last_updated"],
                    "last_issue": xlastissue,
                }
            )
        else:
            dataset.append(
                {
                    "comicid": x["volume"],
                    "issueid": x["id"],
                    "last_updated": x["date_last_updated"],
                    "issue_number": x["issue_number"],
                }
            )
    return dataset


def drophtml(html):
    if html is not None:
        soup = Soup(html, "html.parser")

        text_parts = soup.findAll(text=True)
        return "".join(text_parts)
    else:
        return ""


def get_imprint_volume_and_booktype(
    series,
    comicyear,
    publisher,
    firstissueid,
    description,
    deck,
    annual_check=False,
    issue_count=None,
    series_name=None,
    first_issue_name=None,
):
    comic = {}

    comic["ComicYear"] = comicyear
    if any([comicyear[-1:] == "-", comicyear[-1:] == "?"]):
        comic["ComicYear"] = comicyear[:-1]

    found = False
    comic["ComicPublisher"] = publisher
    comicPublisher = publisher
    publisherImprint = None

    if series is True:
        refresh = runtime.current().imprint_refresh
        if not runtime.current().publisher_imprints and refresh is not None:
            # First start: the list is still downloading, and a series saved
            # without it would be filed under the wrong publisher. Wait once.
            refresh.join(IMPRINT_WAIT_SECONDS)
            runtime.current().imprint_refresh = None
        try:
            for k, v in runtime.current().publisher_imprints.items():
                if k == "publishers":
                    for b in v:
                        for d, e in b.items():
                            for g in e:
                                chkyear = False
                                for f, h in g.items():
                                    if f == "name":
                                        pubname = h
                                    if f == "publication_run" and chkyear is True:
                                        pubrun = h
                                        y = pubrun.find("-")
                                        pub_start = pubrun[:y][:4].strip()
                                        pub_start_month = pubrun[:y][pubrun.find(".") + 1 :].strip()
                                        pub_end = pubrun[y + 2 :][:4].strip()
                                        if len(pub_end) == 0 and len(pub_start) == 0:
                                            chkyear = False
                                            found = False
                                            continue
                                        elif len(pub_end) == 0:
                                            pub_end = None
                                            if int(comic["ComicYear"]) <= int(pub_start[:4]):
                                                logger.info(
                                                    "comic year of %s is prior to imprint publication date of %s"
                                                    % (comic["ComicYear"], pub_start[:4])
                                                )
                                                comic["ComicPublisher"] = None
                                                comic["PublisherImprint"] = None
                                                found = False
                                            else:
                                                found = True
                                        else:
                                            if int(pub_end[:4]) > int(comic["ComicYear"]) > int(pub_start[:4]):
                                                found = True
                                            else:
                                                pub_end_month = pubrun[y + 2 :][pubrun.find(".", y + 2) + 1 :].strip()
                                                if any(
                                                    [
                                                        int(pub_end[:4]) == int(comic["ComicYear"]),
                                                        int(pub_start[:4]) == int(comic["ComicYear"]),
                                                    ]
                                                ):
                                                    quick_chk = getComic(
                                                        comicid=None, rtype="imprints_first", issueid=firstissueid
                                                    )
                                                    if quick_chk:
                                                        cdate = None
                                                        sdate = None
                                                        if (
                                                            quick_chk["cover_date"]
                                                            and quick_chk["cover_date"] != "0000"
                                                        ):
                                                            cdate = quick_chk["cover_date"][5:7]
                                                        if (
                                                            quick_chk["store_date"]
                                                            and quick_chk["store_date"] != "0000"
                                                        ):
                                                            sdate = quick_chk["store_date"][5:7]

                                                        if int(pub_end[:4]) == int(comic["ComicYear"]):
                                                            if cdate is not None:
                                                                end_month = cdate
                                                            else:
                                                                end_month = sdate
                                                            if int(pub_end_month) <= int(end_month):
                                                                logger.fdebug(
                                                                    "[Year;%s] publication month of %s is before the end imprint date of %s"
                                                                    % (comic["ComicYear"], end_month, pub_end_month)
                                                                )
                                                                found = True
                                                            else:
                                                                found = False

                                                        elif int(pub_start[:4]) == int(comic["ComicYear"]):
                                                            if cdate is not None:
                                                                start_month = cdate
                                                            else:
                                                                start_month = sdate
                                                            if int(pub_start_month) <= int(start_month):
                                                                logger.fdebug(
                                                                    "[Year:%s] issue publication month of %s is after the start imprint date of %s"
                                                                    % (comic["ComicYear"], start_month, pub_start_month)
                                                                )
                                                                found = True
                                                            else:
                                                                found = False

                                                else:
                                                    logger.info(
                                                        "comic year of %s is not within the imprint publication date range of %s - %s"
                                                        % (comic["ComicYear"], pub_start[:4], pub_end[:4])
                                                    )
                                                    comicPublisher = None
                                                    publisherImprint = None
                                                    found = False
                                        chkyear = False

                                    elif f == "imprints" and h is not None:
                                        for i in h:
                                            if i["name"].lower() == comic["ComicPublisher"].lower():
                                                logger.info("imprint matched: %s ---> %s" % (i["name"], h))
                                                comicPublisher = pubname
                                                publisherImprint = i["name"]
                                                found = True
                                                break
                                    elif (
                                        all([f != "imprints", f != "publication_run"])
                                        and h is not None
                                        and found is not True
                                    ):
                                        imprint_match = False
                                        for x, y in IMPRINT_MAPPING.items():
                                            if all(
                                                [y.lower() == h.lower(), x.lower() == comic["ComicPublisher"].lower()]
                                            ):
                                                imprint_match = True
                                                break

                                        if h.lower() == comic["ComicPublisher"].lower() or imprint_match is True:
                                            if runtime.current().config.IMPRINT_MAPPING_TYPE == "CV":
                                                comicPublisher = d
                                                publisherImprint = comic["ComicPublisher"]
                                            else:
                                                comicPublisher = d
                                                publisherImprint = h
                                            logger.fdebug(
                                                "imprint matching: [PRIORITY:%s] %s ---> %s"
                                                % (
                                                    runtime.current().config.IMPRINT_MAPPING_TYPE,
                                                    comicPublisher,
                                                    publisherImprint,
                                                )
                                            )
                                            chkyear = True
                                            found = True

                                if found is True:
                                    break
                            if found is True:
                                break
                        if found is True:
                            break
        except Exception as e:
            logger.error("error: %s" % e)

    if comicPublisher is not None:
        comic["ComicPublisher"] = comicPublisher
    comic["PublisherImprint"] = publisherImprint

    desdeck = 0
    try:
        if annual_check is False:
            comic_desc = drophtml(description)
        else:
            comic_desc = description
        desdeck += 1
    except (AttributeError, TypeError):
        comic_desc = "None"

    try:
        comic_deck = deck.strip()
        desdeck += 1
    except (AttributeError, TypeError):
        comic_deck = "None"

    comic["ComicDescription"] = comic_desc

    comic["ComicVersion"] = "None"

    comic["Type"] = "Print"
    if comic_deck != "None":
        if any(
            [
                "print" in comic_deck.lower(),
                "digital" in comic_deck.lower(),
                "paperback" in comic_deck.lower(),
                "one shot" in re.sub("-", "", comic_deck.lower()).strip(),
                "hardcover" in comic_deck.lower(),
            ]
        ):
            if all(["print" in comic_deck.lower(), "reprint" not in comic_deck.lower()]):
                comic["Type"] = "Print"
            elif "digital" in comic_deck.lower():
                comic["Type"] = "Digital"
            elif "paperback" in comic_deck.lower():
                comic["Type"] = "TPB"
            elif "graphic novel" in comic_deck.lower():
                comic["Type"] = "GN"
            elif "hardcover" in comic_deck.lower():
                comic["Type"] = "HC"
            elif "oneshot" in re.sub("-", "", comic_deck.lower()).strip():
                comic["Type"] = "One-Shot"
            else:
                comic["Type"] = "Print"

    if comic_desc != "None" and comic["Type"] == "Print":
        if "print" in comic_desc[:60].lower() and all(
            [
                "also available as a print" not in comic_desc.lower(),
                "for the printed edition" not in comic_desc.lower(),
                "print edition can be found" not in comic_desc.lower(),
                "reprints" not in comic_desc.lower(),
            ]
        ):
            comic["Type"] = "Print"
        elif all(
            [
                "digital" in comic_desc[:60].lower(),
                "graphic novel" not in comic_desc[:60].lower(),
                "digital edition can be found" not in comic_desc.lower(),
            ]
        ):
            comic["Type"] = "Digital"
        elif all(["paperback" in comic_desc[:60].lower(), "paperback can be found" not in comic_desc.lower()]) or all(
            ["hardcover" not in comic_desc[:60].lower(), "collects" in comic_desc[:60].lower()]
        ):
            comic["Type"] = "TPB"
        elif all(["graphic novel" in comic_desc[:60].lower(), "graphic novel can be found" not in comic_desc.lower()]):
            comic["Type"] = "GN"
        elif "hardcover" in comic_desc[:60].lower() and "hardcover can be found" not in comic_desc.lower():
            comic["Type"] = "HC"
        elif any(["one-shot" in comic_desc[:60].lower(), "one shot" in comic_desc[:60].lower()]) and any(
            [
                "can be found" not in comic_desc.lower(),
                "following the" not in comic_desc.lower(),
                "after the" not in comic_desc.lower(),
            ]
        ):
            i = 0
            comic["Type"] = "One-Shot"
            avoidwords = ["preceding", "after the", "following the", "continued from"]
            while i < 2:
                if i == 0:
                    cbd = "one-shot"
                elif i == 1:
                    cbd = "one shot"
                tmp1 = comic_desc[:60].lower().find(cbd)
                if tmp1 != -1:
                    for x in avoidwords:
                        tmp2 = comic_desc[:tmp1].lower().find(x)
                        if tmp2 != -1:
                            logger.fdebug("FAKE NEWS: caught incorrect reference to one-shot. Forcing to Print")
                            comic["Type"] = "Print"
                            i = 3
                            break
                i += 1
        else:
            comic["Type"] = "Print"

    comic["incorrect_volume"] = None
    while desdeck > 0:
        if desdeck == 1:
            if comic_desc == "None":
                comicDes = comic_deck[:30]
            else:
                comicDes = comic_desc[:60].replace("New 52", "")
        elif desdeck == 2:
            comicDes = comic_deck[:30].replace("New 52", "")
        else:
            break

        i = 0
        while i < 2:
            incorrect_volume = None
            if "volume" in comicDes.lower():
                v_find = comicDes.lower().find("volume")
                if "collected" in comicDes.lower():
                    cde = re.sub(r"[\s\-]", "", comicDes).strip().lower()
                    if "oneshot" in cde[: cde.find("collected")] and cde.find("volume") > cde.find("collected"):
                        incorrect_volume = comicDes[v_find : v_find + 15]
                cbd = comicDes.find(" ", v_find + 7)
                if comicDes.find(" ", v_find + 7) == -1:
                    cbd = len(comicDes)
                if comicDes[v_find + 7 : cbd].isdigit():
                    comic["ComicVersion"] = re.sub("[^0-9]", "", comicDes[v_find + 7 : cbd]).strip()
                    break
                elif i == 0:
                    vfind = comicDes[v_find : v_find + 15]
                    basenums = basenum_mapping(ordinal=False)
                    logger.fdebug("volume X format - %s: %s" % (i, vfind))
                else:
                    vfind = comicDes[:v_find]
                    basenums = basenum_mapping(ordinal=True)
                    logger.fdebug("X volume format - %s: %s" % (i, vfind))
                og_vfind = vfind
                for nums in basenums:
                    if nums in vfind.lower():
                        sconv = basenums[nums]
                        vfind = re.sub(nums, sconv, vfind.lower())
                        break

                if i == 0:
                    volthis = vfind.lower().find("volume")
                    volthis = volthis + 6
                    vfind = vfind[volthis : volthis + 4]
                elif i == 1:
                    volthis = vfind.lower().find("volume")
                    vfind = vfind[volthis - 4 : volthis]

                if "(" in vfind:
                    vfindit = re.findall("[^()]+", vfind)
                    vfind = vfindit[0]
                vf = re.findall("[^<>]+", vfind)
                try:
                    ledigit = re.sub("[^0-9]", "", vf[0])
                    if ledigit != "":
                        if all([incorrect_volume is not None, incorrect_volume == og_vfind]):
                            logger.fdebug(
                                "previous incorrect volume possible. Assigning incorrect value as: %s" % ledigit
                            )
                            comic["incorrect_volume"] = ledigit
                        else:
                            comic["ComicVersion"] = ledigit
                            logger.fdebug(
                                "Volume information found! Adding to series record : volume " + comic["ComicVersion"]
                            )
                            break
                except (IndexError, ValueError):
                    pass

                i += 1
            else:
                i += 1

        if comic["ComicVersion"] == "None":
            logger.fdebug("comic[ComicVersion]:" + str(comic["ComicVersion"]))
            desdeck -= 1
        else:
            break

    comic["Type"] = resolve_series_edition(
        series_type=comic.get("Type"),
        issue_count=issue_count,
        series_year=comic.get("ComicYear"),
        current_year=common_dates.today()[:4],
        volume=comic.get("ComicVersion"),
        description=comic.get("ComicDescription") or comic_desc,
        deck=comic_deck,
        first_issue_name=first_issue_name,
        series_name=series_name,
    )

    logger.info("comic_values: %s" % (comic,))

    return comic


def basenum_mapping(ordinal=False):
    if not ordinal:
        basenums = {
            "zero": "0",
            "one": "1",
            "two": "2",
            "three": "3",
            "four": "4",
            "five": "5",
            "six": "6",
            "seven": "7",
            "eight": "8",
            "nine": "9",
            "ten": "10",
            "eleven": "11",
            "twelve": "12",
            "thirteen": "13",
            "fourteen": "14",
            "fifteen": "15",
            "i": "1",
            "ii": "2",
            "iii": "3",
            "iv": "4",
            "v": "5",
            "vi": "6",
            "vii": "7",
            "viii": "8",
            "xi": "9",
        }
    else:
        basenums = {
            "zero": "0",
            "first": "1",
            "second": "2",
            "third": "3",
            "fourth": "4",
            "fifth": "5",
            "sixth": "6",
            "seventh": "7",
            "eighth": "8",
            "nineth": "9",
            "tenth": "10",
            "eleventh": "11",
            "twelfth": "12",
            "thirteenth": "13",
            "fourteenth": "14",
            "fifteenth": "15",
            "i": "1",
            "ii": "2",
            "iii": "3",
            "iv": "4",
            "v": "5",
            "vi": "6",
            "vii": "7",
            "viii": "8",
            "xi": "9",
        }

    return basenums


def check_that_biatch(comicid, oldinfo, newinfo):
    failures = 0
    if newinfo["ComicName"] is not None:
        if newinfo["ComicName"].lower() != oldinfo["comicname"].lower():
            failures += 1
    if newinfo["ComicYear"] is not None:
        if newinfo["ComicYear"] != oldinfo["comicyear"]:
            failures += 1
    if newinfo["ComicPublisher"] is not None:
        if newinfo["ComicPublisher"] != oldinfo["publisher"]:
            failures += 1
    if newinfo["ComicURL"] is not None:
        if newinfo["ComicURL"] != oldinfo["detailurl"]:
            failures += 1

    if failures > 2:
        logger.warn(
            "[%s] Detected CV removing existing data for series [%s (%s)] and replacing it with [%s (%s)]."
            "This is a failure for this series and will be paused until fixed manually"
            % (failures, oldinfo["comicname"], oldinfo["comicyear"], newinfo["ComicName"], newinfo["ComicYear"])
        )
        return True

    return False
