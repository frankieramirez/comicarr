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


import collections
import contextvars
import datetime
import functools
import math
import os
import re
import shutil
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import replace
from email.utils import parsedate_to_datetime
from operator import itemgetter
from threading import Lock
from urllib.parse import urljoin

import feedparser
import requests
from requests.adapters import HTTPAdapter
from sqlalchemy import or_, select, update
from urllib3.util.retry import Retry

import comicarr
from comicarr.app.common import configured as configured
from comicarr.app.common import series_kind
from comicarr.app.common import strings as common_strings
from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.common.remote_artifacts import (
    resolve_remote_artifact_path,
    safe_remote_filename,
    write_chunks_atomically,
)
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core import security as core_security
from comicarr.app.core.tables import (
    annuals,
    comics,
    issues,
    provider_searches,
    storyarcs,
    weekly,
)
from comicarr.app.downloads import (
    failed,
    getcomics,
    grabs,
    handoff,
    next_release,
    nzbget,
    sabnzbd,
    snatch_record,
    snatch_script,
)
from comicarr.app.downloads import service as downloads_service
from comicarr.app.downloads.ddl import external_server as exs
from comicarr.app.downloads.torrent import monitor as torrent_monitor
from comicarr.app.library import filechecker
from comicarr.app.library.title_spelling import LibrarySpelling, plain_letters
from comicarr.app.manga import manga_parser
from comicarr.app.manga import volumes as manga_volumes
from comicarr.app.notifications import service as notifiers
from comicarr.app.search import diagnostics as search_diagnostics
from comicarr.app.search import download_limits, fast_start, progress, prowlarr
from comicarr.app.search import failures as search_failures
from comicarr.app.search import rss_feeds as rsscheck
from comicarr.app.search import service as search_service
from comicarr.app.search.backlog import (
    PASS_RSS_WANTED,
    PassBudget,
    indexer_limit_reached,
    is_older_issue,
    is_recent_release,
    left_to_new_issues,
    new_issue_cutoff,
    older_searches_due,
    release_pass,
    try_acquire_pass,
)
from comicarr.app.search.evaluation import EvaluationSession, posts_may_be_old
from comicarr.app.search.evaluation_handoff import handoff_matches
from comicarr.app.search.health import note_getcomics_answer, search_providers_available
from comicarr.app.search.provider_config import provider_enabled, split_newznab_category_field
from comicarr.app.search.queue import LATER, NEW_ISSUE, GaveWay, pause_before_request
from comicarr.app.series import service as series_service

_indexer_cooldowns = {}
_indexer_cooldown_lock = Lock()

# Recorded on a queued search that no provider answered because of a rate limit.
RATE_LIMITED_REASON = "not searched: search providers are rate limited"
# Recorded on a queued search while every provider is blocked after an error.
PROVIDERS_BLOCKED_REASON = "not searched: search providers are blocked for now"
# Recorded on a queued search when every provider it asked failed.
NO_ANSWER_REASON = "no search provider answered"

# The search queue asks a host that was down again after this time. A longer block
# saves no request and refuses a person's own search when there is no other provider.
UNREACHABLE_BLOCK_SECONDS = search_failures.UNREACHABLE_TTL_SECONDS

# Newznab error 500 is "Request limit reached". Some servers use 500 for any
# failure, so its text has to name the limit. 501 is the limit on downloads.
_REQUEST_LIMIT_TEXT = re.compile(
    r"too many requests|\b(?:requests?|api|hits?|calls?|rate|quer(?:y|ies)|search(?:es)?|hourly|daily) limit\b",
    re.IGNORECASE,
)


def _request_limit_reached(error):
    """Whether an error a search was answered with says that the request limit is reached."""
    code = str(error.get("code") or "").strip()
    text = str(error.get("description") or "").strip()
    if re.search(r"download|grab", text, re.IGNORECASE):
        return False
    return code in ("429", "500") and (not text or bool(_REQUEST_LIMIT_TEXT.search(text)))


def _indexer_cooling_down(key, provider):
    with _indexer_cooldown_lock:
        remaining = _indexer_cooldowns.get(key, 0) - time.monotonic()
        if remaining <= 0:
            _indexer_cooldowns.pop(key, None)
            return False
    logger.warn(
        "[PROVIDER-SEARCH-DELAY][%s] Skipping rate-limited provider: cooldown for %.0f seconds." % (provider, remaining)
    )
    progress.report_provider_failure(provider, "rate_limited", "Provider cooldown for %.0f seconds." % remaining)
    return True


def _retry_after_seconds(retry_after):
    """The seconds that a Retry-After header asks for, or None when there is no usable one."""
    value = str(retry_after or "").strip()
    try:
        if value.isdigit():
            seconds = float(value)
        elif value:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
            seconds = max(0, retry_at.timestamp() - time.time())
        else:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) else None


def _cool_down_indexer(key, provider, retry_after, cause="HTTP 429"):
    value = str(retry_after or "").strip()
    seconds = _retry_after_seconds(value)
    if seconds is None:
        seconds = 60
    with _indexer_cooldown_lock:
        _indexer_cooldowns[key] = max(_indexer_cooldowns.get(key, 0), time.monotonic() + seconds)
    logger.warn(
        "[PROVIDER-SEARCH-DELAY][%s] Rate limited (%s); cooldown for %.0f seconds." % (provider, cause, seconds)
    )
    progress.report_provider_failure(
        provider, "rate_limited", "%s; provider cooldown for %.0f seconds." % (cause, seconds)
    )
    if not value or seconds > 3600:
        # An indexer that answers again within the hour has no day to save requests for.
        indexer_limit_reached(key)
    fast_start.limited(key, provider, seconds)


def _request_limit_answer(key, provider, retry_after):
    """An indexer said in the body of an HTTP 200 that its request limit is reached."""
    cause = "Request limit reached"
    if retry_after or fast_start.can_hold(key):
        _cool_down_indexer(key, provider, retry_after, cause)
        return
    # The search delay is cooldown enough. Skipping this indexer would use up
    # the rest of the queue, unsearched, before a daily limit resets.
    logger.warn("[PROVIDER-SEARCH-DELAY][%s] Rate limited (%s)." % (provider, cause))
    progress.report_provider_failure(provider, "rate_limited", "%s." % cause)
    indexer_limit_reached(key)


def _finds_nothing_any_more(key, known_search, verify, headers):
    """Whether an indexer has no results any more for a search that had some a moment ago."""
    pacing.wait(fast_start.next_pause(key, check_the_search_delay(), time.time()))
    try:
        r = get_http_session(indexer=True).get(known_search, verify=verify, headers=headers, timeout=30)
        r.raise_for_status()
        answer = feedparser.parse(r.content)
    except requests.exceptions.RequestException as e:
        logger.fdebug("[NZB-SEARCH] The search could not be repeated: %s" % type(e).__name__)
        return False
    return bool(answer.get("version")) and not answer["entries"] and not answer["feed"].get("error")


_WANTED_SERIES = select(
    comics.c.ComicName,
    comics.c.ComicName_Filesafe,
    comics.c.ComicYear,
    comics.c.ComicPublisher,
    comics.c.AlternateSearch,
    comics.c.UseFuzzy,
    comics.c.ComicVersion,
    comics.c.Type,
    comics.c.Corrected_Type,
    comics.c.IgnoreType,
    comics.c.AllowPacks,
)


def _wanted_candidate_rows(table, statuses, *extra_conditions):
    """Load candidate and series state together for bulk eligibility checks."""
    stmt = (
        select(
            table,
            comics.c.Status.label("SeriesStatus"),
            comics.c.ComicID.label("SeriesComicID"),
            series_kind.manga_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy).label(
                "SeriesIsManga"
            ),
        )
        .select_from(table.outerjoin(comics, comics.c.ComicID == table.c.ComicID))
        .where(table.c.Status.in_(statuses), *extra_conditions)
    )
    return db.select_all(stmt)


_http_session = None
_indexer_http_session = None


def _rss_result_log_summary(result):
    """Return useful RSS metadata without retaining provider-signed links."""
    return "rss result: site=%s title=%s" % (
        redact_sensitive_text(result.get("site", "unknown")),
        redact_sensitive_text(result.get("title", "unknown")),
    )


def _issue_search_summary(
    comic_name, issue_number, series_year, providers_tried, modes, names_tried=(), found_via=None, rate_limited=False
):
    """One INFO line for an issue search: outcome, modes, providers, and the alternate names searched."""
    year_bit = " (%s)" % series_year if series_year else ""
    if issue_number is not None:
        target = "%s%s #%s" % (comic_name, year_bit, issue_number)
    else:
        target = "%s%s" % (comic_name, year_bit)
    mode_bit = "+".join(modes) if modes else "search"
    alternates = [name for name in names_tried if name != comic_name]
    names_bit = "; names: %s" % ", ".join(alternates) if alternates else ""
    if found_via is not None:
        return "[SEARCH] %s: found via %s after %s%s" % (target, found_via, mode_bit, names_bit)
    if rate_limited:
        return "[SEARCH] %s: %s (%s)" % (target, RATE_LIMITED_REASON, ", ".join(providers_tried))
    if not providers_tried:
        return "[SEARCH] %s: no match after %s (no providers tried)%s" % (target, mode_bit, names_bit)
    return "[SEARCH] %s: no match after %s across %s provider(s) (%s)%s" % (
        target,
        mode_bit,
        len(providers_tried),
        ", ".join(providers_tried),
        names_bit,
    )


def get_http_session(*, indexer=False):
    """
    Get the module-level HTTP session with connection pooling.
    Creates the session lazily on first use.
    """
    global _http_session, _indexer_http_session
    if unfiltered_pass_active():
        return _get_no_retry_http_session()
    session = _indexer_http_session if indexer else _http_session
    if session is None:
        session = requests.Session()

        retry_strategy = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504] + ([] if indexer else [429]),
            respect_retry_after_header=not indexer,
            allowed_methods=["HEAD", "GET", "OPTIONS"],
        )

        adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=10, pool_maxsize=20)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        if indexer:
            _indexer_http_session = session
        else:
            _http_session = session

    return session


_no_retry_http_session = None

_UNFILTERED_SERIES_PASS = contextvars.ContextVar("unfiltered_series_pass", default=False)

_ONLY_PROVIDER = contextvars.ContextVar("only_provider", default=None)

_FOR_OLDER_ISSUE = contextvars.ContextVar("search_for_older_issue", default=False)


@contextmanager
def older_issue_search():
    """Skip an indexer that reached its limit lately: what it still answers is for the new issues."""
    token = _FOR_OLDER_ISSUE.set(True)
    try:
        yield
    finally:
        _FOR_OLDER_ISSUE.reset(token)


@contextmanager
def only_provider(name):
    """Scope a search to the enabled provider called ``name``; None asks them all.

    Such a search is one provider's share of a larger one, so it does not
    replace the issue's search history.
    """

    token = _ONLY_PROVIDER.set(name)
    try:
        yield
    finally:
        _ONLY_PROVIDER.reset(token)


_SKIPS_FEEDS = contextvars.ContextVar("skips_providers_with_a_feed", default=False)


@contextmanager
def without_feeds():
    """Scope a search to the providers that no RSS feed covers. It does not replace the issue's search history either."""
    token = _SKIPS_FEEDS.set(True)
    try:
        yield
    finally:
        _SKIPS_FEEDS.reset(token)


def unfiltered_pass_active():
    return bool(_UNFILTERED_SERIES_PASS.get())


@contextmanager
def unfiltered_series_pass():
    """Scope an unfiltered series search: one bare-title query per indexer.

    While active (#767): the bare-title pass runs on newznab as well as
    torznab, the pack-shaped pre-filter is skipped so every result reaches
    evaluation, RSS and alternate-name query variants are skipped so each
    indexer is queried exactly once, and HTTP transport retries are disabled
    so a failing indexer surfaces its error instead of being retried.
    """

    token = _UNFILTERED_SERIES_PASS.set(True)
    try:
        yield
    finally:
        _UNFILTERED_SERIES_PASS.reset(token)


def _get_no_retry_http_session():
    global _no_retry_http_session
    if _no_retry_http_session is None:
        _no_retry_http_session = requests.Session()
        adapter = HTTPAdapter(max_retries=Retry(total=0), pool_connections=10, pool_maxsize=20)
        _no_retry_http_session.mount("http://", adapter)
        _no_retry_http_session.mount("https://", adapter)
    return _no_retry_http_session


def _allow_packs_enabled(allow_packs):
    """Per-series AllowPacks arrives as 1, '1', or True depending on source."""
    return any([allow_packs == 1, allow_packs == "1", allow_packs is True])


def _bare_pack_pass_allowed(provider_stat):
    """The cmloopit-0 bare-title pack pass targets word-AND torrent indexers.

    Usenet (newznab) and experimental providers get nothing from a bare
    query that pack matching needs, so they keep the numbered passes only.
    The unfiltered series pass widens this to newznab: there the operator
    asked for every indexer's bare-title results, packs or not (#767).
    """
    if not isinstance(provider_stat, dict):
        return False
    if unfiltered_pass_active():
        return provider_stat.get("type") in ("torznab", "newznab")
    return provider_stat.get("type") == "torznab"


def search_init(*args, **kwargs):
    """Search one issue and remember what the search saw for its issue page.

    The outermost call owns the history: an AI-expanded retry reuses the
    caller's session, so it must not clear or write the observations.
    """
    if kwargs.get("_ai_expanded"):
        return _search_init(*args, **kwargs)
    evaluator = kwargs.get("evaluator") or EvaluationSession()
    kwargs["evaluator"] = evaluator
    evaluator.take_observed()
    not_searched = False
    try:
        result = _search_init(*args, **kwargs)
        not_searched = isinstance(result[0], dict) and bool(
            result[0].get("rate_limited") or result[0].get("providers_blocked")
        )
        return result
    except GaveWay:
        # It starts again later. What it saw so far is not the whole answer.
        evaluator.take_observed()
        not_searched = True
        raise
    finally:
        _record_search_history(args, kwargs, evaluator, not_searched)


def _record_search_history(args, kwargs, evaluator, not_searched=False):
    if _ONLY_PROVIDER.get() is not None or _SKIPS_FEEDS.get():
        return
    try:
        issue_id = kwargs.get("IssueID") if "IssueID" in kwargs else (args[7] if len(args) > 7 else None)
        observed = evaluator.take_observed()
        if (kwargs.get("rsschecker") or not_searched) and not observed:
            return
        from comicarr.app.search import search_history

        search_history.record(issue_id, observed)
    except Exception as e:
        logger.fdebug("[SEARCH-HISTORY] Skipped recording search history: %s" % e)


def _search_init(
    ComicName,
    IssueNumber,
    ComicYear,
    SeriesYear,
    Publisher,
    IssueDate,
    StoreDate,
    IssueID,
    AlternateSearch=None,
    UseFuzzy=None,
    ComicVersion=None,
    SARC=None,
    IssueArcID=None,
    smode=None,
    rsschecker=None,
    ComicID=None,
    manualsearch=None,
    filesafe=None,
    allow_packs=None,
    oneoff=False,
    manual=False,
    digitaldate=None,
    booktype=None,
    ignore_booktype=False,
    _ai_expanded=False,
    content_type=None,
    chapter_number=None,
    volume_number=None,
    evaluator=None,
):

    evaluator = evaluator or EvaluationSession()
    evaluator.start_search()

    if ComicYear is None:
        ComicYear = str(datetime.datetime.now().year)
    else:
        ComicYear = str(ComicYear)[:4]
    if Publisher:
        if Publisher == "IDW Publishing":
            Publisher = "IDW"
        logger.fdebug("Publisher is : %s" % Publisher)

    if IssueArcID and not IssueID:
        issuetitle = series_service.get_issue_title(IssueArcID)
    else:
        issuetitle = series_service.get_issue_title(IssueID)

    if issuetitle:
        logger.fdebug("Issue Title given as : %s" % issuetitle)
    else:
        logger.fdebug("Issue Title not found. Setting to None.")

    if smode == "pullwant" or IssueID is None:
        logger.fdebug("One-Off Search parameters:")
        logger.fdebug("ComicName: %s" % ComicName)
        logger.fdebug("Issue: %s" % IssueNumber)
        logger.fdebug("Year: %s" % ComicYear)
        logger.fdebug("IssueDate: %s" % IssueDate)
        oneoff = True
    if SARC:
        logger.fdebug("Story-ARC Search parameters:")
        logger.fdebug("Story-ARC: %s" % SARC)
        logger.fdebug("IssueArcID: %s" % IssueArcID)

    from comicarr.app.manga.ledger import is_volume_target

    manga_volume_terms = {}
    # Generated chapter queries ("<series> c002", "<series> chapter 002")
    # already carry their number, so each is searched once as-is.
    manga_chapter_terms = {}
    manga_volume_target = content_type == "manga" and is_volume_target(chapter_number, volume_number)
    if content_type == "manga":
        logger.fdebug("[SEARCH-MANGA] Manga content detected for %s" % ComicName)
        # A VOLUME target deliberately does not go through AlternateSearch.
        # gen_altnames() splits that string on `!` and `#`, which shreds a term
        # like "Gantz! v01", and whatever survived would be ordered AFTER the
        # bare series name -- whose pass appends the issue number, so a
        # same-numbered CHAPTER release ("One-Punch Man 030") wins on the first
        # hit and the v30 pass never runs. Volume terms are built from the
        # finished name list instead, below.
        if not manga_volume_target:
            manga_terms = _build_manga_search_terms(ComicName, chapter_number, volume_number)
            if manga_terms:
                manga_chapter_terms = dict.fromkeys(manga_terms, ComicName)
                logger.fdebug("[SEARCH-MANGA] Generated %d search variations: %s" % (len(manga_terms), manga_terms))

    provider_list = provider_order(initial_run=True, comic_id=ComicID)
    if content_type == "manga":
        filesafe = None  # manga_query() writes these titles plainly.
        provider_list = _providers_without_ddl(provider_list)
    findit = {}
    findit["status"] = False

    if provider_list["totalproviders"] == 0 and _ONLY_PROVIDER.get() is not None:
        logger.fdebug("[SEARCH] %s cannot be asked for %s right now." % (_ONLY_PROVIDER.get(), ComicName))
        return findit, None
    if provider_list["totalproviders"] == 0 and provider_list.get("blocked"):
        logger.info("[SEARCH] %s: %s" % (ComicName, PROVIDERS_BLOCKED_REASON))
        findit["providers_blocked"] = True
        return findit, None
    if provider_list["totalproviders"] == 0 and _SKIPS_FEEDS.get():
        logger.fdebug("[SEARCH] Every provider that can be asked for %s has a feed." % ComicName)
        return findit, None
    if provider_list["totalproviders"] == 0 and provider_list.get("series_override"):
        logger.warning(
            "[SEARCH] The provider override for %s excludes every enabled search provider. Aborting search." % ComicName
        )
        nzbprov = None
        return findit, nzbprov
    if provider_list["totalproviders"] == 0:
        logger.error(
            "[WARNING] You have %s search providers enabled. I need at least ONE"
            " provider to work. Aborting search." % provider_list["totalproviders"]
        )
        nzbprov = None
        return findit, nzbprov

    logger.fdebug("search provider order is %s" % provider_list["prov_order"])

    IssDateFix = "no"
    if StoreDate not in (None, "0000-00-00"):
        StDt = str(StoreDate)[5:7]
        if any(
            [
                StDt == "10",
                StDt == "12",
                StDt == "11",
                StDt == "01",
                StDt == "02",
                StDt == "03",
            ]
        ):
            IssDateFix = StDt
    else:
        IssDt = str(IssueDate)[5:7]
        if any([IssDt == "12", IssDt == "11", IssDt == "01", IssDt == "02", IssDt == "03"]):
            IssDateFix = IssDt

    srchloop = 1

    interactive = evaluator.review

    if rsschecker:
        if runtime.current().config.ENABLE_RSS:
            searchcnt = 1
        else:
            searchcnt = 1
    elif interactive:
        searchcnt = 2
        srchloop = 2
    else:
        if runtime.current().config.ENABLE_RSS:
            searchcnt = 2
        else:
            searchcnt = 2
            srchloop = 2

    if unfiltered_pass_active():
        searchcnt = 2
        srchloop = 2

    findcomiciss, c_number = get_findcomiciss(IssueNumber)

    providers_tried = []
    provider_answered = provider_failed = False
    rate_limited = False
    download_limited = False
    search_modes_used = []
    names_tried = []

    evaluator.old_posts_wait = functools.cache(next_release.only_usenet_failures)

    while srchloop <= searchcnt:
        """searchmodes:
        rss - will run through the built-cached db of entries
        api - will run through the providers via api (or non-api in the case of
              Experimental) the trick is if the search is done during an rss compare,
              it needs to exit when done. Ootherwise, the order of operations is rss
              feed check first, followed by api on non-results.
        """

        if srchloop == 1:
            searchmode = "rss"
        elif srchloop == 2:
            searchmode = "api"

        if "0-Day" in ComicName:
            cmloopit = 1
        else:
            cmloopit = None
            if any([booktype == "One-Shot", "annual" in ComicName.lower()]):
                cmloopit = 4
                if "annual" in ComicName.lower():
                    if IssueNumber is not None:
                        if configured.issuedigits(IssueNumber) != 1000:
                            cmloopit = None
            if cmloopit is None:
                if len(c_number) == 1:
                    cmloopit = 3
                elif len(c_number) == 2:
                    cmloopit = 2
                else:
                    cmloopit = 1
        logger.fdebug("cmloopit: %s" % cmloopit)
        chktpb = 0
        from comicarr.app.manga.acquisition import booktype_bypasses_format_gates

        if any([booktype == "TPB", booktype == "HC", booktype == "GN"]) and not booktype_bypasses_format_gates(
            booktype
        ):
            chktpb = 1

        pack_title_pass = all(
            [
                _allow_packs_enabled(allow_packs),
                runtime.current().config.ENABLE_TORRENT_SEARCH,
                chktpb == 0,
                IssueNumber is not None,
                searchmode != "rss",
            ]
        )

        if unfiltered_pass_active():
            cmloopit = 0
            pack_title_pass = True

        if findit["status"] is True:
            logger.fdebug("Found result on first run, exiting search module now.")
            break

        logger.fdebug("Initiating Search via : %s" % searchmode)

        if len(provider_list["prov_order"]) == 1:
            tmp_prov_count = 1
        else:
            tmp_prov_count = len(provider_list["prov_order"])

        checked_once = []
        prov_count = 0

        if searchmode not in search_modes_used:
            search_modes_used.append(searchmode)
        if searchmode == "rss":
            # Stored entries are looked up by the name of the series, whatever is asked here.
            altnames = gen_altnames(ComicName, AlternateSearch, None, smode)
        elif unfiltered_pass_active():
            altnames = [
                {
                    "ComicName": ComicName,
                    "unaltered_ComicName": ComicName,
                }
            ]
        else:
            altnames = gen_altnames(ComicName, AlternateSearch, filesafe, smode)
            if content_type != "manga" and smode != "want_ann":
                altnames += _without_accents(ComicName, altnames)
        if manga_volume_target and unfiltered_pass_active():
            # The query stays the bare title; its results are matched as volumes.
            names = [ComicName, *(x["ComicName"] for x in gen_altnames(ComicName, AlternateSearch, filesafe, smode))]
            manga_volume_terms = {name: name for name in names}
        elif manga_volume_target:
            altnames, manga_volume_terms = manga_volume_altnames(altnames, volume_number)
        elif manga_chapter_terms and not unfiltered_pass_active():
            altnames = manga_chapter_altnames(altnames, ComicName, manga_chapter_terms)

        while tmp_prov_count > prov_count:
            logger.fdebug("tmp_prov_count: %s / prov_count: %s" % (tmp_prov_count, prov_count))
            tmp_cmloopit = cmloopit
            progress_provider = provider_list["prov_order"][prov_count]
            while tmp_cmloopit >= (0 if pack_title_pass else 1):
                if tmp_cmloopit == 4:
                    tmp_IssueNumber = None
                else:
                    tmp_IssueNumber = IssueNumber

                prov_order = provider_list["prov_order"]
                logger.fdebug("checked_once: %s" % (checked_once,))
                if checked_once:
                    if prov_order[prov_count] in checked_once:
                        break
                provider_blocked = search_service.block_provider_check(prov_order[prov_count])
                if provider_blocked:
                    logger.warn("provider blocked. Ignoring search on this provider.")
                    break
                send_prov_count = tmp_prov_count - prov_count
                newznab_host = None
                torznab_host = None
                logger.fdebug("prov_order[prov_count]: %s" % (prov_order[prov_count],))

                searchprov = last_run_check(check=True)

                if prov_order[prov_count] == "DDL(GetComics)":
                    if "DDL(GetComics)" not in searchprov.keys():
                        searchprov["DDL(GetComics)"] = {
                            "id": 200,
                            "type": "DDL",
                            "lastrun": 0,
                            "active": True,
                            "hits": 0,
                        }
                    else:
                        searchprov["DDL(GetComics)"]["active"] = True
                elif prov_order[prov_count] == "DDL(External)":
                    if "DDL(External)" not in searchprov.keys():
                        searchprov["DDL(External)"] = {
                            "id": 201,
                            "type": "DDL(External)",
                            "lastrun": 0,
                            "active": True,
                            "hits": 0,
                        }
                    else:
                        searchprov["DDL(External)"]["active"] = True
                elif "torznab" in prov_order[prov_count]:
                    fnd = False
                    for nninfo in provider_list["torznab_info"]:
                        torznab_host = nninfo["info"]
                        if torznab_host is None:
                            logger.fdebug("there was an error - torznab information was blank and it should not be.")
                            break
                        if all(
                            [
                                nninfo["provider"] == prov_order[prov_count],
                                torznab_host[0] not in searchprov.keys(),
                            ]
                        ):
                            searchprov[torznab_host[0]] = {
                                "id": _provider_id(torznab_host),
                                "type": "torznab",
                                "lastrun": 0,
                                "active": True,
                                "hits": 0,
                            }
                            fnd = True
                        elif all(
                            [
                                nninfo["provider"] == prov_order[prov_count],
                                torznab_host[0] in searchprov.keys(),
                            ]
                        ):
                            # A row stored before each provider had its own id can hold the other kind.
                            searchprov[torznab_host[0]].update(active=True, type="torznab")
                            fnd = True
                        if fnd is True:
                            break
                elif "newznab" in prov_order[prov_count]:
                    fnd = False
                    for nninfo in provider_list["newznab_info"]:
                        newznab_host = nninfo["info"]
                        if newznab_host is None:
                            logger.fdebug("there was an error - newznab information was blank and it should not be.")
                            break
                        if all(
                            [
                                nninfo["provider"] == prov_order[prov_count],
                                newznab_host[0] not in searchprov.keys(),
                            ]
                        ):
                            searchprov[newznab_host[0]] = {
                                "id": _provider_id(newznab_host),
                                "type": "newznab",
                                "lastrun": 0,
                                "active": True,
                                "hits": 0,
                            }
                            fnd = True
                        elif all(
                            [
                                nninfo["provider"] == prov_order[prov_count],
                                newznab_host[0] in searchprov.keys(),
                            ]
                        ):
                            # A row stored before each provider had its own id can hold the other kind.
                            searchprov[newznab_host[0]].update(active=True, type="newznab")
                            fnd = True
                        if fnd is True:
                            break
                else:
                    logger.fdebug("why here? resetting searchprov - last run here..")
                    newznab_host = None
                    torznab_host = None
                    if prov_order[prov_count].lower() not in searchprov.keys():
                        searchprov[prov_order[prov_count].lower()] = {
                            "id": runtime.current().provider_start_id + 1,
                            "type": prov_order[prov_count].lower(),
                            "lastrun": 0,
                            "active": True,
                            "hits": 0,
                        }
                    else:
                        searchprov[prov_order[prov_count].lower()]["active"] = True

                current_prov = get_current_prov(searchprov)
                logger.fdebug("current_prov: %s" % (current_prov))

                if "".join(current_prov.keys()) in checked_once:
                    break

                logger.fdebug("tmp_cmloopit: %s [Issue #:%s]" % (tmp_cmloopit, tmp_IssueNumber))

                scarios = {
                    "tmp_IssueNumber": tmp_IssueNumber,
                    "ComicYear": ComicYear,
                    "SeriesYear": SeriesYear,
                    "Publisher": Publisher,
                    "IssueDate": IssueDate,
                    "StoreDate": StoreDate,
                    "current_prov": current_prov,
                    "send_prov_count": send_prov_count,
                    "IssDateFix": IssDateFix,
                    "IssueID": IssueID,
                    "UseFuzzy": UseFuzzy,
                    "newznab_host": newznab_host,
                    "ComicVersion": ComicVersion,
                    "SARC": SARC,
                    "IssueArcID": IssueArcID,
                    "ComicID": ComicID,
                    "issuetitle": issuetitle,
                    "oneoff": oneoff,
                    "cmloopit": tmp_cmloopit,
                    "manual": manual,
                    "torznab_host": torznab_host,
                    "digitaldate": digitaldate,
                    "booktype": booktype,
                    "chktpb": chktpb,
                    "ignore_booktype": ignore_booktype,
                    "smode": smode,
                    "allow_packs": allow_packs,
                    "manga_volume_terms": manga_volume_terms,
                    "manga_chapter_terms": manga_chapter_terms,
                    "evaluator": evaluator,
                    "findit": findit,
                }

                scarios["RSS"] = "yes" if searchmode == "rss" else "no"
                logger.fdebug("%s searchmode enabled for %s" % (searchmode.upper(), ComicName))
                evaluator.only_usenet_left = searchmode == "api" and all(
                    name.startswith("newznab") for name in prov_order[prov_count:]
                )
                prov_label = "".join(current_prov.keys()) if current_prov else None
                if prov_label and prov_label not in providers_tried:
                    providers_tried.append(prov_label)
                for xx in altnames:
                    if tmp_cmloopit != cmloopit and _numbered_manga_term(
                        xx["ComicName"], manga_volume_terms, manga_chapter_terms
                    ):
                        # A volume or chapter query is the same on every
                        # padding pass; it already ran on this provider's first.
                        continue
                    if xx.get("plain_spelling") and (
                        tmp_cmloopit != (1 if chktpb else cmloopit) or "DDL" in str(prov_label)
                    ):
                        # Asked once for each indexer: with the "001" of an issue, without a number
                        # for a collected edition. GetComics writes titles in full.
                        continue
                    of_title = {**manga_volume_terms, **manga_chapter_terms}.get(xx["ComicName"], xx["ComicName"])
                    if content_type == "manga" and _skip_on_usenet(of_title, ComicName, current_prov):
                        logger.fdebug("[SEARCH-MANGA] Not searching usenet for non-Latin title %s" % xx["ComicName"])
                        continue
                    logger.fdebug("comicname searched for: %s" % xx["ComicName"])
                    if all([findit["status"] is False, not provider_blocked]):
                        if xx["ComicName"] not in names_tried:
                            names_tried.append(xx["ComicName"])
                        scarios["ComicName"] = xx["ComicName"]
                        scarios["unaltered_ComicName"] = xx["unaltered_ComicName"]
                        findit = search_the_matrix(scarios)
                        logger.fdebug("findit: %s" % (findit,))
                        download_limited |= findit.pop("download_limited", False)
                        if searchmode == "api":
                            # The rss pass reads stored entries, so it asks no provider.
                            if findit.pop("rate_limited", False):
                                rate_limited = True
                            elif not findit.get("provider_failed"):
                                provider_answered = True
                            else:
                                provider_failed = True
                        if findit["status"] is True:
                            logger.fdebug("findit = found!")
                            break
                        if findit.get("provider_failed") and prov_label != "DDL(GetComics)":
                            # The provider could not be reached or errored. Every
                            # remaining name variant would hit the same wall, so
                            # stop here and report it once.
                            break

                if findit["status"] is True:
                    break
                if findit.get("provider_failed"):
                    findit.pop("provider_failed", None)
                    break

                provider_name = "".join(current_prov.keys())
                if provider_name not in checked_once and provider_name in (
                    "DDL(GetComics)",
                    "DDL(External)",
                    "experimental",
                ):
                    logger.fdebug("check_once check.")
                    checked_once.append(provider_name)

                if current_prov.get("newznab"):
                    current_prov[newznab_host[0].rstrip()] = current_prov.pop("newznab")
                elif current_prov.get("torznab"):
                    current_prov[torznab_host[0].rstrip()] = current_prov.pop("torznab")
                if manual is not True:
                    if tmp_IssueNumber is not None:
                        issuedisplay = tmp_IssueNumber
                    else:
                        if any([booktype == "One-Shot", booktype == "TPB", booktype == "HC", booktype == "GC"]):
                            issuedisplay = None
                        else:
                            issuedisplay = StoreDate[5:]
                            if "annual" in ComicName.lower():
                                if re.findall(r"(?:19|20)\d{2}", ComicName):
                                    issuedisplay = None

                    if issuedisplay is None:
                        logger.fdebug(
                            "Could not find %s (%s) using %s [%s]"
                            % (ComicName, SeriesYear, list(current_prov.keys())[0], searchmode)
                        )
                    else:
                        logger.fdebug(
                            "Could not find Issue %s of %s (%s) using %s [%s]"
                            % (
                                issuedisplay,
                                ComicName,
                                SeriesYear,
                                list(current_prov.keys())[0],
                                searchmode,
                            )
                        )

                if interactive and chktpb == 1 and 1 < tmp_cmloopit < 4:
                    # A collected edition is usually named without a number, which the last pass asks for (#1900).
                    tmp_cmloopit = 1
                elif interactive:
                    tmp_cmloopit = 0 if (pack_title_pass and tmp_cmloopit > 0) else -1
                else:
                    tmp_cmloopit -= 1

            progress.report_provider_complete(progress_provider)
            prov_count += 1
            logger.fdebug("attempting to set %s to not being the active provider." % (list(current_prov.keys())[0]))
            asked = "".join(current_prov.keys())
            # After a find, findit still names the provider that had it, not the ones left over.
            if findit["lastrun"] != 0 and findit.get("provider", asked) == asked:
                logger.fdebug("setting last run to: %s" % (findit["lastrun"]))
                last_run_check(
                    write={
                        "".join(current_prov.keys()): {
                            "active": False,
                            "lastrun": findit["lastrun"],
                            "type": current_prov[list(current_prov.keys())[0]]["type"],
                            "hits": current_prov[list(current_prov.keys())[0]]["hits"],
                            "id": current_prov[list(current_prov.keys())[0]]["id"],
                        }
                    }
                )
            current_prov[list(current_prov.keys())[0]]["active"] = False
            logger.fdebug("setting took. Current provider is: %s" % (current_prov,))

        srchloop += 1

    if manual is True:
        logger.info("[SEARCH] I have matched %s files" % len(evaluator.matches))
        return evaluator.matches, "None"

    unshared_from = None
    if findit["status"] is False:
        # They come last instead of never: the number of seeders may be old, and many Usenet servers keep old posts.
        for matches, info in evaluator.take_unshared():
            if evaluator.may_be_too_old(matches, info) and next_release.only_usenet_failures():
                # The server may not reach back this far. The issue stays Wanted.
                logger.info(
                    "[%s] A post that may be old waits: the last Usenet downloads all failed." % info["nzbprov"]
                )
                continue
            logger.info("[%s] Nothing else found. Trying a release that comes last." % info["nzbprov"])
            verification(matches, info)
            if info["foundc"]["status"] is True:
                findit, unshared_from = info["foundc"], info["nzbprov"]
                break
            download_limited |= info["foundc"].get("download_limited", False)

    if findit["status"] is True:
        if runtime.current().config.SNATCHED_HAVETOTAL and any([oneoff is False, IssueID is not None]):
            logger.fdebug("Adding this to the HAVE total for the series.")
            series_service.incr_snatched(ComicID)
        found_prov = unshared_from or list(current_prov.keys())[0]
        if manualsearch is None:
            logger.info(
                _issue_search_summary(
                    ComicName,
                    IssueNumber,
                    SeriesYear,
                    providers_tried,
                    search_modes_used,
                    names_tried,
                    found_via=found_prov,
                )
            )
        return findit, found_prov
    else:
        if provider_failed and not provider_answered:
            findit["reason"] = NO_ANSWER_REASON
        if download_limited:
            findit["download_limited"] = True
        logger.fdebug("findit: %s" % findit)
        not_searched = rate_limited and not provider_answered
        if not_searched:
            findit["rate_limited"] = True
        if manualsearch is None:
            logger.info(
                _issue_search_summary(
                    ComicName,
                    IssueNumber,
                    SeriesYear,
                    providers_tried,
                    search_modes_used,
                    names_tried,
                    rate_limited=not_searched,
                )
            )
        else:
            logger.fdebug("Could not find issue doing a manual search via : %s" % searchmode)
        if not _ai_expanded and ComicID is not None and not not_searched:
            try:
                from comicarr.app.ai.search_expansion import (
                    expand_search_queries,
                    persist_successful_expansion,
                )

                ai_alternates = expand_search_queries(
                    comic_id=ComicID,
                    series_name=ComicName,
                    publisher=Publisher,
                    year=SeriesYear,
                )
                if ai_alternates:
                    logger.fdebug(
                        "[AI-SEARCH] Retrying search with %d AI-generated alternates for %s"
                        % (len(ai_alternates), ComicName)
                    )
                    ai_alt_str = "##".join(ai_alternates)
                    if AlternateSearch and AlternateSearch != "None":
                        expanded_alt = AlternateSearch + "##" + ai_alt_str
                    else:
                        expanded_alt = ai_alt_str

                    ai_findit, ai_prov = search_init(
                        ComicName,
                        IssueNumber,
                        ComicYear,
                        SeriesYear,
                        Publisher,
                        IssueDate,
                        StoreDate,
                        IssueID,
                        AlternateSearch=expanded_alt,
                        UseFuzzy=UseFuzzy,
                        ComicVersion=ComicVersion,
                        SARC=SARC,
                        IssueArcID=IssueArcID,
                        smode=smode,
                        rsschecker=rsschecker,
                        ComicID=ComicID,
                        manualsearch=manualsearch,
                        filesafe=filesafe,
                        allow_packs=allow_packs,
                        oneoff=oneoff,
                        manual=manual,
                        digitaldate=digitaldate,
                        booktype=booktype,
                        ignore_booktype=ignore_booktype,
                        _ai_expanded=True,
                        content_type=content_type,
                        chapter_number=chapter_number,
                        volume_number=volume_number,
                    )
                    if ai_findit.get("status") is True:
                        for alt in ai_alternates:
                            persist_successful_expansion(ComicID, alt)
                            break
                        return ai_findit, ai_prov
            except Exception as e:
                logger.error("[AI-SEARCH] Expansion fallback error: %s" % e)

    return findit, "None"


def _providers_without_ddl(provider_list):
    """Copy a provider_order() result with comic DDL indexers removed."""
    filtered = dict(provider_list)
    filtered["prov_order"] = [name for name in provider_list.get("prov_order", []) if not str(name).startswith("DDL(")]
    filtered["blocked"] = [name for name in provider_list.get("blocked", []) if not str(name).startswith("DDL(")]
    filtered["totalproviders"] = len(filtered["prov_order"])
    return filtered


def provider_order(initial_run=False, comic_id=None):
    from comicarr.app.search.providers import (
        effective_provider_plan,
        has_feed,
        parse_provider_override,
        runtime_provider_entry,
    )
    from comicarr.app.series.queries import get_comic_provider_override

    override = parse_provider_override(get_comic_provider_override(comic_id))
    plan = effective_provider_plan(
        runtime.current().config, is_blocked=search_service.block_provider_check, override=override
    )
    only = _ONLY_PROVIDER.get()
    if only is not None:
        plan = [candidate for candidate in plan if candidate.name == only]
    if _SKIPS_FEEDS.get():
        plan = [candidate for candidate in plan if not has_feed(candidate)]
    tor_candidates = [
        candidate for candidate in plan if candidate.kind in {"torznab", "torrent"} and not candidate.blocked
    ]
    nzb_candidates = [candidate for candidate in plan if candidate.kind == "newznab" and not candidate.blocked]
    ddl_candidates = [candidate for candidate in plan if candidate.kind == "ddl" and not candidate.blocked]

    torp = sum(1 for candidate in tor_candidates if candidate.kind == "torrent")
    torznabs = sum(1 for candidate in tor_candidates if candidate.kind == "torznab")
    newznabs = sum(1 for candidate in nzb_candidates if candidate.kind == "newznab")
    ddls = len(ddl_candidates)

    if initial_run:
        logger.fdebug("nzbprovider(s): %s" % [candidate.execution_name for candidate in nzb_candidates])
    torproviders = torp + torznabs
    if initial_run:
        logger.fdebug("There are %s torrent providers you have selected." % torproviders)
    providercount = int(newznabs)
    if initial_run:
        logger.fdebug("There are : %s nzb providers you have selected" % providercount)
        if providercount > 0:
            logger.fdebug("Usenet Retention : %s days" % runtime.current().config.USENET_RETENTION)

    if ddls > 0 and initial_run:
        logger.fdebug("there are %s Direct Download providers that are currently enabled." % ddls)

    totalproviders = providercount + torproviders + ddls

    active_plan = [candidate for candidate in plan if not candidate.blocked]
    prov_order = [candidate.execution_name for candidate in active_plan]
    torznab_info = [
        {"provider": candidate.execution_name, "info": runtime_provider_entry(candidate)}
        for candidate in active_plan
        if candidate.kind == "torznab"
    ]
    newznab_info = [
        {"provider": candidate.execution_name, "info": runtime_provider_entry(candidate)}
        for candidate in active_plan
        if candidate.kind == "newznab"
    ]

    return {
        "prov_order": prov_order,
        "torznab_info": torznab_info,
        "newznab_info": newznab_info,
        "totalproviders": totalproviders,
        "blocked": [candidate.execution_name for candidate in plan if candidate.blocked],
        "series_override": override is not None,
    }


def NZB_SEARCH(
    ComicName,
    IssueNumber,
    ComicYear,
    SeriesYear,
    Publisher,
    IssueDate,
    StoreDate,
    nzbprov,
    prov_count,
    IssDateFix,
    IssueID,
    UseFuzzy,
    newznab_host=None,
    ComicVersion=None,
    SARC=None,
    IssueArcID=None,
    RSS=None,
    ComicID=None,
    issuetitle=None,
    unaltered_ComicName=None,
    allow_packs=None,
    oneoff=False,
    cmloopit=None,
    manual=False,
    torznab_host=None,
    digitaldate=None,
    booktype=None,
    chktpb=0,
    ignore_booktype=False,
    smode=None,
    manga_volume_terms=None,
    manga_chapter_terms=None,
    evaluator=None,
):
    evaluator = evaluator or EvaluationSession()

    if _allow_packs_enabled(allow_packs) and runtime.current().config.ENABLE_TORRENT_SEARCH:
        allow_packs = True
    else:
        allow_packs = False
    newznab_local = False
    untouched_name = None
    provider_stat = nzbprov
    if type(nzbprov) != str:
        nzbprov = list(nzbprov.keys())[0]
        provider_stat = provider_stat.get(list(provider_stat.keys())[0])
    if nzbprov == "experimental":
        apikey = "none"
        verify = False
    elif provider_stat["type"] == "torznab":
        name_torznab = torznab_host[0].rstrip()
        host_torznab = torznab_host[1].rstrip()
        verify = bool(int(torznab_host[2]))
        apikey = torznab_host[3].rstrip()
        category_torznab = torznab_host[4]
        if any([category_torznab is None, category_torznab == "None"]):
            category_torznab = "8020"
        if "#" in category_torznab:
            category_torznab = category_torznab.replace("#", ",")
        logger.fdebug("Using Torznab host of : %s" % name_torznab)
    elif provider_stat["type"] == "newznab":
        name_newznab = newznab_host[0].rstrip()
        host_newznab = newznab_host[1].rstrip()
        untouched_name = name_newznab
        if name_newznab[-7:] == "[local]":
            name_newznab = name_newznab[:-7].strip()
            newznab_local = True
        elif name_newznab[-10:] == "[nzbhydra]":
            name_newznab = name_newznab[:-10].strip()
            newznab_local = False
        apikey = newznab_host[3].rstrip()
        verify = bool(int(newznab_host[2]))
        if "#" in newznab_host[4].rstrip():
            category_newznab = split_newznab_category_field(newznab_host[4])[1]
            logger.fdebug("Non-default Newznab category set to : %s" % category_newznab)
        else:
            category_newznab = "7030"
        logger.fdebug("Using Newznab host of : %s" % name_newznab)

    if RSS == "yes":
        if provider_stat["type"] == "newznab":
            tmpprov = "%s (%s) [RSS]" % (name_newznab, provider_stat["type"])
        elif provider_stat["type"] == "torznab":
            tmpprov = "%s (%s) [RSS]" % (name_torznab, provider_stat["type"])
        else:
            tmpprov = "%s [RSS]" % nzbprov
    else:
        if provider_stat["type"] == "newznab":
            tmpprov = "%s (%s)" % (name_newznab, provider_stat["type"])
        elif provider_stat["type"] == "torznab":
            tmpprov = "%s (%s)" % (name_torznab, provider_stat["type"])
        else:
            tmpprov = nzbprov
    if cmloopit == 4:
        issuedisplay = None
        logger.fdebug("Shhh be very quiet...I'm looking for %s (%s) using %s." % (ComicName, ComicYear, tmpprov))
    elif IssueNumber is not None:
        issuedisplay = IssueNumber
    else:
        issuedisplay = StoreDate[5:]

    if "0-Day Comics Pack" in ComicName:
        logger.fdebug("Shhh be very quiet...I'm looking for %s using %s." % (ComicName, tmpprov))
    elif cmloopit != 4:
        logger.fdebug(
            "Shhh be very quiet...I'm looking for %s issue: %s (%s) using %s."
            % (ComicName, issuedisplay, ComicYear, tmpprov)
        )

    comyear = str(ComicYear)
    findcomic = ComicName

    asked = manga_query(findcomic) if manga_volume_terms or manga_chapter_terms else findcomic
    cm1 = re.sub(r"[\/\-]", " ", asked)
    cm = re.sub("\\band\\b", "", cm1.lower())

    cm = re.sub("\\bthe\\b", "", cm.lower())

    # '#' joins the strip list because it is not merely awkward in a query, it
    # TERMINATES the URL: everything after it is the fragment, so the apikey and
    # every later parameter appended below never reach the provider.
    # The rest is what a release name may leave out. It becomes a space, so "MI:13"
    # and "B&W" stay the two words that an indexer reads in them.
    cm = re.sub(r'[&:?,#!"]', " ", str(cm)).rstrip()
    cm = re.sub(r"\s+", " ", cm)
    cm = re.sub(" ", "%20", str(cm))
    cm = re.sub("'", "%27", str(cm))

    if IssueNumber is not None:
        intIss = configured.issuedigits(IssueNumber)
        iss = IssueNumber
        if "\xbd" in IssueNumber:
            findcomiciss = "0.5"
        elif "\xbc" in IssueNumber:
            findcomiciss = "0.25"
        elif "\xbe" in IssueNumber:
            findcomiciss = "0.75"
        elif "\u221e" in IssueNumber:
            findcomiciss = "infinity"
        else:
            findcomiciss = iss

        isssearch = str(findcomiciss)
    else:
        intIss = None
        isssearch = None
        findcomiciss = None

    comsearch = cm
    findcount = 1
    # The query with a year, asked once after an answer that did not list everything.
    cut_search = None

    findloop = 0
    foundc = {}
    foundc["status"] = False
    foundc["provider"] = nzbprov
    foundc["lastrun"] = provider_stat["lastrun"]

    indexer_key = None
    if RSS != "yes" and isinstance(provider_stat, dict):
        if provider_stat["type"] == "torznab":
            indexer_key = ("torznab", host_torznab.rstrip("/"))
        elif provider_stat["type"] == "newznab":
            indexer_key = ("newznab", host_newznab.rstrip("/"))
        if indexer_key is not None and _indexer_cooling_down(indexer_key, tmpprov):
            foundc["rate_limited"] = True
            return foundc
        if indexer_key is not None and _FOR_OLDER_ISSUE.get() and left_to_new_issues(indexer_key):
            logger.fdebug("[NZB-SEARCH] Leaving %s to new issues: it reached its request limit lately" % tmpprov)
            foundc["rate_limited"] = True
            return foundc
        if indexer_key is not None:
            remembered = search_failures.unreachable(indexer_key[1])
            if remembered is not None:
                code, message = remembered
                logger.fdebug("[NZB-SEARCH] Skipping %s: its host failed moments ago (%s)" % (tmpprov, message))
                progress.report_provider_failure(nzbprov, code, message)
                foundc["provider_failed"] = True
                return foundc

    # Set only when this pass is searching a manga volume term. Carries the
    # real series name, because the term itself ("<series> v01") is a query
    # rather than a name and would fail every series comparison.
    manga_match_name = (manga_volume_terms or {}).get(ComicName)

    is_info = {
        # A chapter query ("<series> c023") is judged like a query for the plain name.
        # The plain spelling of a title is only a query too.
        "ComicName": (manga_chapter_terms or {}).get(ComicName, unaltered_ComicName or ComicName),
        "plain_spelling": bool(unaltered_ComicName) and unaltered_ComicName != ComicName,
        "manga_match_name": manga_match_name,
        "manga_chapter_target": bool(manga_chapter_terms),
        "manga_names": tuple((manga_volume_terms or {}).values()),
        "Publisher": Publisher,
        "nzbprov": nzbprov,
        "RSS": RSS,
        "UseFuzzy": UseFuzzy,
        "StoreDate": StoreDate,
        "IssueDate": IssueDate,
        "digitaldate": digitaldate,
        "booktype": booktype,
        "ignore_booktype": ignore_booktype,
        "SeriesYear": SeriesYear,
        "ComicVersion": ComicVersion,
        "IssDateFix": IssDateFix,
        "ComicYear": ComicYear,
        "IssueID": IssueID,
        "ComicID": ComicID,
        "IssueNumber": IssueNumber,
        "manual": manual,
        "newznab_host": newznab_host,
        "torznab_host": torznab_host,
        "oneoff": oneoff,
        "tmpprov": tmpprov,
        "SARC": SARC,
        "IssueArcID": IssueArcID,
        "cmloopit": cmloopit,
        "findcomiciss": findcomiciss,
        "intIss": intIss,
        "chktpb": chktpb,
        "smode": smode,
        "provider_stat": provider_stat,
        "allow_packs": allow_packs,
        "foundc": foundc,
    }

    while findloop < findcount:
        logger.fdebug("findloop: %s / findcount: %s" % (findloop, findcount))
        comsrc = comsearch
        # Every branch below should set this; a provider no branch handles
        # (the retired "experimental" one did) must end as "no results"
        # instead of raising UnboundLocalError and aborting the issue search.
        verified_matches = "no results"
        if "DDL" in nzbprov or nzbprov == "experimental":
            findloop = 99

        if cut_search is not None:
            comsearch = cut_search
        elif IssueNumber is not None and ComicName in (manga_volume_terms or ()):
            # Manga VOLUME target. comsrc is already the volume search name
            # ("<series> v01"), and volume releases are published without an
            # issue number -- "One-Punch Man v01 (2014) (Digital)" -- so
            # appending one gives "<series> v01 001" and matches nothing.
            # Search the volume name as-is, the way the TPB pass does.
            comsearch = comsrc
            mod_isssearch = ""
        elif IssueNumber is not None and ComicName in (manga_chapter_terms or ()):
            # Manga CHAPTER target. comsrc is already "<series> c002" or
            # "<series> chapter 002"; padding passes would append the number
            # again ("<series> c002 02"), which matches nothing.
            comsearch = comsrc
            mod_isssearch = str(isssearch)
        elif IssueNumber is not None:
            if cmloopit == 3:
                comsearch = comsrc + "%2000" + str(isssearch)
                issdig = "00"
            elif cmloopit == 2:
                comsearch = comsrc + "%200" + str(isssearch)
                issdig = "0"
            elif cmloopit == 1:
                comsearch = comsrc + "%20" + str(isssearch)
                issdig = ""
                if chktpb == 1:
                    comsearch = comsrc
            elif cmloopit == 0:
                if not _bare_pack_pass_allowed(provider_stat):
                    is_info["foundc"]["status"] = False
                    break
                comsearch = comsrc
                issdig = ""
            else:
                is_info["foundc"]["status"] = False
                break
            mod_isssearch = str(issdig) + str(isssearch)
        else:
            if cmloopit == 4:
                if any([booktype == "TPB", booktype == "HC", booktype == "GN"]):
                    comsearch = comsrc + "%20v" + str(isssearch)
                mod_isssearch = ""
            else:
                comsearch = StoreDate
                mod_isssearch = StoreDate

        if "DDL" in nzbprov and RSS == "no":
            logger.fdebug("Sending request to %s site for : %s %s" % (nzbprov, findcomic, isssearch))
            if nzbprov == "DDL(GetComics)":
                fline = {"comicname": findcomic, "issue": isssearch, "year": comyear}
                b = getcomics.GC(query=fline, provider_stat=provider_stat)
                verified_matches = b.search(is_info=is_info, evaluator=evaluator)
                code, reason = b.failure or (None, None)
                note_getcomics_answer(reason)
                if reason:
                    foundc["provider_failed"] = True
                    progress.report_provider_failure(nzbprov, code, reason)
            elif nzbprov == "DDL(External)":
                b = exs.MegaNZ(query="%s" % ComicName, provider_stat=provider_stat)
                verified_matches = b.ddl_search(is_info=is_info)

        elif RSS == "yes" and "DDL(External)" not in nzbprov:
            if "DDL(GetComics)" in nzbprov:
                logger.fdebug("Sending request to [%s] RSS for %s : %s" % (nzbprov, ComicName, mod_isssearch))
                bb = rsscheck.ddl_dbsearch(ComicName, mod_isssearch, ComicID, nzbprov, oneoff)
                if all([bb != "no results", bb is not None]):
                    entries = []
                    for bdb in bb["entries"]:
                        ddl_checkpack = rsscheck.ddlrss_pack_detect(bdb["title"], bdb["link"])
                        # A pack keeps its full title; the rest of what was read describes it.
                        entries.append(
                            bdb if ddl_checkpack is None else {**bdb, **ddl_checkpack, "title": bdb["title"]}
                        )
                    bb["entries"] = entries
            else:
                logger.fdebug("Sending request to RSS for %s : %s (%s)" % (findcomic, mod_isssearch, ComicYear))
                if untouched_name is not None:
                    nzbprov_fix = untouched_name
                elif nzbprov == "newznab":
                    nzbprov_fix = name_newznab
                elif nzbprov == "torznab":
                    nzbprov_fix = name_torznab
                else:
                    nzbprov_fix = nzbprov
                bb = rsscheck.nzbdbsearch(
                    findcomic,
                    mod_isssearch,
                    ComicID,
                    nzbprov_fix,
                    ComicYear,
                    ComicVersion,
                    oneoff,
                )
            logger.fdebug("bb: %s" % (bb,))
            rss_query = "%s %s" % (ComicName if "DDL(GetComics)" in nzbprov else findcomic, mod_isssearch)
            if any([bb is None, bb == "no results"]):
                search_diagnostics.log_query(is_info, "rss", rss_query, 0)
                verified_matches = "no results"
            else:
                search_diagnostics.log_query(is_info, "rss", rss_query, len(bb["entries"]))
                if len(bb["entries"]) > 0:
                    verified_matches = evaluator.evaluate(bb["entries"], is_info).selected
                    if not (manual or evaluator.review):
                        verified_matches = evaluator.without_unshared(verified_matches, is_info)
                else:
                    verified_matches = "no results"

        else:
            if nzbprov == "":
                verified_matches = "no results"
            elif nzbprov != "experimental":
                books_added = False
                if provider_stat["type"] == "newznab" and prowlarr.is_search_endpoint(host_newznab):
                    host_newznab_fix = host_newznab.rstrip("/")
                    findurl = prowlarr.search_url(host_newznab_fix, comsearch, category_newznab, prowlarr.USENET)
                elif provider_stat["type"] == "newznab":
                    host_newznab_fix = host_newznab
                    if not host_newznab_fix.endswith("api"):
                        if not host_newznab_fix.endswith("/"):
                            host_newznab_fix += "/"
                        host_newznab_fix = urljoin(host_newznab_fix, "api")
                    findurl = "%s?t=search&q=%s&o=xml&cat=%s" % (
                        host_newznab_fix,
                        comsearch,
                        category_newznab,
                    )
                elif provider_stat["type"] == "torznab":
                    if host_torznab[len(host_torznab) - 1 : len(host_torznab)] == "/":
                        torznab_fix = host_torznab[:-1]
                    else:
                        torznab_fix = host_torznab
                    if prowlarr.is_search_endpoint(torznab_fix):
                        # Not for a title without a number: books could crowd the comics out of the answer.
                        if (manga_volume_terms or manga_chapter_terms) and cmloopit in (1, 2, 3):
                            books_added = category_torznab == prowlarr.DEFAULT_CATEGORIES
                        asked = "%s,%s" % (category_torznab, prowlarr.BOOKS) if books_added else category_torznab
                        findurl = prowlarr.search_url(torznab_fix, comsearch, asked, prowlarr.TORRENT)
                    else:
                        findurl = str(torznab_fix) + "?t=search&q=" + str(comsearch)
                        if category_torznab is not None:
                            findurl += "&cat=" + str(category_torznab)
                else:
                    logger.warn(
                        "You have a blank newznab entry within your configuration."
                        "Remove it, save the config and restart comicarr to fix things."
                        "Skipping this blank provider until fixed."
                    )
                    findurl = None
                    verified_matches = "no results"

                if findurl:
                    findurl = findurl + "&apikey=" + str(apikey)
                    logsearch = core_security.apiremove(str(findurl), "nzb")

                    prowlarr_protocol = None
                    if provider_stat["type"] == "torznab" and prowlarr.is_search_endpoint(host_torznab):
                        prowlarr_protocol = prowlarr.TORRENT
                    elif provider_stat["type"] == "newznab" and prowlarr.is_search_endpoint(host_newznab):
                        prowlarr_protocol = prowlarr.USENET

                    if (
                        runtime.current().config.USENET_RETENTION
                        and provider_stat["type"] != "torznab"
                        and prowlarr_protocol is None
                    ):
                        findurl = findurl + "&maxage=" + str(runtime.current().config.USENET_RETENTION)
                    elif provider_stat["type"] == "newznab" and prowlarr_protocol is None and posts_may_be_old(is_info):
                        # Then the answer also says when a release was posted, not only when it was listed.
                        findurl = findurl + "&extended=1"

                    pause_the_search = check_the_search_delay(manual)

                    localbypass = False
                    if provider_stat["type"] == "newznab":
                        if host_newznab_fix.startswith("http"):
                            hnc = host_newznab_fix.replace("http://", "")
                        elif host_newznab_fix.startswith("https"):
                            hnc = host_newznab_fix.replace("https://", "")
                        else:
                            hnc = host_newznab_fix

                        if (
                            any(
                                [
                                    hnc[:3] == "10.",
                                    hnc[:4] == "172.",
                                    hnc[:4] == "192.",
                                    hnc.startswith("localhost"),
                                    newznab_local is True,
                                ]
                            )
                            and newznab_local is not False
                        ):
                            logger.fdebug("local domain bypass for %s is active." % name_newznab)
                            localbypass = True

                    headers = {"User-Agent": str(runtime.current().user_agent)}
                    payload = None

                    if findurl.startswith("https:") and verify is False:
                        try:
                            from requests.packages.urllib3 import disable_warnings

                            disable_warnings()
                        except Exception as e:
                            logger.warn(
                                "Unable to disable https warnings. Expect some spam ifusing https nzb providers." % e
                            )

                    elif findurl.startswith("http:") and verify is True:
                        verify = False

                    logger.fdebug("[SSL: %s] Search URL: %s" % (verify, logsearch))

                    if localbypass is False:
                        pause_the_search = fast_start.next_pause(indexer_key, pause_the_search, foundc["lastrun"])
                        _honour_search_delay(nzbprov, pause_the_search, foundc["lastrun"], review=evaluator.review)

                    try:
                        r = get_http_session(indexer=True).get(
                            findurl, params=payload, verify=verify, headers=headers, timeout=30
                        )
                        if r.status_code == 429:
                            _cool_down_indexer(indexer_key, tmpprov, r.headers.get("Retry-After"))
                            is_info["foundc"]["rate_limited"] = True
                            break
                        no_indexer = prowlarr_protocol is not None and prowlarr.has_no_indexer(r)
                        if not no_indexer:
                            r.raise_for_status()
                    except requests.exceptions.Timeout as e:
                        logger.warn(
                            "[NZB-SEARCH] Timeout occured fetching data from %s: %s"
                            % (nzbprov, redact_sensitive_text(e, secrets=(apikey,)))
                        )
                        is_info["foundc"]["status"] = False
                        is_info["foundc"]["provider_failed"] = True
                        message = search_failures.describe(e, findurl, timeout=30)
                        progress.report_provider_failure(nzbprov, "timeout", message)
                        break
                    except requests.exceptions.ConnectionError as e:
                        logger.warn(
                            "[NZB-SEARCH] Connection error trying to retrieve data from %s: %s"
                            % (nzbprov, redact_sensitive_text(e, secrets=(apikey,)))
                        )
                        message = search_failures.describe(e, findurl)
                        first = search_failures.mark_unreachable(findurl, "connection_error", message)
                        unreachable = first and search_service.provider_unreachable(e)
                        if unreachable:
                            search_service.disable_provider(
                                tmpprov, "Connection Refused.", at_most=UNREACHABLE_BLOCK_SECONDS
                            )
                        is_info["foundc"]["status"] = False
                        is_info["foundc"]["provider_failed"] = True
                        progress.report_provider_failure(nzbprov, "connection_error", message)
                        break
                    except requests.exceptions.RequestException as e:
                        logger.warn(
                            "[NZB-SEARCH] General Error fetching data from %s: %s"
                            % (nzbprov, redact_sensitive_text(e, secrets=(apikey,)))
                        )
                        if search_service.provider_unreachable(e):
                            search_service.disable_provider(
                                tmpprov, "Connection Refused.", at_most=UNREACHABLE_BLOCK_SECONDS
                            )
                            logger.warn("Aborting search due to Provider unavailability")
                        else:
                            logger.warn(
                                "%s answered with an error - skipping this provider for this search, "
                                "but leaving it enabled." % nzbprov
                            )
                        is_info["foundc"]["status"] = False
                        is_info["foundc"]["provider_failed"] = True
                        progress.report_provider_failure(
                            nzbprov,
                            "request_error",
                            search_failures.describe(e, findurl),
                        )
                        break
                    is_info["foundc"]["lastrun"] = time.time()
                    logger.fdebug(
                        "setting lastrun for %s to %s"
                        % (is_info["foundc"]["provider"], time.ctime(is_info["foundc"]["lastrun"]))
                    )
                    last_run_check(
                        write={
                            str(nzbprov): {
                                "active": provider_stat["active"],
                                "lastrun": is_info["foundc"]["lastrun"],
                                "type": provider_stat["type"],
                                "hits": provider_stat["hits"] + 1,
                                "id": provider_stat["id"],
                            }
                        }
                    )
                    try:
                        if no_indexer:
                            logger.fdebug("[PROWLARR] No %s indexer is available right now." % prowlarr_protocol)
                            data = b"[]"
                        elif str(r.status_code) != "200":
                            logger.warn(
                                "Unable to retrieve search results from %s"
                                "[Status Code returned: %s]" % (tmpprov, r.status_code)
                            )
                            data = False
                        else:
                            data = r.content
                    except Exception as e:
                        logger.warn("[ERROR] %s" % e)
                        data = False

                    if data and prowlarr_protocol is not None:
                        try:
                            prowlarr_entries = prowlarr.entries_from_response(
                                data, prowlarr_protocol, books_added=books_added
                            )
                            if prowlarr_protocol == prowlarr.USENET:
                                # Prowlarr's search takes no maxage, so apply
                                # Usenet retention to its results here.
                                prowlarr_entries = prowlarr.within_retention(
                                    prowlarr_entries, runtime.current().config.USENET_RETENTION
                                )
                            verified_matches = {"entries": prowlarr_entries}
                        except ValueError as e:
                            logger.warn("[PROWLARR] %s" % e)
                            is_info["foundc"]["status"] = False
                            progress.report_provider_failure(nzbprov, "request_error", str(e))
                            verified_matches = "no results"
                    elif data:
                        verified_matches = feedparser.parse(data)
                    else:
                        verified_matches = "no results"

                    try:
                        if verified_matches == "no results":
                            logger.fdebug("No results for search query from %s" % tmpprov)
                            fast_start.failed(indexer_key, tmpprov)
                            break
                        if verified_matches["feed"]["error"]:
                            if _request_limit_reached(verified_matches["feed"]["error"]):
                                _request_limit_answer(indexer_key, tmpprov, r.headers.get("Retry-After"))
                                is_info["foundc"]["rate_limited"] = True
                                verified_matches = "no results"
                                break
                            fast_start.failed(indexer_key, tmpprov)
                            logger.error(
                                "[ERROR CODE: %s] %s"
                                % (
                                    verified_matches["feed"]["error"]["code"],
                                    verified_matches["feed"]["error"]["description"],
                                )
                            )
                            if verified_matches["feed"]["error"]["code"] == "910":
                                logger.warn("DAILY API limit reached. Disabling %s" % tmpprov)
                                search_service.disable_provider(tmpprov, "API Limit reached")
                                indexer_limit_reached(indexer_key)
                                is_info["foundc"]["rate_limited"] = True
                                verified_matches = "no results"
                                is_info["foundc"]["status"] = False
                                progress.report_provider_failure(nzbprov, "rate_limited", "API limit reached.")
                            else:
                                logger.warn("API Error. Check the error message and take action if required.")
                                progress.report_provider_failure(
                                    nzbprov,
                                    "request_error",
                                    redact_sensitive_text(
                                        verified_matches["feed"]["error"]["description"], secrets=(apikey,)
                                    ),
                                )
                                verified_matches = "no results"
                                is_info["foundc"]["status"] = False
                            break
                    except Exception:
                        logger.fdebug("no errors on data retrieval...proceeding")
                        entries = verified_matches["entries"]
                        returned = len(entries)
                        if verified_matches.get("version") == "" and not entries:
                            # A page instead of a feed, such as a login or a bot check.
                            fast_start.failed(indexer_key, tmpprov)
                            logger.warn("[NZB-SEARCH] %s answered with something other than a feed." % nzbprov)
                            progress.report_provider_failure(
                                nzbprov, "request_error", "The indexer answered with a page instead of search results."
                            )
                        else:
                            fast_start.answered(indexer_key, tmpprov, returned, findurl)
                            known_search = None
                            if not (returned or manual or evaluator.review or prowlarr_protocol):
                                known_search = fast_start.search_to_repeat(indexer_key)
                            if known_search:
                                banned = _finds_nothing_any_more(indexer_key, known_search, verify, headers)
                                # The next search keeps its distance from this one too.
                                provider_stat = dict(provider_stat, lastrun=time.time(), hits=provider_stat["hits"] + 1)
                                is_info["foundc"]["lastrun"] = provider_stat["lastrun"]
                                last_run_check(write={str(nzbprov): provider_stat})
                                if banned:
                                    fast_start.banned(indexer_key, tmpprov)
                                    is_info["foundc"]["rate_limited"] = True
                                    verified_matches = "no results"
                                    break
                        if cmloopit == 0 and not unfiltered_pass_active():
                            from comicarr.app.search.packs import pack_shaped

                            kept = [entry for entry in entries if pack_shaped(entry.get("title"))]
                            if len(kept) != len(entries):
                                logger.fdebug(
                                    "[PACK-PASS] %s of %s bare-title results are pack-shaped; dropping the rest"
                                    % (len(kept), len(entries))
                                )
                            entries = kept
                        search_diagnostics.log_query(is_info, "api", comsearch, returned, len(entries))
                        was_cut = cut_search is None and _answer_was_cut(verified_matches)
                        verified_matches = evaluator.evaluate(entries, is_info).selected
                        # A pack has the year in which the series began, and a manga chapter mostly has none.
                        year = str(SeriesYear if cmloopit == 0 else ComicYear)
                        if (
                            was_cut
                            and not verified_matches
                            and not (manga_chapter_terms or unfiltered_pass_active())
                            and re.fullmatch(r"(19|20)\d\d", year)
                            # An annual can have the year in its name.
                            and year not in comsearch.split("%20")
                        ):
                            # The release can be among the older ones that the answer left out.
                            cut_search = "%s%%20%s" % (comsearch, year)
                            findcount += 1
                            is_info["asked_again"] = True
                            provider_stat = dict(provider_stat, hits=provider_stat["hits"] + 1)
                        if not (manual or evaluator.review):
                            verified_matches = evaluator.without_unshared(verified_matches, is_info)

        if verified_matches != "no results":
            verification(verified_matches, is_info)

        logger.fdebug("booktype:%s / chktpb: %s / findloop: %s" % (is_info["booktype"], is_info["chktpb"], findloop))
        if (
            any(
                [
                    is_info["booktype"] == "TPB",
                    is_info["booktype"] == "GN",
                    is_info["booktype"] == "HC",
                ]
            )
            and is_info["chktpb"] == 1
            and findloop + 1 > findcount
        ):
            pass
        else:
            findloop += 1

    if is_info["foundc"].get("provider_failed"):
        fast_start.failed(indexer_key, tmpprov)
    return is_info["foundc"]


# As many releases as most indexers list in one answer, the newest first.
_FULL_ANSWER = 100
# One with a limit of its own stops at a round number. A higher total beside any other number is wrong,
# as when doubles were taken out of the list after counting.
_ROUND = 25


def _answer_was_cut(answer):
    """Whether the indexer has more releases for this query than it listed."""
    # Prowlarr gives the answers of several indexers as one.
    listed = collections.Counter(entry.get("indexer") for entry in answer["entries"])
    if _FULL_ANSWER in listed.values():
        # Prowlarr and Jackett do not say how many there are in all.
        return True
    try:
        place = answer["feed"]["newznab_response"]
        at_a_limit = listed.total() > _ROUND and listed.total() % _ROUND == 0
        return at_a_limit and int(place["total"]) > int(place.get("offset") or 0) + listed.total()
    except (KeyError, TypeError, ValueError):
        return False


# So many dead links in one answer mean that the indexer has a problem.
_DEAD_LINKS = 3


def _nzb_link_is_dead(answer):
    """Whether an indexer that gave no NZB says that this one is gone, not that it refuses for now."""
    if answer.status_code in (404, 410):
        return True
    try:
        # "No such item" of the Newznab API.
        return re.search(rb'<error[^>]*\bcode="300"', next(answer.iter_content(chunk_size=1024), b"")) is not None
    except Exception as e:
        logger.fdebug("The answer could not be read: %s" % type(e).__name__)
        return False


def _no_longer_wanted(is_info):
    """Why the item of an automatic search must not be grabbed any more, or None.

    Asking the indexers can take more than a minute. In that time somebody can skip the issue, pause
    the series or grab another release. The start of the search read the same row with the same rules.
    A pass over the feeds did not: it takes Skipped chapters and volumes without a row of a manga series,
    and can send a second release of an issue on purpose.
    """
    if is_info.get("manual") or is_info.get("RSS") == "yes":
        return None
    smode = is_info.get("smode")
    entity_type = {"want": "issue", "want_ann": "annual", "story_arc": "story_arc"}.get(smode)
    item_id = is_info.get("IssueArcID") if smode == "story_arc" else is_info.get("IssueID")
    if entity_type is None or not item_id:
        return None

    from comicarr.app.search.commands import evaluate_search_candidate
    from comicarr.app.series import queries as series_queries

    candidate = series_queries.get_search_candidate_state(item_id, entity_type=entity_type)
    if candidate is None:
        volume = _manga_volume_source(item_id) if smode == "want" else None
        if volume is None:
            return "deleted"
        return "volume is not wanted" if volume["Status"] or volume["SeriesStatus"] == "Paused" else None
    # Its dates passed at the start.
    today = datetime.date.today()
    return evaluate_search_candidate(candidate, release_date=today, digital_date=None, issue_date=None)["reason"]


def verification(verified_matches, is_info):
    if verified_matches != "no results":
        verified_matches = handoff_matches(verified_matches)
    if verified_matches != "no results" and any(
        verified["downloadit"] and not verified.get("manual_grab") for verified in verified_matches
    ):
        reason = _no_longer_wanted(is_info)
        if reason:
            logger.info(
                "%s #%s changed while it was searched for (%s), so nothing is sent"
                % (is_info["ComicName"], is_info["IssueNumber"], reason)
            )
            is_info["foundc"]["status"] = False
            return is_info
    verified_index = 0
    dead_links = 0
    if verified_matches != "no results":
        # verified_index has to track the candidate actually in hand: the post-loop
        # block reads verified_matches[verified_index] for the pack check, the nzbid
        # it hands nzblog(), and the snatch notification. Evaluation also emits
        # alt_match entries with downloadit=False into this same list, and those were
        # skipped without advancing the index -- so any candidate sent after one of
        # them was logged under an earlier entry's nzbid.
        for verified_index, verified in enumerate(verified_matches):
            if verified["downloadit"]:
                # nzbname_create() reads ComicName, IssueNumber and comyear off
                # info[0] for the blackhole name, so it needs the candidate being
                # tried for the same reason searcher() below does.
                nzbname = nzbname_create(is_info["nzbprov"], info=[verified], title=verified["ComicTitle"])
                if nzbname is None:
                    logger.error(
                        "[NZBPROVIDER = NONE] Encountered an error using given "
                        "provider with requested information: %s. You have a blank "
                        "entry most likely in your newznabs, fix it & restart Comicarr" % verified
                    )
                    continue
                try:
                    links = {"id": verified["entry"]["id"], "link": verified["entry"]["link"]}
                except Exception:
                    links = verified["entry"]["link"]
                searchresult = searcher(
                    verified["nzbprov"],
                    nzbname,
                    # searcher() reads every field off comicinfo[0], so it has to be
                    # handed the candidate currently being tried. Passing the whole
                    # verified_matches list pins it to the first candidate, so the
                    # failed-release check (and the nzbid, size and title it logs)
                    # describe candidate 0 no matter which one is in hand -- meaning
                    # one previously-failed release rejects every alternative.
                    [verified],
                    links,
                    verified["IssueID"],
                    verified["ComicID"],
                    verified["tmpprov"],
                    newznab=verified["newznab"],
                    torznab=verified["torznab"],
                    rss=is_info["RSS"],
                    provider_stat=verified["provider_stat"],
                )

                if searchresult == "downloadchk-fail":
                    is_info["foundc"]["status"] = False
                    continue
                elif searchresult == "link-fail":
                    # The release's own link is dead. The next one may be fine, unless the indexer itself is broken.
                    is_info["foundc"]["status"] = False
                    if is_info["RSS"] == "yes":
                        rsscheck.rest_dead_link(verified["entry"]["link"])
                    dead_links += 1
                    if dead_links == _DEAD_LINKS:
                        return is_info
                    continue
                elif searchresult == "limit-fail":
                    # The next release can come from another indexer behind the same Prowlarr.
                    is_info["foundc"]["status"] = False
                    is_info["foundc"]["download_limited"] = True
                    continue
                elif any(
                    [
                        searchresult == "torrent-fail",
                        searchresult == "nzbget-fail",
                        searchresult == "sab-fail",
                        searchresult == "blackhole-fail",
                        searchresult == "ddl-fail",
                    ]
                ):
                    is_info["foundc"]["status"] = False
                    return is_info

                nzbname = searchresult["nzbname"]
                sent_to = searchresult["sent_to"]
                alt_nzbname = searchresult["alt_nzbname"]
                is_info["foundc"]["info"] = searchresult
                is_info["foundc"]["status"] = True
                break

    if is_info["foundc"]["status"] is True:
        if verified_matches[verified_index]["pack"] is True:
            try:
                issinfo = verified_matches[verified_index]["pack_issuelist"]
            except Exception:
                issinfo = verified_matches["pack_issuelist"]
            if issinfo is not None:
                try:
                    logger.fdebug(
                        "Found matching comic within pack...preparing to send to"
                        " Updater with IssueIDs: %s and nzbname of %s" % (issueid_info, nzbname)
                    )
                except NameError:
                    logger.fdebug("Did not find issueid_info")

                pack_ids = [str(isid["issueid"]) for isid in issinfo["issues"]]
                unasked = set()
                if is_info["smode"] == "want" and str(is_info["IssueID"]) in pack_ids:
                    unasked = snatch_record.not_wanted(pack_ids) - {str(is_info["IssueID"])}
                for isid in issinfo["issues"]:
                    snatch_record.nzblog(
                        isid["issueid"],
                        nzbname,
                        is_info["ComicName"],
                        SARC=is_info["SARC"],
                        IssueArcID=is_info["IssueArcID"],
                        id=verified_matches[verified_index]["nzbid"],
                        prov=is_info["nzbprov"],
                        oneoff=is_info["oneoff"],
                    )
                    if str(isid["issueid"]) in unasked:
                        # It comes along. If it does not, it is not Wanted either.
                        continue
                    snatch_record.foundsearch(
                        is_info["ComicID"],
                        isid["issueid"],
                        mode=is_info["smode"],
                        provider=is_info["nzbprov"],
                        hash=searchresult.get("t_hash"),
                        nzbname=nzbname,
                        journal_release_key=searchresult.get("journal_release_key"),
                        journal_managed=searchresult.get("journal_managed", False),
                    )
                notify_snatch(
                    sent_to,
                    verified_matches[verified_index]["entry"]["series"],
                    verified_matches[verified_index]["entry"]["year"],
                    verified_matches[verified_index]["pack_numbers"],
                    verified_matches[verified_index]["nzbprov"],
                    True,
                )
            else:
                notify_snatch(
                    sent_to,
                    is_info["ComicName"],
                    is_info["ComicYear"],
                    None,
                    is_info["nzbprov"],
                    True,
                )

        else:
            tmpprov = is_info["nzbprov"]
            if alt_nzbname is None or alt_nzbname == "":
                logger.fdebug(
                    "Found matching comic...preparing to send to Updater with IssueID:"
                    " %s and nzbname: %s" % (is_info["IssueID"], nzbname)
                )
                if "[RSS]" in tmpprov:
                    tmpprov = re.sub(r"\[RSS\]", "", tmpprov).strip()
                snatch_record.nzblog(
                    is_info["IssueID"],
                    nzbname,
                    is_info["ComicName"],
                    SARC=is_info["SARC"],
                    IssueArcID=is_info["IssueArcID"],
                    id=verified_matches[verified_index]["nzbid"],
                    prov=tmpprov,
                    oneoff=is_info["oneoff"],
                )
            else:
                logger.fdebug(
                    "Found matching comic...preparing to send to Updater with IssueID:"
                    " %s and nzbname: %s [%s]" % (is_info["IssueID"], nzbname, alt_nzbname)
                )
                if "[RSS]" in tmpprov:
                    tmpprov = re.sub(r"\[RSS\]", "", tmpprov).strip()
                snatch_record.nzblog(
                    is_info["IssueID"],
                    nzbname,
                    is_info["ComicName"],
                    SARC=is_info["SARC"],
                    IssueArcID=is_info["IssueArcID"],
                    id=verified_matches[verified_index]["nzbid"],
                    prov=tmpprov,
                    alt_nzbname=alt_nzbname,
                    oneoff=is_info["oneoff"],
                )
            snatch_record.foundsearch(
                is_info["ComicID"],
                is_info["IssueID"],
                mode=is_info["smode"],
                provider=tmpprov,
                SARC=is_info["SARC"],
                IssueArcID=is_info["IssueArcID"],
                hash=searchresult.get("t_hash"),
                nzbname=nzbname,
                journal_release_key=searchresult.get("journal_release_key"),
                journal_managed=searchresult.get("journal_managed", False),
            )

            if any([is_info["oneoff"] is True, is_info["IssueID"] is None]):
                cyear = is_info["ComicYear"]
            else:
                cyear = verified_matches[verified_index]["comyear"]
            notify_snatch(sent_to, is_info["ComicName"], cyear, is_info["IssueNumber"], tmpprov, False)

    return is_info


def _manga_volume_source(issueid):
    """A recorded manga volume in the shape of an issues row, or None. A volume has no dates."""
    volume = manga_volumes.find_volume(issueid)
    comic = volume and db.select_one(select(comics).where(comics.c.ComicID == volume["ComicID"]))
    if not comic:
        return None
    return {
        "IssueID": volume["VolumeID"],
        "ComicID": volume["ComicID"],
        "ComicName": comic["ComicName"],
        "Issue_Number": volume["VolumeNumber"],
        "VolumeNumber": volume["VolumeNumber"],
        "Status": volume["Status"],
        "SeriesStatus": comic["Status"],
        "IssueDate": "0000-00-00",
        "ReleaseDate": "0000-00-00",
        "DigitalDate": "0000-00-00",
    }


def _library_lists_issue(issueid):
    return any(
        db.select_one(select(table.c.IssueID).where(table.c.IssueID == issueid)) is not None
        for table in (issues, annuals)
    )


def _search_source_for_issue(issueid, entity_type=None):
    """Resolve an explicit durable entity identity without table-order ambiguity."""

    normalized_type = str(entity_type or "").strip().lower()
    if normalized_type == "annual":
        return (
            db.select_one(
                select(annuals).where(
                    annuals.c.IssueID == issueid,
                    or_(annuals.c.Deleted.is_(None), annuals.c.Deleted != 1),
                )
            ),
            "want_ann",
            False,
        )
    if normalized_type == "story_arc":
        return db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == issueid)), "story_arc", True
    if normalized_type == "issue":
        result = db.select_one(select(issues).where(issues.c.IssueID == issueid))
        return result or _manga_volume_source(issueid), "want", False

    result = db.select_one(select(issues).where(issues.c.IssueID == issueid, issues.c.ComicID.is_not(None)))
    if result is not None:
        return result, "want", False

    result = db.select_one(
        select(annuals).where(
            annuals.c.IssueID == issueid,
            or_(annuals.c.Deleted.is_(None), annuals.c.Deleted != 1),
        )
    )
    if result is not None:
        return result, "want_ann", False

    result = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == issueid))
    if result is not None:
        return result, "story_arc", True

    result = db.select_one(select(issues).where(issues.c.IssueID == issueid))
    if result is not None:
        return result, "want", False

    return db.select_one(select(weekly).where(weekly.c.IssueID == issueid)), "pullwant", True


def _queue_run_commands(commands, run_id, trigger):
    """Queue one Wanted run's searches together and return how many were refused."""
    from comicarr.app.search.commands import enqueue_search_commands

    try:
        failures = enqueue_search_commands(
            commands,
            trigger=trigger or "wanted_scan",
            run_id=run_id,
            scope_type="wanted_backlog",
            scope_id="all",
        )
    except Exception as e:
        failures = [(command, e) for command in commands]

    failures_by_cause = {}
    for command, error in failures:
        failures_by_cause.setdefault((type(error).__name__, str(error)), []).append((command, error))
    for (error_type, message), group in failures_by_cause.items():
        command, error = group[0]
        logger.error(
            "[SEARCH] %s Wanted issue(s) could not be queued, starting with %s #%s [IssueID: %s]: %s: %s"
            % (len(group), command.comicname, command.issuenumber, command.issueid, error_type, message),
            exc_info=(type(error), error, error.__traceback__),
        )
    return len(failures)


def searchforissue(
    issueid=None,
    new=False,
    rsschecker=None,
    manual=False,
    acquisition_run_id=None,
    acquisition_trigger=None,
    entity_type=None,
    evaluator=None,
):
    """Queue or run searches while preserving an optional outer run identity.

    The historical backlog scan owns candidate discovery.  Manual callers can
    now supply one durable run ID so all accepted Wanted rows become visible as
    a single operation without changing the per-issue worker contract.
    """
    evaluator = evaluator or EvaluationSession()
    # An Interactive Search (review) pass does not use the search lock, so it
    # runs beside a background search.
    exclusive = not evaluator.review
    # A scheduled scan asks no indexer. It only adds to the search queue, without
    # the issues that wait there, so a running search is no reason to drop it.
    only_queues = not issueid and not rsschecker and acquisition_run_id is None
    if rsschecker != "yes" and exclusive and not only_queues and runtime.current().search_lock.locked():
        logger.info("A search is currently in progress....queueing this up again to try in a bit.")
        return {"status": "IN PROGRESS"}

    ens = [x for x in runtime.current().config.EXTRA_NEWZNABS if provider_enabled(x)]
    if search_providers_available(runtime.current().config):
        if not issueid or rsschecker:
            backlog_held = False
            rss_budget = None
            try:
                if rsschecker:
                    logger.info(
                        "Initiating RSS Search Scan at the scheduled interval of %s minutes"
                        % runtime.current().config.RSS_CHECKINTERVAL
                    )
                    if not try_acquire_pass():
                        logger.info(
                            "A scheduled Wanted/RSS backlog pass is already running; skipping this RSS watchlist scan"
                        )
                        return {"status": "IN PROGRESS"}
                    backlog_held = True
                else:
                    logger.info("Initiating check to add Wanted items to Search Queue....")

                stloop = 2
                results = []
                accepted_issue_ids = set()
                search_skip = {}
                rss_ineligible_ids = []
                queued_count = 0
                error_count = 0

                def _eligible_for_scan(checkit, issue_id):
                    if checkit.get("status") is True:
                        return True
                    if rsschecker and issue_id:
                        rss_ineligible_ids.append(issue_id)
                    return False

                if runtime.current().config.ANNUALS_ON:
                    stloop += 1
                while stloop > 0:
                    if stloop == 1:
                        if runtime.current().config.FAILED_DOWNLOAD_HANDLING and runtime.current().config.FAILED_AUTO:
                            issues_1 = _wanted_candidate_rows(issues, ["Wanted", "Failed"])
                        else:
                            issues_1 = _wanted_candidate_rows(issues, ["Wanted"])
                        covered_chapters = manga_volumes.covered_chapter_ids_for_series(
                            row["ComicID"] for row in issues_1 if row["SeriesIsManga"]
                        )

                        for iss in issues_1:
                            if iss["IssueID"] in covered_chapters:
                                if rsschecker:
                                    rss_ineligible_ids.append(iss["IssueID"])
                                continue
                            checkit = searchforissue_checker(
                                iss["IssueID"],
                                iss["ReleaseDate"],
                                iss["IssueDate"],
                                iss["DigitalDate"],
                                {
                                    "ComicName": iss["ComicName"],
                                    "Issue_Number": iss["Issue_Number"],
                                    "ComicID": iss["ComicID"],
                                    "candidate": {
                                        "LegacyStatus": iss["Status"],
                                        "AcquisitionIntent": iss.get("AcquisitionIntent"),
                                        "SeriesStatus": iss["SeriesStatus"],
                                        "SeriesComicID": iss.get("SeriesComicID"),
                                    },
                                },
                            )
                            if _eligible_for_scan(checkit, iss["IssueID"]):
                                if iss["IssueID"] not in accepted_issue_ids:
                                    accepted_issue_ids.add(iss["IssueID"])
                                    results.append(
                                        {
                                            "ComicID": iss["ComicID"],
                                            "IssueID": iss["IssueID"],
                                            "Issue_Number": iss["Issue_Number"],
                                            "IssueDate": iss["IssueDate"],
                                            "StoreDate": iss["ReleaseDate"],
                                            "DigitalDate": iss["DigitalDate"],
                                            "SARC": None,
                                            "StoryArcID": None,
                                            "IssueArcID": None,
                                            "mode": "want",
                                            "DateAdded": iss["DateAdded"],
                                            "ComicName": iss["ComicName"],
                                        }
                                    )
                            else:
                                schk = False
                                for s in search_skip:
                                    if s == iss["ComicID"]:
                                        search_skip[iss["ComicID"]].update(
                                            {"issue": iss["Issue_Number"], "reason": checkit["reason"]}
                                        )
                                        schk = True
                                        break
                                if schk is False:
                                    search_skip[iss["ComicID"]] = {
                                        "Issue_Number": [iss["Issue_Number"]],
                                        "ComicName": iss["ComicName"],
                                    }

                    elif stloop == 2:
                        if runtime.current().config.SEARCH_STORYARCS is True or rsschecker:
                            if (
                                runtime.current().config.FAILED_DOWNLOAD_HANDLING
                                and runtime.current().config.FAILED_AUTO
                            ):
                                issues_2 = _wanted_candidate_rows(storyarcs, ["Wanted", "Failed"])
                            else:
                                issues_2 = _wanted_candidate_rows(storyarcs, ["Wanted"])
                            cnt = 0
                            for iss in issues_2:
                                checkit = searchforissue_checker(
                                    iss["IssueID"],
                                    iss["ReleaseDate"],
                                    iss["IssueDate"],
                                    iss["DigitalDate"],
                                    {
                                        "ComicName": iss["ComicName"],
                                        "Issue_Number": iss["IssueNumber"],
                                        "ComicID": iss["ComicID"],
                                        "candidate": {
                                            "LegacyStatus": iss["Status"],
                                            "AcquisitionIntent": None,
                                            "SeriesStatus": iss["SeriesStatus"],
                                            "SeriesComicID": iss.get("SeriesComicID"),
                                            "SeriesOptional": True,
                                        },
                                    },
                                )
                                if _eligible_for_scan(checkit, iss["IssueID"] or iss.get("IssueArcID")):
                                    if iss["IssueID"] not in accepted_issue_ids:
                                        accepted_issue_ids.add(iss["IssueID"])
                                        results.append(
                                            {
                                                "ComicID": iss["ComicID"],
                                                "IssueID": iss["IssueID"],
                                                "Issue_Number": iss["IssueNumber"],
                                                "IssueDate": iss["IssueDate"],
                                                "StoreDate": iss["ReleaseDate"],
                                                "DigitalDate": iss["DigitalDate"],
                                                "SARC": iss["StoryArc"],
                                                "StoryArcID": iss["StoryArcID"],
                                                "IssueArcID": iss["IssueArcID"],
                                                "mode": "story_arc",
                                                "DateAdded": iss["DateAdded"],
                                                "ComicName": iss["ComicName"],
                                            }
                                        )
                                    cnt += 1
                                else:
                                    schk = False
                                    for s in search_skip:
                                        if s == iss["ComicID"]:
                                            search_skip[iss["ComicID"]].update(
                                                {"issue": iss["IssueNumber"], "reason": checkit["reason"]}
                                            )
                                            schk = True
                                            break
                                    if schk is False:
                                        search_skip[iss["ComicID"]] = {
                                            "Issue_Number": [iss["IssueNumber"]],
                                            "ComicName": iss["ComicName"],
                                        }

                            logger.info("Issues that belong to part of a Story Arc to be searched for : %s" % cnt)
                    elif stloop == 3:
                        from comicarr.app.series import queries as series_queries

                        orphan_annuals = series_queries.count_orphan_annuals()
                        if orphan_annuals:
                            logger.warn(
                                "[SEARCH] %s annual(s) have no matching series and will not be searched"
                                % orphan_annuals
                            )
                        if runtime.current().config.FAILED_DOWNLOAD_HANDLING and runtime.current().config.FAILED_AUTO:
                            issues_3 = _wanted_candidate_rows(
                                annuals,
                                ["Wanted", "Failed"],
                                or_(annuals.c.Deleted.is_(None), annuals.c.Deleted != 1),
                            )
                        else:
                            issues_3 = _wanted_candidate_rows(
                                annuals,
                                ["Wanted"],
                                or_(annuals.c.Deleted.is_(None), annuals.c.Deleted != 1),
                            )
                        for iss in issues_3:
                            checkit = searchforissue_checker(
                                iss["IssueID"],
                                iss["ReleaseDate"],
                                iss["IssueDate"],
                                iss["DigitalDate"],
                                {
                                    "ComicName": iss["ComicName"],
                                    "Issue_Number": iss["Issue_Number"],
                                    "ComicID": iss["ComicID"],
                                    "candidate": {
                                        "LegacyStatus": iss["Status"],
                                        "AcquisitionIntent": iss.get("AcquisitionIntent"),
                                        "SeriesStatus": iss["SeriesStatus"],
                                        "SeriesComicID": iss.get("SeriesComicID"),
                                    },
                                },
                            )
                            if _eligible_for_scan(checkit, iss["IssueID"]):
                                if iss["IssueID"] not in accepted_issue_ids:
                                    accepted_issue_ids.add(iss["IssueID"])
                                    results.append(
                                        {
                                            "ComicID": iss["ComicID"],
                                            "IssueID": iss["IssueID"],
                                            "Issue_Number": iss["Issue_Number"],
                                            "IssueDate": iss["IssueDate"],
                                            "StoreDate": iss["ReleaseDate"],
                                            "DigitalDate": iss["DigitalDate"],
                                            "SARC": None,
                                            "StoryArcID": None,
                                            "IssueArcID": None,
                                            "mode": "want_ann",
                                            "DateAdded": iss["DateAdded"],
                                            "ComicName": iss["ReleaseComicName"],
                                        }
                                    )
                            else:
                                schk = False
                                for s in search_skip:
                                    if s == iss["ComicID"]:
                                        search_skip[iss["ComicID"]].update(
                                            {"issue": iss["Issue_Number"], "reason": checkit["reason"]}
                                        )
                                        schk = True
                                        break
                                if schk is False:
                                    search_skip[iss["ComicID"]] = {
                                        "Issue_Number": [iss["Issue_Number"]],
                                        "ComicName": iss["ComicName"],
                                    }

                    stloop -= 1

                accepted_issue_ids.clear()
                rss_queue = []
                if len(search_skip) > 0:
                    logger.info(
                        "The following series have been skipped due to either being"
                        " already in a Downloaded/Snatched status or having Invalid"
                        " Date-data in the database: %s" % (search_skip)
                    )

                run_commands = []
                first_new_day = new_issue_cutoff()
                older_commands = []
                older_waiting = 0
                no_release = next_release.without_a_release_for_days()
                waiting = had_their_turn = set()
                already_waiting = already_searched = 0
                if rsschecker is None and acquisition_run_id is None:
                    from comicarr.app.search.commands import searched_while_others_wait, waiting_searches

                    waiting = waiting_searches()
                    had_their_turn = searched_while_others_wait()
                series_by_id = {}
                scan_results = sorted(results, key=itemgetter("StoreDate"), reverse=True)
                if rsschecker:
                    rss_budget = PassBudget(PASS_RSS_WANTED)
                    for issue_id in rss_ineligible_ids:
                        rss_budget.mark_ineligible(issue_id)
                    scan_results = rss_budget.select_candidates(
                        scan_results, lambda row: row.get("IssueID"), recent=is_recent_release
                    )
                    logger.info(
                        "RSS Search Scan considering %s Wanted item(s) this pass (%s already checked this cycle)"
                        % (len(scan_results), rss_budget.skipped)
                    )

                for result in scan_results:
                    if rss_budget is not None:
                        if not rss_budget.remaining():
                            logger.info(
                                "RSS Search Scan reached its time budget; remaining Wanted items resume next pass"
                            )
                            break
                        # Mark every handed-out row checked, including ones skipped below; an
                        # unconsumed row would keep the cycle from ever completing.
                        rss_budget.consume(result["IssueID"])
                    try:
                        OneOff = False
                        storyarc_watchlist = False
                        if result["ComicID"] not in series_by_id:
                            series_by_id[result["ComicID"]] = db.select_one(
                                _WANTED_SERIES.where(
                                    (comics.c.ComicID == result["ComicID"]) & (comics.c.ComicName != "None")
                                )
                            )
                        comic = series_by_id[result["ComicID"]]
                        if all([comic is None, result["mode"] == "story_arc"]):
                            comic = db.select_one(
                                select(storyarcs).where(
                                    (storyarcs.c.StoryArcID == result["StoryArcID"])
                                    & (storyarcs.c.IssueArcID == result["IssueArcID"])
                                )
                            )
                            if comic is None:
                                logger.fdebug(
                                    "%s has no associated comic information in the Arc."
                                    " Skipping searching for this series." % result["ComicID"]
                                )
                                continue
                            else:
                                OneOff = True
                        elif comic is None:
                            logger.fdebug(
                                "%s has no associated comic information in the Arc."
                                " Skipping searching for this series." % result["ComicID"]
                            )
                            continue
                        else:
                            storyarc_watchlist = True
                        if result["StoreDate"] == "0000-00-00" or result["StoreDate"] is None:
                            if (
                                any(
                                    [
                                        result["IssueDate"] is None,
                                        result["IssueDate"] == "0000-00-00",
                                    ]
                                )
                                and result["DigitalDate"] == "0000-00-00"
                            ):
                                logger.fdebug(
                                    "ComicID: %s has invalid Date data. Skipping searching"
                                    " for this series." % result["ComicID"]
                                )
                                continue

                        AllowPacks = False
                        if result["mode"] == "want_ann" or "annual" in result["ComicName"]:
                            comicname = result["ComicName"]
                        else:
                            comicname = comic["ComicName"]
                        if all([result["mode"] == "story_arc", storyarc_watchlist is False]):
                            Comicname_filesafe = common_strings.filesafe(comicname)
                            SeriesYear = comic["SeriesYear"]
                            Publisher = comic["Publisher"]
                            AlternateSearch = None
                            UseFuzzy = None
                            ComicVersion = comic["Volume"]
                            booktype = comic["Type"]
                            ignore_booktype = False
                        else:
                            Comicname_filesafe = comic["ComicName_Filesafe"]
                            SeriesYear = comic["ComicYear"]
                            Publisher = comic["ComicPublisher"]
                            AlternateSearch = comic["AlternateSearch"]
                            UseFuzzy = comic["UseFuzzy"]
                            ComicVersion = comic["ComicVersion"]
                            booktype = comic["Type"]
                            if comic["Corrected_Type"] is not None and comic["Type"] != comic["Corrected_Type"]:
                                booktype = comic["Corrected_Type"]
                            ignore_booktype = bool(comic["IgnoreType"])
                            if any([comic["AllowPacks"] == 1, comic["AllowPacks"] == "1"]):
                                AllowPacks = True

                        IssueDate = result["IssueDate"]
                        StoreDate = result["StoreDate"]
                        DigitalDate = result["DigitalDate"]

                        if result["IssueDate"] is None:
                            ComicYear = SeriesYear
                        else:
                            ComicYear = str(result["IssueDate"])[:4]

                        if result["DateAdded"] is None:
                            DA = datetime.datetime.today()
                            DateAdded = DA.strftime("%Y-%m-%d")
                            if result["mode"] == "want":
                                table = "issues"
                            elif result["mode"] == "want_ann":
                                table = "annuals"
                            elif result["mode"] == "story_arc":
                                table = "storyarcs"
                            else:
                                table = None
                                logger.warn(
                                    "[SEARCH-ERROR] Error while trying to write DateAdded"
                                    " value to non-existant table due to given search mode"
                                    " of %s" % result["mode"]
                                )
                            if table is not None:
                                logger.fdebug(
                                    "%s #%s did not have a DateAdded recorded, setting it"
                                    " : %s"
                                    % (
                                        comicname,
                                        result["Issue_Number"],
                                        DateAdded,
                                    )
                                )
                                if table == "storyarcs":
                                    # storyarcs upserts key on IssueArcID, so an IssueID
                                    # key would insert an empty row on every search (#1514).
                                    with db.get_engine().begin() as conn:
                                        conn.execute(
                                            update(storyarcs)
                                            .where(storyarcs.c.IssueID == result["IssueID"])
                                            .where(storyarcs.c.DateAdded.is_(None))
                                            .values(DateAdded=DateAdded)
                                        )
                                else:
                                    db.upsert(
                                        table,
                                        {"DateAdded": DateAdded},
                                        {"IssueID": result["IssueID"]},
                                    )

                        else:
                            DateAdded = result["DateAdded"]

                        if rsschecker is None:
                            older = acquisition_run_id is None and (
                                result["IssueID"] in no_release or is_older_issue(DateAdded, StoreDate, first_new_day)
                            )
                            logger.fdebug(
                                "[%s] %s #%s [ComicID:%s / IssueiD: %s][%s, new since %s]"
                                % (
                                    "TIER2" if older else "TIER1",
                                    comicname,
                                    result["Issue_Number"],
                                    result["ComicID"],
                                    result["IssueID"],
                                    DateAdded,
                                    first_new_day,
                                )
                            )
                            from comicarr.app.search.commands import SearchCommand

                            search_values = {
                                "comicname": comicname,
                                "seriesyear": SeriesYear,
                                "issuenumber": result["Issue_Number"],
                                "issueid": result["IssueID"],
                                "comicid": result["ComicID"],
                                "booktype": booktype,
                                "entity_type": "annual" if result.get("mode") == "want_ann" else "issue",
                            }
                            if result["mode"] == "story_arc" and not _library_lists_issue(result["IssueID"]):
                                # Only the arc knows this issue, so the search has to look it up there.
                                search_values |= {"issueid": result["IssueArcID"], "entity_type": "story_arc"}
                            command = SearchCommand.from_mapping(search_values)
                            if (command.entity_type, command.issueid) in waiting:
                                already_waiting += 1
                                older_waiting += older
                            else:
                                if acquisition_run_id is None and is_recent_release({"StoreDate": StoreDate}):
                                    command = replace(command, queue_priority=NEW_ISSUE)
                                elif not older and (command.entity_type, command.issueid) in had_their_turn:
                                    already_searched += 1
                                    continue
                                (older_commands if older else run_commands).append(command)
                            continue
                        else:
                            if not [x for x in rss_queue if result["IssueID"] == x[8]]:
                                rss_queue.append(
                                    (
                                        comic["ComicName"],
                                        rsscheck.name_pattern(comic["ComicName"]),
                                        result["Issue_Number"],
                                        ComicYear,
                                        SeriesYear,
                                        Publisher,
                                        IssueDate,
                                        StoreDate,
                                        result["IssueID"],
                                        AlternateSearch,
                                        UseFuzzy,
                                        ComicVersion,
                                        result["SARC"],
                                        result["IssueArcID"],
                                        result["mode"],
                                        rsschecker,
                                        result["ComicID"],
                                        Comicname_filesafe,
                                        AllowPacks,
                                        OneOff,
                                        DigitalDate,
                                        booktype,
                                        ignore_booktype,
                                    )
                                )

                    except Exception as err:
                        error_count += 1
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
                            # The row can fail before these are assigned; the report must not raise.
                            "comicname": locals().get("comicname"),
                            "issuenumber": result.get("Issue_Number"),
                            "seriesyear": locals().get("SeriesYear"),
                            "issueid": result.get("IssueID"),
                            "comicid": result.get("ComicID"),
                            "smode": "rss" if rsschecker else ("manual" if manual else "backlog"),
                            "booktype": locals().get("booktype"),
                        }

                        configured.log_that_exception(except_line)

                        logger.exception(tracebackline)
                        continue

                if older_commands:
                    # Behind every other search, which must not wait for them.
                    turn = older_searches_due(older_commands, older_waiting)
                    logger.info(
                        "%s of %s older Wanted item(s) get a search this time" % (len(turn), len(older_commands))
                    )
                    run_commands += [replace(command, queue_priority=LATER) for command in turn]
                if run_commands:
                    refused = _queue_run_commands(
                        run_commands, acquisition_run_id or str(uuid.uuid4()), acquisition_trigger
                    )
                    queued_count += len(run_commands) - refused
                    error_count += refused

                if rsschecker:
                    provider_list = provider_order()
                    # Torznab and Prowlarr have no RSS feed, so such a setup has no
                    # RSS entries to match: skip the lookup instead of iterating
                    # the issue list as if it were lookup results (#1442).
                    results = {"entries": []}
                    if all(
                        [
                            runtime.current().config.ENABLE_TORRENTS is True,
                            runtime.current().config.ENABLE_TORRENT_SEARCH is True,
                        ]
                    ) or (
                        any(
                            [
                                runtime.current().config.ENABLE_GETCOMICS is True,
                                runtime.current().config.ENABLE_EXTERNAL_SERVER is True,
                            ]
                        )
                        or all([runtime.current().config.NEWZNAB is True, len(ens) > 0])
                        and any(
                            [
                                runtime.current().use_sabnzbd is True,
                                runtime.current().use_nzbget is True,
                                runtime.current().use_blackhole is True,
                            ]
                        )
                    ):
                        results = comicarr.app.search.rss_feeds.nzbdbsearch(
                            None, None, rsslist=rss_queue, provider_list=provider_list
                        )
                    sent = set()
                    for x in results["entries"]:
                        logger.info(_rss_result_log_summary(x))
                        try:
                            foundc = {}
                            foundc["status"] = False
                            foundc["provider"] = x["site"]

                            xr = x["info"]
                            comicname = xr["ComicName"]
                            issue_number = xr["Issue_Number"]
                            seriesyear = xr["SeriesYear"]
                            comicid = xr["ComicID"]
                            issueid = xr["IssueID"]
                            booktype = xr["booktype"]
                            searchmode = xr["searchmode"]

                            current_prov = last_run_check(check=True, provider=x["site"])
                            logger.fdebug("current_prov: %s" % (current_prov,))
                            if len(current_prov) > 0:
                                nzbprov = list(current_prov.keys())[0]
                                provider_stat = current_prov.get(list(current_prov.keys())[0])
                            else:
                                nzbprov = x["site"]
                            foundc["lastrun"] = provider_stat["lastrun"]
                            logger.fdebug("nzbprov: %s" % nzbprov)
                            logger.fdebug("provider_stat: %s" % (provider_stat,))

                            newznab_info = None
                            torznab_info = None
                            if provider_stat["type"] == "newznab":
                                if provider_list["newznab_info"]:
                                    pni = provider_list["newznab_info"]
                                    for pl in pni:
                                        if pl["info"][0] == nzbprov:
                                            logger.fdebug("newznab match: %s" % nzbprov)
                                            newznab_info = pl["info"]
                                            break

                            elif provider_stat["type"] == "torznab":
                                if provider_list["torznab_info"]:
                                    pni = provider_list["torznab_info"]
                                    for pl in pni:
                                        if pl["info"][0] == nzbprov:
                                            logger.fdebug("torznab match: %s" % nzbprov)
                                            torznab_info = pl["info"]
                                            break

                            IssDateFix = "no"
                            if xr["IssueDate"] is not None:
                                IssDt = xr["IssueDate"][5:7]
                                if any([IssDt == "12", IssDt == "11", IssDt == "01", IssDt == "02", IssDt == "03"]):
                                    IssDateFix = IssDt

                            else:
                                if xr["StoreDate"] is not None:
                                    StDt = xr["StoreDate"][5:7]
                                    if any(
                                        [
                                            StDt == "10",
                                            StDt == "12",
                                            StDt == "11",
                                            StDt == "01",
                                            StDt == "02",
                                            StDt == "03",
                                        ]
                                    ):
                                        IssDateFix = StDt

                            chktpb = 0
                            if any([booktype == "TPB", booktype == "HC", booktype == "GN"]):
                                chktpb = 1

                            logger.fdebug("provider order: %s" % provider_list["prov_order"])

                            intIss = configured.issuedigits(xr["Issue_Number"])

                            findcomiciss, c_number = get_findcomiciss(xr["Issue_Number"])

                            if "0-Day" in comicname:
                                cmloopit = 1
                            else:
                                cmloopit = None
                                if any([booktype == "One-Shot", "annual" in comicname.lower()]):
                                    cmloopit = 4
                                    if "annual" in comicname.lower():
                                        if xr["Issue_Number"] is not None:
                                            if configured.issuedigits(xr["Issue_Number"]) != 1000:
                                                cmloopit = None
                                if cmloopit is None:
                                    if len(c_number) == 1:
                                        cmloopit = 3
                                    elif len(c_number) == 2:
                                        cmloopit = 2
                                    else:
                                        cmloopit = 1

                            is_info = {
                                "ComicName": xr["ComicName"],
                                "nzbprov": nzbprov,
                                "RSS": xr["RSS"],
                                "UseFuzzy": xr["UseFuzzy"],
                                "StoreDate": xr["StoreDate"],
                                "IssueDate": xr["IssueDate"],
                                "digitaldate": xr["DigitalDate"],
                                "booktype": xr["booktype"],
                                "ignore_booktype": xr["ignore_booktype"],
                                "SeriesYear": xr["SeriesYear"],
                                "ComicVersion": xr["ComicVersion"],
                                "IssDateFix": IssDateFix,
                                "ComicYear": xr["ComicYear"],
                                "IssueID": xr["IssueID"],
                                "ComicID": xr["ComicID"],
                                "IssueNumber": xr["Issue_Number"],
                                "manual": False,
                                "newznab_host": newznab_info,
                                "torznab_host": torznab_info,
                                "oneoff": xr["OneOff"],
                                "tmpprov": nzbprov,
                                "SARC": xr["SARC"],
                                "IssueArcID": xr["IssueArcID"],
                                "cmloopit": cmloopit,
                                "findcomiciss": findcomiciss,
                                "intIss": intIss,
                                "chktpb": chktpb,
                                "smode": xr["searchmode"],
                                "provider_stat": provider_stat,
                                "allow_packs": (
                                    xr["AllowPacks"] in (1, "1", True)
                                    and runtime.current().config.ENABLE_TORRENT_SEARCH
                                ),
                                "foundc": foundc,
                            }

                            logger.info(
                                "looking for : %s %s (%s) [oneoff: %s][ignore_booktype: %s]"
                                % (
                                    xr["ComicName"],
                                    xr["Issue_Number"],
                                    xr["StoreDate"],
                                    xr["OneOff"],
                                    xr["ignore_booktype"],
                                )
                            )

                            entries = [
                                {
                                    "title": x["title"],
                                    "link": x["link"],
                                    "pubdate": x["pubdate"],
                                    "site": x["site"],
                                    "length": x["length"],
                                    "pack": x["pack"],
                                    "issues": x["issues"],
                                }
                            ]

                            verified_matches = evaluator.evaluate(entries, is_info).selected
                            logger.fdebug("verified_matches_returned: %s" % (verified_matches,))
                            in_a_pack = any(match.verdict["match_kind"] == "pack" for match in verified_matches)
                            if verified_matches and issueid in sent and not in_a_pack:
                                logger.info("This run already sent a release of this issue, so this one is skipped")
                            elif len(verified_matches) > 0:
                                response = verification(verified_matches, is_info)
                                logger.fdebug("response: %s" % (response,))
                                # One in another language does not count. Nor does a direct download: when a
                                # Usenet download fails, another release is searched for at once, but not for those.
                                if foundc["status"] is True and not in_a_pack and "DDL" not in nzbprov:
                                    if evaluator.without_unshared(verified_matches, is_info):
                                        sent.add(issueid)

                        except Exception as err:
                            exc_type, exc_value, exc_tb = sys.exc_info()
                            filename, line_num, func_name, err_text = traceback.extract_tb(exc_tb)[-1]
                            tracebackline = traceback.format_exc()

                            except_line = {
                                "exc_value": exc_value,
                                "exc_tb": exc_tb,
                                "filename": filename,
                                "line_num": line_num,
                                "func_name": func_name,
                                "err": str(err),
                                "err_text": err_text,
                                "traceback": tracebackline,
                                "comicname": comicname,
                                "issuenumber": issue_number,
                                "seriesyear": seriesyear,
                                "issueid": issueid,
                                "comicid": comicid,
                                "mode": searchmode,
                                "booktype": booktype,
                            }

                            configured.log_that_exception(except_line)

                            logger.exception(tracebackline)
                            continue

                    logger.info("Completed RSS Search scan")
                    if rss_budget is not None:
                        rss_budget.log_summary()
                else:
                    if already_waiting:
                        logger.info("%s Wanted item(s) are still waiting from an earlier scan" % already_waiting)
                    if already_searched:
                        logger.info("%s other Wanted item(s) come again once those are done" % already_searched)
                    logger.info("Completed Queueing API Search scan")
                    return {
                        "status": "QUEUED",
                        "queued_count": queued_count,
                        "error_count": error_count,
                        "run_id": acquisition_run_id,
                    }
            finally:
                if backlog_held:
                    release_pass()
        else:
            try:
                if exclusive:
                    runtime.current().search_lock.acquire()
                result, smode, oneoff = _search_source_for_issue(issueid, entity_type=entity_type)
                if result is None:
                    logger.fdebug("Unable to locate IssueID - you probably should delete/refresh the series.")
                    return

                is_volume = "SeriesStatus" in result
                if is_volume:
                    if not manual and (result["Status"] or result["SeriesStatus"] == "Paused"):
                        logger.fdebug("Volume %s is grabbed, here, ignored or paused: not searching it" % issueid)
                        return {"status": "BLOCKED", "reason": "volume is not wanted"}
                elif not manual:
                    if smode == "story_arc":
                        issnumb = result["IssueNumber"]
                    else:
                        issnumb = result["Issue_Number"]
                    checkit = searchforissue_checker(
                        issueid if smode == "story_arc" else result["IssueID"],
                        result["ReleaseDate"],
                        result["IssueDate"],
                        result["DigitalDate"],
                        {
                            "ComicName": result["ComicName"],
                            "Issue_Number": issnumb,
                            "ComicID": result["ComicID"],
                            "entity_type": {"want_ann": "annual", "story_arc": "story_arc"}.get(smode, "issue"),
                        },
                    )
                    if checkit["status"] is False:
                        logger.fdebug(
                            "Issue is already in a Downloaded / Snatched status. If this is"
                            " still wanted, perform a Manual search or mark issue as Skipped"
                            " or Wanted."
                        )
                        return {"status": "BLOCKED", "reason": "already downloaded or snatched"}

                allow_packs = False
                ComicID = result["ComicID"]
                content_type = "comic"
                manga_chapter_number = None
                manga_volume_number = None
                if smode == "story_arc":
                    ComicName = result["ComicName"]
                    Comicname_filesafe = common_strings.filesafe(ComicName)
                    SeriesYear = result["SeriesYear"]
                    IssueNumber = result["IssueNumber"]
                    Publisher = result["Publisher"]
                    AlternateSearch = None
                    UseFuzzy = None
                    ComicVersion = result["Volume"]
                    SARC = result["StoryArc"]
                    IssueArcID = issueid
                    actissueid = result["IssueID"]
                    IssueDate = result["IssueDate"]
                    StoreDate = result["ReleaseDate"]
                    DigitalDate = result["DigitalDate"]
                    booktype = result["Type"]
                    ignore_booktype = False
                elif smode == "pullwant":
                    ComicName = result["COMIC"]
                    Comicname_filesafe = common_strings.filesafe(ComicName)
                    SeriesYear = result["seriesyear"]
                    IssueNumber = result["ISSUE"]
                    Publisher = result["PUBLISHER"]
                    AlternateSearch = None
                    UseFuzzy = None
                    ComicVersion = result["volume"]
                    SARC = None
                    IssueArcID = None
                    actissueid = issueid
                    IssueDate = result["SHIPDATE"]
                    StoreDate = IssueDate
                    DigitalDate = "0000-00-00"
                    booktype = result["format"]
                    ignore_booktype = False
                else:
                    comic = db.select_one(select(comics).where(comics.c.ComicID == ComicID))
                    content_type = "manga" if series_kind.is_manga(comic) else "comic"
                    if content_type == "manga":
                        manga_row = db.select_one(
                            select(issues.c.ChapterNumber, issues.c.VolumeNumber).where(issues.c.IssueID == issueid)
                        )
                        # Best-effort enrichment: a Series whose ledger row is
                        # missing or does not carry these columns must still be
                        # searched (by issue number), never fail outright.
                        manga_keys = set(manga_row.keys()) if manga_row is not None else set()
                        if is_volume:
                            manga_volume_number = result["VolumeNumber"]
                        if "ChapterNumber" in manga_keys:
                            manga_chapter_number = manga_row["ChapterNumber"]
                        if "VolumeNumber" in manga_keys:
                            manga_volume_number = manga_row["VolumeNumber"]
                    if smode == "want_ann":
                        ComicName = result["ReleaseComicName"]
                        Comicname_filesafe = None
                        AlternateSearch = None
                    else:
                        ComicName = comic["ComicName"]
                        Comicname_filesafe = comic["ComicName_Filesafe"]
                        AlternateSearch = comic["AlternateSearch"]
                    SeriesYear = comic["ComicYear"]
                    IssueNumber = result["Issue_Number"]
                    Publisher = comic["ComicPublisher"]
                    UseFuzzy = comic["UseFuzzy"]
                    ComicVersion = comic["ComicVersion"]
                    IssueDate = result["IssueDate"]
                    StoreDate = result["ReleaseDate"]
                    DigitalDate = result["DigitalDate"]
                    SARC = None
                    IssueArcID = None
                    actissueid = issueid
                    booktype = comic["Type"]
                    if comic["Corrected_Type"] is not None and comic["Type"] != comic["Corrected_Type"]:
                        booktype = comic["Corrected_Type"]
                    ignore_booktype = bool(comic["IgnoreType"])
                    if any([comic["AllowPacks"] == 1, comic["AllowPacks"] == "1"]):
                        allow_packs = True
                    if smode == "want":
                        from comicarr.app.manga.acquisition import comicvine_volume_number

                        comicvine_volume = comicvine_volume_number(comic, result)
                        if comicvine_volume is not None:
                            manga_volume_number = comicvine_volume
                            booktype = "Manga"

                IssueYear = SeriesYear
                for release_date in (StoreDate, IssueDate):
                    if release_date not in (None, "", "None", "0000-00-00"):
                        IssueYear = str(release_date)[:4]
                        break

                foundNZB, prov = search_init(
                    ComicName,
                    IssueNumber,
                    str(IssueYear),
                    SeriesYear,
                    Publisher,
                    IssueDate,
                    StoreDate,
                    actissueid,
                    AlternateSearch,
                    UseFuzzy,
                    ComicVersion,
                    SARC=SARC,
                    IssueArcID=IssueArcID,
                    smode=smode,
                    rsschecker=rsschecker,
                    ComicID=ComicID,
                    filesafe=Comicname_filesafe,
                    allow_packs=allow_packs,
                    oneoff=oneoff,
                    manual=manual,
                    digitaldate=DigitalDate,
                    booktype=booktype,
                    ignore_booktype=ignore_booktype,
                    content_type=content_type,
                    chapter_number=(None if manga_chapter_number in (None, "") else str(manga_chapter_number)),
                    volume_number=(None if manga_volume_number in (None, "") else str(manga_volume_number)),
                    evaluator=evaluator,
                )
                if manual is True:
                    return foundNZB
                if foundNZB["status"] is True:
                    logger.fdebug("I found %s #%s" % (ComicName, IssueNumber))
                return foundNZB

            except Exception as err:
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
                    "comicname": result["ComicName"],
                    "issuenumber": issnumb if smode == "story_arc" else result["Issue_Number"],
                    "issueid": result["IssueID"],
                    "comicid": result["ComicID"],
                    "smode": smode,
                    "booktype": booktype,
                }

                configured.log_that_exception(except_line)

                logger.exception(tracebackline)

            finally:
                if exclusive:
                    runtime.current().search_lock.release()
    else:
        if rsschecker:
            logger.warn("There are no search providers enabled atm - not performing an RSS check for obvious reasons")
        else:
            logger.warn("There are no search providers enabled atm - not performing an Force Check for obvious reasons")
    return


def searchIssueIDList(issuelist):
    if search_providers_available(runtime.current().config):
        for issueid in issuelist:
            comicname = None
            entity_type = "issue"
            issue = db.select_one(select(issues).where(issues.c.IssueID == issueid))
            if issue is None:
                annual_issue = db.select_one(
                    select(annuals).where((annuals.c.IssueID == issueid) & (annuals.c.Deleted != 1))
                )
                if annual_issue is not None:
                    issue = annual_issue
                    entity_type = "annual"
                else:
                    issue = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == issueid))
                    if issue is not None:
                        comicname = issue["ComicName"]
                        seriesyear = issue["SeriesYear"]
                        booktype = issue["Type"]
                        issuenumber = issue["IssueNumber"]
                    else:
                        logger.warn(
                            "Unable to determine IssueID - perhaps you need to"
                            " delete/refresh series? Skipping this entry: %s" % issueid
                        )
                        continue

            if any([issue["Status"] == "Downloaded", issue["Status"] == "Snatched"]):
                logger.fdebug(
                    "Issue is already in a Downloaded / Snatched status. If this is"
                    " still wanted, perform a Manual search or mark issue as Skipped"
                    " or Wanted."
                )
                continue

            if comicname is None:
                comic = db.select_one(select(comics).where(comics.c.ComicID == issue["ComicID"]))
                comicname = comic["ComicName"]
                seriesyear = comic["ComicYear"]
                booktype = comic["Type"]
                issuenumber = issue["Issue_Number"]

                if comic["Corrected_Type"] is not None and comic["Type"] != comic["Corrected_Type"]:
                    booktype = comic["Corrected_Type"]

            from comicarr.app.search.commands import enqueue_search_command

            enqueue_search_command(
                {
                    "comicname": comicname,
                    "seriesyear": seriesyear,
                    "issuenumber": issuenumber,
                    "issueid": issue["IssueID"],
                    "comicid": issue["ComicID"],
                    "booktype": booktype,
                    "entity_type": entity_type,
                },
                trigger="issue_list",
            )

        logger.info("Completed queuing of search request.")
    else:
        logger.warn(
            "There are no search providers enabled atm - not performing the requested search for obvious reasons"
        )


def nzbname_create(provider, title=None, info=None):
    """
    The nzbname here is used when post-processing.
    It searches nzblog which contains the nzbname to pull out the IssueID and start the
    post-processing. It is also used to keep the hashinfo for the nzbname in case it
    fails downloading, and then it will get put into the failed db for future exclusions
    """
    nzbname = None

    if runtime.current().use_blackhole:
        if os.path.exists(runtime.current().config.BLACKHOLE_DIR):
            ComicName = info[0]["ComicName"]
            IssueNumber = info[0]["IssueNumber"]
            comyear = info[0]["comyear"]
            BComicName = re.sub(r"[\:\,\/\?\']", "", str(ComicName))
            Bl_ComicName = re.sub(r"[\&]", "and", str(BComicName))
            if IssueNumber is not None:
                if "\xbd" in IssueNumber:
                    str_IssueNumber = "0.5"
                elif "\xbc" in IssueNumber:
                    str_IssueNumber = "0.25"
                elif "\xbe" in IssueNumber:
                    str_IssueNumber = "0.75"
                elif "\u221e" in IssueNumber:
                    str_IssueNumber = "infinity"
                else:
                    str_IssueNumber = IssueNumber
                nzbline = "%s.%s.(%s)"
            else:
                str_IssueNumber = ""
                nzbline = "%s%s(%s)"
            nzbname = nzbline % (
                re.sub(" ", ".", str(Bl_ComicName)),
                str_IssueNumber,
                comyear,
            )

            logger.fdebug("nzb name to be used for post-processing is : %s" % nzbname)

    elif "DDL" in provider:
        nzbname = re.sub(r"\s{2,}", " ", safe_remote_filename(title)).strip()
        nzbname = re.sub(" ", ".", nzbname)
        nzbname = re.sub(r"\&amp;|(amp;)|amp;|\&", "and", nzbname)
        nzbname = re.sub(r"[\,\:\?\']", "", nzbname)
        if nzbname.lower().endswith(".torrent"):
            nzbname = re.sub(".torrent", "", nzbname)

    else:
        logger.fdebug("[SEARCHER] entry[title]: %s" % title)
        nzbname = re.sub(r"\&amp;|(amp;)|amp;|\&", "and", title)
        nzbname = re.sub(r"[\,\:\?\'\+]", "", nzbname)
        nzbname = re.sub(r"[\(\)]", " ", nzbname)
        logger.fdebug("[SEARCHER] nzbname (remove chars): %s" % nzbname)
        nzbname = re.sub(".cbr", "", nzbname).strip()
        nzbname = re.sub(".cbz", "", nzbname).strip()
        nzbname = re.sub(r"[\.\_]", " ", nzbname).strip()
        nzbname = re.sub(r"\s+", " ", nzbname)
        logger.fdebug("[SEARCHER] nzbname : %s" % nzbname)
        nzbname = re.sub(r"\s", ".", nzbname)
        pattern = re.compile(r"\W\d{1,3}\/\d{1,3}\W")
        match = pattern.search(nzbname)
        if match:
            nzbname = re.sub(match.group(), "", nzbname).strip()
        logger.fdebug("[SEARCHER] end nzbname: %s" % nzbname)

    if nzbname is None:
        return None
    else:
        try:
            nzbname = safe_remote_filename(nzbname)
        except ValueError as e:
            logger.warn("[SEARCHER] Refusing unsafe remote artifact name: %s" % e)
            return None
        logger.fdebug("nzbname used for post-processing: %s" % nzbname)
        return nzbname


def _nzb_cache_path(cache_dir, nzbname):
    """Return the cache path as a legacy-compatible string for client APIs."""
    return str(resolve_remote_artifact_path(cache_dir, nzbname))


def _configured_torrent_handoff_route():
    if runtime.current().use_utorrent:
        return "utorrent"
    if runtime.current().use_rtorrent:
        return "rtorrent"
    if runtime.current().use_transmission:
        return "transmission"
    if runtime.current().use_deluge:
        return "deluge"
    if runtime.current().use_qbittorrent:
        return "qbittorrent"
    if runtime.current().use_watchdir:
        return "watchdir"
    return "unknown"


def searcher(
    nzbprov,
    nzbname,
    comicinfo,
    link,
    IssueID,
    ComicID,
    tmpprov,
    directsend=None,
    newznab=None,
    torznab=None,
    rss=None,
    provider_stat=None,
):
    alt_nzbname = None
    ComicName = comicinfo[0]["ComicName"]
    IssueNumber = comicinfo[0]["IssueNumber"]
    comyear = comicinfo[0]["comyear"]
    oneoff = comicinfo[0]["oneoff"]
    nzbid = comicinfo[0]["nzbid"]
    if type(link) != str:
        link = link["link"]
    try:
        SARC = comicinfo[0]["SARC"]
    except Exception:
        SARC = None
    try:
        IssueArcID = comicinfo[0]["IssueArcID"]
    except Exception:
        IssueArcID = None

    if IssueArcID is not None and IssueID is not None and not _library_lists_issue(IssueID):
        # Only the arc knows this issue, so the download carries the arc's id and is filed by it.
        IssueID = None

    journal_issueid = IssueID if IssueID is not None else IssueArcID
    from comicarr.app.downloads import journal as pipeline_journal

    journal_payload = {
        "issueid": journal_issueid,
        "comicid": ComicID,
        "provider": tmpprov,
        "nzbname": nzbname,
        "comicname": ComicName,
        "issuenumber": IssueNumber,
    }
    if comicinfo[0].get("manual_grab"):
        journal_payload["picked"] = True
    journal_release_key = pipeline_journal.release_key(
        journal_issueid,
        tmpprov,
        nzbname=nzbname,
        discriminant=nzbid or nzbname or journal_payload,
    )
    journal_managed = False

    logger.info(
        "[nzbprov:%s] provider_stat:%s"
        % (
            nzbprov,
            provider_stat,
        )
    )

    logger.fdebug("issues match!")
    if comicinfo[0]["pack"] is True:
        if "0-Day Comics Pack" not in comicinfo[0]["ComicName"]:
            logger.info(
                "Found %s (%s) issue: %s using %s within a pack containing issues %s"
                % (
                    ComicName,
                    comyear,
                    IssueNumber,
                    tmpprov,
                    comicinfo[0]["pack_numbers"],
                )
            )
        else:
            logger.info("Found %s using %s for %s" % (ComicName, tmpprov, comicinfo[0]["IssueDate"]))
    else:
        if any([oneoff is True, IssueID is None]):
            logger.fdebug("ComicName: %s" % ComicName)
            logger.fdebug("Issue: %s" % IssueNumber)
            logger.fdebug("Year: %s" % comyear)
            logger.fdebug("IssueDate: %s" % comicinfo[0]["IssueDate"])
        if IssueNumber is None:
            logger.info("Found %s (%s) using %s" % (ComicName, comyear, tmpprov))
        else:
            logger.info("Found %s (%s) #%s using %s" % (ComicName, comyear, IssueNumber, tmpprov))

    logger.fdebug("link given by: %s" % nzbprov)

    # Interactive Search may still take it: that is somebody's own choice.
    if not comicinfo[0].get("manual_grab") and grabs.was_stopped(journal_issueid, tmpprov, nzbid, nzbname):
        logger.info("[%s] Skipping %s: its download was stopped under Activity." % (tmpprov, nzbname))
        return "downloadchk-fail"

    # A blackhole name says nothing about the release, and a repaired post at GetComics keeps its title.
    named = not ("DDL" in nzbprov or runtime.current().use_blackhole)
    if not comicinfo[0].get("manual_grab") and grabs.was_refused(
        journal_issueid, tmpprov, nzbid, nzbname if named else None
    ):
        logger.info("[%s] Skipping %s: what it held did not fit the issue." % (tmpprov, nzbname))
        return "downloadchk-fail"

    if (
        comicinfo[0]["pack"] is True
        and not comicinfo[0].get("manual_grab")
        and grabs.pack_rests(journal_issueid, tmpprov, nzbid, nzbname, comicinfo[0].get("pack_numbers"))
    ):
        logger.info("[%s] Skipping %s: this pack failed, was stopped or lacks issues." % (tmpprov, nzbname))
        return "downloadchk-fail"

    if (
        nzbprov == "DDL(GetComics)"
        and not comicinfo[0].get("manual_grab")
        and grabs.direct_download_rests(journal_issueid, nzbid)
    ):
        logger.info("[%s] Skipping %s for now: its download keeps failing." % (tmpprov, nzbname))
        return "downloadchk-fail"

    if (
        (provider_stat or {}).get("type") == "torznab"
        and not comicinfo[0].get("manual_grab")
        and grabs.torrent_does_not_go_on(journal_release_key, nzbname)
    ):
        logger.info("[%s] Skipping %s: it is stuck in the torrent client." % (tmpprov, nzbname))
        return "downloadchk-fail"

    # The blackhole name is built from the series and the issue, so it says nothing about the release.
    if (
        "DDL" not in nzbprov
        and (provider_stat or {}).get("type") != "torznab"
        and not runtime.current().use_blackhole
        and not comicinfo[0].get("manual_grab")
        and next_release.is_put_aside(journal_issueid, tmpprov, nzbid, nzbname)
    ):
        logger.info("[%s] Skipping %s: its download failed before." % (tmpprov, nzbname))
        return "downloadchk-fail"

    if runtime.current().config.FAILED_DOWNLOAD_HANDLING:
        logger.info("nzbid: %s" % nzbid)
        logger.info("IssueID: %s" % IssueID)
        logger.info("oneoff: %s" % oneoff)
        if all([nzbid is not None and nzbid != "", IssueID is not None, oneoff is False]):
            # Only a usenet release is also checked by name: a torrent under another
            # ID is another torrent, a DDL mark stores the file name, and the
            # blackhole name is built from the series and issue, not the release.
            checked_by_name = not any(
                [
                    runtime.current().use_blackhole,
                    (provider_stat or {}).get("type") == "torznab",
                    "DDL" in nzbprov,
                ]
            )
            call_the_fail = failed.FailedProcessor(
                nzb_name=nzbname if checked_by_name else None,
                id=nzbid,
                issueid=IssueID,
                comicid=ComicID,
                prov=tmpprov,
            )
            check_the_fail = call_the_fail.failed_check()
            if check_the_fail == "Failed":
                logger.fdebug("[FAILED_DOWNLOAD_CHECKER] [%s] Marked as a bad download : %s" % (tmpprov, nzbid))
                return "downloadchk-fail"
            elif check_the_fail == "Good":
                logger.fdebug(
                    "[FAILED_DOWNLOAD_CHECKER] This is not in the failed downloads"
                    " list. Will continue with the download."
                )
        else:
            logger.fdebug(
                "[FAILED_DOWNLOAD_CHECKER] Failed download checking is not available"
                " for one-off downloads atm. Fixed soon!"
            )

    if link and all(
        [
            provider_stat["type"] != "torznab",
            "DDL" not in nzbprov,
        ]
    ):
        logger.info("nzbprov: %s" % nzbprov)
        logger.info("provider_stat: %s" % (provider_stat,))
        nzbhydra = False
        payload = None
        headers = {"User-Agent": str(runtime.current().user_agent)}
        if provider_stat["type"] == "newznab":
            if provider_stat["type"] == "newznab":
                host_newznab = newznab[1].rstrip()
                if host_newznab[len(host_newznab) - 1 : len(host_newznab)] != "/":
                    host_newznab_fix = str(host_newznab) + "/"
                else:
                    host_newznab_fix = host_newznab

                if "searchresultid" in link:
                    logger.fdebug("NZBHydra V1 url detected. Adjusting...")
                    nzbhydra = True
                else:
                    apikey = newznab[3].rstrip()
                    if rss == "yes":
                        uid = newznab[4].rstrip()
                        payload = {"r": str(apikey)}
                        if uid is not None:
                            payload["i"] = uid
                    # The flag is stored as "1"/"0"; bool("0") is True.
                    verify = str(newznab[2]).strip().lower() in ("1", "true", "yes", "on")

            if nzbhydra is True:
                down_url = link
                verify = False
            elif "https://cdn." in link:
                down_url = host_newznab_fix + "api"
                logger.fdebug("Re-routing incorrect RSS URL response for NZBGeek to correct API")
                payload = {"t": "get", "id": str(nzbid), "apikey": str(apikey)}
            else:
                down_url = link

        else:
            down_url = link
            headers = None
            verify = False

        if payload is None:
            tmp_url = down_url
            tmp_url_st = tmp_url.find("apikey=")
            if tmp_url_st == -1:
                tmp_url_st = tmp_url.find("r=")
                tmp_line = tmp_url[: tmp_url_st + 2]
            else:
                tmp_line = tmp_url[: tmp_url_st + 7]
            tmp_line += "xYOUDONTNEEDTOKNOWTHISx"
            tmp_url_en = tmp_url.find("&", tmp_url_st)
            if tmp_url_en == -1:
                tmp_url_en = len(tmp_url)
            tmp_line += tmp_url[tmp_url_en:]
            logger.fdebug("[PAYLOAD-NONE] Download URL: %s [VerifySSL: %s]" % (tmp_line, verify))
        else:
            tmppay = payload.copy()
            tmppay["apikey"] = "YOUDONTNEEDTOKNOWTHIS"
            logger.fdebug(
                "[PAYLOAD] Download URL: %s?%s [VerifySSL: %s]" % (down_url, urllib.parse.urlencode(tmppay), verify)
            )

        if down_url.startswith("https") and verify is False:
            try:
                from requests.packages.urllib3 import disable_warnings

                disable_warnings()
            except Exception:
                logger.warn("Unable to disable https warnings. Expect some spam if using https nzb providers.")

        by_hand = bool(comicinfo[0].get("manual_grab"))
        rest = download_limits.resting(down_url)
        if rest and not by_hand:
            logger.info(
                "[%s] Skipping %s for now: the indexer accepts no download for %s more minutes."
                % (tmpprov, nzbname, math.ceil(rest / 60))
            )
            return "limit-fail"

        try:
            r = download_limits.download(
                down_url,
                lambda: get_http_session(indexer=True).get(
                    down_url, params=payload, verify=verify, headers=headers, timeout=30
                ),
                lambda answer: _retry_after_seconds(answer.headers.get("Retry-After")),
            )

        except requests.exceptions.Timeout:
            logger.warn("Timeout fetching data from %s" % tmpprov)
            return "sab-fail"
        except Exception as e:
            logger.warn("Error fetching data from %s: %s" % (tmpprov, e))
            return "sab-fail"

        logger.fdebug("Status code returned: %s" % r.status_code)
        if r.status_code == 429:
            minutes = math.ceil(download_limits.resting(down_url, r) / 60)
            logger.warn(
                "[%s] The indexer refuses the download of %s: its download limit is reached. Not asking it for a"
                " download for %s minutes." % (tmpprov, nzbname, minutes)
            )
            if not by_hand and download_limits.tell_once_a_day(down_url):
                from comicarr.app.activity import producers

                producers.emit_grab_failed(
                    IssueID, tmpprov, reason_code="download_limit_reached", reason_detail="HTTP 429"
                )
            return "limit-fail"
        try:
            filen = r.headers["x-dnzb-name"]
        except KeyError:
            filen = None

        if filen is None:
            try:
                filen = (
                    r.headers["content-disposition"][r.headers["content-disposition"].index("filename=") + 9 :]
                    .strip(";")
                    .strip('"')
                )
                if "filename*=UTF-8" in filen:
                    filen = filen[: filen.find("filename*=UTF-8")].strip()
                if filen.endswith('";'):
                    filen = re.sub(r"\"\;", "", filen).strip()
                logger.fdebug("filename within nzb: %s" % filen)
            except Exception:
                pass

        if filen is None:
            if payload is None:
                logger.error(
                    "[PAYLOAD:NONE] Unable to download nzb from link: %s [%s]"
                    % (redact_sensitive_text(down_url), redact_sensitive_text(link))
                )
            else:
                errorlink = down_url + "?" + urllib.parse.urlencode(payload)
                logger.error(
                    "[PAYLOAD:PRESENT] Unable to download nzb from link: %s [%s]"
                    % (redact_sensitive_text(errorlink), redact_sensitive_text(link))
                )
            return "link-fail" if _nzb_link_is_dead(r) else "sab-fail"
        else:
            filen = re.sub(r"\&", "and", filen)
            filen = re.sub(r"[\,\:\?\']", "", filen)
            filen = re.sub(r"[\(\)]", " ", filen)
            filen = re.sub(r"[\s\s+]", "", filen)
            logger.fdebug("[FILENAME] filename (remove chars): %s" % filen)
            filen = re.sub(".cbr", "", filen).strip()
            filen = re.sub(".cbz", "", filen).strip()
            logger.fdebug("[FILENAME] nzbname : %s" % filen)
            logger.fdebug("[FILENAME] end nzbname: %s" % filen)

            if re.sub(".nzb", "", filen.lower()).strip() != re.sub(".nzb", "", nzbname.lower()).strip():
                alt_nzbname = re.sub(".nzb", "", filen).strip()
                alt_nzbname = re.sub(r"[\s+]", " ", alt_nzbname)
                alt_nzbname = re.sub(r"[\s\_]", ".", alt_nzbname)
                logger.info(
                    "filen: %s -- nzbname: %s are not identical."
                    " Storing extra value as : %s" % (filen, nzbname, alt_nzbname)
                )

            if os.path.exists(runtime.current().config.CACHE_DIR):
                if runtime.current().config.ENFORCE_PERMS:
                    logger.fdebug(
                        "Cache Directory successfully found at : %s."
                        " Ensuring proper permissions." % runtime.current().config.CACHE_DIR
                    )
                    filechecker.setperms(runtime.current().config.CACHE_DIR, True)
                else:
                    logger.fdebug("Cache Directory successfully found at : %s" % runtime.current().config.CACHE_DIR)
            else:
                logger.fdebug(
                    "Could not locate Cache Directory, attempting to create at : %s"
                    % runtime.current().config.CACHE_DIR
                )
                try:
                    filechecker.validateAndCreateDirectory(runtime.current().config.CACHE_DIR, True)
                    logger.info(
                        "Temporary NZB Download Directory successfully created at: %s"
                        % runtime.current().config.CACHE_DIR
                    )
                except OSError:
                    raise

            if not nzbname.endswith(".nzb"):
                nzbname = nzbname + ".nzb"
            nzbpath = _nzb_cache_path(runtime.current().config.CACHE_DIR, nzbname)
            write_chunks_atomically(nzbpath, r.iter_content(chunk_size=1024))

    sent_to = None
    t_hash = None
    if runtime.current().config.ENABLE_DDL is True and "DDL" in nzbprov:
        journal_release_key = None
        journal_managed = True
        if all([IssueID is None, IssueArcID is not None]):
            tmp_issueid = IssueArcID
        else:
            tmp_issueid = IssueID

        pack_info = {
            "pack": comicinfo[0]["pack"],
            "pack_numbers": comicinfo[0]["pack_numbers"],
            "pack_issuelist": comicinfo[0]["pack_issuelist"],
        }

        if nzbprov == "DDL(GetComics)":
            ggc = getcomics.GC(issueid=tmp_issueid, comicid=ComicID)
            ggc.loadsite(nzbid, link)
            ddl_it = ggc.parse_downloadresults(nzbid, link, comicinfo, pack_info)
            tnzbprov = nzbprov
            if ddl_it.get("success") is True and not ddl_it.get("partial") and not ddl_it.get("failed_ids"):
                logger.info(
                    "[%s] Successfully snatched %s from DDL site. It is currently being queued"
                    " to download in position %s" % (tnzbprov, nzbname, runtime.current().ddl_queue.qsize())
                )
            else:
                if ddl_it.get("partial") or ddl_it.get("failed_ids"):
                    logger.warn(
                        "[%s] Incomplete DDL handoff for %s (queued=%s failed=%s); not treating as full snatch success"
                        % (
                            tnzbprov,
                            nzbname,
                            ddl_it.get("queued_ids") or [],
                            ddl_it.get("failed_ids") or [],
                        )
                    )
                else:
                    logger.info("[%s] Failed to retrieve %s from the DDL site." % (tnzbprov, nzbname))
                return "ddl-fail"
        else:
            cinfo = {
                "id": nzbid,
                "series": comicinfo[0]["ComicName"],
                "year": comicinfo[0]["comyear"],
                "size": comicinfo[0]["size"],
                "issues": comicinfo[0]["IssueNumber"],
                "issueid": tmp_issueid,
                "comicid": comicinfo[0]["ComicID"],
                "filename": comicinfo[0]["nzbtitle"],
                "oneoff": comicinfo[0]["oneoff"],
                "link": link,
                "site": nzbprov,
            }

            meganz = exs.MegaNZ(provider_stat=provider_stat)
            ddl_it = meganz.queue_the_download(cinfo, comicinfo, pack_info)
            tnzbprov = "DDL(External)"

            if ddl_it["success"] is True:
                logger.info(
                    "[%s] Successfully snatched %s from DDL site. It is currently being queued"
                    " to download in position %s" % (tnzbprov, nzbname, runtime.current().ddl_queue.qsize())
                )
            else:
                logger.info("[%s] Failed to retrieve %s from the DDL site." % (tnzbprov, nzbname))
                return "ddl-fail"

        sent_to = "is downloading it directly via %s" % tnzbprov

    elif runtime.current().use_blackhole and provider_stat["type"] != "torznab":
        logger.fdebug("Using blackhole directory at : %s" % runtime.current().config.BLACKHOLE_DIR)
        if os.path.exists(runtime.current().config.BLACKHOLE_DIR):
            try:

                def _blackhole_sender():
                    shutil.move(nzbpath, os.path.join(runtime.current().config.BLACKHOLE_DIR, nzbname))
                    return {"status": True}

                handoff.perform_handoff(
                    journal_release_key,
                    "blackhole",
                    _blackhole_sender,
                    payload=journal_payload,
                    issueid=journal_issueid,
                    provider=tmpprov,
                    nzbname=nzbname,
                )
                journal_managed = True
            except (OSError, IOError, handoff.HandoffError):
                logger.warn(
                    "Failed to move nzb into blackhole directory - check blackhole directory and/or permissions."
                )
                return "blackhole-fail"
            logger.fdebug("Filename saved to your blackhole as : %s" % nzbname)
            logger.info(
                "Successfully sent .nzb to your Blackhole directory : %s"
                % (os.path.join(runtime.current().config.BLACKHOLE_DIR, nzbname))
            )
            sent_to = "has sent it to your Blackhole Directory"

            if runtime.current().config.ENABLE_SNATCH_SCRIPT:
                if comicinfo[0]["pack"] is False:
                    pnumbers = None
                    plist = None
                else:
                    pnumbers = "|".join(comicinfo[0]["pack_numbers"])
                    plist = "|".join(comicinfo[0]["pack_issuelist"])
                snatch_vars = {
                    "nzbinfo": {
                        "link": link,
                        "id": nzbid,
                        "nzbname": nzbname,
                        "nzbpath": nzbpath,
                        "blackhole": runtime.current().config.BLACKHOLE_DIR,
                    },
                    "comicinfo": {
                        "comicname": ComicName,
                        "volume": comicinfo[0]["ComicVolume"],
                        "comicid": ComicID,
                        "issueid": IssueID,
                        "issuearcid": IssueArcID,
                        "issuenumber": IssueNumber,
                        "issuedate": comicinfo[0]["IssueDate"],
                        "seriesyear": comyear,
                    },
                    "pack": comicinfo[0]["pack"],
                    "pack_numbers": pnumbers,
                    "pack_issuelist": plist,
                    "provider": nzbprov,
                    "method": "nzb",
                    "clientmode": "blackhole",
                }

                snatchitup = snatch_script.run_snatch_script(snatch_vars)
                if snatchitup is True:
                    logger.info("Successfully submitted on-grab script as requested.")
                else:
                    logger.info("Could not Successfully submit on-grab script as requested. Please check logs...")

    elif provider_stat["type"] == "torznab":
        logger.fdebug("ComicName: %s" % ComicName)
        logger.fdebug("link: %s" % link)
        logger.fdebug("Torrent Provider: %s" % nzbprov)

        torrent_route = _configured_torrent_handoff_route()
        try:
            rcheck, _route_acceptance = handoff.perform_handoff(
                journal_release_key,
                torrent_route,
                lambda: rsscheck.torsend2client(ComicName, IssueNumber, comyear, link, nzbprov, nzbid, comicid=ComicID),
                payload=journal_payload,
                issueid=journal_issueid,
                provider=tmpprov,
                nzbname=nzbname,
            )
            journal_managed = True
        except Exception as e:
            logger.error("Torrent handoff could not be durably completed: %s" % type(e).__name__)
            return "torrent-fail"
        no_torrent = isinstance(rcheck, dict) and "dead_link" in rcheck
        if rcheck == "fail" or no_torrent:
            if runtime.current().config.FAILED_DOWNLOAD_HANDLING:
                logger.error(
                    "Unable to send torrent to client. Assuming incomplete link -"
                    " sending to Failed Handler and continuing search."
                )
                if any([oneoff is True, IssueID is None]):
                    logger.fdebug(
                        "One-off mode was initiated - Failed Download handling for : %s #%s" % (ComicName, IssueNumber)
                    )
                    comicinfo = {"ComicName": ComicName, "IssueNumber": IssueNumber}
                else:
                    comicinfo_temp = {
                        "ComicName": comicinfo[0]["ComicName"],
                        "modcomicname": comicinfo[0]["modcomicname"],
                        "IssueNumber": comicinfo[0]["IssueNumber"],
                        "comyear": comicinfo[0]["comyear"],
                    }
                    comicinfo = comicinfo_temp
                return FailedMark(
                    ComicID=ComicID,
                    IssueID=IssueID,
                    id=nzbid,
                    nzbname=nzbname,
                    prov=nzbprov,
                    oneoffinfo=comicinfo,
                    journal_release_key=journal_release_key,
                )
            else:
                logger.error(
                    "Unable to send torrent - check logs and settings (this would be"
                    " marked as a BAD torrent if Failed Handling was enabled)"
                )
                return "link-fail" if no_torrent and rcheck["dead_link"] else "torrent-fail"
        else:
            t_hash = rcheck["hash"]
            rcheck.update({"torrent_filename": nzbname})

            monitorable = torrent_monitor.configured_route() is not None
            legacy_queue_route = any([runtime.current().use_rtorrent, runtime.current().use_deluge])
            queued_for_monitoring = runtime.current().config.AUTO_SNATCH or runtime.current().config.LOCAL_TORRENT_PP
            if monitorable and runtime.current().config.AUTO_SNATCH:
                runtime.current().snatched_queue.put(
                    {
                        "issueid": IssueID,
                        "comicid": ComicID,
                        "hash": rcheck["hash"],
                        "provider": nzbprov,
                        "nzbname": nzbname,
                        "journal_release_key": journal_release_key,
                    }
                )
            elif monitorable and runtime.current().config.LOCAL_TORRENT_PP:
                runtime.current().snatched_queue.put(
                    {
                        "issueid": IssueID,
                        "comicid": ComicID,
                        "hash": rcheck["hash"],
                        "provider": nzbprov,
                        "nzbname": nzbname,
                        "journal_release_key": journal_release_key,
                    }
                )
            if not (legacy_queue_route and queued_for_monitoring):
                if runtime.current().config.ENABLE_SNATCH_SCRIPT:
                    try:
                        if comicinfo[0]["pack"] is False:
                            pnumbers = None
                            plist = None
                        else:
                            if "0-Day Comics Pack" in ComicName:
                                downloads_service.lookupthebitches(
                                    rcheck["files"],
                                    rcheck["folder"],
                                    nzbname,
                                    nzbid,
                                    nzbprov,
                                    t_hash,
                                    comicinfo[0]["IssueDate"],
                                    journal_release_key=journal_release_key,
                                    journal_managed=True,
                                )
                                pnumbers = None
                                plist = None
                            else:
                                pnumbers = "|".join(comicinfo[0]["pack_numbers"])
                                plist = "|".join(comicinfo[0]["pack_issuelist"])
                        snatch_vars = {
                            "comicinfo": {
                                "comicname": ComicName,
                                "volume": comicinfo[0]["ComicVolume"],
                                "issuenumber": IssueNumber,
                                "issuedate": comicinfo[0]["IssueDate"],
                                "seriesyear": comyear,
                                "comicid": ComicID,
                                "issueid": IssueID,
                                "issuearcid": IssueArcID,
                            },
                            "pack": comicinfo[0]["pack"],
                            "pack_numbers": pnumbers,
                            "pack_issuelist": plist,
                            "provider": nzbprov,
                            "method": "torrent",
                            "clientmode": rcheck["clientmode"],
                            "torrentinfo": rcheck,
                        }

                        snatchitup = snatch_script.run_snatch_script(snatch_vars)
                        if snatchitup is True:
                            logger.info("Successfully submitted on-grab script as requested.")
                        else:
                            logger.info(
                                "Could not Successfully submit on-grab script as requested. Please check logs..."
                            )
                    except Exception as e:
                        logger.warn("error: %s" % e)

        if runtime.current().use_watchdir is True:
            if rsscheck.has_local_watch_folder(runtime.current().config):
                sent_to = "has sent it to your local Watch folder"
            else:
                sent_to = "has sent it to your seedbox Watch folder"
        elif runtime.current().use_utorrent is True:
            sent_to = "has sent it to your uTorrent client"
        elif runtime.current().use_rtorrent is True:
            sent_to = "has sent it to your rTorrent client"
        elif runtime.current().use_transmission is True:
            sent_to = "has sent it to your Transmission client"
        elif runtime.current().use_deluge is True:
            sent_to = "has sent it to your Deluge client"
        elif runtime.current().use_qbittorrent is True:
            sent_to = "has sent it to your qBittorrent client"

    else:
        if runtime.current().use_nzbget:
            try:
                send_to_nzbget, _route_acceptance = handoff.perform_handoff(
                    journal_release_key,
                    "nzbget",
                    lambda: nzbget.submit(nzbpath),
                    payload=journal_payload,
                    issueid=journal_issueid,
                    provider=tmpprov,
                    nzbname=nzbname,
                )
                journal_managed = True
            except Exception as e:
                logger.error("NZBGet handoff could not be durably completed: %s" % type(e).__name__)
                return "nzbget-fail"
            if runtime.current().config.NZBGET_CLIENT_POST_PROCESSING is True:
                if send_to_nzbget["status"] is True:
                    send_to_nzbget["comicid"] = ComicID
                    if IssueID is not None:
                        send_to_nzbget["issueid"] = IssueID
                    else:
                        send_to_nzbget["issueid"] = IssueArcID
                    send_to_nzbget["apicall"] = True
                    send_to_nzbget["download_info"] = {"provider": nzbprov, "id": nzbid}
                    send_to_nzbget["journal_release_key"] = journal_release_key
                    send_to_nzbget["clientmode"] = "nzbget"
                    runtime.current().nzb_queue.put(send_to_nzbget)
                else:
                    logger.warn("Unable to send nzb file to NZBGet. There was an unknown parameter error")
                    return "nzbget-fail"

            if send_to_nzbget["status"] is True:
                logger.info("Successfully sent nzb to NZBGet!")
            else:
                logger.info("Unable to send nzb to NZBGet - check your configs.")
                return "nzbget-fail"
            sent_to = "has sent it to your NZBGet"

        elif runtime.current().use_sabnzbd:
            sab_params = {
                "apikey": runtime.current().config.SAB_APIKEY,
                "mode": "addfile",
                "nzbname": nzbname,
                "output": "json",
            }

            if runtime.current().config.SAB_PRIORITY:
                if runtime.current().config.SAB_PRIORITY == "Default":
                    sabpriority = "-100"
                elif runtime.current().config.SAB_PRIORITY == "Low":
                    sabpriority = "-1"
                elif runtime.current().config.SAB_PRIORITY == "Normal":
                    sabpriority = "0"
                elif runtime.current().config.SAB_PRIORITY == "High":
                    sabpriority = "1"
                elif runtime.current().config.SAB_PRIORITY == "Paused":
                    sabpriority = "-2"
            else:
                sabpriority = "0"

            sab_params["priority"] = sabpriority

            if runtime.current().config.SAB_CATEGORY:
                sab_params["cat"] = runtime.current().config.SAB_CATEGORY

            ss = sabnzbd.SABnzbd(sab_params)
            try:
                sendtosab, _route_acceptance = handoff.perform_handoff(
                    journal_release_key,
                    "sabnzbd",
                    lambda: ss.sender(nzbpath),
                    payload=journal_payload,
                    issueid=journal_issueid,
                    provider=tmpprov,
                    nzbname=nzbname,
                )
                journal_managed = True
            except Exception as e:
                logger.error("SABnzbd handoff could not be durably completed: %s" % type(e).__name__)
                return "sab-fail"
            if all(
                [
                    sendtosab["status"] is True,
                    runtime.current().config.SAB_CLIENT_POST_PROCESSING is True,
                ]
            ):
                sendtosab["comicid"] = ComicID
                if IssueID is not None:
                    sendtosab["issueid"] = IssueID
                else:
                    sendtosab["issueid"] = IssueArcID
                sendtosab["apicall"] = True
                sendtosab["download_info"] = {"provider": nzbprov, "id": nzbid}
                sendtosab["journal_release_key"] = journal_release_key
                sendtosab["clientmode"] = "sabnzbd"
                logger.info("SABnzbd accepted download id=%s" % sendtosab.get("nzo_id"))
                runtime.current().nzb_queue.put(sendtosab)
            elif sendtosab["status"] is False:
                return "sab-fail"

            sent_to = "has sent it to your SABnzbd+"
            logger.info("Successfully sent nzb file to SABnzbd")

        if runtime.current().config.ENABLE_SNATCH_SCRIPT:
            if runtime.current().use_nzbget:
                clientmode = "nzbget"
                client_id = "%s" % send_to_nzbget["NZBID"]
            elif runtime.current().use_sabnzbd:
                clientmode = "sabnzbd"
                client_id = sendtosab["nzo_id"]

            if comicinfo[0]["pack"] is False:
                pnumbers = None
                plist = None
            else:
                pnumbers = "|".join(comicinfo[0]["pack_numbers"])
                plist = "|".join(comicinfo[0]["pack_issuelist"])
            snatch_vars = {
                "nzbinfo": {
                    "link": link,
                    "id": nzbid,
                    "client_id": client_id,
                    "nzbname": nzbname,
                    "nzbpath": nzbpath,
                },
                "comicinfo": {
                    "comicname": comicinfo[0]["ComicName"].encode("utf-8"),
                    "volume": comicinfo[0]["ComicVolume"],
                    "comicid": ComicID,
                    "issueid": IssueID,
                    "issuearcid": IssueArcID,
                    "issuenumber": IssueNumber,
                    "issuedate": comicinfo[0]["IssueDate"],
                    "seriesyear": comyear,
                },
                "pack": comicinfo[0]["pack"],
                "pack_numbers": pnumbers,
                "pack_issuelist": plist,
                "provider": nzbprov,
                "method": "nzb",
                "clientmode": clientmode,
            }

            snatchitup = snatch_script.run_snatch_script(snatch_vars)
            if snatchitup is True:
                logger.info("Successfully submitted on-grab script as requested.")
            else:
                logger.info("Could not Successfully submit on-grab script as requested. Please check logs...")

    nzbname = re.sub(".nzb", "", nzbname).strip()

    return_val = {
        "nzbid": nzbid,
        "nzbname": nzbname,
        "sent_to": sent_to,
        "SARC": SARC,
        "alt_nzbname": alt_nzbname,
        "t_hash": t_hash,
        "journal_release_key": journal_release_key,
        "journal_managed": journal_managed,
    }

    if directsend is None:
        return return_val
    else:
        if alt_nzbname is None or alt_nzbname == "":
            logger.fdebug(
                "Found matching comic...preparing to send to Updater with IssueID %s"
                " and nzbname of %s [Oneoff:%s]" % (IssueID, nzbname, oneoff)
            )
            if "[RSS]" in tmpprov:
                tmpprov = re.sub(r"\[RSS\]", "", tmpprov).strip()
            snatch_record.nzblog(
                IssueID,
                nzbname,
                ComicName,
                SARC=SARC,
                IssueArcID=IssueArcID,
                id=nzbid,
                prov=tmpprov,
                oneoff=oneoff,
            )
        else:
            logger.fdebug(
                "Found matching comic...preparing to send to Updater with IssueID %s"
                " and nzbname of %s [ALTNZBNAME:%s][OneOff:%s]" % (IssueID, nzbname, alt_nzbname, oneoff)
            )
            if "[RSS]" in tmpprov:
                tmpprov = re.sub(r"\[RSS\]", "", tmpprov).strip()
            snatch_record.nzblog(
                IssueID,
                nzbname,
                ComicName,
                SARC=SARC,
                IssueArcID=IssueArcID,
                id=nzbid,
                prov=tmpprov,
                alt_nzbname=alt_nzbname,
                oneoff=oneoff,
            )
        notify_snatch(sent_to, ComicName, comyear, IssueNumber, tmpprov, False)
        return return_val


def notify_snatch(sent_to, comicname, comyear, IssueNumber, nzbprov, pack):
    """Tell the enabled notifiers about a grab. The search worker does not wait for them."""
    values = (sent_to, comicname, comyear, IssueNumber, nzbprov, pack)
    notifiers.send_later(_send_snatch, *values, keep=("grab", values))


def _send_snatch(sent_to, comicname, comyear, IssueNumber, nzbprov, pack):

    if pack is False:
        snline = "Issue snatched!"
        if IssueNumber is not None:
            snatched_name = "%s (%s) #%s" % (comicname, comyear, IssueNumber)
        else:
            snatched_name = "%s (%s)" % (comicname, comyear)
    else:
        snline = "Pack snatched!"
        snatched_name = "%s %s (%s)" % (comicname, IssueNumber, comyear)

    nzbprov = re.sub(r"\(newznab\)", "", nzbprov).strip()
    nzbprov = re.sub(r"\(torznab\)", "", nzbprov).strip()

    if runtime.current().config.PROWL_ENABLED and runtime.current().config.PROWL_ONSNATCH:
        logger.info("Sending Prowl notification")
        notifiers.attempt(
            "Prowl", lambda: notifiers.PROWL().notify(snatched_name, "Download started using %s" % sent_to)
        )
    if runtime.current().config.PUSHOVER_ENABLED and runtime.current().config.PUSHOVER_ONSNATCH:
        logger.info("Sending Pushover notification")
        notifiers.attempt(
            "Pushover",
            lambda: notifiers.PUSHOVER().notify(snline, snatched_nzb=snatched_name, prov=nzbprov, sent_to=sent_to),
        )
    if runtime.current().config.BOXCAR_ENABLED and runtime.current().config.BOXCAR_ONSNATCH:
        logger.info("Sending Boxcar notification")
        notifiers.attempt(
            "Boxcar", lambda: notifiers.BOXCAR().notify(snatched_nzb=snatched_name, sent_to=sent_to, snline=snline)
        )
    if runtime.current().config.PUSHBULLET_ENABLED and runtime.current().config.PUSHBULLET_ONSNATCH:
        logger.info("Sending Pushbullet notification")
        notifiers.attempt(
            "Pushbullet",
            lambda: notifiers.PUSHBULLET().notify(
                snline=snline,
                snatched=snatched_name,
                sent_to=sent_to,
                prov=nzbprov,
                method="POST",
            ),
        )
    if runtime.current().config.TELEGRAM_ENABLED and runtime.current().config.TELEGRAM_ONSNATCH:
        logger.info("Sending Telegram notification")
        notifiers.attempt(
            "Telegram", lambda: notifiers.TELEGRAM().notify("%s - %s - Comicarr %s" % (snline, snatched_name, sent_to))
        )
    if runtime.current().config.SLACK_ENABLED and runtime.current().config.SLACK_ONSNATCH:
        logger.info("Sending Slack notification")
        notifiers.attempt(
            "Slack",
            lambda: notifiers.SLACK().notify(
                "Snatched",
                snline,
                snatched_nzb=snatched_name,
                sent_to=sent_to,
                prov=nzbprov,
            ),
        )
    if runtime.current().config.MATTERMOST_ENABLED and runtime.current().config.MATTERMOST_ONSNATCH:
        logger.info("Sending Mattermost notification")
        notifiers.attempt(
            "Mattermost",
            lambda: notifiers.MATTERMOST().notify(
                "Snatched",
                snline,
                snatched_nzb=snatched_name,
                sent_to=sent_to,
                prov=nzbprov,
            ),
        )
    if runtime.current().config.DISCORD_ENABLED and runtime.current().config.DISCORD_ONSNATCH:
        logger.info("Sending Discord notification")
        notifiers.attempt(
            "Discord",
            lambda: notifiers.DISCORD().notify(
                "Snatched",
                snline,
                snatched_nzb=snatched_name,
                sent_to=sent_to,
                prov=nzbprov,
            ),
        )
    if runtime.current().config.EMAIL_ENABLED and runtime.current().config.EMAIL_ONGRAB:
        logger.info("Sending email notification")
        notifiers.attempt(
            "Email",
            lambda: notifiers.EMAIL().notify(
                snline + " - " + snatched_name,
                "Comicarr notification - Snatch",
                module="[SEARCH]",
            ),
        )
    if runtime.current().config.GOTIFY_ENABLED and runtime.current().config.GOTIFY_ONSNATCH:
        logger.info("Sending Gotify notification")
        notifiers.attempt(
            "Gotify",
            lambda: notifiers.GOTIFY().notify(
                "Snatched",
                snline,
                snatched_nzb=snatched_name,
                sent_to=sent_to,
                prov=nzbprov,
            ),
        )
    if runtime.current().config.MATRIX_ENABLED and runtime.current().config.MATRIX_ONSNATCH:
        logger.info("Sending Matrix notification")
        notifiers.attempt(
            "Matrix",
            lambda: notifiers.MATRIX().notify(
                "Snatched",
                snline,
                snatched_nzb=snatched_name,
                sent_to=sent_to,
                prov=nzbprov,
            ),
        )

    return


def FailedMark(IssueID, ComicID, id, nzbname, prov, oneoffinfo=None, journal_release_key=None):

    FailProcess = failed.FailedProcessor(
        issueid=IssueID,
        comicid=ComicID,
        id=id,
        nzb_name=nzbname,
        prov=prov,
        oneoffinfo=oneoffinfo,
        journal_release_key=journal_release_key,
    )
    FailProcess.markFailed()

    return "downloadchk-fail"


def check_time(last_run):
    rd = datetime.datetime.utcfromtimestamp(last_run)
    rd_now = datetime.datetime.utcfromtimestamp(time.time())
    diff = abs(rd_now - rd).total_seconds()
    return diff


def _provider_id(entry):
    """The id of a provider that has no row yet, such as one just switched on in Settings.

    Two of them with one id would overwrite each other's row, type included.
    """
    return entry[6] if len(entry) > 6 else runtime.current().provider_start_id + 1


def get_current_prov(providers):
    for k, v in providers.items():
        if v["active"] is True:
            return {k: providers[k]}

    return False


def last_run_check(write=None, check=None, provider=None):
    if check is True:
        checkout = db.select_all(select(provider_searches))
        chk = {}
        if checkout:
            if provider is not None:
                if provider == "Experimental":
                    provider = "experimental"
                for ck in checkout:
                    if provider == ck["provider"]:
                        chk[ck["provider"]] = {
                            "type": ck["type"],
                            "lastrun": ck["lastrun"],
                            "active": ck["active"],
                            "hits": ck["hits"],
                            "id": ck["id"],
                        }
                        break
            else:
                for ck in checkout:
                    ck_prov = ck["provider"]
                    if ck_prov == "Experimental":
                        ck_prov = "experimental"
                    chk[ck_prov] = {
                        "type": ck["type"],
                        "lastrun": ck["lastrun"],
                        "active": ck["active"],
                        "hits": ck["hits"],
                        "id": ck["id"],
                    }
        return chk
    else:
        writekey = list(write.keys())[0]
        if writekey == "Experimental":
            writekey = "experimental"
        writevals = write[writekey]
        vals = {
            "active": writevals["active"],
            "lastrun": writevals["lastrun"],
            "type": writevals["type"],
            "hits": writevals["hits"],
        }
        ctrls = {"provider": writekey, "id": writevals["id"]}
        db.upsert("provider_searches", vals, ctrls)


def check_the_search_delay(manual=False):
    if runtime.current().config.SEARCH_DELAY == "None" or runtime.current().config.SEARCH_DELAY is None or manual:
        pause_the_search = 30
    elif str(runtime.current().config.SEARCH_DELAY).isdigit() and manual is False:
        pause_the_search = int(runtime.current().config.SEARCH_DELAY)
    else:
        logger.warn("Check Search Delay - invalid numerical given. Force-setting to 30 seconds.")
        pause_the_search = 30
    return pause_the_search


def _honour_search_delay(nzbprov, pause_the_search, lastrun, *, review=False):
    """Sleep out the remainder of a provider's backoff window.

    Interactive review never blocks on the window (#768): the operator is
    waiting on the session, and a provider that objects to the pace answers
    with an error that surfaces as a provider failure instead.
    """

    if lastrun == 0:
        return
    diff = check_time(lastrun)
    if diff >= pause_the_search:
        logger.fdebug(
            "[PROVIDER-SEARCH-DELAY][%s] Last search took place %s seconds ago. We're clear..." % (nzbprov, int(diff))
        )
        return
    if review:
        logger.fdebug(
            "[PROVIDER-SEARCH-DELAY][%s] Interactive search - skipping the remaining %s second backoff."
            % (nzbprov, (pause_the_search - int(diff)))
        )
        return
    logger.warn(
        "[PROVIDER-SEARCH-DELAY][%s] Waiting %s seconds before we search again..."
        % (nzbprov, (pause_the_search - int(diff)))
    )
    pause_before_request(pause_the_search - int(diff))


def search_the_matrix(scarios):
    return NZB_SEARCH(
        scarios["ComicName"],
        scarios["tmp_IssueNumber"],
        scarios["ComicYear"],
        scarios["SeriesYear"],
        scarios["Publisher"],
        scarios["IssueDate"],
        scarios["StoreDate"],
        scarios["current_prov"],
        scarios["send_prov_count"],
        scarios["IssDateFix"],
        scarios["IssueID"],
        scarios["UseFuzzy"],
        scarios["newznab_host"],
        ComicVersion=scarios["ComicVersion"],
        SARC=scarios["SARC"],
        IssueArcID=scarios["IssueArcID"],
        RSS=scarios["RSS"],
        ComicID=scarios["ComicID"],
        issuetitle=scarios["issuetitle"],
        unaltered_ComicName=scarios["unaltered_ComicName"],
        oneoff=scarios["oneoff"],
        cmloopit=scarios["cmloopit"],
        manual=scarios["manual"],
        torznab_host=scarios["torznab_host"],
        digitaldate=scarios["digitaldate"],
        booktype=scarios["booktype"],
        chktpb=scarios["chktpb"],
        ignore_booktype=scarios["ignore_booktype"],
        smode=scarios["smode"],
        allow_packs=scarios.get("allow_packs"),
        manga_volume_terms=scarios.get("manga_volume_terms"),
        manga_chapter_terms=scarios.get("manga_chapter_terms"),
        evaluator=scarios.get("evaluator"),
    )


def _plain_spelling(title):
    """``title`` as release names without its signs write it, or None when the usual query finds those too.

    "Worlds Finest" for "World's Finest". An indexer lists the titles that have
    every word asked for, so each spelling finds only its own releases.
    """
    plain = re.sub(r"\s+", " ", common_strings.filesafe(title)).strip()
    if list(filter(str.isalnum, plain)) != list(filter(str.isalnum, title)):
        # Another letter makes another title: the import refuses "Asterix" for "Ast\u00e9rix".
        return None
    if re.findall(r"\w+", plain) == re.findall(r"\w+", title):
        return None
    return plain


def gen_altnames(ComicName, AlternateSearch, filesafe, smode):
    if smode == "want_ann":
        logger.fdebug("Annual/Special issue search detected. Appending to issue #")

        if all(
            [
                AlternateSearch is not None,
                AlternateSearch != "None",
                "special" not in ComicName.lower(),
            ]
        ):
            AlternateSearch += "##%s Annual" % AlternateSearch

    searchlist = []
    Altname = None
    logger.fdebug("AlternateSearch: %s" % AlternateSearch)
    if AlternateSearch is not None and AlternateSearch != "None":
        altpriority = AlternateSearch.find("!!")
        logger.fdebug("altpriority: %s" % altpriority)
        if altpriority != -1:
            altsplit = AlternateSearch.find("##", altpriority)
            logger.fdebug("altsplit: %s" % altsplit)
            if altsplit == -1:
                Altname = AlternateSearch[altpriority + 2 :]
            else:
                Altname = AlternateSearch[altpriority + 2 : altsplit]
            logger.fdebug("Altname: %s" % Altname)
            if common_strings.filesafe(Altname).lower() == common_strings.filesafe(ComicName).lower():
                logger.fdebug("Alternate search pattern is an exact match to previous query. Not recreating")
            else:
                logger.fdebug(
                    "Alternate Search Priority enabled. Using %s before %s during queries" % (Altname, ComicName)
                )
                searchlist.append({"ComicName": Altname, "unaltered_ComicName": Altname})

    searchlist.append({"ComicName": ComicName, "unaltered_ComicName": ComicName})

    if AlternateSearch is not None and AlternateSearch != "None":
        chkthealt = list(filter(None, re.split(r"[\!\!]+|[\#\#]+", AlternateSearch)))
        for AS_Alternate in chkthealt:
            if common_strings.filesafe(AS_Alternate).lower() == common_strings.filesafe(ComicName).lower():
                logger.fdebug("Alternate search pattern is an exact match to previous query. Not recreating")
                continue
            if Altname != AS_Alternate:
                logger.fdebug("Alternate Search pattern detected...re-adjusting to : %s" % AS_Alternate)
                searchlist.append({"ComicName": AS_Alternate, "unaltered_ComicName": AS_Alternate})

    plain = _plain_spelling(ComicName) if filesafe and smode != "want_ann" else None
    if plain and plain.lower() not in [entry["ComicName"].lower() for entry in searchlist]:
        searchlist.append({"ComicName": plain, "unaltered_ComicName": ComicName, "plain_spelling": True})

    logger.fdebug("searchlist: %s" % (searchlist,))
    return searchlist


def _without_accents(title, altnames):
    """One more query for "Ast\u00e9rix": "Asterix". Many indexers look for the letters as they are asked.

    Not when the library has a series of each spelling, as the release would be the other one's.
    """
    plain = " ".join(plain_letters(title).split())
    if plain == title or plain.lower() in [entry["ComicName"].lower() for entry in altnames]:
        return []
    if LibrarySpelling().of({"series_name": plain}, [title])["series_name"] != title:
        return []
    return [{"ComicName": plain, "unaltered_ComicName": title, "plain_spelling": True}]


def searchforissue_checker(issueid, storedate, issuedate, digitaldate, info):
    if issueid is not None:
        from comicarr.app.search.commands import evaluate_search_candidate
        from comicarr.app.series import queries as series_queries

        candidate = info.get("candidate") or series_queries.get_search_candidate_state(
            issueid,
            entity_type=info.get("entity_type"),
        )
        if candidate is not None:
            return evaluate_search_candidate(
                candidate,
                release_date=storedate,
                digital_date=digitaldate,
                issue_date=issuedate,
            )

        isscheck = series_service.issue_status(issueid)
        if isscheck is True:
            return {"status": False, "reason": "already downloaded/snatched"}

        if storedate == "0000-00-00" or storedate is None:
            if (
                any(
                    [
                        issuedate is None,
                        issuedate == "0000-00-00",
                    ]
                )
                and digitaldate == "0000-00-00"
            ):
                return {"status": False, "reason": "invalid date-data"}
        return {"status": True, "reason": None}
    else:
        return {"status": False, "reason": "invalid issueid"}


def _build_manga_search_terms(series_name, chapter_num, volume_num):
    """Build manga-specific search query variations.

    Volume targets search ``vNN`` and ``vol NN`` only. Chapter targets search ``cNNN`` /
    ``chapter NNN`` only. Never both — the blended frontier already chose
    which kind to look for.
    """
    from comicarr.app.manga.acquisition import search_terms_for_target
    from comicarr.app.manga.ledger import is_volume_target

    if is_volume_target(chapter_num, volume_num):
        return search_terms_for_target(series_name, {"kind": "volume", "number": volume_num})
    return search_terms_for_target(series_name, {"kind": "chapter", "number": chapter_num})


_LATIN_LETTER = re.compile(r"[A-Za-z]")


def _skip_on_usenet(name, series_name, current_prov):
    """Whether a manga alternate title is skipped on a usenet indexer.

    Usenet posts name manga in Latin script, so a Japanese, Chinese or Persian
    alternate title only adds padded queries that find nothing. The series'
    own name is always searched, and torrent indexers keep every title.
    """
    if name == series_name or _LATIN_LETTER.search(name or ""):
        return False
    return any(
        isinstance(prov, dict) and prov.get("type") in ("newznab", "experimental")
        for prov in (current_prov or {}).values()
    )


def _numbered_manga_term(name, manga_volume_terms, manga_chapter_terms):
    """Whether a query name is a generated manga volume or chapter term."""
    return name in (manga_volume_terms or ()) or name in (manga_chapter_terms or ())


# A word that release names write in two ways: "Can't" and "Cant", "Caf\u00e9" and "Cafe".
_APOSTROPHE = re.compile("['\u2019]")
# What a query has besides the title: "v03", "vol 03", "c012", "chapter 012".
_QUERY_TOKEN = re.compile(r"the|and|vol|chapter|\w?\d+(?:\.\d+)?", re.IGNORECASE)


def manga_query(name):
    """``name`` as an indexer is asked for it.

    An indexer lists the titles that have every word of the query, so a word
    with an apostrophe or an accent finds only one of its two spellings. It is
    left out when two other words remain; the results are compared with the
    whole title anyway. Otherwise it is asked in plain letters.
    """
    # "Spy \u00d7 Family" is written "Spy x Family", but "3\u00d73 Eyes" is "3x3 Eyes".
    name = re.sub("(?<!\\d)\u00d7|\u00d7(?!\\d)", " x ", name).replace("\u00d7", "x")
    words = re.sub("[\u2013\u2014]", " ", name).split()
    kept = [word for word in words if not _APOSTROPHE.search(word) and manga_parser.plain_letters(word) == word]
    of_title = [word for word in kept if len(re.sub(r"[\W_]", "", word)) > 2 and not _QUERY_TOKEN.fullmatch(word)]
    return manga_parser.plain_letters(" ".join(kept if len(of_title) > 1 else words)).replace("\u2019", "'")


def manga_volume_altnames(altnames, volume_num):
    """Rewrite a finished name list into VOLUME queries.

    Takes the list gen_altnames() produced -- the series name plus every
    alternate, already split and de-duplicated -- and replaces each entry with
    its volume query, so no pass is left searching a bare name with an issue
    number appended. Alternate titles keep their coverage: each one gets its
    own "<alt> vNN" and "<alt> vol NN" rather than being dropped.

    Returns ``(entries, terms)`` where ``terms`` maps each query back to the
    name the release will actually parse as, which is what the matcher has to
    compare against -- "<series> v01" is a query, never a series name.

    Falls back to the original list when no term can be built (an unusable
    volume number), so a series is never left unsearchable.
    """
    from comicarr.app.manga.acquisition import search_terms_for_target

    entries = []
    terms = {}
    for entry in altnames or ():
        name = entry.get("unaltered_ComicName") or entry.get("ComicName")
        for term in search_terms_for_target(name, {"kind": "volume", "number": volume_num}):
            if term in terms:
                continue
            terms[term] = name
            entries.append({"ComicName": term, "unaltered_ComicName": term})
    if not entries:
        return list(altnames or ()), {}
    logger.fdebug("[SEARCH-MANGA] Volume queries: %s" % ([e["ComicName"] for e in entries],))
    return entries, terms


def manga_chapter_altnames(altnames, series_name, terms):
    """Put the chapter queries after the series name in a finished name list.

    They are not passed through gen_altnames(), which splits on "!" and would
    turn "Example!! c023" into a query for " c023". The first two alternate
    titles in Latin letters are asked as "c023" too, and added to ``terms``.
    """
    entries = list(altnames or ())
    at = next((n for n, entry in enumerate(entries, 1) if entry["ComicName"] == series_name), 0)
    own = [term for term, name in terms.items() if name == series_name]
    entries[at:at] = [{"ComicName": term, "unaltered_ComicName": term} for term in own]
    number = own[0][len(series_name) :] if own else ""
    others = [e for e in altnames or () if e["ComicName"] != series_name and _LATIN_LETTER.search(e["ComicName"])]
    for entry in others[:2] if number else []:
        term = entry["ComicName"].strip() + number
        terms[term] = entry["ComicName"]
        entries.insert(entries.index(entry) + 1, {"ComicName": term, "unaltered_ComicName": term})
    return entries


def get_findcomiciss(IssueNumber):
    findcomiciss = IssueNumber
    if "\xbd" in IssueNumber:
        findcomiciss = "0.5"
    elif "\xbc" in IssueNumber:
        findcomiciss = "0.25"
    elif "\xbe" in IssueNumber:
        findcomiciss = "0.75"
    elif "\u221e" in IssueNumber:
        findcomiciss = "infinity"

    fcs = 0
    c_number = None
    dsp_c_alpha = None
    c_num_a4 = None
    while fcs < len(findcomiciss):
        if findcomiciss[fcs].isalpha():
            c_number = findcomiciss[:fcs].rstrip()
            break
        elif "." in findcomiciss[fcs]:
            c_number = findcomiciss[:fcs].rstrip()
            c_num_a4 = findcomiciss[fcs + 1 :].rstrip()
            if not c_num_a4.isdigit():
                dsp_c_alpha = c_num_a4
            else:
                c_number = str(c_number) + "." + str(c_num_a4)
            break
        fcs += 1
    logger.fdebug("calpha/cnumber: %s / %s" % (dsp_c_alpha, c_number))

    if c_number is None:
        c_number = findcomiciss

    if "." in c_number:
        decst = c_number.find(".")
        c_number = c_number[:decst].rstrip()

    return findcomiciss, c_number
