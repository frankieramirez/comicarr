# -*- coding: utf-8 -*-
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


import datetime
import html
import json
import os
import re
import sys
import time
import traceback
import urllib.parse

import requests
from bs4 import BeautifulSoup

import comicarr
from comicarr.app.common import configured as configured
from comicarr.app.common.remote_artifacts import (
    DOWNLOAD_READ_SIZE,
    ensure_path_within_directory,
    extract_zip_atomically,
    resolve_remote_artifact_path,
    resumable_chunks,
    safe_remote_filename,
    write_chunks_atomically,
)
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.downloads.ddl_commands import DDLCommand, DDLCommandError
from comicarr.app.downloads.silent_hosts import note_failure
from comicarr.app.library import directories
from comicarr.app.search import diagnostics as search_diagnostics
from comicarr.app.search import failures as search_failures
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import EvaluationSession

GC_URL = "https://getcomics.org"


def _refusal(status):
    """The code and the sentence for a search that got something other than a list of posts."""
    if status == 200:
        return "request_error", "GetComics answered with a page instead of search results, which may be a bot check."
    return "rate_limited" if status == 429 else "request_error", "GetComics refused the search (HTTP %s)." % status


# "Batman 5" finds every post with a Batman and a 5 anywhere in its text, which can be thousands, and there is a
# pause before each page. A long list is read on in the largest pages that WordPress gives, and not to its end.
_PAGE, _LARGE_PAGE = 20, 100
_MOST_PAGES, _MOST_LARGE_PAGES = 5, 10


class GC(object):
    # Whether a search of this issue found a long list of posts, and the site still answers.
    long_list = False
    # Why no search of this issue got an answer: a code and a sentence for a person. None once one did.
    failure = None
    answered = False

    # Which link labels on a GetComics post belong to each DDL_PRIORITY_ORDER mirror.
    MIRROR_SITES = {
        "mega": ("mega",),
        "mediafire": ("mediafire",),
        "pixeldrain": ("pixeldrain",),
        "main": ("download now", "mirror download"),
    }

    def cookie_receipt(self, main_url=None):

        flare_test = False
        if main_url is None:
            if runtime.current().config.ENABLE_FLARESOLVERR:
                main_url = runtime.current().config.FLARESOLVERR_URL
            else:
                main_url = GC_URL
        else:
            flare_test = True

        test_success = False
        if not os.path.exists(self.session_path):
            if any([runtime.current().config.ENABLE_FLARESOLVERR, flare_test is True]):
                logger.fdebug("[GC_Cookie_Creator] GetComics Session cookie does not exist. Attempting to create.")
                get_cookies = self.session.post(
                    main_url,
                    json={"url": GC_URL, "cmd": "request.get"},
                    verify=runtime.current().config.PUBLIC_VERIFY,
                    headers=self.flare_headers,
                    timeout=30,
                )
                if get_cookies.status_code == 200:
                    try:
                        gc_json = get_cookies.json()
                        gc_cookie = gc_json["solution"]["cookies"]
                        with open(self.session_path, "w") as f:
                            json.dump(gc_cookie, f)
                    except Exception:
                        logger.warn("[GC_Cookie_Saver] Unable to save cookie to file - will try to recreate later.")
                    else:
                        logger.fdebug("[GC_Cookie_Saver] Successfully saved cookie to file.")
                        for c in gc_cookie:
                            self.session.cookies.set(name=c["name"], value=c["value"])
                        test_success = True

        else:
            logger.fdebug("[GC_Cookie_Loader] GetComics Session cookie found. Attempting to load...")
            try:
                with open(self.session_path, "r") as f:
                    gc_load = json.load(f)
                    for c in gc_load:
                        self.session.cookies.set(name=c["name"], value=c["value"])
            except Exception:
                if os.path.isfile(self.session_path):
                    os.remove(self.session_path)
            else:
                logger.fdebug("[GC_Cookie_Loader] Successfully loaded cookie from file.")
                test_success = True

        if flare_test is True:
            return test_success

    def __init__(self, query=None, issueid=None, comicid=None, oneoff=False, session_path=None, provider_stat=None):

        self.flare_headers = {"Content-type": "application/json"}

        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1",
            "Referer": GC_URL,
        }

        self.session = requests.Session()

        if runtime.current().config.ENABLE_PROXY:
            self.session.proxies.update(
                {"http": runtime.current().config.HTTP_PROXY, "https": runtime.current().config.HTTPS_PROXY}
            )

        self.session_path = (
            session_path
            if session_path is not None
            else os.path.join(runtime.current().config.SECURE_DIR, ".gc_cookies.dat")
        )

        self.url = GC_URL

        self.query = query

        self.comicid = comicid

        self.issueid = issueid

        self.oneoff = oneoff

        self.search_format = ['"%s #%s (%s)"', "%s #%s (%s)", "%s #%s", "%s %s"]

        self.pack_receipts = [
            "+ TPBs",
            "+TPBs",
            "+ TPB",
            "+TPB",
            "TPB",
            "+ Deluxe Books",
            "+ Annuals",
            "+Annuals",
            " & ",
        ]

        self.provider_stat = provider_stat

    def search(self, is_info=None, *, evaluator=None):
        evaluator = evaluator or EvaluationSession()

        self.cookie_receipt()

        try:
            if is_info is not None:
                if is_info["chktpb"] == 0:
                    logger.debug("removing query from loop that accounts for no issue number")
                else:
                    self.search_format.insert(0, self.query["comicname"])
                    logger.debug("setting no issue number query to be first due to no issue number")

            if runtime.current().config.PACK_PRIORITY:
                self.search_format.insert(0, "%s %s" % (self.query["comicname"], self.query["year"]))

            formats, tried = list(self.search_format), []
            while formats:
                sf = formats.pop(0)
                verified_matches = []
                sf_issue = self.query["issue"]
                if is_info["chktpb"] == 1 and self.query["comicname"] == sf:
                    comicname = re.sub(r"[\&\:\?\,\/\-]", "", self.query["comicname"])
                    comicname = re.sub("\\band\\b", "", comicname, flags=re.I)
                    comicname = re.sub("\\bthe\\b", "", comicname, flags=re.I)
                    queryline = re.sub(r"\s+", " ", comicname)
                else:
                    if any([self.query["issue"] == "None", self.query["issue"] is None]):
                        sf_issue = None
                    if sf.count("%s") == 3:
                        if sf == self.search_format[1]:
                            if any([r"/" in self.query["comicname"], r":" in self.query["comicname"]]):
                                self.query["comicname"] = re.sub(r"[/|:]", " ", self.query["comicname"])
                                self.query["comicname"] = re.sub(r"\s+", " ", self.query["comicname"])
                        if sf_issue is None:
                            splits = sf.split(" ")
                            splits.pop(1)
                            queryline = " ".join(splits) % (self.query["comicname"], self.query["year"])
                        else:
                            queryline = sf % (self.query["comicname"], sf_issue, self.query["year"])
                    else:
                        if len(self.search_format) == 5 and sf == self.search_format[4]:
                            splits = sf.split(" ")
                            splits.pop(1)
                            queryline = " ".join(splits) % (self.query["comicname"])
                        else:
                            sf_count = len([m.start() for m in re.finditer("(?=%s)", sf)])
                            if sf_count == 0:
                                queryline = sf
                            elif sf_count == 2:
                                queryline = sf % (self.query["comicname"], sf_issue)
                            else:
                                queryline = sf % (self.query["comicname"])

                if not queryline:
                    continue

                search_diagnostics.log_query(is_info, "getcomics", queryline)
                tried.append(queryline)

                result_generator = self.perform_search_queries(queryline)
                selected = evaluator.evaluate(
                    result_generator, is_info, prefer_pack=bool(runtime.current().config.PACK_PRIORITY)
                ).selected
                if selected:
                    verified_matches = selected
                    logger.fdebug("verified_matches: %s" % (verified_matches,))
                    break
                if self.long_list and not formats:
                    # A pack need not have the number in its title. It has the year in which it begins, which is
                    # mostly that of the series or of the issue.
                    for year in (str((is_info or {}).get("SeriesYear")), str(self.query["year"])):
                        by_year = "%s %s" % (self.query["comicname"], year)
                        if year.isdecimal() and by_year not in tried + formats:
                            formats.append(by_year)
                logger.fdebug("sleep...%s%s" % (runtime.current().config.DDL_QUERY_DELAY, "s"))
                pacing.wait(runtime.current().config.DDL_QUERY_DELAY)

        except requests.exceptions.Timeout as e:
            logger.warn("Timeout occured fetching data from DDL: %s" % e)
            self._note_failure("timeout", "GetComics did not answer in time.")
            return "no results"
        except requests.exceptions.ConnectionError as e:
            logger.warn("[WARNING] Connection refused to DDL site, stopped by a small tank. Error returned as : %s" % e)
            self._note_failure("connection_error", search_failures.describe(e, self.url))
            if search_service.provider_unreachable(e):
                search_service.disable_provider("DDL", "Connection Refused.")
            return "no results"
        except Exception as err:
            logger.warn("[WARNING] Unable to scrape remote site, stopped by a small tank. Error returned as : %s" % err)
            if "Unable to identify Cloudflare IUAM" in str(err):
                search_service.disable_provider("DDL", "Unable to identify Cloudflare IUAM Javascript on website")

            exc_type, exc_value, exc_tb = sys.exc_info()
            filename, line_num, func_name, err_text = traceback.extract_tb(exc_tb)[-1]
            tracebackline = traceback.format_exc()

            except_line = {
                "exc_type": exc_type,
                "exc_value": exc_value,
                "exc_tb": exc_tb,
                "filename": filename,
                "line_num": line_num,
                "func_name": func_name,
                "err": str(err),
                "err_text": err_text,
                "traceback": tracebackline,
                "comicname": None,
                "issuenumber": None,
                "seriesyear": None,
                "issueid": self.issueid,
                "comicid": self.comicid,
                "mode": None,
                "booktype": None,
            }

            configured.log_that_exception(except_line)

            return "no results"
        else:
            return verified_matches

    def _note_failure(self, code, reason):
        if not self.answered:
            self.failure = (code, reason)

    def loadsite(self, id, link):

        title = os.path.join(runtime.current().config.CACHE_DIR, "html_cache", "getcomics-" + id)
        logger.fdebug("now loading info from local html to resolve via url: %s" % link)

        self.cookie_receipt()
        t = self.session.get(link, verify=True, headers=self.headers, stream=True, timeout=(30, 30))

        if t.status_code >= 400 and os.path.exists(title + ".html"):
            logger.warn("[DDL] GetComics answered %s for id=%s; using the saved page" % (t.status_code, id))
            t.close()
            return
        # Read all of it first: a page that breaks off must not replace a saved one.
        page = t.content
        # Startup makes this folder only when direct downloads are on by then.
        os.makedirs(os.path.dirname(title), exist_ok=True)
        with open(title + ".html", "wb") as f:
            f.write(page)

    def perform_search_queries(self, queryline):
        page_no = 1
        total_pages = 1
        per_page, most = _PAGE, None
        seen_urls = set()
        while page_no <= total_pages:
            pause_the_search = runtime.current().config.DDL_QUERY_DELAY
            diff = comicarr.app.search.engine.check_time(self.provider_stat["lastrun"])
            if diff < pause_the_search:
                logger.warn(
                    "[PROVIDER-SEARCH-DELAY][DDL] Waiting %s seconds before we fetch a search page again..."
                    % (pause_the_search - int(diff))
                )
                pacing.wait(pause_the_search - int(diff))
            else:
                logger.fdebug(
                    "[PROVIDER-SEARCH-DELAY][DDL] Last search page fetch took place %s seconds ago. We're clear..."
                    % (int(diff))
                )

            try:
                gc_page = self.session.get(
                    self.url + "/wp-json/wp/v2/posts",
                    params={
                        "search": queryline,
                        "orderby": "relevance",
                        "per_page": per_page,
                        "page": page_no,
                        "_fields": "id,date,link,title,excerpt",
                    },
                    verify=True,
                    headers=self.headers,
                    timeout=(30, 30),
                )
            except requests.exceptions.Timeout:
                if per_page == _PAGE or page_no > 1:
                    raise
                gc_page = None

            if per_page == _LARGE_PAGE and page_no == 1 and getattr(gc_page, "status_code", None) not in (200, 429):
                logger.fdebug("GetComics gives no pages of %s posts. Going on with pages of %s." % (per_page, _PAGE))
                per_page, page_no, total_pages, most = _PAGE, 2, 2, _MOST_PAGES
                self.provider_stat["lastrun"] = time.time()
                continue

            if gc_page.status_code != 200:
                logger.warn(
                    f"Search request not returned by GetComics (Code:{gc_page.status_code}).  This may be a CloudFlare block."
                )
                self._note_failure(*_refusal(gc_page.status_code))
                self.long_list = False
                break

            try:
                posts = gc_page.json()
            except ValueError:
                logger.warn("GetComics search did not return JSON. The WP API may be unavailable.")
                self._note_failure(*_refusal(200))
                break
            if not isinstance(posts, list):
                logger.warn("GetComics search returned an unexpected payload. Aborting.")
                self._note_failure(*_refusal(200))
                break
            self.answered, self.failure = True, None

            try:
                total_pages = int(gc_page.headers.get("X-WP-TotalPages", 1))
            except (TypeError, ValueError):
                total_pages = 1

            write_time = time.time()
            comicarr.app.search.engine.last_run_check(
                write={
                    "DDL(GetComics)": {
                        "id": 200,
                        "active": True,
                        "lastrun": write_time,
                        "type": "DDL",
                        "hits": self.provider_stat["hits"] + 1,
                    }
                }
            )
            self.provider_stat["lastrun"] = write_time

            page_html = "".join(
                '<article id="post-%s"><a href="%s"></a><h1 class="post-title">%s</h1>'
                '<div class="post-excerpt">%s</div><time datetime="%s"></time></article>'
                % (
                    post.get("id", ""),
                    html.escape(str(post.get("link", "")), quote=True),
                    (post.get("title") or {}).get("rendered", ""),
                    (post.get("excerpt") or {}).get("rendered", ""),
                    str(post.get("date", ""))[:10],
                )
                for post in posts
            )
            page_html += '<ul class="page-numbers"><li><span class="current">%d</span></li><li>%d</li></ul>' % (
                page_no,
                total_pages,
            )
            page_results, _next_page = self.parse_search_result(page_html, gc_page.status_code)
            page_no += 1
            if most is None and total_pages > _MOST_PAGES:
                per_page, page_no, total_pages, most = _LARGE_PAGE, 1, 1, _MOST_LARGE_PAGES
                self.long_list = True
            elif most is not None and total_pages > most:
                logger.fdebug("Reading %s of %s result pages for %s" % (most, total_pages, queryline))
                total_pages = most

            for result in page_results:
                if "Weekly" not in self.query.get("comicname", "") and "Weekly" in result.get("title", ""):
                    continue
                if result["link"] in seen_urls:
                    continue
                seen_urls.add(result["link"])
                yield result

    def parse_search_result(self, page_html, status_code):
        resultlist = []
        soup = BeautifulSoup(page_html, "html.parser")

        articles = soup.findAll("article")
        page_list = soup.find("ul", {"class": "page-numbers"})
        page_no = total_pages = "1"
        if page_list is not None:
            page_numbers = page_list.find_all("li")
            if len(page_numbers):
                total_pages = page_numbers[-1].text
            current_page_span = page_list.find("span", class_="current")
            if current_page_span is not None:
                page_no = current_page_span.text

        logger.info(
            f"There are {len(articles)} results on page {page_no} (of {total_pages}) [Status Code: {status_code}]"
        )

        for f in articles:
            id = f["id"]
            lk = f.find("a")
            link = lk["href"]
            titlefind = f.find("h1", {"class": "post-title"})
            title = titlefind.get_text(strip=True)
            title = re.sub("\u2013", "-", title).strip()

            pack_checker = self.check_for_pack(title, issue_in_pack=self.query["issue"])
            if pack_checker:
                issues = pack_checker["issues"]
                gc_booktype = pack_checker["gc_booktype"]
                pack = pack_checker["pack"]
                series = pack_checker["series"]
                title = pack_checker["title"]
                filename = pack_checker["filename"]
                year = pack_checker["year"]
            else:
                if any(
                    [
                        "Marvel Week+" in title,
                        "INDIE Week+" in title,
                        "Image Week" in title,
                        "DC Week+" in title,
                    ]
                ):
                    continue
                else:
                    pack = False
                    issues = None
                    filename = series = title = None

            needle_style = "text-align: center;"
            option_find = f.find("p", {"style": needle_style})
            i = 0
            size = None
            if option_find is None:
                excerpt = f.find("p", class_="post-excerpt")
                if excerpt is not None and needle_style in excerpt.text:
                    option_find = BeautifulSoup(excerpt.text, "html.parser").find("p", {"style": needle_style})
                else:
                    continue
            while i <= 2 and option_find is not None:
                option_find = option_find.findNext(text=True)
                if "Year" in option_find:
                    year = option_find.findNext(text=True)
                    year = re.sub(r"\|", "", year).strip()
                    if pack is True:
                        title = re.sub(r"\(" + year + r"\)", "", title).strip()
                else:
                    size = option_find.findNext(text=True)
                    if all(
                        [
                            re.sub(":", "", size).strip() != "Size",
                            len(re.sub(r"[^0-9]", "", size).strip()) > 0,
                        ]
                    ):
                        if "MB" in size:
                            size = re.sub("MB", "M", size).strip()
                        if "GB" in size:
                            size = re.sub("GB", "G", size).strip()
                        if "//" in size:
                            nwsize = size.find("//")
                            size = re.sub(r"\[", "", size[:nwsize]).strip()
                        elif "/" in size:
                            nwsize = size.find("/")
                            size = re.sub(r"\[", "", size[:nwsize]).strip()
                        if "-" in size:
                            size = None
                    else:
                        size = "0M"
                i += 1
            dateline = f.find("time")
            datefull = dateline["datetime"]
            datestamp = time.mktime(time.strptime(datefull, "%Y-%m-%d"))
            resultlist.append(
                {
                    "title": title,
                    "pubdate": datetime.datetime.fromtimestamp(float(datestamp)).strftime("%a, %d %b %Y %H:%M:%S"),
                    "filename": filename,
                    "size": re.sub(" ", "", size).strip() if size else None,
                    "pack": pack,
                    "series": series,
                    "gc_booktype": gc_booktype,
                    "issues": issues,
                    "link": link,
                    "year": year,
                    "id": re.sub("post-", "", id).strip(),
                    "site": "DDL(GetComics)",
                }
            )
            if pack:
                pck = "yes"
                fname = filename
            else:
                pck = "no"
                fname = title
            logger.fdebug("%s [%s] [PACK: %s]" % (fname, size, pck))

        older_posts_a = soup.find("a", class_="pagination-older")
        next_page = None
        if older_posts_a is not None:
            next_page = older_posts_a.get("href")

        return resultlist, next_page

    def parse_downloadresults(self, id, mainlink, comicinfo=None, packinfo=None, link_type_failure=None):
        try:
            booktype = comicinfo[0]["booktype"]
        except Exception:
            booktype = None

        logger.fdebug("packinfo: %s" % (packinfo,))

        if packinfo is not None:
            pack = packinfo["pack"]
            packinfo["pack_numbers"]
            packinfo["pack_issuelist"]
        else:
            try:
                pack = comicinfo[0]["pack"]
            except Exception:
                pack = False

        series = None
        year = None
        size = None
        title = os.path.join(runtime.current().config.CACHE_DIR, "html_cache", "getcomics-" + id)

        try:
            if self.reload_page:
                self.loadsite(id, mainlink)
        except requests.RequestException as e:
            # The page saved when the release was grabbed lists the same mirrors.
            if not os.path.exists(title + ".html"):
                raise
            logger.warn("[DDL] Could not reload the page of id=%s (%s); using the saved one" % (id, type(e).__name__))

        soup = BeautifulSoup(open(title + ".html", encoding="utf-8"), "html.parser")

        i = 0
        possible_more = None
        valid_links = {}
        multiple_links = None
        gather_links = []
        count_bees = 0
        looped_thru_once = True

        beeswax = soup.findAll("p", {"style": "text-align: center;"})
        logger.info("[DDL-GATHERER-OF-LINKAGE] Now compiling release information & available links...")
        while True:
            try:
                f = beeswax[count_bees]
                option_find = beeswax[count_bees]
                linkage = f.find("div", {"class": "aio-pulse"})
            except Exception:
                if looped_thru_once is False:
                    valid_links[multiple_links].update({"links": gather_links})
                break

            if not linkage:
                linkage_test = f.text.strip()
                if "support and donation" in linkage_test:
                    if looped_thru_once is False:
                        valid_links[multiple_links].update({"links": gather_links})
                    break

                if looped_thru_once and all(
                    [
                        "Language" in linkage_test,
                        "Year" in linkage_test,
                        "Size" in linkage_test,
                    ]
                ):
                    while True:
                        prev_option = option_find
                        option_find = option_find.findNext(text=True)
                        if i == 0 and series is None:
                            series = option_find
                            if "upscaled" in series.lower():
                                valid_links["HD-Upscaled"] = {
                                    "series": re.sub("(hd-upscaled)", "", series, re.IGNORECASE).strip()
                                }
                                multiple_links = "HD-Upscaled"
                            elif "sd-digital" in series.lower():
                                valid_links["SD-Digital"] = {
                                    "series": re.sub("(sd-digital)", "", series, re.IGNORECASE).strip()
                                }
                                multiple_links = "SD-Digital"
                            elif "hd-digital" in series.lower():
                                valid_links["HD-Digital"] = {
                                    "series": re.sub("(hd-digital)", "", series, re.IGNORECASE).strip()
                                }
                                multiple_links = "HD-Digital"
                            else:
                                valid_links["normal"] = {"series": series}
                                multiple_links = "normal"
                        elif "Year" in option_find:
                            year = option_find.findNext(text=True)
                            year = re.sub(r"\|", "", year).strip()
                        else:
                            if "Size" in prev_option:
                                size = option_find
                                possible_more = f.next_sibling

                                looped_thru_once = False
                                break
                        i += 1

            else:
                lk = f.find("a", href=True)
                button = (lk.get("title") or lk.get_text(" ", strip=True)) if lk else ""
                if looped_thru_once is False and button == "Read Online":
                    valid_links[multiple_links].update({"links": gather_links})
                    looped_thru_once = True
                    gather_links = []
                    i = 0
                    series = None
                else:
                    t_site = re.sub("link", "", button.lower()).strip()
                    ltf = False
                    if link_type_failure is not None:
                        if [
                            True
                            for tst in link_type_failure
                            if t_site[:4].lower() in tst.lower()
                            or all(["main" in tst.lower(), "download now" in t_site.lower()])
                            or all(["mirror" in tst.lower(), "mirror" in t_site.lower()])
                        ]:
                            logger.fdebug(
                                "[REDO-FAILURE-DETECTION] detected previous invalid link for %s - ignoring this result"
                                " and seeing if anything else can be downloaded." % t_site
                            )
                            ltf = True

                    if lk and not ltf:
                        if "sh.st" not in lk["href"]:
                            gather_links.append(
                                {
                                    "series": series,
                                    "site": t_site,
                                    "year": year,
                                    "issues": None,
                                    "size": size,
                                    "links": lk["href"],
                                    "pack": pack,
                                }
                            )
            count_bees += 1

        tmp_links = []
        tmp_sites = []
        site_position = {}
        cntr = 0
        link = None

        for k, y in valid_links.items():
            for a in y["links"]:
                if k != "normal":
                    if any([a["site"].lower() == "download now", a["site"].lower() == "mirror download"]):
                        d_site = "%s:%s" % (k, a["site"].lower())
                        tmp_a = a
                        tmp_a["site_type"] = d_site
                        tmp_links.append(tmp_a)
                        tmp_sites.append(d_site)
                        site_position[d_site] = cntr
                        logger.fdebug("%s -- %s" % (d_site, a["series"]))
                        cntr += 1
                    elif any(
                        ["mega" in a["site"].lower(), "pixel" in a["site"].lower(), "mediafire" in a["site"].lower()]
                    ):
                        if "mega" in a["site"].lower():
                            d_site = "%s:%s" % (k, "mega")
                        elif "pixel" in a["site"].lower():
                            d_site = "%s:%s" % (k, "pixeldrain")
                        else:
                            d_site = "%s:%s" % (k, "mediafire")
                        tmp_a = a
                        tmp_a["site_type"] = d_site
                        tmp_links.append(tmp_a)
                        tmp_sites.append(d_site)
                        site_position[d_site] = cntr
                        logger.fdebug("%s -- %s" % (d_site, a["series"]))
                        cntr += 1
                else:
                    if any(
                        [
                            a["site"].lower() == "download now",
                            a["site"].lower() == "mirror download",
                            "mega" in a["site"].lower(),
                            "pixel" in a["site"].lower(),
                            "mediafire" in a["site"].lower(),
                        ]
                    ):
                        t_site = a["site"].lower()
                        if "mega" in a["site"].lower():
                            t_site = "mega"
                        elif "pixel" in a["site"].lower():
                            t_site = "pixeldrain"
                        elif "mediafire" in a["site"].lower():
                            t_site = "mediafire"
                        d_site = "%s:%s" % (k, t_site)
                        tmp_a = a
                        tmp_a["site_type"] = d_site
                        tmp_links.append(tmp_a)
                        tmp_sites.append(d_site)
                        site_position[d_site] = cntr
                        logger.fdebug("%s -- %s" % (d_site, a["series"]))
                        cntr += 1

        logger.fdebug("tmp_sites: %s" % (tmp_sites))
        logger.fdebug("site_position: %s" % (site_position))
        link_types = ("HD-Upscaled", "SD-Digital", "HD-Digital")
        link_matched = False
        if len(tmp_links) == 1:
            link = tmp_links[0]
            series = link["series"]
            logger.info(
                "only one available item that can be downloaded via %s - %s. Let's do this.." % (link["site"], series)
            )
            link_matched = True
        elif len(tmp_links) > 1:
            logger.info(
                "Multiple available download options (%s) - checking configuration to see which to grab..."
                % (" ,".join(tmp_sites))
            )
            site_check = [y for x in link_types for y in tmp_sites if x in y]
            for ddlp in runtime.current().config.DDL_PRIORITY_ORDER:
                force_title = False
                site_lp = ddlp
                logger.fdebug("priority ddl enabled - checking %s" % site_lp)
                if site_check:
                    if runtime.current().config.DDL_PREFER_UPSCALED:
                        if not link_matched and site_lp == "mega":
                            sub_site_chk = [y for y in tmp_sites if "mega" in y]
                            if sub_site_chk:
                                if any("HD-Upscaled" in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position["HD-Upscaled:mega"]]
                                    logger.info("[MEGA] HD-Upscaled preference detected...attempting %s" % kk["series"])
                                    link_matched = True
                                elif any("HD-Digital" in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position["HD-Digital:mega"]]
                                    logger.info("[MEGA] HD-Digital preference detected...attempting %s" % kk["series"])
                                    link_matched = True

                        elif not link_matched and site_lp == "pixeldrain":
                            sub_site_chk = [y for y in tmp_sites if "pixel" in y]
                            if sub_site_chk:
                                if any("HD-Upscaled" in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position["HD-Upscaled:pixeldrain"]]
                                    logger.info(
                                        "[PixelDrain] HD-Upscaled preference detected...attempting %s" % kk["series"]
                                    )
                                    link_matched = True
                                elif any("HD-Digital" in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position["HD-Digital:pixeldrain"]]
                                    logger.info(
                                        "[PixelDrain] HD-Digital preference detected...attempting %s" % kk["series"]
                                    )
                                    link_matched = True

                        elif not link_matched and site_lp == "mediafire":
                            sub_site_chk = [y for y in tmp_sites if "mediafire" in y]
                            if sub_site_chk:
                                if any("HD-Upscaled" in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position["HD-Upscaled:mediafire"]]
                                    logger.info(
                                        "[mediafire] HD-Upscaled preference detected...attempting %s" % kk["series"]
                                    )
                                    link_matched = True
                                elif any("HD-Digital" in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position["HD-Digital:mediafire"]]
                                    logger.info(
                                        "[mediafire] HD-Digital preference detected...attempting %s" % kk["series"]
                                    )
                                    link_matched = True

                        elif not link_matched and site_lp == "main":
                            sub_site_chk = [y for y in tmp_sites if "download now" in y]
                            if any("HD-Upscaled" in ssc for ssc in sub_site_chk):
                                kk = tmp_links[site_position["HD-Upscaled:download now"]]
                                logger.info(
                                    "[MAIN-SERVER] HD-Upscaled preference detected...attempting %s" % kk["series"]
                                )
                                link_matched = True
                            elif any("HD-Digital" in ssc for ssc in sub_site_chk):
                                kk = tmp_links[site_position["HD-Digital:download now"]]
                                logger.info(
                                    "[MAIN-SERVER] HD-Digital preference detected...attempting %s" % kk["series"]
                                )
                                link_matched = True

                    if not link_matched and site_lp == "mega":
                        sub_site_chk = [y for y in tmp_sites if "mega" in y]
                        if sub_site_chk:
                            try:
                                kk = tmp_links[site_position["SD-Digital:mega"]]
                                logger.info("[MEGA] SD-Digital preference detected...attempting %s" % kk["series"])
                                link_matched = True
                            except KeyError:
                                if "normal:mega" in site_position:
                                    kk = tmp_links[site_position["normal:mega"]]
                                    logger.info("[MEGA] mega preference detected...attempting %s" % kk["series"])
                                    link_matched = True

                    elif not link_matched and site_lp == "pixeldrain":
                        sub_site_chk = [y for y in tmp_sites if "pixel" in y]
                        if sub_site_chk:
                            try:
                                kk = tmp_links[site_position["SD-Digital:pixeldrain"]]
                                logger.info(
                                    "[PixelDrain] SD-Digital preference detected...attempting %s" % kk["series"]
                                )
                                link_matched = True
                            except KeyError:
                                if "normal:pixeldrain" in site_position:
                                    kk = tmp_links[site_position["normal:pixeldrain"]]
                                    logger.info(
                                        "[PixelDrain] PixelDrain preference detected...attempting %s" % kk["series"]
                                    )
                                    link_matched = True

                    elif not link_matched and site_lp == "mediafire":
                        sub_site_chk = [y for y in tmp_sites if "mediafire" in y]
                        if sub_site_chk:
                            try:
                                kk = tmp_links[site_position["SD-Digital:mediafire"]]
                                logger.info("[mediafire] SD-Digital preference detected...attempting %s" % kk["series"])
                                link_matched = True
                            except KeyError:
                                if "normal:mediafire" in site_position:
                                    kk = tmp_links[site_position["normal:mediafire"]]
                                    logger.info(
                                        "[mediafire] mediafire preference detected...attempting %s" % kk["series"]
                                    )
                                    link_matched = True

                    elif not link_matched and site_lp == "main":
                        try:
                            kk = tmp_links[site_position["SD-Digital:download now"]]
                            logger.info("[MAIN-SERVER] SD-Digital preference detected...attempting %s" % kk["series"])
                            link_matched = True
                        except Exception:
                            try:
                                kk = tmp_links[site_position["SD-Digital:mirror download"]]
                                logger.info(
                                    "[MIRROR-SERVER] SD-Digital preference detected...attempting %s" % kk["series"]
                                )
                                link_matched = True
                            except KeyError:
                                try:
                                    kk = tmp_links[site_position["normal:download now"]]
                                    logger.info("[MAIN-SERVER] main preference detected...attempting %s" % kk["series"])
                                    link_matched = True
                                except KeyError:
                                    # No usable main link: leave link_matched False so the next mirror is tried.
                                    if "normal:mirror download" in site_position:
                                        kk = tmp_links[site_position["normal:mirror download"]]
                                        logger.info(
                                            "[MIRROR-SERVER] main-mirror preference detected...attempting %s"
                                            % kk["series"]
                                        )
                                        link_matched = True

                    if link_matched:
                        link = kk
                        series = link["series"]
                else:
                    if not link_matched and site_lp == "mega":
                        sub_site_chk = [y for y in tmp_sites if "mega" in y]
                        if sub_site_chk:
                            try:
                                link = tmp_links[site_position["normal:mega"]]
                                link_matched = True
                            except Exception:
                                link = tmp_links[site_position["normal:mega link"]]
                                link_matched = True
                    elif not link_matched and site_lp == "pixeldrain":
                        sub_site_chk = [y for y in tmp_sites if "pixel" in y]
                        if sub_site_chk:
                            try:
                                link = tmp_links[site_position["normal:pixeldrain"]]
                                link_matched = True
                            except Exception:
                                logger.info("[PIXELDRAIN] Unable to attain proper link...")
                                link_matched = False
                    elif not link_matched and site_lp == "mediafire":
                        sub_site_chk = [y for y in tmp_sites if "mediafire" in y]
                        if sub_site_chk:
                            try:
                                link = tmp_links[site_position["normal:mediafire"]]
                                link_matched = True
                            except Exception:
                                logger.info("[mediafire] Unable to attain proper link...")
                                link_matched = False
                    elif not link_matched and site_lp == "main":
                        if "download now" in tmp_sites:
                            link = tmp_links[site_position["normal:download now"]]
                        elif "mirror download" in tmp_sites:
                            link = tmp_links[site_position["normal:mirror download"]]
                        else:
                            link = tmp_links[0]
                            force_title = True
                        if "sh.st" in link:
                            logger.fdebug("[Paywall-link detected] this is not a valid link")
                            link_matched = False
                        else:
                            if force_title:
                                series = link["series"]
                            link_matched = True

            if not link_matched:
                # No mirror in the order had a preferred link: use the first one that has an HD link.
                if runtime.current().config.DDL_PREFER_UPSCALED:
                    qualities = ("HD-Upscaled", "HD-Digital")
                else:
                    qualities = ("HD-Digital", "HD-Upscaled")
                fallbacks = [
                    "%s:%s" % (quality, site)
                    for mirror in runtime.current().config.DDL_PRIORITY_ORDER
                    for quality in qualities
                    for site in self.MIRROR_SITES.get(mirror, ())
                ]
                fallback = next((key for key in fallbacks if key in site_position), None)
                if fallback is not None:
                    link = tmp_links[site_position[fallback]]
                    series = link["series"]
                    logger.info("[DDL] No preferred link available, attempting %s for %s" % (fallback, series))

        else:
            logger.info("No valid items available that I am able to download from. Not downloading...")
            return {"success": False, "links_exhausted": link_type_failure}

        dl_selection = link["site"]

        logger.fdebug(
            "[%s] Now downloading: %s [%s] / %s ... this can take a while"
            " (go get some take-out)..." % (dl_selection, series, year, size)
        )

        tmp_filename = "%s (%s)" % (series, year)

        links = []

        if link is None and possible_more.name == "ul":
            try:
                bb = possible_more.findAll("li")
            except Exception:
                pass
            else:
                for x in bb:
                    linkline = x.find("a")
                    try:
                        tmp = linkline["href"]
                    except Exception:
                        continue

                    site = linkline.findNext(text=True)

                    if tmp:
                        if any(
                            [
                                "run.php" in linkline["href"],
                                "go.php" in linkline["href"],
                                "comicfiles.ru" in linkline["href"],
                                ("links.php" in linkline["href"] and site == "Main Server"),
                            ]
                        ):
                            volume = x.findNext(text=True)
                            if "\u2013" in volume:
                                volume = re.sub(r"\u2013", "-", volume)
                            series_st = volume.find("(")
                            issues_st = volume.find("#")
                            series = volume[:series_st]
                            if any([issues_st == -1, series_st == -1]):
                                issues = None
                            else:
                                series = volume[:issues_st].strip()
                                issues = volume[issues_st + 1 : series_st].strip()
                                ver_check = self.pack_check(issues, packinfo)
                                if ver_check is False:
                                    continue

                            if issues is None and any([booktype == "Print", booktype is None, booktype == "Digital"]):
                                continue
                            year_end = volume.find(")", series_st + 1)
                            year = re.sub(r"[\(\)]", "", volume[series_st + 1 : year_end]).strip()
                            size_end = volume.find(")", year_end + 1)
                            size = re.sub(r"[\(\)]", "", volume[year_end + 1 : size_end]).strip()
                            linked = linkline["href"]
                            if site == "Main Server":
                                links.append(
                                    {
                                        "series": series,
                                        "site": site,
                                        "year": year,
                                        "issues": issues,
                                        "size": size,
                                        "links": linked,
                                        "pack": pack,
                                    }
                                )
        else:
            if booktype != "TPB" and pack is False:
                logger.fdebug("Extra links detected, possibly different booktypes - but booktype set to %s" % booktype)
            else:
                check_extras = soup.findAll("h3")
                for sb in check_extras:
                    header = sb.findNext(text=True)
                    if header == "TPBs" and booktype == "TPB":
                        nxt = sb.next_sibling
                        if nxt.name == "ul":
                            bb = nxt.findAll("li")
                            for x in bb:
                                volume = x.findNext(text=True)
                                if "\u2013" in volume:
                                    volume = re.sub(r"\u2013", "-", volume)
                                series_st = volume.find("(")
                                issues_st = volume.find("#")
                                series = volume[:issues_st].strip()
                                issues = volume[issues_st:series_st].strip()
                                year_end = volume.find(")", series_st + 1)
                                year = re.sub(r"[\(\)\|]", "", volume[series_st + 1 : year_end]).strip()
                                size_end = volume.find(")", year_end + 1)
                                size = re.sub(r"[\(\)\|]", "", volume[year_end + 1 : size_end]).strip()
                                linkline = x.find("a")
                                linked = linkline["href"]
                                site = linkline.findNext(text=True)
                                links.append(
                                    {
                                        "series": series,
                                        "volume": volume,
                                        "site": site,
                                        "year": year,
                                        "issues": issues,
                                        "size": size,
                                        "links": linked,
                                        "pack": pack,
                                    }
                                )

        if all([link is None, len(links) == 0]):
            logger.warn("Unable to retrieve any valid immediate download links. They might not exist.")
            return {"success": False, "links_exhausted": link_type_failure}
        if all([link is not None, len(links) == 0]):
            logger.info("[DDL] Only one item discovered, changing queue length to accomodate: %s" % link["series"])
            links = [link]
        elif len(links) > 0:
            if link is not None:
                links.append(link)
                logger.fdebug("[DDL-QUEUE] Making sure we download the original item in addition to the extra packs.")
            if len(links) > 1:
                logger.fdebug(
                    "[DDL-QUEUER] This pack has been broken up into %s separate packs -"
                    " queueing each in sequence for your enjoyment." % len(links)
                )
        return self._queue_download_batch(id, mainlink, links, tmp_filename, comicinfo, packinfo)

    # The DDL worker turns this off to get the validated commands back instead of having them queued.
    queue_commands = True
    # Off: read the page that was saved when the release was grabbed, without asking GetComics.
    reload_page = True

    def _queue_download_batch(self, item_id, mainlink, links, tmp_filename, comicinfo, packinfo):
        """Validate a GetComics batch completely before its first mutation."""
        if comicinfo:
            if self.issueid is None:
                self.issueid = comicinfo[0].get("IssueID")
            if self.comicid is None:
                self.comicid = comicinfo[0].get("ComicID")
            if self.oneoff is None:
                self.oneoff = comicinfo[0].get("oneoff", False)

        commands = []
        last_link_type = None
        for index, link_info in enumerate(links, start=1):
            command_id = item_id if len(links) == 1 else "%s-%d" % (item_id, index)
            link_site = str(link_info.get("site") or "").lower()
            if link_site in {"main server", "download now"}:
                link_type = "GC-Main"
            elif link_site == "mirror download":
                link_type = "GC-Mirror"
            elif link_site == "mega":
                link_type = "GC-Mega"
            elif link_site == "mediafire":
                link_type = "GC-Media"
            elif link_site == "pixeldrain":
                link_type = "GC-Pixel"
            else:
                link_type = "Unknown"

            command_values = {
                "id": command_id,
                "series": link_info.get("series"),
                "year": link_info.get("year"),
                "size": link_info.get("size"),
                "issues": link_info.get("issues"),
                "pack": link_info.get("pack"),
                "issueid": self.issueid,
                "comicid": self.comicid,
                "oneoff": self.oneoff,
                "link": link_info.get("links"),
                "mainlink": mainlink,
                "site": "DDL(GetComics)",
                "link_type": link_type,
                "filename": tmp_filename,
                "comicinfo": comicinfo,
                "packinfo": packinfo,
                "remote_filesize": 0,
                "resume": None,
            }
            try:
                command = DDLCommand.from_mapping(command_values)
            except DDLCommandError as e:
                logger.warn("[DDL-QUEUER] Refusing non-runnable DDL command %s: %s" % (command_id, e))
                return {
                    "success": False,
                    "validation_error": True,
                    "error": str(e),
                    "queued_ids": [],
                    "failed_ids": [command_id],
                }
            commands.append(command.to_queue_item())
            last_link_type = link_type

        if not self.queue_commands:
            return {"success": True, "commands": commands}

        from comicarr.app.downloads.service import queue_ddl_download

        queued_ids = []
        failed_ids = []
        for command in commands:
            queue_result = queue_ddl_download(command)
            if queue_result["success"]:
                queued_ids.append(command["id"])
            else:
                failed_ids.append(command["id"])
                logger.warn("[DDL-QUEUER] Unable to hand off validated DDL command %s." % command["id"])

        if queued_ids and failed_ids:
            return {
                "success": True,
                "partial": True,
                "site": last_link_type,
                "queued_ids": queued_ids,
                "failed_ids": failed_ids,
            }
        if failed_ids:
            return {
                "success": False,
                "partial": False,
                "error": "Unable to queue any validated DDL commands",
                "queued_ids": [],
                "failed_ids": failed_ids,
            }
        return {
            "success": True,
            "site": last_link_type,
            "queued_ids": queued_ids,
            "failed_ids": [],
        }

    def downloadit(self, id, link, mainlink, resume=None, issueid=None, remote_filesize=0, link_type=None):
        if "sh.st" in link:
            logger.fdebug(
                "[Paywall-link detected] This is not a valid link, this should be requeued to search to gather all available links"
            )
            return {"success": False, "filename": None, "path": None, "link_type": link_type}

        ddl_lock = runtime.current().ddl_lock
        if ddl_lock.locked():
            logger.fdebug(
                "[DDL] Another item is currently downloading via DDL. Only one item can"
                " be downloaded at a time using DDL. Patience."
            )
            return {"success": False, "filename": None, "path": None, "link_type": link_type}

        filename = None
        ddl_lock.acquire()
        try:
            runtime.current().ddl_queued.add(id)
            self.cookie_receipt()
            with requests.Session():
                if resume is not None:
                    logger.info("[DDL-RESUME] Attempting to resume from: %s bytes" % resume)
                    self.headers["Range"] = "bytes=%d-" % resume

                t = self.session.get(link, verify=True, headers=self.headers, stream=True, timeout=(30, 30))

                filename = os.path.basename(urllib.parse.unquote(t.url))
                if "GetComics.INFO" in filename:
                    filename = re.sub("GetComics.INFO", "", filename, re.I).strip()

                if filename is not None:
                    file, ext = os.path.splitext(filename)
                    filename = safe_remote_filename("%s[__%s__]%s" % (file, issueid, ext))

                logger.fdebug("filename: %s" % filename)

                if remote_filesize == 0:
                    try:
                        remote_filesize = int(t.headers["Content-length"])
                        logger.fdebug("remote filesize: %s" % remote_filesize)
                    except Exception as e:
                        if "run.php-urls" not in link:
                            link = re.sub("run.php-url=", "run.php-urls", link)
                            link = re.sub("go.php-url=", "run.php-urls", link)
                            t = self.session.get(link, verify=True, headers=self.headers, stream=True, timeout=(30, 30))
                            filename = os.path.basename(urllib.parse.unquote(t.url))
                            if "GetComics.INFO" in filename:
                                filename = re.sub("GetComics.INFO", "", filename, re.I).strip()
                            filename = safe_remote_filename(filename)
                            try:
                                remote_filesize = int(t.headers["Content-length"])
                                logger.fdebug("remote filesize: %s" % remote_filesize)
                            except Exception as e:
                                logger.warn(
                                    "[WARNING] Unable to retrieve remote file size - this"
                                    " is usually due to the page being behind a different"
                                    " click-bait/ad page. Error returned as : %s" % e
                                )
                                logger.warn(
                                    "[WARNING] Considering this particular download as"
                                    " invalid and will ignore this result."
                                )
                                return {
                                    "success": False,
                                    "filename": filename,
                                    "path": None,
                                    "link_type": link_type,
                                }

                        else:
                            logger.warn(
                                "[WARNING] Unable to retrieve remote file size - this is"
                                " usually due to the page being behind a different"
                                " click-bait/ad page. Error returned as : %s" % e
                            )
                            logger.warn(
                                "[WARNING] Considering this particular download as invalid and will ignore this result."
                            )
                            return {"success": False, "filename": filename, "path": None, "link_type": link_type}

                db.upsert(
                    "ddl_info",
                    {"filename": filename, "remote_filesize": remote_filesize},
                    {"ID": id},
                )

                if runtime.current().config.DDL_LOCATION is not None and not os.path.isdir(
                    runtime.current().config.DDL_LOCATION
                ):
                    checkdirectory = directories.validateAndCreateDirectory(runtime.current().config.DDL_LOCATION, True)
                    if not checkdirectory:
                        logger.warn(
                            "[ABORTING] Error trying to validate/create DDL download"
                            " directory: %s." % runtime.current().config.DDL_LOCATION
                        )
                        return {"success": False, "filename": filename, "path": None, "link_type": link_type}

                dst_path = resolve_remote_artifact_path(runtime.current().config.DDL_LOCATION, filename)

                t.headers["Accept-encoding"] = "gzip"
                if resume is not None:
                    with open(dst_path, "ab") as f:
                        for chunk in t.iter_content(chunk_size=1024):
                            if chunk:
                                f.write(chunk)
                                f.flush()

                else:
                    if os.path.exists(dst_path):
                        logger.fdebug("%s already exists - replacing it after the download completes" % dst_path)

                    chunks = resumable_chunks(
                        self.session, t, DOWNLOAD_READ_SIZE, verify=True, headers=self.headers, timeout=(30, 30)
                    )
                    write_chunks_atomically(dst_path, chunks)
            return self.zip_zip(id, dst_path, filename)

        except requests.exceptions.Timeout as e:
            logger.error("[ERROR] download has timed out due to inactivity...: %s", e)
            note_failure(link_type, e)
            return {"success": False, "filename": filename, "path": None, "link_type": link_type}

        except Exception as e:
            logger.error("[ERROR] %s" % e)
            note_failure(link_type, e)
            return {"success": False, "filename": filename, "path": None, "link_type": link_type}
        finally:
            ddl_lock.release()

    def zip_zip(self, id, dst_path, filename):
        try:
            dst_path = ensure_path_within_directory(runtime.current().config.DDL_LOCATION, dst_path)
        except ValueError as e:
            logger.warn("[ERROR: %s] Refusing archive outside the DDL download directory." % e)
            return {"success": False, "filename": filename, "path": None}

        if os.path.isfile(dst_path):
            if str(dst_path).lower().endswith(".zip"):
                try:
                    archive_name = safe_remote_filename(filename)
                    extraction_name = os.path.splitext(archive_name)[0]
                    new_path = resolve_remote_artifact_path(runtime.current().config.DDL_LOCATION, extraction_name)
                except ValueError as e:
                    logger.warn("[ERROR: %s] Refusing unsafe archive filename." % e)
                    return {"success": False, "filename": filename, "path": None}
                logger.info("Zip file detected. Unzipping into new modified path location: %s" % new_path)
                try:
                    extract_zip_atomically(dst_path, new_path)
                except Exception as e:
                    logger.warn("[ERROR: %s] Unable to extract zip file: %s" % (e, new_path))
                    return {"success": False, "filename": filename, "path": None}
                else:
                    try:
                        os.remove(dst_path)
                    except Exception as e:
                        logger.warn("[ERROR: %s] Unable to remove zip file from %s after extraction." % (e, dst_path))
                    filename = None
            else:
                new_path = str(dst_path)
            return {"success": True, "filename": filename, "path": str(new_path)}

        return {"success": False, "filename": filename, "path": None}

    def check_for_pack(self, title, issue_in_pack=None):

        volume_label = None
        annuals = False
        issues = None
        pack = False

        filename = series = title

        tpb = False
        gc_booktype = None

        volume_issues = None
        year = None

        year_check = re.search(r"(\d{4}-\d{4})", title, flags=re.I)
        if not year_check:
            year_check = re.findall(r"(\d{4})", title, flags=re.I)
            if year_check:
                for yc in year_check:
                    if title[title.find(yc) - 1] != "#":
                        if yc.startswith("19") or yc.startswith("20"):
                            year = yc
                            logger.fdebug("year: %s" % year)
                            break
        else:
            year = year_check.group()

        if year is not None:
            title = re.sub(year, "", title).strip()
            title = re.sub(r"\(\)", "", title).strip()

        issfind_st = title.find("#")
        if issfind_st != -1:
            # "#-1" is a number, not the end of a range.
            issfind_en = title.find("-", issfind_st + 2)
        else:
            issfind_en = title.find("-")
            if title[issfind_en - 2].isdigit():
                issfind_st = issfind_en - 2
            if title.lower().rfind("vol") != -1:
                vol_find = title.lower().rfind("vol")
                logger.fdebug("vol_find: %s" % vol_find)
                if vol_find + 2 == issfind_st:
                    issfind_st = vol_find + 3
                if vol_find + 3 == issfind_st:
                    issfind_st = vol_find + 4

        if issfind_en != -1:
            if all([title[issfind_en + 1 :][:1] == " ", title[issfind_en + 2 :][:1].isdigit()]):
                iss_en = title.find(" ", issfind_en + 2)
                if iss_en == -1:
                    iss_en = len(title)
                if iss_en != -1:
                    issues = title[issfind_st:iss_en]
                    if title.lower().rfind("vol") == issfind_st - 5 or title.lower().rfind("vol") == issfind_st - 4:
                        series = "%s %s" % (title[: title.lower().rfind("vol")].strip(), title[iss_en:].strip())
                        logger.info("new series: %s" % series)
                        volume_issues = issues
                        if len(title) - 6 > title.lower().rfind("tpb") > 1:
                            gc_booktype = "TPB"
                        elif len(title) - 6 > title.lower().rfind("gn") > 1:
                            gc_booktype = "GN"
                        elif len(title) - 6 > title.lower().rfind("hc") > 1:
                            gc_booktype = "HC"
                        elif len(title) - 6 > title.lower().rfind("one-shot") > 1:
                            gc_booktype = "One-Shot"
                        else:
                            gc_booktype = "TPB/GN/HC/One-Shot"
                        tpb = True
                    t1 = title.lower().rfind("volume")
                    vcheck = "volume"
                    if t1 == -1:
                        t1 = title.lower().rfind("vol.")
                        vcheck = "vol."
                        if t1 == -1:
                            t1 = title.lower().rfind("vol")
                            vcheck = "vol"
                    if t1 != -1:
                        vv = title.lower().find(" ", title.lower().find(" ", t1) + 1)
                        if tpb:
                            volume_label = title[t1 : t1 + len(vcheck)].strip()
                        else:
                            volume_label = title[t1:vv].strip()
                        logger.fdebug("volume discovered: %s" % volume_label)

                    pack = True
                    logger.fdebug("issues: %s" % issues)
            elif title[issfind_en + 1 :][:1].isdigit():
                iss_en = title.find(" ", issfind_en + 1)
                if iss_en != -1:
                    issues = title[issfind_st + 1 : iss_en]
                    pack = True

        logger.fdebug("pack: [%s] %s" % (type(pack), pack))
        if not pack and title.find("-") != -1:
            if all(
                [
                    title[issfind_en + 1 :][:1] == " ",
                    title[issfind_en + 2 :][:1].isdigit(),
                ]
            ) and all(
                [
                    title[issfind_en - 1] == " ",
                ]
            ):
                spaces = [m.start() for m in re.finditer(" ", title)]
                dashfind = title.find("–")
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
        if pack is True or pack is False:
            logger.fdebug("pack_check: %s/ title: %s" % (pack, title))
            issues = r"%s" % issues
            title = re.sub(issues, "", title).strip()
            issues = re.sub(r"[\(\)\[\]]", "", issues).strip()

            crap = re.findall(r"\(.*?\)", title)
            for c in crap:
                title = re.sub(c, "", title).strip()
            if crap:
                title = re.sub(r"[\(\)\[\]]", "", title).strip()

            pr = [x for x in self.pack_receipts if x in title]
            nott = title
            for x in pr:
                try:
                    if x == "TPB":
                        if gc_booktype is None:
                            gc_booktype = "TPB"
                        tpb = True
                    if "Annual" in x:
                        annuals = True
                    if " &" in x and title.rfind(x) <= len(title) + 3:
                        x = title[title.rfind(x) :]
                    nt = nott.replace(x, "").strip()
                except Exception:
                    pass
                else:
                    nott = nt

            if nott != title:
                series = re.sub(r"\s+", " ", nott).strip()
                series = re.sub(r"[\(\)\[\]]", "", series).strip()
                title = re.sub(r"\s+", " ", nott).strip()
                title = re.sub(r"[\(\)\[\]]", "", title).strip()
            else:
                series = re.sub(r"\s+", " ", nott).strip()

            if pack is True:
                if year is not None:
                    title += " (%s)" % year
                else:
                    title = "%s #%s (%s)" % (title, self.query["issue"], self.query["year"])
            else:
                title = series = filename

            if volume_label:
                series = re.sub(volume_label, "", series, flags=re.I).strip()
                volume_label = re.sub("[^0-9]", "", volume_label).strip()

            if tpb and gc_booktype is None:
                gc_booktype = "TPB"
            else:
                if gc_booktype is None:
                    gc_booktype = "issue"

            logger.fdebug("title: %s" % title)
            logger.fdebug("series: %s" % series)
            logger.fdebug("filename: %s" % filename)
            logger.fdebug("year: %s" % year)
            logger.fdebug("pack: %s" % pack)
            logger.fdebug("tpb/gn/hc: %s" % tpb)
            if all([pack, tpb]):
                logger.fdebug("volumes: %s" % volume_issues)
            else:
                if volume_label:
                    logger.fdebug("volume: %s" % volume_label)
                if annuals:
                    logger.fdebug("annuals: %s" % annuals)
                logger.fdebug("issues: %s" % issues)

            return {
                "title": title,
                "filename": filename,
                "series": series,
                "year": year,
                "pack": pack,
                "volume": volume_label,
                "annuals": annuals,
                "gc_booktype": gc_booktype,
                "issues": issues,
            }
        else:
            return None

    def pack_check(self, issues, packinfo):
        try:
            pack_numbers = packinfo["pack_numbers"]
            issue_range = packinfo["pack_issuelist"]["issue_range"]
            ist = re.sub("#", "", issues).strip()
            iss = ist.find("-")
            first_iss = issues[:iss].strip()
            last_iss = issues[iss + 1 :].strip()
            if all([int(first_iss) in issue_range, int(last_iss) in issue_range]):
                logger.fdebug(
                    "first issue(%s) and last issue (%s) of ddl link fall within pack range of %s"
                    % (first_iss, last_iss, pack_numbers)
                )
                return True
        except Exception:
            pass

        return False

    def issue_list(self, pack):
        packlist = pack.replace("+", " ").replace(",", " ").split()
        plist = []
        pack_issues = []
        for pl in packlist:
            if "-" in pl:
                plist.append(list(range(int(pl[: pl.find("-")]), int(pl[pl.find("-") + 1 :]) + 1)))
            else:
                if "TPBs" not in pl:
                    plist.append(int(pl))
                else:
                    plist.append("TPBs")

        for pi in plist:
            if type(pi) == list:
                for x in pi:
                    pack_issues.append(x)
            else:
                pack_issues.append(pi)

        pack_issues.sort()
        logger.fdebug("pack_issues: %s" % pack_issues)
