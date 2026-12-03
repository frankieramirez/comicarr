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

import os
import random
import re
import sys
import time
import urllib.parse
from datetime import datetime

import feedparser
import requests
from bs4 import BeautifulSoup
from packaging.version import parse as parse_version
from sqlalchemy import Column, Integer, MetaData, Table, Text, func, or_, select
from sqlalchemy.exc import OperationalError

import comicarr
from comicarr.app.common import configured as configured
from comicarr.app.common import numbers as common_numbers
from comicarr.app.common import strings as common_strings
from comicarr.app.common import utilities as common_utilities
from comicarr.app.common.cfscrape_compat import import_cfscrape
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics, rssdb
from comicarr.app.downloads.torrent.clients import deluge as deluge
from comicarr.app.downloads.torrent.clients import qbittorrent as qbittorrent
from comicarr.app.downloads.torrent.clients import transmission
from comicarr.app.library import filechecker
from comicarr.app.search import rss_utorrent as utorrent
from comicarr.app.search import service as search_service
from comicarr.app.search.backlog import (
    get_rss_provider_lookup,
    put_rss_provider_lookup,
    rss_lookup_memo,
    rss_provider_lookup_key,
)
from comicarr.app.search.provider_config import provider_enabled
from comicarr.app.series import service as series_service

REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)
# Redirects torsend2client follows by hand after the first one before it gives up on a torrent link. It used to
# let requests follow them, so this is requests' own limit (requests.models.DEFAULT_REDIRECT_LIMIT).
MAX_TORRENT_REDIRECTS = 30


def _redirect_location(response):
    """Return a redirect response's Location, or None when it has none.

    http.client decodes header bytes as latin-1, but servers send UTF-8, so re-decode it the
    way requests' own redirect handling does (Session.get_redirect_target).
    """
    location = response.headers.get("Location")
    if location:
        try:
            location = location.encode("latin1").decode("utf8")
        except UnicodeError:
            pass
    return location


def _is_magnet(url):
    return bool(url) and url.lower().startswith("magnet:")


def _lowercase_magnet_scheme(url):
    # The download clients and the rest of torsend2client only recognise a lowercase "magnet:".
    return "magnet:" + url[len("magnet:") :]


cfscrape = import_cfscrape()


def _start_newznab_attr(self, attrsD):
    context = self._getContext()

    context.setdefault("newznab", feedparser.FeedParserDict())
    context["newznab"].setdefault("tags", feedparser.FeedParserDict())

    name = attrsD.get("name")
    value = attrsD.get("value")

    if name == "category":
        context["newznab"].setdefault("categories", []).append(value)
    else:
        context["newznab"][name] = value


if parse_version(feedparser.__version__) < parse_version("6.0.0"):
    feedparser._FeedParserMixin._start_newznab_attr = _start_newznab_attr
else:
    feedparser.mixin._FeedParserMixin._start_newznab_attr = _start_newznab_attr


def torrents(pickfeed=None, seriesname=None, issue=None, feedinfo=None):
    if pickfeed is None:
        return

    srchterm = None

    if seriesname:
        srchterm = re.sub(" ", "%20", seriesname)
    if issue:
        srchterm += "%20" + str(issue)

    loopit = 1

    if pickfeed == "Public":
        pickfeed = "999"

    lp = 0
    totalcount = 0

    link = []

    feeddata = []
    torthetpse = []
    torthe32p = []
    torinfo = {}

    while lp < loopit:
        if lp == 0 and loopit == 2:
            pickfeed = "6"
        elif lp == 1 and loopit == 2:
            pickfeed = "999"

        feedtype = None

        if pickfeed == "1" and runtime.current().config.ENABLE_32P is True:
            feed = (
                "https://32pag.es/feeds.php?feed=torrents_all&user="
                + feedinfo["user"]
                + "&auth="
                + feedinfo["auth"]
                + "&passkey="
                + feedinfo["passkey"]
                + "&authkey="
                + feedinfo["authkey"]
            )
            feedtype = " from the New Releases RSS Feed for comics"
            verify = bool(runtime.current().config.VERIFY_32P)
        elif pickfeed == "2" and srchterm is not None:
            lp += 1
            continue
        elif pickfeed == "3":
            lp += 1
            continue
        elif pickfeed == "4":
            if any(
                [
                    runtime.current().config.USERNAME_32P is None,
                    runtime.current().config.USERNAME_32P == "",
                    runtime.current().config.PASSWORD_32P is None,
                    runtime.current().config.PASSWORD_32P == "",
                ]
            ):
                logger.error("[RSS] Warning - you NEED to enter in your 32P Username and Password to use this option.")
                lp = +1
                continue
            if runtime.current().config.MODE_32P is False:
                logger.warn(
                    "[32P] Searching is not available in 32p Legacy mode. Switch to Auth mode to use the search functionality."
                )
                lp = +1
                continue
            return
        elif pickfeed == "5" and srchterm is not None:
            feed = (
                search_service.DEMURL
                + "files/?category=10&subcategory=All&language=0&seeded=2&external=2&query="
                + str(srchterm)
                + "&uid=0&out=rss"
            )
            verify = bool(runtime.current().config.PUBLIC_VERIFY)
        elif pickfeed == "6":
            feed = search_service.DEMURL + "rss/10.xml"
            feedtype = " from the New Releases RSS Feed from Demonoid"
            verify = bool(runtime.current().config.PUBLIC_VERIFY)
        elif pickfeed == "999":
            feed = search_service.WWTURL + "rss.php?cat=132,50"
            feedtype = " from the New Releases RSS Feed from WorldWideTorrents"
            verify = bool(runtime.current().config.PUBLIC_VERIFY)
        elif int(pickfeed) >= 7 and feedinfo is not None and runtime.current().config.ENABLE_32P is True:
            feed = (
                "https://32pag.es/feeds.php?feed="
                + feedinfo["feed"]
                + "&user="
                + feedinfo["user"]
                + "&auth="
                + feedinfo["auth"]
                + "&passkey="
                + feedinfo["passkey"]
                + "&authkey="
                + feedinfo["authkey"]
                + "&name="
                + feedinfo["feedname"]
            )
            feedtype = " from your Personal Notification Feed : " + feedinfo["feedname"]
            verify = bool(runtime.current().config.VERIFY_32P)
        else:
            logger.error("invalid pickfeed denoted...")
            return

        if pickfeed == "5" or pickfeed == "6":
            picksite = "DEM"
        elif pickfeed == "999":
            picksite = "WWT"
        elif pickfeed == "1" or pickfeed == "4" or int(pickfeed) > 7:
            picksite = "32P"

        if all([pickfeed != "4", pickfeed != "3", pickfeed != "5"]):
            ddos_protection = round(random.uniform(0, 15), 2)
            time.sleep(ddos_protection)

            logger.info("Now retrieving feed from %s" % picksite)
            try:
                headers = {"Accept-encoding": "gzip", "User-Agent": runtime.current().cv_headers["User-Agent"]}
                cf_cookievalue = None
                scraper = cfscrape.create_scraper()
                if pickfeed == "999":
                    if all([pickfeed == "999", runtime.current().wwt_cf_cookievalue is None]):
                        try:
                            cf_cookievalue, cf_user_agent = scraper.get_tokens(
                                feed, user_agent=runtime.current().cv_headers["User-Agent"]
                            )
                        except Exception as e:
                            logger.warn("[WWT-RSSFEED] Unable to retrieve RSS properly: %s" % e)
                            lp += 1
                            continue
                        else:
                            runtime.current().wwt_cf_cookievalue = cf_cookievalue
                            cookievalue = cf_cookievalue
                    elif pickfeed == "999":
                        cookievalue = runtime.current().wwt_cf_cookievalue

                    r = scraper.get(feed, verify=verify, cookies=cookievalue, headers=headers)
                else:
                    r = scraper.get(feed, verify=verify, headers=headers)
            except Exception as e:
                logger.warn("Error fetching RSS Feed Data from %s: %s" % (picksite, e))
                lp += 1
                continue

            feedme = feedparser.parse(r.content)

        i = 0

        # pickfeed "4" (32P search) returns before the feed loop, so it never reaches here.
        if pickfeed == "3":
            pass
        elif pickfeed == "5":
            pass
        elif pickfeed == "999":
            for entry in feedme.entries:
                tmpsz = entry.description
                tmpsz_st = tmpsz.find("Size:") + 6
                if "GB" in tmpsz[tmpsz_st:]:
                    szform = "GB"
                    sz = "G"
                elif "MB" in tmpsz[tmpsz_st:]:
                    szform = "MB"
                    sz = "M"
                linkwwt = urllib.parse.parse_qs(urllib.parse.urlparse(entry.link).query)["id"]
                feeddata.append(
                    {
                        "site": picksite,
                        "title": entry.title,
                        "link": "".join(linkwwt),
                        "pubdate": entry.updated,
                        "size": common_numbers.human2bytes(
                            str(tmpsz[tmpsz_st : tmpsz.find(szform, tmpsz_st) - 1]) + str(sz)
                        ),
                    }
                )
                i += 1
        else:
            for entry in feedme["entries"]:
                if pickfeed == "6":
                    tmpsz = feedme.entries[i].description
                    tmpsz_st = tmpsz.find("Size")
                    if tmpsz_st != -1:
                        tmpsize = tmpsz[tmpsz_st : tmpsz_st + 14]
                        if any(["GB" in tmpsize, "MB" in tmpsize, "KB" in tmpsize, "TB" in tmpsize]):
                            tmp1 = tmpsz.find("MB", tmpsz_st)
                            if tmp1 == -1:
                                tmp1 = tmpsz.find("GB", tmpsz_st)
                                if tmp1 == -1:
                                    tmp1 = tmpsz.find("TB", tmpsz_st)
                                    if tmp1 == -1:
                                        tmp1 = tmpsz.find("KB", tmpsz_st)
                            tmpsz_end = tmp1 + 2
                            tmpsz_st += 7
                    else:
                        tmpsz = tmpsz[:80]
                        tmpsz_st = tmpsz.rfind("|")
                        if tmpsz_st != -1:
                            tmpsz_end = tmpsz.find("<br />", tmpsz_st)
                            tmpsize = tmpsz[tmpsz_st:tmpsz_end]
                            if any(["GB" in tmpsize, "MB" in tmpsize, "KB" in tmpsize, "TB" in tmpsize]):
                                tmp1 = tmpsz.find("MB", tmpsz_st)
                                if tmp1 == -1:
                                    tmp1 = tmpsz.find("GB", tmpsz_st)
                                    if tmp1 == -1:
                                        tmp1 = tmpsz.find("TB", tmpsz_st)
                                        if tmp1 == -1:
                                            tmp1 = tmpsz.find("KB", tmpsz_st)

                            tmpsz_end = tmp1 + 2
                            tmpsz_st += 2

                    if "KB" in tmpsz[tmpsz_st:tmpsz_end]:
                        szform = "KB"
                        sz = "K"
                    elif "GB" in tmpsz[tmpsz_st:tmpsz_end]:
                        szform = "GB"
                        sz = "G"
                    elif "MB" in tmpsz[tmpsz_st:tmpsz_end]:
                        szform = "MB"
                        sz = "M"
                    elif "TB" in tmpsz[tmpsz_st:tmpsz_end]:
                        szform = "TB"
                        sz = "T"
                    tsize = common_numbers.human2bytes(
                        str(tmpsz[tmpsz_st : tmpsz.find(szform, tmpsz_st) - 1]) + str(sz)
                    )

                    dt = feedme.entries[i].updated
                    try:
                        pd = datetime.strptime(dt[0:19], "%Y-%m-%dT%H:%M:%S")
                        pdate = pd.strftime("%a, %d %b %Y %H:%M:%S") + " " + re.sub(":", "", dt[19:]).strip()
                    except Exception:
                        pdate = feedme.entries[i].updated

                    feeddata.append(
                        {
                            "site": picksite,
                            "title": feedme.entries[i].title,
                            "link": str(re.sub("genid=", "", urllib.parse.urlparse(feedme.entries[i].link)[4]).strip()),
                            "pubdate": pdate,
                            "size": tsize,
                        }
                    )

                elif pickfeed == "1" or int(pickfeed) > 7:
                    feedme.entries[i].description
                    st_pub = feedme.entries[i].title.find("(")
                    st_end = feedme.entries[i].title.find(")")
                    feedme.entries[i].title[st_pub + 1 : st_end]
                    vol_find = feedme.entries[i].title.find("vol.")
                    series = feedme.entries[i].title[st_end + 1 : vol_find].strip()
                    series = re.sub("&amp;", "&", series).strip()
                    iss_st = feedme.entries[i].title.find(" - ", vol_find)
                    vol = re.sub(r"\.", "", feedme.entries[i].title[vol_find:iss_st]).strip()
                    issue = feedme.entries[i].title[iss_st + 3 :].strip()

                    try:
                        justdigits = feedme.entries[i].torrent_contentlength
                    except Exception:
                        justdigits = "0"

                    seeddigits = 0

                    if int(runtime.current().config.MINSEEDS) >= int(seeddigits):
                        link = feedme.entries[i].link
                        link = re.sub("&amp", "&", link)
                        link = re.sub("&amp;", "&", link)
                        linkst = link.find("&id")
                        linken = link.find("&", linkst + 1)
                        if linken == -1:
                            linken = len(link)
                        newlink = re.sub("&id=", "", link[linkst:linken]).strip()
                        feeddata.append(
                            {
                                "site": picksite,
                                "title": series.lstrip() + " " + vol + " #" + issue,
                                "volume": vol,
                                "issue": issue,
                                "link": newlink,
                                "pubdate": feedme.entries[i].updated,
                                "size": justdigits,
                            }
                        )

                i += 1

        if feedtype is None:
            logger.info("[" + picksite + "] there were " + str(i) + " results..")
        else:
            logger.info("[" + picksite + "] there were " + str(i) + " results" + feedtype)

        totalcount += i
        lp += 1

    if not seriesname:
        rssdbupdate(feeddata, totalcount, "torrent")
    else:
        if pickfeed == "4":
            torinfo["entries"] = torthe32p
        else:
            torinfo["entries"] = torthetpse
        return torinfo
    return


def ddl(forcerss=False):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1"}
    ddl_feed = "https://getcomics.info/feed/"
    try:
        r = requests.get(ddl_feed, verify=True, headers=headers, timeout=30)
    except Exception as e:
        logger.warn("Error fetching RSS Feed Data from DDL: %s" % (e))
        return False
    else:
        if r.status_code != 200:
            if r.status_code == 503:
                logger.warn("[ERROR - Cloudflare is probably active] Status code returned: %s" % r.status_code)
            else:
                logger.warn("[ERROR] Status code returned: %s" % r.status_code)
            return False

    feedme = feedparser.parse(r.content)
    results = []
    for entry in feedme.entries:
        soup = BeautifulSoup(entry.get("summary", ""), "html.parser")
        orig_find = soup.find("p", {"style": "text-align: center;"})
        if orig_find is None:
            # GetComics changes its post markup from time to time. One post
            # without the details paragraph used to abort the whole RSS run
            # ('NoneType' object has no attribute 'findNext') before the
            # watchlist check ever ran.
            logger.fdebug("[RSS][DDL] Skipping %s: no release details in the post." % entry.get("title"))
            continue
        i = 0
        option_find = orig_find
        size = None
        while True:
            prev_option = option_find
            option_find = option_find.findNext(text=True)
            if option_find is None:
                break
            if "Year" in option_find:
                year = option_find.findNext(text=True)
                if year is None:
                    break
                year = re.sub(r"\|", "", year).strip()
            else:
                if "Size" in prev_option:
                    size = option_find
                    if "- MB" in size:
                        size = "0 MB"
                    break
        i += 1
        if size is None:
            logger.fdebug("[RSS][DDL] Skipping %s: no size in the post." % entry.get("title"))
            continue

        title = entry.title
        updated = entry.updated
        if updated.endswith("+0000"):
            updated = updated[:-5].strip()
        tmpid = entry.id
        id = tmpid[tmpid.find("=") + 1 :]
        sz = "M"
        if "KB" in size:
            sz = "K"
        elif "GB" in size:
            sz = "G"
        elif "MB" in size:
            sz = "M"
        elif "TB" in size:
            sz = "T"
        tsize = common_numbers.human2bytes(re.sub("[^0-9]", "", size).strip() + sz)

        results.append({"Title": title, "Size": tsize, "Link": id, "Site": "DDL(GetComics)", "Pubdate": updated})

    logger.info("[DDL][RSS-RESULTS] %s" % (results,))
    if len(results) > 0:
        logger.info(
            "[RSS][DDL] %s entries have been indexed and are now going to be stored for caching." % len(results)
        )
        rssdbupdate(results, len(results), "ddl")

    return


def _newznab_api_url(host):
    """The Newznab API endpoint for a configured host, the way search builds it.

    Hosts are saved either as the site root or already ending in ``/api``
    (Prowlarr's per-indexer ``http://prowlarr:9696/<id>/api``). Appending
    ``/api`` to the latter produced ``/api/api``.
    """
    host = str(host or "").strip().rstrip("/")
    return host if host.endswith("api") else host + "/api"


def _newznab_rss_url(host):
    """The site's ``/rss`` feed URL, taken from the root rather than the API path."""
    host = str(host or "").strip().rstrip("/")
    if host.endswith("/api"):
        host = host[: -len("/api")]
    return host + "/rss"


def nzbs(provider=None, forcerss=False):

    feedthis = []

    def _parse_feed(site, url, verify, payload=None):
        logger.fdebug("[RSS] Fetching items from " + site)
        headers = {"User-Agent": str(runtime.current().user_agent)}

        try:
            r = requests.get(url, params=payload, verify=verify, headers=headers, timeout=30)
        except requests.exceptions.Timeout:
            logger.warn("Timeout fetching RSS Feed Data from %s" % site)
            return False
        except Exception as e:
            logger.warn("Error fetching RSS Feed Data from %s: %s" % (site, e))
            return False

        if r.status_code != 200:
            if r.status_code == 403:
                return False
            else:
                logger.warn("[%s] Status code returned: %s" % (site, r.status_code))
                if r.status_code == 503:
                    logger.warn("[%s] Site appears unresponsive/down. Disabling..." % (site))
                    return "disable"
                else:
                    return False

        feedme = feedparser.parse(r.content)

        if not feedme.get("version") and not feedme.entries:
            # A 200 that is not RSS/Atom, such as Prowlarr's web page for an
            # unknown path. Report it as a failure so the caller falls back to
            # the API instead of indexing nothing.
            logger.warn(
                "[RSS] %s did not return a feed (content type %s)."
                % (site, (getattr(r, "headers", None) or {}).get("Content-Type", "unknown"))
            )
            return False

        feedthis.append({"site": site, "feed": feedme})

        return True

    newznab_hosts = []

    if runtime.current().config.NEWZNAB is True:
        for newznab_host in runtime.current().config.EXTRA_NEWZNABS:
            if provider_enabled(newznab_host):
                newznab_hosts.append(newznab_host)

    providercount = len(newznab_hosts)
    logger.fdebug("[RSS] You have enabled " + str(providercount) + " NZB RSS search providers.")

    if providercount > 0:
        for newznab_host in newznab_hosts:
            site = newznab_host[0].rstrip()
            (newznabuid, _, newznabcat) = (newznab_host[4] or "").partition("#")
            newznabuid = newznabuid or "1"
            newznabcat = newznabcat or "7030"

            if site[-10:] == "[nzbhydra]":
                url = newznab_host[1].rstrip() + "/api"
                params = {
                    "t": "search",
                    "cat": str(newznabcat),
                    "dl": "1",
                    "apikey": newznab_host[3].rstrip(),
                    "num": "100",
                }
                check = _parse_feed(site, url, bool(int(newznab_host[2])), params)
            else:
                url = _newznab_rss_url(newznab_host[1])
                params = {
                    "t": str(newznabcat),
                    "dl": "1",
                    "i": str(newznabuid),
                    "r": newznab_host[3].rstrip(),
                    "num": "100",
                }

                check = _parse_feed(site, url, bool(int(newznab_host[2])), params)

                if check is not True:
                    logger.fdebug(
                        "RSS url returning error code. Attempting to use API to get most recent items in lieu of RSS feed"
                    )
                    url = _newznab_api_url(newznab_host[1])
                    params = {
                        "t": "search",
                        "cat": str(newznabcat),
                        "dl": "1",
                        "apikey": newznab_host[3].rstrip(),
                        "num": "100",
                    }

                    check = _parse_feed(site, url, bool(int(newznab_host[2])), params)
                if check == "disable":
                    search_service.disable_provider(site)

        feeddata = []

        for ft in feedthis:
            site = ft["site"]
            logger.fdebug("[RSS] (" + site + ") now being updated...")
            for entry in ft["feed"].entries:
                if site == "experimental":
                    size = entry.enclosures[0]["length"]
                    link = entry.enclosures[0]["url"]
                    titlename = experimental_cleaner(entry.title_detail["value"])
                    if titlename is None:
                        logger.fdebug(
                            "[EXPERIMENTAL][RSS_FEED] Not adding to rss entries. Cannot properly parse :%s"
                            % entry.title
                        )
                        continue
                else:
                    titlename = entry.title
                    size = 0
                    try:
                        size = entry.enclosures[0]["length"]
                    except Exception:
                        if "newznab" in entry and "size" in entry["newznab"]:
                            size = entry["newznab"]["size"]

                    link = entry.link

                    filter_patterns = ["&i=[0-9a-zA-Z]+", "&r=[0-9a-zA-Z]+"]
                    for pattern in filter_patterns:
                        link = re.sub(pattern, "", link).strip()

                feeddata.append(
                    {"Site": site, "Title": titlename, "Link": link, "Pubdate": entry.updated, "Size": size}
                )

            logger.info("[RSS] (" + site + ") " + str(len(ft["feed"].entries)) + " entries indexed.")

        i = len(feeddata)
        if i:
            logger.info("[RSS] " + str(i) + " entries have been indexed and are now going to be stored for caching.")
            rssdbupdate(feeddata, i, "usenet")

    return


def experimental_cleaner(rls):
    except_list = ["releases", "gold line", "distribution", "0-day", "0 day", "0day", "o-day", ".jpg", ".pdf"]
    block_regex = r"\[\d{1,3}\/\d{1,3}\]"
    splitTitle = rls.split('"')
    _digits = re.compile(r"\d")
    subcnt = 0
    filename = None
    for subs in splitTitle:
        if (
            not (any(d in subs.lower() for d in except_list) or re.search(block_regex, subs))
            and bool(_digits.search(subs)) is True
        ):
            p = re.compile(r"\d{4}\-(0?[1-9]|1[012])\-(0?[1-9]|[12][0-9]|3[01])*")
            d = p.match(subs)
            if d:
                dtchk = d.group()
                if any(["2019" in dtchk, "2020" in dtchk, "2021" in dtchk, "2022" in dtchk]) and subcnt == 0:
                    subcnt += 1
                    continue
            filename = subs
            break
        subcnt += 1

    return filename


def rssdbupdate(feeddata, i, type):

    for dataval in feeddata:
        if type == "torrent":
            newVal = {
                "Link": dataval["link"],
                "Pubdate": dataval["pubdate"],
                "Site": dataval["site"],
                "Size": dataval["size"],
            }
            ctrlVal = {"Title": dataval["title"]}
            tmp_title = dataval["title"]

        else:
            newlink = dataval["Link"]
            newVal = {"Link": newlink, "Pubdate": dataval["Pubdate"], "Site": dataval["Site"], "Size": dataval["Size"]}
            ctrlVal = {"Title": dataval["Title"]}
            tmp_title = dataval["Title"]

        seriesname = None
        issuenumber = None
        try:
            filelist = filechecker.FileChecker(file=tmp_title).listFiles()
        except Exception as e:
            # One title the parser cannot read must not abort the whole RSS
            # run (#1441): cache it without a series name and move on.
            logger.warn("[RSS] Could not parse feed title %r; caching it without a series name: %s" % (tmp_title, e))
            filelist = {"series_name": None, "issue_number": None}
        if (
            all([filelist["series_name"] != "", filelist["series_name"] is not None])
            and filelist["issue_number"] != "-"
        ):
            issuenumber = filelist["issue_number"]
            seriesname = re.sub(r"[\u2014|\u2013|\u2e3a|\u2e3b]", "-", filelist["series_name"]).strip()
            if seriesname.endswith("-") and "#" in seriesname[-6:]:
                ck1 = seriesname.rfind("#")
                ck2 = seriesname.rfind("-")
                if seriesname[ck1 + 1 : ck2 - 1].strip().isdigit():
                    issuenumber = "%s %s" % (seriesname[ck1:].strip(), issuenumber)
                    seriesname = seriesname[: ck1 - 1].strip()
                    issuenumber.strip()

        newVal["ComicName"] = seriesname
        newVal["Issue_Number"] = issuenumber

        db.upsert("rssdb", newVal, ctrlVal)

    logger.fdebug(
        "Completed adding new data to RSS DB. Next add in "
        + str(runtime.current().config.RSS_CHECKINTERVAL)
        + " minutes"
    )
    return


def _ddl_name_pattern(seriesname):
    """ILIKE pattern ddl_dbsearch matches against rssdb.ComicName."""
    dsearch_rem1 = re.sub("\\band\\b", "%", seriesname.lower())
    dsearch_rem2 = re.sub("\\bthe\\b", "%", dsearch_rem1.lower())
    dsearch_removed = re.sub(r"\s+", " ", dsearch_rem2)
    dsearch_seriesname = re.sub("['\\!\\@\\#\\$\\%\\:\\-\\;\\/\\=\\?\\&\\.\\s\\,]", "%", dsearch_removed)
    return "%" + dsearch_seriesname + "%"


def _nzb_name_pattern(seriesname):
    """ILIKE pattern nzbdbsearch matches against rssdb.Title for the primary name."""
    nsearch_seriesname = re.sub("['\\!\\@\\#\\$\\%\\:\\;\\/\\=\\?\\.\\-\\s]", "%", seriesname)
    return "%" + nsearch_seriesname + "%"


def _nzb_alt_pattern(alternate):
    """ILIKE pattern nzbdbsearch matches against rssdb.Title for one ##-separated alternate."""
    return "%" + re.sub("##", "", alternate) + "%"


def series_has_rss_match(seriesname, alternate_search=None):
    """True when any rssdb row, on any site, matches the series the way RSS lookups do.

    Covers the nzbdbsearch primary-name and alternate-name patterns and the
    ddl_dbsearch ComicName pattern, without the per-site filter. A False result
    therefore means every RSS-mode provider lookup for the series would return
    "no results". Fails open: an error reports a match so nothing is skipped.
    """
    conditions = [
        rssdb.c.Title.ilike(_nzb_name_pattern(seriesname)),
        rssdb.c.ComicName.ilike(_ddl_name_pattern(seriesname)),
    ]
    if alternate_search is not None:
        conditions.extend(rssdb.c.Title.ilike(_nzb_alt_pattern(alt)) for alt in alternate_search.split("##"))
    try:
        with db.get_engine().connect() as conn:
            return conn.execute(select(rssdb.c.Title).where(or_(*conditions)).limit(1)).first() is not None
    except Exception as e:
        logger.fdebug("[MANGA-RSS] rssdb match probe failed for %s; searching anyway: %s" % (seriesname, e))
        return True


def ddl_dbsearch(seriesname, issue, comicid=None, nzbprov=None, oneoff=False):
    if any([comicid is None, comicid == "None", oneoff is True]):
        pass
    else:
        with db.get_engine().connect() as conn:
            stmt = select(comics).where(comics.c.ComicID == comicid)
            snm = conn.execute(stmt).mappings().first()
        if snm is None:
            logger.fdebug("Invalid ComicID of %s. Aborting search" % comicid)
            return "no results"
        else:
            seriesname = snm["ComicName"]

    cache_key = rss_provider_lookup_key(seriesname, comicid, "DDL(GetComics)", oneoff=oneoff)
    cached = get_rss_provider_lookup(cache_key)
    if cached is not None:
        return cached

    dsearch = _ddl_name_pattern(seriesname)

    with db.get_engine().connect() as conn:
        stmt = select(rssdb).where(
            rssdb.c.ComicName.ilike(dsearch),
            rssdb.c.Site == "DDL(GetComics)",
        )
        dresults = [dict(row) for row in conn.execute(stmt).mappings()]

    ddltheinfo = []
    ddlinfo = {}
    if not dresults:
        put_rss_provider_lookup(cache_key, "no results")
        return "no results"
    else:
        for dl in dresults:
            ddltheinfo.append(
                {
                    "title": dl["Title"],
                    "link": dl["Link"],
                    "pubdate": dl["Pubdate"],
                    "site": dl["Site"],
                    "length": dl["Size"],
                }
            )
    logger.fdebug("[DDL][RSS][DB-QUERY] results: %s" % (ddltheinfo,))
    ddlinfo["entries"] = ddltheinfo
    put_rss_provider_lookup(cache_key, ddlinfo)
    return ddlinfo


def nzbdbsearch(
    seriesname,
    issue,
    comicid=None,
    nzbprov=None,
    searchYear=None,
    ComicVersion=None,
    oneoff=False,
    rsslist=None,
    provider_list=None,
):
    nzbtheinfo = []
    nzbinfo = {}

    seriesname_alt = None
    cache_key = None
    if any([comicid is None, comicid == "None", oneoff is True, rsslist is not None]):
        pass
    else:
        with db.get_engine().connect() as conn:
            stmt = select(comics).where(comics.c.ComicID == comicid)
            snm = conn.execute(stmt).mappings().first()
        if snm is None:
            logger.info("Invalid ComicID of " + str(comicid) + ". Aborting search.")
            return
        else:
            seriesname = snm["ComicName"]
            seriesname_alt = snm["AlternateSearch"]

    if rsslist is not None:
        _tmp_metadata = MetaData()
        variable_table = Table(
            "VariableTable",
            _tmp_metadata,
            Column("ComicName", Text),
            Column("SQLquery_name", Text),
            Column("Issue_Number", Text),
            Column("ComicYear", Text),
            Column("SeriesYear", Text),
            Column("Publisher", Text),
            Column("IssueDate", Text),
            Column("StoreDate", Text),
            Column("IssueID", Text, unique=True, nullable=False),
            Column("AlternateSearch", Text),
            Column("UseFuzzy", Text),
            Column("ComicVersion", Text),
            Column("SARC", Text),
            Column("IssueArcID", Text),
            Column("searchmode", Text),
            Column("RSS", Text),
            Column("ComicID", Text),
            Column("ComicName_Filesafe", Text),
            Column("AllowPacks", Text),
            Column("OneOff", Integer),
            Column("TorrentID_32P", Text),
            Column("DigitalDate", Text),
            Column("BookType", Text),
            Column("Ignore_Booktype", Text),
            prefixes=["TEMPORARY"],
        )

        with db.get_engine().connect() as conn:
            try:
                variable_table.drop(conn, checkfirst=False)
            except OperationalError:
                pass
            variable_table.create(conn)

            dialect = db.get_dialect()
            try:
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as dialect_insert
                elif dialect == "postgresql":
                    from sqlalchemy.dialects.postgresql import insert as dialect_insert
                else:
                    dialect_insert = None

                for row_tuple in rsslist:
                    row_dict = {
                        "ComicName": row_tuple[0],
                        "SQLquery_name": row_tuple[1],
                        "Issue_Number": row_tuple[2],
                        "ComicYear": row_tuple[3],
                        "SeriesYear": row_tuple[4],
                        "Publisher": row_tuple[5],
                        "IssueDate": row_tuple[6],
                        "StoreDate": row_tuple[7],
                        "IssueID": row_tuple[8],
                        "AlternateSearch": row_tuple[9],
                        "UseFuzzy": row_tuple[10],
                        "ComicVersion": row_tuple[11],
                        "SARC": row_tuple[12],
                        "IssueArcID": row_tuple[13],
                        "searchmode": row_tuple[14],
                        "RSS": row_tuple[15],
                        "ComicID": row_tuple[16],
                        "ComicName_Filesafe": row_tuple[17],
                        "AllowPacks": row_tuple[18],
                        "OneOff": row_tuple[19],
                        "TorrentID_32P": row_tuple[20],
                        "DigitalDate": row_tuple[21],
                        "BookType": row_tuple[22],
                        "Ignore_Booktype": row_tuple[23],
                    }
                    if dialect_insert is not None:
                        ins = dialect_insert(variable_table).values(**row_dict)
                        if dialect == "sqlite":
                            ins = ins.on_conflict_do_nothing(index_elements=["IssueID"])
                        else:
                            ins = ins.on_conflict_do_nothing(index_elements=["IssueID"])
                        conn.execute(ins)
                    else:
                        ins = variable_table.insert().prefix_with("IGNORE").values(**row_dict)
                        conn.execute(ins)
                conn.commit()
            except Exception as e:
                logger.warn("error: %s" % e)
            else:
                logger.info("executed insert...now attempting to select")

            cnt_stmt = select(func.count()).select_from(rssdb)
            totalcnt = conn.execute(cnt_stmt).scalar() or 0
            cnt = 0

            r = rssdb
            v = variable_table
            like_pattern = func.concat("%", v.c.SQLquery_name, "%")
            join_cond = r.c.Title.ilike(like_pattern)
            j = r.join(v, join_cond)
            join_stmt = (
                select(
                    r.c.ComicName.label("RSS_ComicName"),
                    r.c.Issue_Number.label("RSS_IssueNumber"),
                    r.c.Title,
                    r.c.Link,
                    r.c.Pubdate,
                    r.c.Size,
                    r.c.Site,
                    v,
                )
                .select_from(j)
                .where(
                    r.c.ComicName.ilike(like_pattern),
                    v.c.SQLquery_name.isnot(None),
                    v.c.Issue_Number == r.c.Issue_Number,
                )
                .distinct()
            )

            for nzb in [dict(row) for row in conn.execute(join_stmt).mappings()]:
                cnt += 1
                nzbTITLE = re.sub("&amp;", "&", nzb["Title"]).strip()
                nzbTITLE = re.sub("&#39;", "'", nzbTITLE).strip()
                if runtime.current().config.PREFERRED_QUALITY == 1:
                    if "cbr" not in nzbTITLE:
                        continue
                elif runtime.current().config.PREFERRED_QUALITY == 2:
                    if "cbz" not in nzbTITLE:
                        continue
                if provider_list is not None:
                    if not any(
                        nzb["Site"] in olist for olist in provider_list["prov_order"]
                    ) or search_service.block_provider_check(nzb["Site"]):
                        continue

                else:
                    if nzbprov is not None:
                        if nzbprov != nzb["Site"] or not runtime.current().config.ENABLE_NEWZNABS:
                            continue

                fmod = comicarr.app.library.filechecker.FileChecker()
                formatrem_seriesname = fmod.dynamic_replace(nzb["ComicName"])["mod_seriesname"]
                formatrem_nzbsplit = fmod.dynamic_replace(nzbTITLE)["mod_seriesname"]
                if formatrem_seriesname.lower() in formatrem_nzbsplit.lower():
                    titleend = formatrem_nzbsplit[len(formatrem_seriesname) :]
                    titleend = re.sub(r"\-", "", titleend)
                    titleend = re.sub("cbr", "", titleend)
                    titleend = re.sub("cbz", "", titleend)
                    titleend = re.sub("none", "", titleend)

                    titleend.split()

                    issues = None
                    pack = False
                    if nzb["Site"] == "DDL(GetComics)":
                        ddl_check = ddlrss_pack_detect(nzbTITLE, nzb["Link"])
                        if ddl_check is not None:
                            nzbTITLE = ddl_check["title"]
                            issues = ddl_check["issues"]
                            pack = ddl_check["pack"]

                    nzbtheinfo.append(
                        {
                            "title": nzbTITLE,
                            "link": nzb["Link"],
                            "pubdate": nzb["Pubdate"],
                            "site": nzb["Site"],
                            "length": nzb["Size"],
                            "issues": issues,
                            "pack": pack,
                            "info": {
                                "ComicName": nzb["ComicName"],
                                "Issue_Number": nzb["Issue_Number"],
                                "ComicYear": nzb["ComicYear"],
                                "SeriesYear": nzb["SeriesYear"],
                                "Publisher": nzb["Publisher"],
                                "IssueDate": nzb["IssueDate"],
                                "StoreDate": nzb["StoreDate"],
                                "IssueID": nzb["IssueID"],
                                "AlternateSearch": nzb["AlternateSearch"],
                                "UseFuzzy": nzb["UseFuzzy"],
                                "ComicVersion": nzb["ComicVersion"],
                                "SARC": nzb["SARC"],
                                "IssueArcID": nzb["IssueArcID"],
                                "searchmode": nzb["searchmode"],
                                "RSS": nzb["RSS"],
                                "ComicID": nzb["ComicID"],
                                "ComicName_Filesafe": nzb["ComicName_Filesafe"],
                                "AllowPacks": nzb["AllowPacks"] in (1, "1"),
                                "OneOff": bool(nzb["OneOff"]),
                                "TorrentID_32P": nzb["TorrentID_32P"],
                                "DigitalDate": nzb["DigitalDate"],
                                "booktype": nzb["BookType"],
                                "ignore_booktype": nzb["Ignore_Booktype"] in (1, "1", True),
                            },
                        }
                    )

            try:
                variable_table.drop(conn)
            except OperationalError:
                pass

            logger.info(
                "[RSS-QUERY] Searched through RSSDB looking for %s Wanted items in %s RSS entries. Rough matching to %s items."
                % (len(rsslist), totalcnt, len(nzbtheinfo))
            )
    else:
        cache_key = rss_provider_lookup_key(seriesname, comicid, nzbprov, searchYear, ComicVersion, oneoff)
        cached = get_rss_provider_lookup(cache_key)
        if cached is not None:
            logger.fdebug("[RSS-CACHE] hit for %s / %s" % (cache_key[1], nzbprov))
            return cached

        formatrem_seriesname = re.sub("['\\!\\@\\#\\$\\%\\:\\;\\/\\=\\?\\.]", "", seriesname)

        nsearch = _nzb_name_pattern(seriesname)

        with db.get_engine().connect() as conn:
            stmt = select(rssdb).where(
                rssdb.c.Title.ilike(nsearch),
                rssdb.c.Site == nzbprov,
            )
            nresults = [dict(row) for row in conn.execute(stmt).mappings()]

        if not nresults:
            logger.fdebug("nzb search returned no results for " + seriesname)
            if seriesname_alt is None:
                logger.fdebug("no nzb Alternate name given. Aborting search.")
                put_rss_provider_lookup(cache_key, "no results")
                return "no results"
            else:
                chkthealt = seriesname_alt.split("##")
                for calt in chkthealt:
                    AS_Alternate = _nzb_alt_pattern(calt)
                    with db.get_engine().connect() as conn:
                        stmt = select(rssdb).where(
                            rssdb.c.Title.ilike(AS_Alternate),
                            rssdb.c.Site == nzbprov,
                        )
                        nresults += [dict(row) for row in conn.execute(stmt).mappings()]
                if not nresults:
                    logger.fdebug("nzb alternate name search returned no results.")
                    put_rss_provider_lookup(cache_key, "no results")
                    return "no results"

        nzbtheinfo = []
        nzbinfo = {}

        if nzbprov == "experimental":
            except_list = ["releases", "gold line", "distribution", "0-day", "0 day"]

            if ComicVersion:
                ComVersChk = re.sub("[^0-9]", "", ComicVersion)
                if ComVersChk == "":
                    ComVersChk = 0
                else:
                    ComVersChk = 0
            else:
                ComVersChk = 0

            filetype = None
            if runtime.current().config.PREFERRED_QUALITY == 1:
                filetype = "cbr"
            elif runtime.current().config.PREFERRED_QUALITY == 2:
                filetype = "cbz"

            for results in nresults:
                title = results["Title"]
                splitTitle = title.split('"')
                noYear = "False"
                _digits = re.compile(r"\d")
                for subs in splitTitle:
                    if (
                        len(subs) >= len(seriesname)
                        and not any(d in subs.lower() for d in except_list)
                        and bool(_digits.search(subs)) is True
                    ):
                        if subs.lower().startswith("for"):
                            if seriesname.lower().startswith("for"):
                                pass
                            else:
                                logger.fdebug(
                                    "this starts with FOR : "
                                    + str(subs)
                                    + ". This is not present in the series - ignoring."
                                )
                                continue

                        if ComVersChk == 0:
                            noYear = "False"

                        if ComVersChk != 0 and searchYear not in subs:
                            noYear = "True"
                            noYearline = subs

                        if searchYear in subs and noYear == "True":
                            subs = noYearline + " (" + searchYear + ")"
                            noYear = "False"

                        if noYear == "False":
                            if filetype is not None:
                                if filetype not in subs.lower():
                                    continue

                            nzbtheinfo.append(
                                {
                                    "title": subs,
                                    "link": re.sub(r"\/release\/", "/download/", results["Link"]),
                                    "pubdate": str(results["Pubdate"]),
                                    "site": str(results["Site"]),
                                    "length": str(results["Size"]),
                                }
                            )

        else:
            for nzb in nresults:
                nzbtheinfo.append(
                    {
                        "title": nzb["Title"],
                        "link": nzb["Link"],
                        "pubdate": nzb["Pubdate"],
                        "site": nzb["Site"],
                        "length": nzb["Size"],
                    }
                )

    nzbinfo["entries"] = nzbtheinfo
    if cache_key is not None:
        put_rss_provider_lookup(cache_key, nzbinfo)
    return nzbinfo


def torsend2client(seriesname, issue, seriesyear, linkit, site, pubhash=None, comicid=None):
    logger.info("matched on " + seriesname)
    filename = common_strings.filesafe(seriesname)
    filename = re.sub(" ", "_", filename)
    filename += "_" + str(issue) + "_" + str(seriesyear)

    if linkit[-7:] != "torrent":
        filename += ".torrent"
    if any(
        [
            runtime.current().use_utorrent,
            runtime.current().use_rtorrent,
            runtime.current().use_transmission,
            runtime.current().use_deluge,
            runtime.current().use_qbittorrent,
        ]
    ):
        filepath = os.path.join(runtime.current().config.CACHE_DIR, filename)
        logger.fdebug("filename for torrent set to : " + filepath)

    elif runtime.current().use_watchdir:
        if runtime.current().config.TORRENT_LOCAL and runtime.current().config.LOCAL_WATCHDIR is not None:
            filepath = os.path.join(runtime.current().config.LOCAL_WATCHDIR, filename)
            logger.fdebug("filename for torrent set to : " + filepath)
        elif runtime.current().config.TORRENT_SEEDBOX and runtime.current().config.SEEDBOX_WATCHDIR is not None:
            filepath = os.path.join(runtime.current().config.CACHE_DIR, filename)
            logger.fdebug("filename for torrent set to : " + filepath)
        else:
            logger.error("No Local Watch Directory or Seedbox Watch Directory specified. Set it and try again.")
            return "fail"

    cf_cookievalue = None
    if site == "32P":
        # 32P shut down; the integration was removed (ADR-0007, #1404).
        logger.warn("[32P] 32P is no longer available, so this torrent cannot be downloaded.")
        return "fail"

    if site == "DEM":
        url = search_service.torrent_create("DEM", linkit)

        if url.startswith("https"):
            dem_referrer = search_service.DEMURL + "files/download/"
        else:
            dem_referrer = "http" + search_service.DEMURL[5:] + "files/download/"

        headers = {"Accept-encoding": "gzip", "User-Agent": str(runtime.current().user_agent), "Referer": dem_referrer}

        logger.fdebug("Grabbing torrent from url:" + str(url))

        payload = None
        verify = False

    elif site == "WWT":
        url = search_service.torrent_create("WWT", linkit)

        if url.startswith("https"):
            wwt_referrer = search_service.WWTURL
        else:
            wwt_referrer = "http" + search_service.WWTURL[5:]

        headers = {
            "Accept-encoding": "gzip",
            "User-Agent": runtime.current().cv_headers["User-Agent"],
            "Referer": wwt_referrer,
        }

        logger.fdebug("Grabbing torrent [id:" + str(linkit) + "] from url:" + str(url))

        payload = {"id": linkit}
        verify = False

    else:
        headers = {"Accept-encoding": "gzip", "User-Agent": str(runtime.current().user_agent)}

        url = linkit

        payload = None
        verify = False

    if site != "Public Torrents" and site != "32P":
        if not verify:
            try:
                from requests.packages.urllib3 import disable_warnings

                disable_warnings()
            except ImportError:
                requests.packages.urllib3.disable_warnings()
                try:
                    import urllib3

                    urllib3.disable_warnings()
                except ImportError:
                    logger.warn("[EPIC FAILURE] Cannot load the requests module")
                    return "fail"

        try:
            scraper = cfscrape.create_scraper()
            if site == "WWT":
                if runtime.current().wwt_cf_cookievalue is None:
                    cf_cookievalue, cf_user_agent = scraper.get_tokens(
                        url, user_agent=runtime.current().cv_headers["User-Agent"]
                    )
                    runtime.current().wwt_cf_cookievalue = cf_cookievalue
                r = scraper.get(
                    url,
                    params=payload,
                    cookies=runtime.current().wwt_cf_cookievalue,
                    verify=verify,
                    stream=True,
                    headers=headers,
                )
            else:
                if url.startswith("magnet"):
                    logger.info("Magnet url do not scrape.")
                    linkit = filepath = url
                    logger.fdebug("Grabbed magnet link: %s" + linkit)
                else:
                    r = scraper.get(
                        url, params=payload, verify=verify, stream=True, headers=headers, allow_redirects=False
                    )
                    if r.status_code in REDIRECT_STATUS_CODES:
                        redir_url = _redirect_location(r)
                        if _is_magnet(redir_url):
                            logger.info("Got a magnet url from redirect.")
                            linkit = filepath = _lowercase_magnet_scheme(redir_url)
                            logger.fdebug("Grabbed magnet link: %s" + linkit)
                        else:
                            # The link can redirect more than once before the magnet (an indexer manager
                            # in front of an indexer proxy), so follow each hop by hand and stop at the magnet.
                            # A Location can be relative, so resolve it against the URL that sent it.
                            # Credentials in the link's or a hop's URL carry on to later hops on the same host,
                            # scheme and port, and are dropped when a hop leaves them, by requests' own rule
                            # (Session.should_strip_auth). Credentials in a hop's own URL replace carried ones.
                            # One request per further redirect, plus the one that answers without redirecting.
                            hop_auth = requests.utils.get_auth_from_url(r.url)
                            if not any(hop_auth):
                                hop_auth = None
                            for _hop in range(MAX_TORRENT_REDIRECTS + 1):
                                if not redir_url:
                                    r.close()
                                    logger.warn("Redirect without a Location fetching the torrent from %s" % site)
                                    return "fail"
                                redir_url = urllib.parse.urljoin(r.url, redir_url)
                                # Decide about credentials on the URL the request will really go to: urlparse and
                                # urllib3 disagree on some malformed hosts (a backslash before "@"), and the request
                                # follows urllib3, as browsers do.
                                sent_url = requests.Request("GET", redir_url).prepare().url
                                url_auth = requests.utils.get_auth_from_url(sent_url)
                                if any(url_auth) or (
                                    hop_auth is not None and scraper.should_strip_auth(r.url, sent_url)
                                ):
                                    hop_auth = None
                                r.close()
                                r = scraper.get(redir_url, stream=True, allow_redirects=False, auth=hop_auth)
                                if any(url_auth):
                                    hop_auth = url_auth
                                if r.status_code not in REDIRECT_STATUS_CODES:
                                    break
                                redir_url = _redirect_location(r)
                                if _is_magnet(redir_url):
                                    logger.info("Got a magnet url from redirect.")
                                    linkit = filepath = _lowercase_magnet_scheme(redir_url)
                                    logger.fdebug("Grabbed magnet link: %s" % linkit)
                                    break
                            else:
                                r.close()
                                logger.warn("Too many redirects fetching the torrent from %s" % site)
                                return "fail"
        except Exception as e:
            logger.warn("Error fetching data from %s (%s): %s" % (site, url, e))
            return "fail"

        if not filepath.startswith("magnet:"):
            if any([site == "DEM", site == "WWT"]) and any(
                [str(r.status_code) == "403", str(r.status_code) == "404", str(r.status_code) == "503"]
            ):
                if str(r.status_code) != "503":
                    logger.warn("Unable to download from " + site + " [" + str(r.status_code) + "]")
                    url = search_service.torrent_create(site, linkit, True)
                    logger.fdebug("Trying alternate url: " + str(url))
                    try:
                        r = requests.get(url, params=payload, verify=verify, stream=True, headers=headers, timeout=30)

                    except Exception:
                        return "fail"
                else:
                    logger.warn("Cloudflare protection online for " + site + ". Attempting to bypass...")
                    try:
                        scraper = cfscrape.create_scraper()
                        cf_cookievalue, cf_user_agent = cfscrape.get_cookie_string(url)
                        headers = {"Accept-encoding": "gzip", "User-Agent": cf_user_agent}

                        r = scraper.get(url, verify=verify, cookies=cf_cookievalue, stream=True, headers=headers)
                    except Exception:
                        return "fail"

            with open(filepath, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024):
                    if chunk:
                        f.write(chunk)
                        f.flush()

            logger.fdebug("[" + site + "] Saved torrent file to : " + filepath)
    else:
        if site != "32P":
            filepath = linkit

    if runtime.current().use_utorrent:
        uTC = utorrent.utorrentclient()
        if linkit.startswith("magnet"):
            logger.fdebug("Sending magnet to uTorrent: %s" % linkit)
            ti = uTC.addurl(linkit)
        else:
            ti = uTC.addfile(filepath, filename)
        if ti == "fail":
            return ti
        else:
            torrent_info = {}
            torrent_info["hash"] = ti
            torrent_info["clientmode"] = "utorrent"
            torrent_info["link"] = linkit
            return torrent_info

    elif runtime.current().use_rtorrent:
        from comicarr.app.downloads.torrent.clients import rtorrent

        try:
            torrent_info = rtorrent.send_or_check(filepath=filepath)
        except Exception as e:
            logger.error("Could not send the torrent to rTorrent: %s" % e)
            return "fail"

        if torrent_info:
            torrent_info["clientmode"] = "rtorrent"
            torrent_info["link"] = linkit
            return torrent_info
        else:
            return "fail"
    elif runtime.current().use_transmission:
        try:
            rpc = transmission.TorrentClient()
            if not rpc.connect(
                runtime.current().config.TRANSMISSION_HOST,
                runtime.current().config.TRANSMISSION_USERNAME,
                runtime.current().config.TRANSMISSION_PASSWORD,
            ):
                return "fail"
            torrent_info = rpc.load_torrent(filepath)
            if torrent_info:
                torrent_info["clientmode"] = "transmission"
                torrent_info["link"] = linkit
                return torrent_info
            else:
                return "fail"
        except Exception as e:
            logger.error(e)
            return "fail"

    elif runtime.current().use_deluge:
        try:
            dc = deluge.TorrentClient()
            if not dc.connect(
                runtime.current().config.DELUGE_HOST,
                runtime.current().config.DELUGE_USERNAME,
                runtime.current().config.DELUGE_PASSWORD,
            ):
                logger.info("Not connected to Deluge!")
                return "fail"
            else:
                logger.info("Connected to Deluge! Will try to add torrent now!")
            torrent_info = dc.load_torrent(filepath)

            if torrent_info:
                torrent_info["clientmode"] = "deluge"
                torrent_info["link"] = linkit
                return torrent_info
            else:
                return "fail"
                logger.info("Unable to connect to Deluge!")
        except Exception as e:
            logger.error(e)
            return "fail"

    elif runtime.current().use_qbittorrent:
        try:
            qc = qbittorrent.TorrentClient()
            if not qc.connect(
                runtime.current().config.QBITTORRENT_HOST,
                runtime.current().config.QBITTORRENT_USERNAME,
                runtime.current().config.QBITTORRENT_PASSWORD,
            ):
                logger.info("Not connected to qBittorrent - Make sure the Web UI is enabled and the port is correct!")
                return "fail"
            else:
                logger.info("Connected to qBittorrent! Will try to add torrent now!")
            torrent_info = qc.load_torrent(filepath, comicid=comicid)

            if torrent_info["status"] is True:
                torrent_info["clientmode"] = "qbittorrent"
                torrent_info["link"] = linkit
                return torrent_info
            else:
                logger.info("Unable to add torrent to qBittorrent")
                return "fail"
        except Exception as e:
            logger.error(e)
            return "fail"

    elif runtime.current().use_watchdir:
        if runtime.current().config.TORRENT_LOCAL:
            torrent_info = common_utilities.get_the_hash(filepath)
            torrent_info["clientmode"] = "watchdir"
            torrent_info["link"] = linkit
            torrent_info["filepath"] = filepath
            return torrent_info
        else:
            from comicarr.app.downloads import seedbox

            return seedbox.put_torrent(filepath, filename)


def delete_cache_entry(id):
    with db.get_engine().begin() as conn:
        stmt = rssdb.delete().where(
            rssdb.c.Link == id,
            rssdb.c.Site == "32P",
        )
        conn.execute(stmt)


if __name__ == "__main__":
    nzbs(provider=sys.argv[1])


def ddlrss_pack_detect(title, link):
    issues = None
    pack = False
    issfind_st = title.find("#")
    issfind_en = title.find("-", issfind_st)
    if issfind_en != -1:
        if all([title[issfind_en + 1] == " ", title[issfind_en + 2].isdigit()]):
            iss_en = title.find(" ", issfind_en + 2)
            if iss_en != -1:
                issues = title[issfind_st + 1 : iss_en]
                pack = True
        if title[issfind_en + 1].isdigit():
            iss_en = title.find(" ", issfind_en + 1)
            if iss_en != -1:
                issues = title[issfind_st + 1 : iss_en]
                pack = True

    if pack is False and title.find("-") != -1:
        issfind_en = title.find("-")
        if all(
            [
                title[issfind_en + 1] == " ",
                title[issfind_en + 2].isdigit(),
            ]
        ) and all(
            [
                title[issfind_en - 1] == " ",
            ]
        ):
            spaces = [m.start() for m in re.finditer(" ", title)]
            dashfind = title.find("-")
            space_beforedash = title.find(" ", dashfind - 1)
            space_afterdash = title.find(" ", dashfind + 1)
            if not title[space_afterdash + 1].isdigit():
                pass
            else:
                iss_end = title.find(" ", space_afterdash + 1)
                if iss_end == -1:
                    iss_end = len(title)
                set_sp = None
                for sp in spaces:
                    if sp < space_beforedash:
                        prior_sp = sp
                    else:
                        set_sp = prior_sp
                        break

                if title[set_sp:space_beforedash].strip().isdigit():
                    issues = title[set_sp:iss_end].strip()
                    pack = True

    if pack is True:
        try:
            title = re.sub(issues, "", title).strip()
            issues = re.sub(r"[\(\)\[\]]", "", issues).strip()
        except Exception:
            return
        else:
            if title.endswith("#"):
                title = title[:-1].strip()

        return {"title": title, "issues": issues, "pack": pack, "link": link}
    else:
        return


def mangaCheck():
    """Search the blended frontier for each active manga series.

    Uses the persisted per-series MonitorMode (default blended): missing
    released volumes plus chapters beyond the last released volume. Paused
    series are skipped. Callable from the scheduler or manually.

    A series whose names match no rssdb row on any site is skipped without a
    search_init call, and identical rssdb lookups inside the pass run once.
    """
    from comicarr.app.core.tables import comics as t_comics
    from comicarr.app.core.tables import issues as t_issues
    from comicarr.app.core.tables import manga_volumes as t_volumes
    from comicarr.app.manga.acquisition import search_plan_for_series
    from comicarr.app.manga.ledger import volume_id
    from comicarr.app.manga.sync import active_manga_clause
    from comicarr.app.search import engine as search

    logger.info("[MANGA-RSS] Starting manga blended-frontier search")

    manga_series = db.select_all(
        select(t_comics).where(
            active_manga_clause(),
            t_comics.c.Status != "Paused",
        )
    )

    if not manga_series:
        logger.info("[MANGA-RSS] No active manga series found")
        return

    logger.info("[MANGA-RSS] Found %d active manga series to check" % len(manga_series))

    total_searched = 0
    searched_series = 0
    skipped_series = 0
    issues_by_series = {}

    for series in manga_series:
        comic_id = series["ComicID"]
        issues_by_series[comic_id] = db.select_all(select(t_issues).where(t_issues.c.ComicID == comic_id))

    # Volumes are not issues (ADR-0004): a grabbed or downloaded volume is
    # owned from manga_volumes, so it leaves the frontier (#1278).
    # The rows carry any operator-set end chapter, so search skips the same
    # chapters the series page shows inside an owned volume.
    volumes_by_series = {}
    for row in db.select_all(
        select(
            t_volumes.c.ComicID,
            t_volumes.c.VolumeNumber,
            t_volumes.c.Status,
            t_volumes.c.LastChapter,
        ).where(t_volumes.c.ComicID.in_([series["ComicID"] for series in manga_series]))
    ):
        volumes_by_series.setdefault(row["ComicID"], []).append(dict(row))

    with rss_lookup_memo():
        for series in manga_series:
            comic_id = series["ComicID"]
            comic_name = series["ComicName"]
            series_year = series.get("ComicYear") or str(datetime.now().year)
            issues = issues_by_series.get(comic_id) or []
            targets = search_plan_for_series(series, issues, volumes_by_series.get(comic_id, []))
            if not targets:
                continue

            if not series_has_rss_match(comic_name, series.get("AlternateSearch")):
                logger.fdebug(
                    "[MANGA-RSS] %s matches no rssdb entries on any site; skipping its %d target(s)"
                    % (comic_name, len(targets))
                )
                skipped_series += 1
                continue

            searched_series += 1
            logger.info("[MANGA-RSS] %s has %d blended-frontier target(s)" % (comic_name, len(targets)))
            issue_by_id = {row.get("IssueID"): row for row in issues}

            for target in targets:
                if target.get("kind") == "volume":
                    issue_id = volume_id(comic_id, target.get("number"))
                    issue_number = target.get("number")
                    chapter_number = None
                    volume_number = target.get("number")
                else:
                    issue_id = target.get("id")
                    issue_number = target.get("number")
                    chapter_number = target.get("number")
                    volume_number = None
                issue_row = issue_by_id.get(issue_id) or {}
                issue_date = issue_row.get("IssueDate") or "0000-00-00"
                store_date = issue_row.get("ReleaseDate") or "0000-00-00"
                digital_date = issue_row.get("DigitalDate") or "0000-00-00"

                if issue_id and series_service.issue_status(issue_id) is True:
                    continue

                try:
                    search.search_init(
                        comic_name,
                        str(issue_number or "1"),
                        str(series_year)[:4],
                        str(series_year)[:4],
                        series.get("ComicPublisher", ""),
                        issue_date,
                        store_date,
                        issue_id,
                        AlternateSearch=series.get("AlternateSearch"),
                        UseFuzzy=series.get("UseFuzzy"),
                        ComicVersion=series.get("ComicVersion"),
                        smode="want",
                        rsschecker="yes",
                        ComicID=comic_id,
                        filesafe=series.get("ComicName_Filesafe"),
                        booktype="manga",
                        digitaldate=digital_date,
                        content_type="manga",
                        chapter_number=None if chapter_number is None else str(chapter_number),
                        volume_number=None if volume_number is None else str(volume_number),
                    )
                    total_searched += 1
                except Exception as e:
                    logger.error(
                        "[MANGA-RSS] Error searching for %s %s %s: %s"
                        % (comic_name, target.get("kind"), issue_number, e)
                    )

    logger.info(
        "[MANGA-RSS] Manga search complete — searched %d target(s) across %d series; skipped %d series with no RSS matches"
        % (total_searched, searched_series, skipped_series)
    )


def mangadexNewChapterCheck():
    """Poll MangaDex for new chapters not yet tracked in the database.

    For each active manga series with a resolvable MangaDex chapter source —
    MangaDex-issued series, and MyAnimeList ones that have resolved a
    MangaDexID — calls the MangaDex API to retrieve the full chapter list and
    compares it against existing issues in the database.  Any new chapters are
    inserted as 'Wanted' issues.

    Uses the built-in rate limiter in mangadex._rate_limit() to stay within
    the MangaDex 5 req/s limit.

    Callable from the scheduler or manually.
    """
    from comicarr.app.common import series_kind
    from comicarr.app.core.tables import comics as t_comics
    from comicarr.app.core.tables import issues as t_issues
    from comicarr.app.manga import mangadex

    logger.info("[MANGA-RSS] Starting MangaDex new-chapter check")

    from comicarr.app.manga.sync import active_manga_clause

    manga_series = db.select_all(
        select(t_comics).where(
            active_manga_clause(),
            t_comics.c.Status != "Paused",
            or_(
                t_comics.c.ComicID.like("md-%"),
                t_comics.c.MangaDexID.isnot(None),
            ),
        )
    )

    if not manga_series:
        logger.info("[MANGA-RSS] No active MangaDex manga series found")
        return

    logger.info("[MANGA-RSS] Checking MangaDex for new chapters across %d series" % len(manga_series))

    total_new = 0

    for series in manga_series:
        comic_id = series["ComicID"]
        comic_name = series["ComicName"]
        mangadex_id = series_kind.chapter_source_id(series)
        if not mangadex_id:
            continue

        existing_issues = db.select_all(
            select(t_issues.c.IssueID, t_issues.c.ChapterNumber).where(
                t_issues.c.ComicID == comic_id,
            )
        )

        existing_chapter_nums = set()
        existing_issue_ids = set()
        for iss in existing_issues:
            existing_issue_ids.add(iss["IssueID"])
            ch = iss.get("ChapterNumber")
            if ch is not None:
                existing_chapter_nums.add(str(ch))

        try:
            mdx_chapters = mangadex.get_all_chapters(mangadex_id)
        except Exception as e:
            logger.error("[MANGA-RSS] Error fetching MangaDex chapters for %s: %s" % (comic_name, e))
            continue

        if not mdx_chapters:
            logger.fdebug("[MANGA-RSS] No chapters returned from MangaDex for %s" % comic_name)
            continue

        new_count = 0
        for ch in mdx_chapters:
            ch_num = ch.get("chapter")

            if ch_num is None:
                continue

            if str(ch_num) in existing_chapter_nums:
                continue

            issue_id = "%s-ch%s" % (comic_id, ch_num)
            if issue_id in existing_issue_ids:
                continue

            ch_title = ch.get("title") or ("Chapter %s" % ch_num)

            publish_at = ch.get("publish_at") or ch.get("created_at") or ""
            issue_date = publish_at[:10] if len(publish_at) >= 10 else "0000-00-00"

            try:
                db.upsert(
                    "issues",
                    {
                        "ComicName": comic_name,
                        "IssueName": ch_title,
                        "Issue_Number": str(ch_num),
                        "DateAdded": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "Status": "Wanted",
                        "ComicID": comic_id,
                        "IssueDate": issue_date,
                        "ReleaseDate": issue_date,
                        "Int_IssueNumber": configured.issuedigits(str(ch_num)),
                        "ChapterNumber": str(ch_num),
                        "VolumeNumber": str(ch.get("volume")) if ch.get("volume") else None,
                    },
                    {"IssueID": issue_id},
                )
                new_count += 1
                logger.fdebug("[MANGA-RSS] Added wanted chapter %s for %s" % (ch_num, comic_name))
            except Exception as e:
                logger.error("[MANGA-RSS] Error inserting chapter %s for %s: %s" % (ch_num, comic_name, e))

        if new_count > 0:
            logger.info("[MANGA-RSS] Added %d new wanted chapter(s) for %s" % (new_count, comic_name))
            total_new += new_count

    logger.info("[MANGA-RSS] MangaDex check complete — added %d new wanted chapter(s) total" % total_new)
