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

import io
import os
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
from sqlalchemy.schema import DropTable

from comicarr.app.common import configured as configured
from comicarr.app.common import numbers as common_numbers
from comicarr.app.common import strings as common_strings
from comicarr.app.common import utilities as common_utilities
from comicarr.app.common.cfscrape_compat import import_cfscrape
from comicarr.app.common.series_names import dynamic_series_key
from comicarr.app.core import db, logger, pacing, runtime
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

# Longer than for a search: an indexer manager can have to get the file from a slow site first.
TORRENT_TIMEOUT = 60

# Stored releases are never removed, so a link that is gone would be asked for at every scan.
# An indexer in trouble may say so of a link that works, hence the short first rest.
_FIRST_REST_SECONDS = 60 * 60
_LONGEST_REST_SECONDS = 24 * 60 * 60
_dead_links: dict[str, tuple[float, float]] = {}


def rest_dead_link(link: str) -> None:
    """Leave out a stored release the indexer says is gone: for an hour, then twice as long each time, up to a day."""
    _until, rest = _dead_links.get(link, (0, _FIRST_REST_SECONDS / 2))
    rest = min(rest * 2, _LONGEST_REST_SECONDS)
    _dead_links[link] = (time.monotonic() + rest, rest)


def _is_resting(link: str) -> bool:
    return link in _dead_links and time.monotonic() < _dead_links[link][0]


class _MagnetLinkAdapter(requests.adapters.BaseAdapter):
    """Answer a request for a ``magnet:`` link without any network I/O.

    requests has no connection adapter for ``magnet:``, so a redirect that leads to a magnet link raises
    ``InvalidSchema``. Mounted on a session for the ``magnet:`` prefix, this adapter ends the redirect
    chain there instead: the response's ``url`` is the magnet link, with a lowercase scheme.
    """

    def send(self, request, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.url = "magnet:" + request.url[len("magnet:") :]
        response.request = request
        response.raw = io.BytesIO()
        return response

    def close(self):
        pass


cfscrape = import_cfscrape()


def _start_newznab_attr(self, attrsD):
    # feedparser 6 renamed it, and says nothing about an AttributeError in here.
    context = self._get_context() if hasattr(self, "_get_context") else self._getContext()

    context.setdefault("newznab", feedparser.FeedParserDict())
    context["newznab"].setdefault("tags", feedparser.FeedParserDict())

    name = attrsD.get("name")
    value = attrsD.get("value")

    if name == "category":
        context["newznab"].setdefault("categories", []).append(value)
    else:
        context["newznab"][name] = value


def _start_torznab_attr(self, attrsD):
    """Keep the number of seeders. feedparser itself keeps only the last attribute of an entry."""
    if attrsD.get("name") == "seeders":
        context = self._get_context() if hasattr(self, "_get_context") else self._getContext()
        context["seeders"] = attrsD.get("value")


if parse_version(feedparser.__version__) < parse_version("6.0.0"):
    feedparser._FeedParserMixin._start_newznab_attr = _start_newznab_attr
    feedparser._FeedParserMixin._start_torznab_attr = _start_torznab_attr
else:
    feedparser.mixin._FeedParserMixin._start_newznab_attr = _start_newznab_attr
    feedparser.mixin._FeedParserMixin._start_torznab_attr = _start_torznab_attr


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
            else:
                if "Size" in prev_option:
                    size = option_find
                    if "- MB" in size:
                        size = "0 MB"
                    break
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

    count = len(results)
    logger.info("[RSS][DDL] indexed=%d" % count)
    if results:
        rssdbupdate(results, count, "ddl")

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

        newVal["ComicName"] = seriesname
        newVal["Issue_Number"] = _issue_key(issuenumber)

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


def name_pattern(name):
    """ILIKE pattern for a series name in rssdb: its words in order, with anything between them.

    A release name has dots or underscores where the series has spaces, and often leaves out other signs.
    """
    return "%" + "%".join(re.findall(r"[^\W_]+", name) or [name]) + "%"


def series_has_rss_match(seriesname, alternate_search=None):
    """True when any rssdb row, on any site, matches the series the way RSS lookups do.

    Covers the nzbdbsearch primary-name and alternate-name patterns and the
    ddl_dbsearch ComicName pattern, without the per-site filter. A False result
    therefore means every RSS-mode provider lookup for the series would return
    "no results". Fails open: an error reports a match so nothing is skipped.
    """
    conditions = [
        rssdb.c.Title.ilike(name_pattern(seriesname)),
        rssdb.c.ComicName.ilike(_ddl_name_pattern(seriesname)),
    ]
    if alternate_search is not None:
        conditions.extend(rssdb.c.Title.ilike(name_pattern(alt)) for alt in alternate_search.split("##"))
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


# One temporary table per database connection, one definition for the process:
# SQLAlchemy caches compiled statements by table object, so a definition made
# for each pass stays in that cache.
_WANTED_TABLE = Table(
    "VariableTable",
    MetaData(),
    Column("ComicName", Text),
    Column("SQLquery_name", Text),
    Column("Issue_Number", Text),
    Column("IssueKey", Text),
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
    Column("DigitalDate", Text),
    Column("BookType", Text),
    Column("Ignore_Booktype", Text),
    prefixes=["TEMPORARY"],
)
# IssueKey is worked out here; every other column is a field of the wanted tuple.
_WANTED_FIELDS = len(_WANTED_TABLE.c) - 1


def _issue_key(number):
    """An issue number without leading zeros, so "001" and "1" compare equal as text."""
    return re.sub(r"^0+(?=\d)", "", number) if isinstance(number, str) else number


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
        if not rsslist:
            return {"entries": []}

        variable_table = _WANTED_TABLE

        with db.get_engine().connect() as conn:
            # PostgreSQL refuses everything after a failed DROP in the same transaction.
            conn.execute(DropTable(variable_table, if_exists=True))
            variable_table.create(conn)

            dialect = db.get_dialect()
            try:
                batch = []
                if dialect == "sqlite":
                    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                    stage = sqlite_insert(variable_table).on_conflict_do_nothing(index_elements=["IssueID"])
                elif dialect == "postgresql":
                    from sqlalchemy.dialects.postgresql import insert as dialect_insert

                for row_tuple in rsslist:
                    # Bound executemany even on uncapped scans. Flush before a short tuple
                    # so the error path can still match the preceding valid candidates.
                    if batch and (len(batch) == 250 or len(row_tuple) < _WANTED_FIELDS):
                        conn.execute(stage, batch)
                        batch = []
                    row_dict = {
                        "ComicName": row_tuple[0],
                        "SQLquery_name": row_tuple[1],
                        "Issue_Number": row_tuple[2],
                        "IssueKey": _issue_key(row_tuple[2]),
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
                        "DigitalDate": row_tuple[20],
                        "BookType": row_tuple[21],
                        "Ignore_Booktype": row_tuple[22],
                    }
                    # PostgreSQL does not store a boolean in an integer column, and writes "true" in a text one.
                    row_dict = {k: int(v) if isinstance(v, bool) else v for k, v in row_dict.items()}
                    if dialect == "sqlite":
                        batch.append(row_dict)
                    elif dialect == "postgresql":
                        ins = dialect_insert(variable_table).values(**row_dict)
                        conn.execute(ins.on_conflict_do_nothing(index_elements=["IssueID"]))
                    else:
                        ins = variable_table.insert().prefix_with("IGNORE").values(**row_dict)
                        conn.execute(ins)
                if batch:
                    conn.execute(stage, batch)
                conn.commit()
            except Exception as e:
                logger.warn("error: %s" % e)
            else:
                logger.info("executed insert...now attempting to select")

            cnt_stmt = select(func.count()).select_from(rssdb)
            totalcnt = conn.execute(cnt_stmt).scalar() or 0

            r = rssdb
            v = variable_table
            like_pattern = func.concat("%", v.c.SQLquery_name, "%")
            # LIKE ignores case in SQLite already; ILIKE would also lower both sides of every pair.
            ilike = "like" if dialect == "sqlite" else "ilike"
            join_cond = getattr(r.c.Title, ilike)(like_pattern)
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
                    getattr(r.c.ComicName, ilike)(like_pattern),
                    v.c.SQLquery_name.isnot(None),
                    v.c.IssueKey == r.c.Issue_Number,
                )
                .distinct()
            )

            for nzb in [dict(row) for row in conn.execute(join_stmt).mappings()]:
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
                        if nzbprov != nzb["Site"]:
                            continue

                if dynamic_series_key(nzb["ComicName"]) in dynamic_series_key(nzbTITLE):
                    issues = None
                    pack = False
                    pack_fields = {}
                    if nzb["Site"] == "DDL(GetComics)":
                        ddl_check = ddlrss_pack_detect(nzbTITLE, nzb["Link"])
                        if ddl_check is not None:
                            nzbTITLE = ddl_check["title"]
                            issues = ddl_check["issues"]
                            pack = ddl_check["pack"]
                            pack_fields = {key: ddl_check[key] for key in ("series", "filename", "gc_booktype", "year")}

                    nzbtheinfo.append(
                        {
                            "title": nzbTITLE,
                            "link": nzb["Link"],
                            "pubdate": nzb["Pubdate"],
                            "site": nzb["Site"],
                            "length": nzb["Size"],
                            "issues": issues,
                            "pack": pack,
                            **pack_fields,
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

        nsearch = name_pattern(seriesname)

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
                    AS_Alternate = name_pattern(calt)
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

    nzbinfo["entries"] = [entry for entry in nzbtheinfo if not _is_resting(entry["link"])]
    if cache_key is not None:
        put_rss_provider_lookup(cache_key, nzbinfo)
    return nzbinfo


def has_local_watch_folder(config):
    """True when torrents go to a watch folder that Comicarr can write to, not to a seedbox.

    Settings has the folder and no switch for it, so the folder alone is
    enough. A seedbox can only be set up in config.ini, and keeps its place.
    """
    if not config.LOCAL_WATCHDIR:
        return False
    return bool(config.TORRENT_LOCAL or not (config.TORRENT_SEEDBOX and config.SEEDBOX_WATCHDIR))


def torsend2client(seriesname, issue, seriesyear, linkit, site, pubhash=None, comicid=None):
    logger.info("matched on " + seriesname)
    filename = common_strings.filesafe(seriesname)
    filename = re.sub(" ", "_", filename)
    filename += "_" + str(issue) + "_" + str(seriesyear) + ".torrent"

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
        if has_local_watch_folder(runtime.current().config):
            # A client takes a .torrent file as soon as it appears, so it gets that name when it is complete.
            filepath = os.path.join(runtime.current().config.LOCAL_WATCHDIR, filename + ".part")
            logger.fdebug("filename for torrent set to : " + filepath)
        elif runtime.current().config.TORRENT_SEEDBOX and runtime.current().config.SEEDBOX_WATCHDIR is not None:
            filepath = os.path.join(runtime.current().config.CACHE_DIR, filename)
            logger.fdebug("filename for torrent set to : " + filepath)
        else:
            logger.error("No Local Watch Directory or Seedbox Watch Directory specified. Set it and try again.")
            return "fail"

    headers = {"Accept-encoding": "gzip", "User-Agent": str(runtime.current().user_agent)}
    url = linkit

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
        if url.startswith("magnet"):
            logger.info("[TORRENT] Magnet url do not scrape.")
            linkit = filepath = url
            logger.fdebug("[TORRENT] Grabbed magnet link: %s" % linkit)
        else:
            r = scraper.get(
                url, verify=False, stream=True, headers=headers, allow_redirects=False, timeout=TORRENT_TIMEOUT
            )
            if r.status_code in REDIRECT_STATUS_CODES:
                # requests' own reading of the header: a UTF-8 Location arrives latin-1 decoded.
                redir_url = scraper.get_redirect_target(r)
                if not redir_url:
                    r.close()
                    logger.warn("[TORRENT] Redirect without a Location fetching the torrent from %s" % site)
                    return "fail"
                if redir_url.startswith("magnet:"):
                    logger.info("[TORRENT] Got a magnet url from redirect.")
                    linkit = filepath = redir_url
                    logger.fdebug("[TORRENT] Grabbed magnet link: %s" % linkit)
                else:
                    # A Location with a scheme is requested as given, as before; a relative one is resolved
                    # against the URL that sent it.
                    if not urllib.parse.urlsplit(redir_url).scheme:
                        redir_url = urllib.parse.urljoin(r.url, redir_url)
                    # requests follows any further redirects. One of them can lead to a magnet link (an
                    # indexer manager in front of an indexer proxy), which requests cannot open; the
                    # adapter ends the chain there and hands the link back as the response's URL.
                    scraper.mount("magnet:", _MagnetLinkAdapter())
                    r = scraper.get(redir_url, stream=True, timeout=TORRENT_TIMEOUT)
                    if r.url.startswith("magnet:"):
                        logger.info("[TORRENT] Got a magnet url from redirect.")
                        linkit = filepath = r.url
                        logger.fdebug("[TORRENT] Grabbed magnet link: %s" % linkit)
    except Exception as e:
        logger.warn("[TORRENT] Error fetching data from %s (%s): %s" % (site, url, e))
        return "fail"

    if not filepath.startswith("magnet:"):
        try:
            chunks = r.iter_content(chunk_size=1024)
            first = next(chunks, b"") if r.ok else b""
        except Exception as e:
            logger.warn("[TORRENT] Error fetching data from %s (%s): %s" % (site, url, e))
            return "fail"
        if first[:1] != b"d":
            # A .torrent file is a bencoded dictionary. This is an error page or a login page.
            r.close()
            logger.warn("[TORRENT] %s gave no torrent for this link (HTTP %s)." % (site, r.status_code))
            return {
                "status": False,
                "handoff_detail": "The indexer's link gave no torrent (HTTP %s)." % r.status_code,
                # These say that the indexer refuses for now, which the next link would not change.
                "dead_link": r.status_code not in (401, 403, 429),
            }
        try:
            with open(filepath, "wb") as f:
                f.write(first)
                for chunk in chunks:
                    if chunk:
                        f.write(chunk)
                        f.flush()
        except OSError as e:  # also what requests raises when the rest does not arrive
            logger.warn("[TORRENT] Could not save the torrent from %s to %s: %s" % (site, filepath, e))
            return "fail"

        logger.fdebug("[" + site + "] Saved torrent file to : " + filepath)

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
        # A watch folder takes .torrent files, so a magnet link can't be put there.
        if filepath.startswith("magnet:"):
            logger.warn("[TORRENT] Got a magnet link from %s, which can't be put in a watch folder." % site)
            return "fail"
        if has_local_watch_folder(runtime.current().config):
            watched = os.path.join(runtime.current().config.LOCAL_WATCHDIR, filename)
            try:
                torrent_info = common_utilities.get_the_hash(filepath)
                os.replace(filepath, watched)
            except Exception as e:
                logger.error("[TORRENT] Could not put the torrent in the watch folder: %s" % e)
                return "fail"
            torrent_info["clientmode"] = "watchdir"
            torrent_info["link"] = linkit
            torrent_info["filepath"] = watched
            return torrent_info
        else:
            from comicarr.app.downloads import seedbox

            return seedbox.put_torrent(filepath, filename)


if __name__ == "__main__":
    nzbs(provider=sys.argv[1])


def ddlrss_pack_detect(title, link):
    full_title = title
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

        # The evaluator reads a pack from these fields, as the site search
        # fills them, and never from its title.
        years = re.search(r"\((\d{4}(?:\s*-\s*\d{4})?)\)", full_title)
        return {
            "title": title,
            "issues": issues,
            "pack": pack,
            "link": link,
            "series": re.sub(r"\s+", " ", re.sub(r"\(.*?\)|\[.*?\]|#", "", title)).strip(),
            "filename": full_title,
            "gc_booktype": "issue",
            "year": years.group(1) if years else None,
        }
    else:
        return


def _manga_search_rows(comic_ids):
    """Read the full chapter roster and volume coverage without a query per series."""
    from comicarr.app.core.tables import issues as t_issues
    from comicarr.app.core.tables import manga_volumes as t_volumes

    issues_by_series = {}
    volumes_by_series = {}
    # Use the series key for grouping even when a database collation matches
    # differently cased issue keys. Keep the old IS NULL lookup for legacy rows.
    roster = select(
        func.coalesce(comics.c.ComicID, t_issues.c.ComicID).label("ComicID"),
        t_issues.c.IssueID,
        t_issues.c.Issue_Number,
        t_issues.c.ChapterNumber,
        t_issues.c.VolumeNumber,
        t_issues.c.Status,
        t_issues.c.IssueDate,
        t_issues.c.ReleaseDate,
        t_issues.c.DigitalDate,
    ).select_from(t_issues.outerjoin(comics, t_issues.c.ComicID == comics.c.ComicID))
    # A grabbed or downloaded volume leaves the frontier. LastChapter also
    # keeps the covered chapters in step with the series page (ADR-0004).
    volumes = select(
        t_volumes.c.ComicID,
        t_volumes.c.VolumeNumber,
        t_volumes.c.Status,
        t_volumes.c.LastChapter,
    )
    for batch in common_utilities.chunker(comic_ids, 500):
        matches = t_issues.c.ComicID.in_(batch)
        if None in batch:
            matches = or_(matches, t_issues.c.ComicID.is_(None))
        for row in db.select_all(roster.where(matches)):
            issues_by_series.setdefault(row["ComicID"], []).append(row)
        for row in db.select_all(volumes.where(t_volumes.c.ComicID.in_(batch))):
            volumes_by_series.setdefault(row["ComicID"], []).append(row)
    return issues_by_series, volumes_by_series


def mangaCheck():
    """Search the blended frontier for each active manga series.

    Uses the persisted per-series MonitorMode (default blended): missing
    released volumes plus chapters beyond the last released volume. Paused
    series are skipped. Callable from the scheduler or manually.

    A series whose names match no rssdb row on any site is skipped without a
    search_init call, and identical rssdb lookups inside the pass run once.
    """
    from comicarr.app.core.tables import comics as t_comics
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
    comic_ids = list(dict.fromkeys(row["ComicID"] for row in manga_series))
    issues_by_series, volumes_by_series = _manga_search_rows(comic_ids)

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
                pacing.leave_if_stopping()
                if target.get("kind") == "volume":
                    issue_id = target.get("id") or volume_id(comic_id, target.get("number"))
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
    inserted as 'Wanted' issues, and so is a chapter that had a placeholder
    because it was out in another language first.

    Uses the built-in rate limiter in mangadex._rate_limit() to stay within
    the MangaDex 5 req/s limit.

    Callable from the scheduler or manually.
    """
    from comicarr.app.common import series_kind
    from comicarr.app.core.tables import comics as t_comics
    from comicarr.app.core.tables import issues as t_issues
    from comicarr.app.manga import add as manga_add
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
        pacing.leave_if_stopping()
        comic_id = series["ComicID"]
        comic_name = series["ComicName"]
        mangadex_id = series_kind.chapter_source_id(series)
        if not mangadex_id:
            continue

        existing_issues = db.select_all(
            select(
                t_issues.c.IssueID,
                t_issues.c.ComicID,
                t_issues.c.ChapterNumber,
                t_issues.c.Status,
                t_issues.c.AcquisitionIntent,
                t_issues.c.Location,
                t_issues.c.ReleaseDate,
            ).where(
                t_issues.c.ComicID == comic_id,
            )
        )

        existing = {}
        for iss in existing_issues:
            existing[iss["IssueID"]] = iss
            if iss.get("ChapterNumber") is not None:
                existing[str(iss["ChapterNumber"])] = iss
        reached = manga_add.last_reached(existing_issues)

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

            issue_id = "%s-ch%s" % (comic_id, ch_num)
            ch_title = ch.get("title") or ("Chapter %s" % ch_num)

            publish_at = ch.get("publish_at") or ch.get("created_at") or ""
            issue_date = publish_at[:10] if len(publish_at) >= 10 else "0000-00-00"
            from_mangadex = {
                "IssueName": ch_title,
                "IssueDate": issue_date,
                "ReleaseDate": issue_date,
                "VolumeNumber": str(ch.get("volume")) if ch.get("volume") else None,
            }

            held = existing.get(str(ch_num)) or existing.get(issue_id)
            if held is not None and not manga_add.is_awaited(held, issue_date, reached):
                continue

            try:
                if held is not None:
                    if not manga_add.want_awaited([held["IssueID"]], from_mangadex):
                        continue
                else:
                    db.upsert(
                        "issues",
                        {
                            **from_mangadex,
                            "ComicName": comic_name,
                            "Issue_Number": str(ch_num),
                            "DateAdded": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "Status": "Wanted",
                            "ComicID": comic_id,
                            "Int_IssueNumber": configured.issuedigits(str(ch_num)),
                            "ChapterNumber": str(ch_num),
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
