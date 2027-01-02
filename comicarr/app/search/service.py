#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Search domain service — provider search, RSS monitoring.

"""

import errno
import re
import time
import uuid
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from operator import itemgetter
from pathlib import Path

import requests

import comicarr
from comicarr.app.acquisition.models import DispatchState, ItemOutcome, RunState
from comicarr.app.common.filesystem import torrent_copy_folder
from comicarr.app.core import db, job_history, logger, pacing, runtime
from comicarr.app.core.tables import issues
from comicarr.app.core.workers import start_background_thread
from comicarr.app.downloads.torrent import monitor as torrent_monitor
from comicarr.app.library import filers
from comicarr.app.search import download_limits, fast_start, rss
from comicarr.app.search.commands import SearchCommand, SearchCommandError
from comicarr.app.search.queue import INTERACTIVE, LATER, GaveWay, giving_way
from comicarr.app.search.routes import classify, route_health


def find_comic(
    ctx,
    name,
    issue=None,
    type_="comic",
    mode="series",
    limit=None,
    offset=None,
    sort=None,
    content_type=None,
    read=None,
):
    """Search for comics across configured providers.

    Delegates to MangaDex for manga, or mb.findComic for comics/story arcs.
    Returns results with in_library boolean added. ``read`` is how many results a
    ComicVine search by "relevance" looks through for its first page.
    """
    from comicarr.app.search import mb

    if not name:
        return {"error": "Missing a Comic name"}

    try:
        parsed_limit = int(limit) if limit else None
        parsed_offset = int(offset) if offset else None
        parsed_read = int(read) if read else None
    except (ValueError, TypeError):
        return {"error": "Invalid pagination parameters"}

    if content_type != "manga" and type_ != "story_arc":
        from comicarr.app.search.exact_lookup import lookup, parse_identifier

        identifier = parse_identifier(name)
        if identifier:
            page_limit = parsed_limit or 1
            page_offset = parsed_offset or 0
            if page_limit < 1 or page_offset < 0:
                return {"error": "Invalid pagination parameters"}
            result = lookup(ctx, *identifier)
            if "results" in result:
                total = len(result["results"])
                result["results"] = result["results"][page_offset : page_offset + page_limit]
                result["pagination"] = {
                    "total": total,
                    "limit": page_limit,
                    "offset": page_offset,
                    "returned": len(result["results"]),
                }
            return result

    searched = "mangadex" if content_type == "manga" else mb.provider_of_series_search()
    if content_type == "manga":
        if not ctx.config or not getattr(ctx.config, "MANGADEX_ENABLED", False):
            return {"error": "MangaDex integration is not enabled"}
        from comicarr.app.manga import mangadex

        searchresults = mangadex.search_manga(name, limit=parsed_limit, offset=parsed_offset, sort=sort)
    else:
        story_arc = type_ == "story_arc"
        try:
            searchresults = mb.findComic(
                name,
                mode,
                issue=None if story_arc else issue,
                search_type="story_arc" if story_arc else None,
                limit=parsed_limit,
                offset=parsed_offset,
                sort=sort,
                content_type=None if story_arc else content_type,
                strict=True,
                read=parsed_read,
            )
        except mb.ComicVineError as e:
            logger.warn("[SEARCH] ComicVine gave no results to show: %s" % (e,))
            return {"error": mb.search_error_text(e)}

    def add_in_library(comic):
        comic["in_library"] = comic.get("haveit") != "No"
        return comic

    if isinstance(searchresults, dict) and searchresults.get("error"):
        # A provider failure (MangaDex says so with ``error``), not a no-match.
        return {"error": searchresults["error"]}
    if isinstance(searchresults, dict) and "results" in searchresults:
        searchresults["results"] = [add_in_library(c) for c in searchresults["results"]]
        return searchresults if type_ == "story_arc" else dict(searchresults, searched=searched)
    elif searchresults:
        searchresults = sorted(searchresults, key=itemgetter("comicyear", "issues"), reverse=True)
        searchresults = [add_in_library(c) for c in searchresults]
        return {"results": searchresults}
    else:
        return {"error": "Search returned no results"}


def series_search_needs_key(ctx):
    """Whether a search for a comic series would ask ComicVine, and there is no key to ask it with."""
    from comicarr.app.search import mb

    return mb.provider_of_series_search() == "comicvine" and getattr(ctx.config, "COMICVINE_API", None) in (
        None,
        "",
        "None",
    )


def find_manga(ctx, name, limit=None, offset=None, sort=None):
    """Search for manga via MAL (primary) or MangaDex (fallback)."""
    mal_ok = getattr(ctx.config, "MAL_ENABLED", False) and getattr(ctx.config, "MAL_CLIENT_ID", None)
    mdex_ok = getattr(ctx.config, "MANGADEX_ENABLED", False)
    if not ctx.config or not (mal_ok or mdex_ok):
        return {"error": "Manga integration is not enabled"}

    try:
        parsed_limit = int(limit) if limit else None
        parsed_offset = int(offset) if offset else None
    except (ValueError, TypeError):
        return {"error": "Invalid pagination parameters"}

    def add_in_library(manga):
        manga["in_library"] = manga.get("haveit") != "No"
        return manga

    mal_enabled = getattr(ctx.config, "MAL_ENABLED", False)
    mal_client_id = getattr(ctx.config, "MAL_CLIENT_ID", None)

    from comicarr.app.manga import mangadex

    if mal_enabled and mal_client_id and not (mdex_ok and mangadex.id_from(name)):
        from comicarr.app.manga import myanimelist

        try:
            searchresults = myanimelist.search_manga(name, limit=parsed_limit, offset=parsed_offset, sort=sort)
            if isinstance(searchresults, dict) and "results" in searchresults:
                searchresults["results"] = [add_in_library(m) for m in searchresults["results"]]
                return dict(searchresults, searched="myanimelist")
        except Exception as e:
            logger.error("[SEARCH] MAL search failed, falling back to MangaDex: %s" % e)

    searchresults = mangadex.search_manga(name, limit=parsed_limit, offset=parsed_offset, sort=sort)

    if isinstance(searchresults, dict) and searchresults.get("error"):
        # MangaDex failed (or MyAnimeList raised and MangaDex failed too): not a no-match.
        return {"error": searchresults["error"]}
    if isinstance(searchresults, dict) and "results" in searchresults:
        searchresults["results"] = [add_in_library(m) for m in searchresults["results"]]
        return dict(searchresults, searched="mangadex")
    return {"error": "Search returned no results"}


def add_comic(ctx, comic_id, folder=None, *, want=False, announce=False):
    """Add a comic to the watchlist via the Series add seam.

    ``announce`` narrates the add as soon as the series page has something to show.
    """
    from comicarr.app.metadata import metron, metron_limit
    from comicarr.app.series import add as series_add
    from comicarr.app.series import location as series_location

    try:
        if metron.is_metron_id(comic_id):
            cv_comicid = metron.get_cv_id(comic_id)
            if not cv_comicid:
                return {
                    "success": False,
                    "error": "Metron series %s has no ComicVine mapping - cannot add. "
                    "Try disabling Metron search and re-searching via ComicVine."
                    % metron.strip_metron_prefix(comic_id),
                }
            comic_id = cv_comicid
        try:
            location = series_location.folder_for_new_series(
                re.sub("^4050-", "", comic_id), folder, getattr(ctx, "config", None)
            )
        except series_location.SeriesLocationError as e:
            return {"success": False, "error": e.detail, "status": e.status}
        watch = {"comicid": comic_id, "comicname": None, "seriesyear": None}
        if location:
            watch["location"] = location
        if want:
            watch["want"] = True
        if announce:
            watch["announce"] = True
        series_add.queue_series_adds([watch])
    except metron_limit.MetronRefused as e:
        return {"success": False, "error": str(e), "status": 429}
    except metron_limit.MetronUnavailable as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error("[SEARCH] Error adding comic %s: %s" % (comic_id, e))
        return {"success": False, "error": "Could not queue this series. The log has the reason."}
    return {
        "success": True,
        "message": "Successfully queued adding id: %s" % comic_id,
        "comicid": comic_id,
    }


def _mangadex_mal_id(comic_id):
    """MangaDex's MyAnimeList id for ``comic_id``, or None when it has none or
    the fetch fails (the worker then reports the failed add itself)."""
    from comicarr.app.manga import mangadex

    try:
        details = mangadex.get_manga_details(comic_id)
    except Exception as e:
        logger.fdebug("[SEARCH] MangaDex details lookup failed for %s: %s" % (comic_id, e))
        return None
    mal_id = (details or {}).get("mal_id")
    return str(mal_id) if mal_id else None


def add_manga(ctx, manga_id, folder=None, *, want=False, announce=False):
    """Queue a manga add on the mass-add thread (same contract as add_comic)."""
    mal_ok = getattr(ctx.config, "MAL_ENABLED", False) and getattr(ctx.config, "MAL_CLIENT_ID", None)
    mdex_ok = getattr(ctx.config, "MANGADEX_ENABLED", False)
    if not ctx.config or not (mal_ok or mdex_ok):
        return {"success": False, "error": "Manga integration is not enabled"}

    from comicarr.app.common import series_kind
    from comicarr.app.manga.duplicates import find_existing_manga_series
    from comicarr.app.series import add as series_add
    from comicarr.app.series import location as series_location

    try:
        if series_kind.provider_of(manga_id) is series_kind.SeriesProvider.MYANIMELIST:
            comic_id = series_kind.add_prefix(manga_id, series_kind.SeriesProvider.MYANIMELIST)
            lookup_ids = {"comic_id": comic_id, "mal_id": series_kind.strip_prefix(comic_id)}
        else:
            comic_id = series_kind.add_prefix(manga_id, series_kind.SeriesProvider.MANGADEX)
            lookup_ids = {"comic_id": comic_id, "mangadex_id": series_kind.strip_prefix(comic_id)}
        try:
            existing = find_existing_manga_series(**lookup_ids)
            if not existing and "mangadex_id" in lookup_ids and mdex_ok:
                # The library may hold this work under its MyAnimeList id, which
                # only MangaDex's metadata names. The worker would refuse the
                # add as a duplicate after this call reported success, so look
                # now; get_manga_details caches, so the worker's fetch is free.
                mal_id = _mangadex_mal_id(comic_id)
                if mal_id:
                    existing = find_existing_manga_series(comic_id=comic_id, mal_id=mal_id)
        except Exception as lookup_error:
            logger.fdebug("[SEARCH] Duplicate manga lookup failed for %s: %s" % (comic_id, lookup_error))
            existing = None
        if existing:
            name = existing.get("ComicName") or existing["ComicID"]
            return {
                "success": False,
                "status": 409,
                "error": "Already in the library as %s (%s)" % (name, existing["ComicID"]),
                "comicid": existing["ComicID"],
            }
        try:
            location = series_location.folder_for_new_series(comic_id, folder, ctx.config)
        except series_location.SeriesLocationError as e:
            return {"success": False, "error": e.detail, "status": e.status}
        watch = {"comicid": comic_id, "comicname": None, "seriesyear": None}
        if location:
            watch["location"] = location
        if want:
            watch["want"] = True
        if announce:
            watch["announce"] = True
        series_add.queue_series_adds([watch])
    except Exception as e:
        logger.error("[SEARCH] Error queueing manga %s: %s" % (manga_id, e))
        return {"success": False, "error": "Could not queue this manga. The log has the reason."}
    return {
        "success": True,
        "message": "Successfully queued adding id: %s" % comic_id,
        "comicid": comic_id,
        "content_type": "manga",
    }


COMIC_PROVIDERS = ("comicvine", "metron")
MANGA_PROVIDERS = ("mangadex", "myanimelist")


def add_series_from_provider(ctx, provider, provider_id, *, want=False):
    """Add a series by provider and provider id, for a caller that already
    confirmed it (MCP ``add_series``).

    Returns ``{"success": True, "series_id", "already", "want_queued"}``; an
    existing series is not an error, it is returned with ``already: True`` and
    nothing is queued. A failure carries ``reason``: ``"unavailable"`` (the provider or the
    integration cannot be reached or gave no answer), ``"disabled"`` (the manga
    integration is off) or ``"rejected"`` (anything else, such as
    a folder Comicarr cannot use), plus ``error``.
    """
    from comicarr.app.common import series_kind
    from comicarr.app.metadata import metron, metron_limit
    from comicarr.app.series import queries as series_queries

    provider_id = str(provider_id).strip()
    if provider == "metron":
        try:
            cv_id = metron.get_cv_id(metron.METRON_ID_PREFIX + metron.strip_metron_prefix(provider_id))
        except metron_limit.MetronUnavailable as e:
            return {"success": False, "reason": "unavailable", "error": str(e)}
        except Exception as e:
            logger.error("[SEARCH] Metron lookup failed for %s: %s" % (provider_id, e))
            return {"success": False, "reason": "unavailable", "error": "Metron could not be reached."}
        if not cv_id:
            # get_cv_id answers None both for a series with no mapping and
            # without a Metron login, so this cannot say which.
            return {
                "success": False,
                "reason": "unavailable",
                "error": "Metron gave no ComicVine id for series %s: it has none, or Metron "
                "search is not set up." % provider_id,
            }
        provider, provider_id = "comicvine", str(cv_id)

    if provider == "comicvine":
        series_id = re.sub("^4050-", "", provider_id)
    elif provider == "mangadex":
        series_id = series_kind.add_prefix(provider_id, series_kind.SeriesProvider.MANGADEX)
    else:
        series_id = series_kind.add_prefix(provider_id, series_kind.SeriesProvider.MYANIMELIST)

    if series_queries.get_comic_status(series_id) is not None and not series_queries.is_failed_add_placeholder(
        series_id
    ):
        return {"success": True, "series_id": series_id, "already": True, "want_queued": False}
    if provider == "comicvine" and not (series_id.isascii() and series_id.isdecimal()):
        # The add would leave a "Fetch failed" series behind that no refresh can fill.
        return {
            "success": False,
            "reason": "rejected",
            "error": "%s is not a ComicVine series id: those are numbers." % series_id,
        }

    if provider in MANGA_PROVIDERS:
        result = add_manga(ctx, series_id, want=want)
        if not result.get("success") and result.get("comicid") and result.get("status") == 409:
            return {"success": True, "series_id": result["comicid"], "already": True, "want_queued": False}
        if not result.get("success") and "not enabled" in str(result.get("error")):
            return {
                "success": False,
                "reason": "disabled",
                "error": "Manga integration is off: turn on MangaDex or MyAnimeList in Settings.",
            }
    else:
        result = add_comic(ctx, series_id, want=want)
    if not result.get("success"):
        reason = "rejected" if result.get("status") else "unavailable"
        return {"success": False, "reason": reason, "error": result.get("error") or "The add was not queued."}
    series_id = re.sub("^4050-", "", str(result.get("comicid") or series_id))
    return {"success": True, "series_id": series_id, "already": False, "want_queued": bool(want)}


def search_issue(ctx, issue_id, *, trigger="issue_retry", entity_type=None):
    """Scoped single-issue search with the same route precheck as force_search.

    Used by needs-attention band retry / search-again (#483). Does not rewrite
    journal stage; callers stamp R9 resolution separately.
    """
    from comicarr.app.search.commands import enqueue_search_command
    from comicarr.app.series.queries import normalize_obligation_entity_type

    if issue_id in (None, "") or not str(issue_id).strip():
        return {
            "success": False,
            "status": "failed",
            "error": "Missing issue_id",
            "message": "Missing issue_id",
        }

    precheck = route_health(ctx, routes_only=True)
    if not precheck.get("success"):
        return {
            "success": False,
            "status": "blocked",
            "error": precheck.get("error"),
            "message": precheck.get("message"),
        }

    payload = {"issueid": str(issue_id).strip()}
    normalized_type = normalize_obligation_entity_type(entity_type)
    if normalized_type:
        payload["entity_type"] = normalized_type
    command = enqueue_search_command(
        payload,
        trigger=trigger,
        scope_type="issue",
        scope_id=str(issue_id).strip(),
    )
    return {
        "success": True,
        "status": "accepted",
        "run_id": command.run_id,
        "issue_id": str(issue_id).strip(),
        "message": "Search queued for issue %s" % issue_id,
    }


def force_search(ctx):
    """Trigger a full search for all wanted issues with a durable outcome."""
    from comicarr.app.acquisition.runs import RunLedger
    from comicarr.app.search import engine as search

    precheck = route_health(ctx, routes_only=True)
    if not precheck.get("success"):
        return {
            "success": False,
            "status": "blocked",
            "error": precheck.get("error"),
            "message": precheck.get("message"),
        }

    run_id = str(uuid.uuid4())
    ledger = RunLedger()
    ledger.create_run(
        run_id,
        command_kind="search",
        trigger="manual_wanted_scan",
        scope_type="wanted_backlog",
        scope_id="all",
    )
    try:
        queue_result = search.searchforissue(
            acquisition_run_id=run_id,
            acquisition_trigger="manual_wanted_scan",
        )
    except Exception as e:
        logger.error("[SEARCH] Force search failed: %s" % e)
        ledger.complete_empty_run(
            run_id,
            completion_state=RunState.FAILED,
            dispatch_state=DispatchState.ERROR,
        )
        return {
            "success": False,
            "status": "failed",
            "run_id": run_id,
            "error": "Search failed to start",
            "message": "Search failed to start",
        }

    queue_result = queue_result if isinstance(queue_result, dict) else {}
    if str(queue_result.get("status") or "").strip().upper() == "IN PROGRESS":
        ledger.complete_empty_run(
            run_id,
            completion_state=RunState.BLOCKED,
            dispatch_state=DispatchState.ERROR,
        )
        return {
            "success": False,
            "status": "blocked",
            "run_id": run_id,
            "error": "search_already_in_progress",
            "message": "Search is already running; no new Wanted items were queued",
        }

    try:
        accepted = max(0, int(queue_result.get("queued_count") or 0))
    except (TypeError, ValueError):
        accepted = 0
    try:
        handoff_errors = max(0, int(queue_result.get("error_count") or 0))
    except (TypeError, ValueError):
        handoff_errors = 0
    if accepted == 0:
        if handoff_errors:
            # Items that were saved but not queued keep the run open for a
            # handoff retry or the next restart.
            if not (ledger.get_run(run_id) or {}).get("accepted_count"):
                ledger.complete_empty_run(
                    run_id,
                    completion_state=RunState.FAILED,
                    dispatch_state=DispatchState.ERROR,
                )
            return {
                "success": False,
                "status": "failed",
                "run_id": run_id,
                "accepted": 0,
                "error": "Wanted issues could not be queued",
                "message": "Search could not queue eligible Wanted issues",
            }
        ledger.complete_empty_run(run_id)
        return {
            "success": True,
            "status": "no_match",
            "run_id": run_id,
            "accepted": 0,
            "message": "No eligible Wanted issues were queued",
        }

    ledger.record_dispatch(run_id, DispatchState.ERROR if handoff_errors else DispatchState.ACCEPTED)
    run = ledger.get_run(run_id) or {}
    if handoff_errors:
        return {
            "success": True,
            "status": "partial",
            "run_id": run_id,
            "accepted": int(run.get("accepted_count") or accepted),
            "error": "Some Wanted issues could not be queued",
            "message": "Search queued %s Wanted issue%s; %s could not be queued"
            % (accepted, "" if accepted == 1 else "s", handoff_errors),
        }
    return {
        "success": True,
        "status": "accepted",
        "run_id": run_id,
        "accepted": int(run.get("accepted_count") or accepted),
        "message": "Search queued for %s Wanted issue%s" % (accepted, "" if accepted == 1 else "s"),
    }


def force_rss(ctx):
    """Trigger an RSS feed check."""
    try:
        start_background_thread(
            rss.run_feed_check,
            args=(True,),
            name="ManualRSS",
            registry=ctx.background_workers,
        )
        return {"success": True, "message": "RSS check initiated"}
    except Exception as e:
        logger.error("[SEARCH] Error starting RSS check: %s" % e)
        return {"success": False, "error": "Failed to start RSS check: %s" % str(e)}


def get_provider_stats(ctx):
    """Preserve the provider-list response shape while sanitizing its fields."""
    return get_health(ctx)["providers"]


def get_health(ctx):
    """Get provider, route, run, worker, and maintenance health."""
    from comicarr.app.search.health import get_search_health

    return get_search_health(
        ctx.config,
        provider_blocklist=getattr(ctx, "provider_blocklist", None) or runtime.current().provider_blocklist,
    )


def _attempt_status(state):
    if state == ItemOutcome.ACCEPTED.value:
        return "queued"
    if state == ItemOutcome.RUNNING.value:
        return "searching"
    return state


def get_run(ctx, run_id, include_items=True):
    """Return a durable search run without exposing provider request data."""
    from comicarr.app.acquisition.runs import RunLedger
    from comicarr.app.search.commands import queue_priority_for_trigger

    ledger = RunLedger()
    run = ledger.get_run(run_id)
    if run is None or run["command_kind"] != "search":
        return {"success": False, "error": "search run not found", "status_code": 404}
    items = ledger.list_items(run_id) if include_items else []
    active_priorities = {
        item.get("queue_priority", queue_priority_for_trigger(run["trigger"]))
        for item in items
        if item["state"] in {"accepted", "running"}
    }
    queue_priority = "recovery" if "recovery" in active_priorities else queue_priority_for_trigger(run["trigger"])
    return {
        "success": True,
        "run": {
            key: run[key]
            for key in (
                "run_id",
                "command_kind",
                "trigger",
                "scope_type",
                "scope_id",
                "dispatch_state",
                "completion_state",
                "accepted_count",
                "terminal_count",
                "succeeded_count",
                "no_match_count",
                "blocked_count",
                "failed_count",
                "created_at",
                "updated_at",
                "completed_at",
            )
        }
        | {"queue_priority": queue_priority},
        "items": (
            [
                {
                    "entity_type": item["entity_type"],
                    "entity_id": item["entity_id"],
                    "state": item["state"],
                    "attempt_count": item["attempt_count"],
                    "reason": item["reason"],
                    "updated_at": item["updated_at"],
                    "completed_at": item["completed_at"],
                    "queue_priority": item.get("queue_priority", queue_priority),
                    "attempt_status": _attempt_status(item["state"]),
                }
                for item in items
            ]
        ),
    }


def retry_run(ctx, run_id):
    """Redrive only search items whose durable queue handoff is still pending."""
    from comicarr.app.acquisition.runs import RunLedger
    from comicarr.app.search.commands import dispatch_pending_search_commands

    ledger = RunLedger()
    run = ledger.get_run(run_id)
    if run is None or run["command_kind"] != "search":
        return {"success": False, "error": "search run not found", "status_code": 404}
    if run["completion_state"] in {"completed", "partial", "blocked", "failed"}:
        return {
            "success": False,
            "error": "terminal search runs cannot be retried",
            "status_code": 409,
        }
    try:
        result = dispatch_pending_search_commands(run_id, ledger=ledger)
    except Exception as e:
        logger.error("[SEARCH] Search run retry failed: %s", e)
        return {"success": False, "error": "search queue handoff retry failed", "status_code": 503}
    refreshed = ledger.get_run(run_id) or run
    if result["errors"]:
        status = "partial" if result["dispatched"] else "failed"
        message = "Some search items still need queue handoff retry"
    elif result["dispatched"]:
        status = "accepted"
        message = "Search queue handoff retry accepted"
    else:
        status = "accepted"
        message = "No pending search queue handoffs remain"
    return {
        "success": not bool(result["errors"]),
        "status": status,
        "run_id": run_id,
        "dispatched": result["dispatched"],
        "errors": result["errors"],
        "message": message,
        "run": refreshed,
    }


def LoadAlternateSearchNames(seriesname_alt, comicid):
    AS_Alt = []
    Alternate_Names = {}
    alt_count = 0

    if seriesname_alt is None or seriesname_alt == "None":
        return "no results"
    else:
        chkthealt = seriesname_alt.split("##")
        for calt in chkthealt:
            AS_Alter = re.sub("##", "", calt)
            u_altsearchcomic = AS_Alter
            AS_formatrem_seriesname = re.sub(r"\s+", " ", u_altsearchcomic)
            if AS_formatrem_seriesname[:1] == " ":
                AS_formatrem_seriesname = AS_formatrem_seriesname[1:]

            AS_Alt.append({"AlternateName": AS_formatrem_seriesname})
            alt_count += 1

        Alternate_Names["AlternateName"] = AS_Alt
        Alternate_Names["ComicID"] = comicid
        Alternate_Names["Count"] = alt_count
        logger.info("AlternateNames returned:" + str(Alternate_Names))

        return Alternate_Names


class _NoCopyMade(Exception):
    """A torrent of several files could not be copied, and its originals must stay where they are."""


def _copy_files_for_post_processing(files, folder, torrent_hash):
    """Copy the comics of a torrent with several files into one folder; return the folder.

    The client's folder is often its save path, which also holds other
    torrents, so only the files the client lists are copied. There is no
    falling back to the originals: a Move import would take them away.
    """
    import contextlib
    import os
    import shutil

    comics = [path for path in files if path.lower().endswith((".cbr", ".cbz", ".cb7", ".pdf"))]
    if not folder or not comics:
        raise _NoCopyMade("the torrent client lists no comics for this torrent")
    copy_dir = os.path.join(folder, torrent_copy_folder(torrent_hash))
    partial = os.path.join(copy_dir, "copy.part")
    names = set()
    try:
        os.makedirs(copy_dir, exist_ok=True)
        for path in comics:
            # Post-processing removes the emptied folder, but not folders inside it.
            name = os.path.basename(path)
            if name.lower() in names:
                name = "%s - %s" % (os.path.basename(os.path.dirname(path)), name)
            if name.lower() in names:
                raise _NoCopyMade("the torrent holds several files named %s" % name)
            names.add(name.lower())
            shutil.copy(path, partial)
            os.replace(partial, os.path.join(copy_dir, name))
    except OSError as e:
        raise _NoCopyMade("its files could not be copied: %s" % e) from e
    finally:
        with contextlib.suppress(OSError):
            os.remove(partial)
        with contextlib.suppress(OSError):
            os.rmdir(copy_dir)  # Only succeeds when nothing was copied.
    return copy_dir


def _copy_for_post_processing(torrent_path, torrent_hash):
    """Copy a finished one-file torrent into a folder of its own; return the folder.

    Post-processing only picks up files with a comic extension, so the copy
    keeps its file name. The folder is named after the torrent's hash, so
    another torrent with the same file name cannot replace a copy that still
    waits for its import. A folder is not copied: it raises, and the caller
    falls back to the torrent's own path.

    The copy is written under another name and then renamed. A hardlink or
    softlink import leaves the earlier copy tied to the library file, so a
    later pass must not write into it, and a copy that was cut short must not
    look like a comic.
    """
    import contextlib
    import os
    import shutil

    folder, filename = os.path.split(torrent_path)
    copy_dir = os.path.join(folder, torrent_copy_folder(torrent_hash))
    partial = os.path.join(copy_dir, "copy.part")
    with contextlib.suppress(FileExistsError):
        os.mkdir(copy_dir)
    try:
        shutil.copy(torrent_path, partial)
        os.replace(partial, os.path.join(copy_dir, filename))
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(partial)
        with contextlib.suppress(OSError):
            os.rmdir(copy_dir)  # Fails, as it should, when an earlier copy is in it.
        raise
    return copy_dir


def torrentinfo(issueid=None, torrent_hash=None, download=False, monitor=False, waiting=()):
    import os
    import shlex
    import subprocess
    import sys

    from sqlalchemy import select

    from comicarr.app.common.torrent_hash import hex_info_hash
    from comicarr.app.core.tables import snatched

    if issueid:
        stmt = (
            select(
                issues.c.Issue_Number,
                issues.c.ComicName,
                issues.c.Status,
                snatched.c.Hash,
            )
            .select_from(issues.join(snatched, issues.c.IssueID == snatched.c.IssueID))
            .where(issues.c.IssueID == issueid)
        )
        cinfo = db.select_one(stmt)
        if cinfo is None:
            logger.warn("Unable to locate IssueID of : " + issueid)
            return {"snatch_status": "MONITOR ERROR"}

        if cinfo["Status"] != "Snatched" or cinfo["Hash"] is None:
            logger.warn(
                cinfo["ComicName"] + " #" + cinfo["Issue_Number"] + " is currently in a " + cinfo["Status"] + " Status."
            )
            return {"snatch_status": "MONITOR ERROR"}

        torrent_hash = cinfo["Hash"]

    logger.fdebug("Working on torrent: " + torrent_hash)
    if len(torrent_hash) == 32:
        torrent_hash = hex_info_hash(torrent_hash)

    if not len(torrent_hash) == 40:
        logger.error("Torrent hash is missing, or an invalid hash value has been passed")
        return {"snatch_status": "INVALID HASH", "error": "invalid hash"}

    snapshot = torrent_monitor.probe(torrent_hash, waiting)
    logger.fdebug("torrent_info: %s" % snapshot)

    if not snapshot.get("reachable"):
        logger.warn("torrent client unreachable for hash %s: %s" % (torrent_hash, snapshot.get("reason")))
        return {
            "snatch_status": "MONITOR ERROR",
            "error": snapshot.get("reason"),
            "client_unreachable": True,
        }

    if not snapshot.get("found"):
        logger.warn("torrent not present in client for hash %s (explicit NOT FOUND)." % torrent_hash)
        return {"snatch_status": "NOT FOUND", "hash": torrent_hash}
    else:
        torrent_info = dict(snapshot)
        torrent_status = bool(snapshot.get("completed"))
        torrent_files = snapshot.get("files") or []
        torrent_folder = snapshot.get("folder")

        def resolve_torrent_path():
            if len(torrent_files) == 1:
                return torrent_files[0]
            return torrent_folder

        def copy_torrent():
            if len(torrent_files) == 1:
                return _copy_for_post_processing(torrent_files[0], torrent_hash)
            return _copy_files_for_post_processing(torrent_files, torrent_folder, torrent_hash)

        def refuse_import(reason):
            logger.error("[TORRENT] %s was not imported: %s" % (torrent_info.get("name"), reason))
            torrent_info["error"] = str(reason)
            torrent_info["copied_filepath"] = None

        auto_snatch_script = getattr(runtime.current().config, "AUTO_SNATCH_SCRIPT", None)
        auto_snatch_ready = bool(getattr(runtime.current().config, "AUTO_SNATCH", False)) and bool(auto_snatch_script)
        local_torrent_pp = bool(getattr(runtime.current().config, "LOCAL_TORRENT_PP", False))

        if all([torrent_status is True, download is True, auto_snatch_ready]):
            logger.info("Torrent is completed and status is currently Snatched. Attempting to auto-retrieve.")
            with open(auto_snatch_script, "r") as f:
                first_line = f.readline()

            if str(auto_snatch_script).endswith(".sh"):
                shell_cmd = re.sub("#!", "", first_line)
                if shell_cmd == "" or shell_cmd is None:
                    shell_cmd = "/bin/bash"
            else:
                shell_cmd = sys.executable

            curScriptName = shell_cmd + " " + str(auto_snatch_script)
            downlocation = resolve_torrent_path()

            autosnatch_env = os.environ.copy()
            autosnatch_env["downlocation"] = downlocation.replace("'", "\\'")

            autosnatch_env["host"] = runtime.current().config.PP_SSHHOST
            autosnatch_env["port"] = runtime.current().config.PP_SSHPORT
            autosnatch_env["user"] = runtime.current().config.PP_SSHUSER
            autosnatch_env["localcd"] = runtime.current().config.PP_SSHLOCALCD
            if runtime.current().config.PP_SSHKEYFILE is not None:
                autosnatch_env["keyfile"] = runtime.current().config.PP_SSHKEYFILE
            else:
                autosnatch_env["keyfile"] = ""
            if runtime.current().config.PP_SSHPASSWD is not None:
                autosnatch_env["passwd"] = runtime.current().config.PP_SSHPASSWD
            else:
                autosnatch_env["passwd"] = ""

            script_cmd = shlex.split(curScriptName, posix=False)
            logger.fdebug("Executing command %s" % script_cmd)
            try:
                p = subprocess.Popen(
                    script_cmd,
                    env=dict(autosnatch_env),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=runtime.current().prog_dir,
                )
                out, err = p.communicate()
                logger.fdebug("Script result: %s" % out)
            except OSError as e:
                logger.warn("Unable to run extra_script: %s" % e)
                torrent_info["snatch_status"] = "SCRIPT ERROR"
                torrent_info["error"] = str(e)
            else:
                if "Access failed: No such file" in str(out):
                    logger.fdebug(
                        "Not located in location it is supposed to be in - probably has been moved by some script and I got the wrong location due to timing. Trying again..."
                    )
                    snatch_status = "IN PROGRESS"
                else:
                    snatch_status = "MONITOR COMPLETE"
                torrent_info["completed"] = torrent_status
                torrent_info["files"] = torrent_files
                torrent_info["folder"] = torrent_folder
                torrent_info["copied_filepath"] = os.path.join(
                    runtime.current().config.PP_SSHLOCALCD, torrent_info["name"]
                )
                torrent_info["snatch_status"] = snatch_status
        else:
            snatch_status = "IN PROGRESS"
            run_local_copy = monitor is True or (download is True and torrent_status is True and local_torrent_pp)
            if run_local_copy:
                if snapshot.get("client") in torrent_monitor.PAUSABLE_ROUTES:
                    pauseit = torrent_monitor.pause(torrent_hash)
                    if pauseit is False:
                        logger.warn("Unable to pause torrent - cannot run post-process on item at this time.")
                        snatch_status = "MONITOR FAIL"
                    else:
                        torrent_path = torrent_folder
                        try:
                            torrent_path = resolve_torrent_path()
                            new_filepath = copy_torrent()
                            logger.fdebug("New_Filepath: %s" % new_filepath)
                            torrent_info["copied_filepath"] = new_filepath
                        except _NoCopyMade as e:
                            refuse_import(e)
                            snatch_status = "COPY FAILED"
                        except Exception:
                            logger.warn("Unexpected Error: %s" % sys.exc_info()[0])
                            logger.warn(
                                "Unable to create temporary directory to perform meta-tagging. Processing cannot continue with given item at this time."
                            )
                            torrent_info["copied_filepath"] = torrent_path
                        finally:
                            if torrent_monitor.resume(torrent_hash) is False:
                                logger.warn(
                                    "Unable to resume torrent %s after the local copy - it may still be paused in the client."
                                    % torrent_hash
                                )
                else:
                    if torrent_status is True:
                        logger.fdebug(
                            "%s has no pause API; copying the completed torrent while it continues to seed."
                            % snapshot.get("client")
                        )
                        try:
                            torrent_path = resolve_torrent_path()
                            new_filepath = copy_torrent()
                            logger.fdebug("New_Filepath: %s" % new_filepath)
                            torrent_info["copied_filepath"] = new_filepath
                        except _NoCopyMade as e:
                            refuse_import(e)
                            snatch_status = "COPY FAILED"
                        except Exception:
                            logger.warn("Unexpected Error: %s" % sys.exc_info()[0])
                            logger.warn(
                                "Unable to create temporary directory to perform meta-tagging. Processing cannot continue with given item at this time."
                            )
                            torrent_info["copied_filepath"] = resolve_torrent_path()
                    else:
                        logger.fdebug(
                            "%s has no pause API; skipping the local copy and leaving the torrent running."
                            % snapshot.get("client")
                        )
                if (
                    download is True
                    and torrent_status is True
                    and local_torrent_pp
                    and snatch_status == "IN PROGRESS"
                    and torrent_info.get("copied_filepath")
                ):
                    snatch_status = "MONITOR COMPLETE"
            torrent_info["snatch_status"] = snatch_status

    return torrent_info


def _forget_provider_block(entry):
    try:
        runtime.current().provider_blocklist.remove(entry)
    except ValueError:
        pass  # another search, running at the same time, removed it first


def block_provider_check(site, simple=True, force=False):
    timenow = int(time.time())
    for prov in list(runtime.current().provider_blocklist):
        if prov["site"] == site:
            if force is True:
                _forget_provider_block(prov)
                try:
                    from comicarr.app.search.health import clear_route_block

                    clear_route_block(classify(site))
                except Exception as e:
                    logger.fdebug("[SEARCH] Unable to clear durable route block: %s" % e)
                if simple is True:
                    return False
                else:
                    return {"blocked": False, "remain": (int(prov["resume"]) - timenow) / 60}
            else:
                if timenow < int(prov["resume"]):
                    if simple is True:
                        return True
                    else:
                        return {"blocked": True, "remain": (int(prov["resume"]) - timenow) / 60}
                else:
                    _forget_provider_block(prov)
    if simple is True:
        return False
    else:
        return {"blocked": False, "remain": 0}


PROVIDER_DOWN_ERRNOS = frozenset(
    {
        errno.ETIMEDOUT,
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.EHOSTDOWN,
        errno.EHOSTUNREACH,
        errno.ENETDOWN,
        errno.ENETUNREACH,
    }
)


def _nested_errno(exc, depth=0):
    """Dig the OS-level errno out of a requests exception.

    requests wraps urllib3 which wraps the original OSError, so the errno is
    never on the exception we catch — it sits a few layers down in `args`,
    `__cause__` or `__context__`.
    """
    if exc is None or depth > 6:
        return None
    code = getattr(exc, "errno", None)
    if isinstance(code, int) and code:
        return code
    for nested in list(getattr(exc, "args", ()) or ()) + [exc.__cause__, exc.__context__]:
        if isinstance(nested, BaseException):
            code = _nested_errno(nested, depth + 1)
            if code is not None:
                return code
    return None


def provider_unreachable(exc):
    """True when a requests exception means the provider is down, not just unhappy.

    A rate-limit (429), an auth failure or any other HTTP error means the
    provider answered — blocklisting it for an hour is the wrong response.
    """
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None):
        return False
    code = _nested_errno(exc)
    if code is not None:
        return code in PROVIDER_DOWN_ERRNOS
    return isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))


def disable_provider(site, reason=None, delay=0, at_most=None):
    if not delay:
        if runtime.current().config.BLOCKLIST_TIMER > 0:
            delay = int(runtime.current().config.BLOCKLIST_TIMER)
        else:
            delay = 3600
    if at_most:
        delay = min(delay, at_most)
    mins = int(delay / 60) + (delay % 60 > 0)
    logger.info("Temporarily blocking provider %s for %s minutes..." % (site, mins))
    for entry in list(runtime.current().provider_blocklist):
        if entry["site"] == site:
            _forget_provider_block(entry)
    newentry = {"site": site, "resume": int(time.time()) + delay, "reason": reason}
    runtime.current().provider_blocklist.append(newentry)
    try:
        from comicarr.app.search.health import record_route_outcome

        record_route_outcome(
            classify(site),
            success=False,
            error=reason or "Provider temporarily blocked",
            blocked_until=newentry["resume"],
        )
    except Exception as e:
        logger.fdebug("[SEARCH] Unable to persist provider route failure: %s" % e)
    logger.info("provider_blocklist: %s" % runtime.current().provider_blocklist)


def ignored_publisher_check(publisher):
    if publisher is not None:
        if runtime.current().config.IGNORED_PUBLISHERS is not None and any(
            x
            for x in runtime.current().config.IGNORED_PUBLISHERS
            if any(
                [
                    x.lower() == publisher.lower(),
                    ("*" in x and re.sub(r"\*", "", x.lower()).strip() in publisher.lower()),
                ]
            )
        ):
            logger.fdebug("Ignored publisher [%s]. Ignoring this result." % publisher)
            return True
    return False


def _process_search_command(command):
    """Process one validated command or raise to the queue owner."""
    if command.issueid in runtime.current().pack_issueids_dont_queue:
        if runtime.current().pack_issueids_dont_queue[command.issueid] in runtime.current().ddl_queued:
            logger.fdebug(
                "[SEARCH-QUEUE-PACK-DETECTION] %s already queued to download via pack...Ignoring" % command.issueid
            )
            return {"status": "BLOCKED", "reason": "already queued by pack"}

    logger.fdebug("[SEARCH-QUEUE] Now loading item from search queue: %s" % command.to_mapping())
    arcid = None
    comicid = command.comicid
    issueid = command.issueid
    if "_" in issueid:
        arcid = issueid
        comicid = None
        issueid = None

    mofo = filers.FileHandlers(
        ComicID=comicid,
        IssueID=issueid,
        arcID=arcid,
        entity_type=command.entity_type,
    )
    local_check = mofo.walk_the_walk()

    if local_check["status"]:
        from comicarr.app.downloads.service import check_file_condition

        fullpath = Path(local_check["filepath"]) / local_check["filename"]
        filecondition = check_file_condition(fullpath)
        if not filecondition["status"]:
            logger.warn(f"CRC Check: File {fullpath} failed condition check ({filecondition['quality']}).  Ignoring.")
            local_check["status"] = False

    if local_check["status"] is True:
        runtime.current().pp_queue.put(
            {
                "nzb_name": local_check["filename"],
                "nzb_folder": local_check["filepath"],
                "failed": False,
                "issueid": command.issueid,
                "comicid": command.comicid,
                "apicall": True,
                "ddl": False,
                "download_info": None,
            }
        )
        return {"status": True, "source": "local"}
    engine = comicarr.app.search.engine
    with engine.older_issue_search() if command.queue_priority == LATER else nullcontext():
        return engine.searchforissue(
            command.issueid,
            manual=command.manual,
            entity_type=command.entity_type,
        )


def _search_outcome(result, held=False):
    if isinstance(result, dict):
        status = result.get("status")
        if isinstance(status, str) and status.strip().upper() == "IN PROGRESS":
            return None, "search already in progress"
        if isinstance(status, str) and status.strip().upper() == "BLOCKED":
            return ItemOutcome.BLOCKED, str(result.get("reason") or "search blocked")
        if status is True:
            return ItemOutcome.SUCCEEDED, None
        if status is False and held:
            return None, fast_start.HOLD_REASON
        if status is False and result.get("download_limited"):
            return ItemOutcome.BLOCKED, download_limits.REASON
        if status is False and result.get("rate_limited"):
            return ItemOutcome.BLOCKED, comicarr.app.search.engine.RATE_LIMITED_REASON
        if status is False and result.get("providers_blocked"):
            return ItemOutcome.BLOCKED, comicarr.app.search.engine.PROVIDERS_BLOCKED_REASON
        if status is False:
            return ItemOutcome.NO_MATCH, str(result.get("reason") or "provider returned no match")
    return ItemOutcome.FAILED, "search returned no explicit outcome"


def _safe_task_done(queue):
    try:
        queue.task_done()
    except (AttributeError, ValueError):
        pass


def _requeue_search_command(queue, command, ledger, reason, *, first=False):
    requeued = None
    if ledger and command.run_id:
        requeued = ledger.record_requeue(command.run_id, command.entity_type, command.issueid, reason=reason)
    put = queue.put_back if first else queue.put
    put(command.to_mapping())
    return requeued


# After so many starts an automatic search is not interrupted any more.
_GIVES_WAY = 1


def _whom_to_let_pass(queue, command, begun):
    """What tells an automatic search that a person waits, or None when it runs to its end.

    With several such searches in the queue it is the turn of this one all the same.
    Who asks for the very issue that is searched for waits less when this goes on than when it starts again.
    """
    someone_waits = getattr(queue, "someone_waits", None)
    if someone_waits is None or not command.run_id or command.queue_priority == INTERACTIVE:
        return None
    return None if begun >= _GIVES_WAY or someone_waits() else partial(someone_waits, besides=command.issueid)


# A search that began this often is not kept again, or a disk that is full for some
# writes only would have the providers asked for the same issue over and over.
_KEEP_THROUGH_OUTAGES = 5


def _keep_through_outage(queue, command, ledger, error):
    """Hold ``command`` and all that waits behind it until the database answers, then queue it again.

    The ledger still has it as open, so when the app stops first, the next start queues it.
    """
    logger.warn("[SEARCH-QUEUE] The database failed during the search for %s: %s" % (command.issueid, error))
    requeue = partial(
        ledger.record_requeue, command.run_id, command.entity_type, command.issueid, reason="database unavailable"
    )
    if not db.keep_trying(requeue, "The search queue"):
        # The app stops, so this does not come back.
        pacing.wait(0)
    queue.put(command.to_mapping())


def _record_search_worker_health(state, error=None):
    """Keep health telemetry best-effort so diagnostics cannot break queue ownership."""
    try:
        from comicarr.app.search.health import record_worker_heartbeat

        record_worker_heartbeat("search", state=state, error=error)
    except Exception as e:
        logger.fdebug("[SEARCH-QUEUE] Unable to persist worker heartbeat: %s" % e)


def search_queue(queue, ledger=None, maintenance=None):
    import queue as queue_module

    from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController, maintenance_retry_delay
    from comicarr.app.search import new_wanted

    worker_maintenance = maintenance
    last_heartbeat = 0.0
    _record_search_worker_health("running")

    while True:
        try:
            if fast_start.holding():
                item = queue.get_during_hold()
                if item is None:
                    pacing.wait(5)
                    raise queue_module.Empty
            else:
                item = queue.get(timeout=5)
        except queue_module.Empty:
            if time.monotonic() - last_heartbeat >= 30:
                _record_search_worker_health("idle")
                last_heartbeat = time.monotonic()
            continue

        command = command_ledger = None
        begun = 0
        try:
            if item == "exit":
                logger.info("[SEARCH-QUEUE] Cleaning up workers for shutdown")
                _record_search_worker_health("stopped")
                break

            command = SearchCommand.from_mapping(item)
            _record_search_worker_health("running")
            command_ledger = ledger
            if command.run_id:
                from comicarr.app.acquisition.runs import RunLedger

                command_ledger = command_ledger or RunLedger()

            if runtime.current().search_lock.locked():
                _requeue_search_command(queue, command, command_ledger, "search lock held")
                logger.fdebug("[SEARCH-QUEUE] Search lock held; deliberately requeued %s" % command.issueid)
                time.sleep(1)
                continue

            if command_ledger and command.run_id:
                item_state = command_ledger.get_item(command.run_id, command.entity_type, command.issueid)
                if item_state is None:
                    raise SearchCommandError("Search command references an unknown durable obligation")
                if ItemOutcome(item_state["state"]).terminal:
                    continue
                if item_state["state"] == ItemOutcome.RUNNING.value:
                    continue
                begun = item_state.get("attempt_count") or 0
                if not command_ledger.claim_item(command.run_id, command.entity_type, command.issueid):
                    continue

            try:
                if worker_maintenance is None:
                    worker_maintenance = MaintenanceController()
                with worker_maintenance.lease(
                    "search-worker",
                    work_kind="provider_search",
                    entity_type=command.entity_type,
                    entity_id=command.issueid,
                ) as lease:
                    worker_maintenance.assert_lease_current(lease)
                    started = time.monotonic()
                    run = command_ledger.get_run(command.run_id) if command_ledger and command.run_id else None
                    engine = comicarr.app.search.engine
                    feeds = engine.without_feeds() if new_wanted.skips_feeds(run) else nullcontext()
                    with feeds, giving_way(_whom_to_let_pass(queue, command, begun)):
                        result = _process_search_command(command)
            except GaveWay:
                logger.info("[SEARCH-QUEUE] %s waits, as someone asked for another issue" % command.issueid)
                _requeue_search_command(
                    queue, command, command_ledger, "a search someone asked for goes first", first=True
                )
                continue
            except Exception as e:
                if not isinstance(e, MaintenanceBlocked):
                    if command_ledger and command.run_id:
                        command_ledger.record_outcome(
                            command.run_id,
                            command.entity_type,
                            command.issueid,
                            ItemOutcome.FAILED,
                            reason=str(e),
                        )
                    logger.error("[SEARCH-QUEUE] Search command %s failed: %s" % (command.issueid, e))
                    _record_search_worker_health("failed", e)
                    continue
                requeued = _requeue_search_command(queue, command, command_ledger, str(e))
                _record_search_worker_health("blocked", e)
                pacing.wait(maintenance_retry_delay((requeued or {}).get("attempt_count", 1)))
                continue

            held = fast_start.held_since(started)
            if command.skips_hold:
                # It asked every provider that is free. Only when there was none does it wait like the others.
                held = isinstance(result, dict) and bool(result.get("rate_limited")) and fast_start.holding()
                command = replace(command, skips_hold=not held)
            outcome, outcome_reason = _search_outcome(result, held=held)
            if outcome is None:
                requeued = _requeue_search_command(queue, command, command_ledger, outcome_reason)
                pacing.wait(maintenance_retry_delay((requeued or {}).get("attempt_count", 1)))
                continue
            if command_ledger and command.run_id:
                command_ledger.record_outcome(
                    command.run_id,
                    command.entity_type,
                    command.issueid,
                    outcome,
                    reason=outcome_reason,
                )
            _record_search_worker_health("idle")
            pacing.wait(5)
        except SearchCommandError as e:
            logger.error("[SEARCH-QUEUE] Rejected malformed command: %s" % e)
            _record_search_worker_health("failed", e)
        except Exception as e:
            if command and command.run_id and begun < _KEEP_THROUGH_OUTAGES and db.is_unavailable(e):
                try:
                    _keep_through_outage(queue, command, command_ledger, e)
                    continue
                except Exception as kept:
                    e = kept
            logger.error("[SEARCH-QUEUE] Queue ownership failure; continuing worker: %s" % e)
            _record_search_worker_health("failed", e)
        finally:
            _safe_task_done(queue)


def run_scheduled_search() -> None:
    """The scheduler's "Auto-Search" job: search for every Wanted issue.

    Job status is written before and after the run. A failure is recorded as
    an Error run and re-raised so the scheduler's health listener sees it.
    """
    from comicarr.app.common import dates as common_dates

    logger.info("[SEARCH] Running Search for Wanted.")
    job_history.job_management(job="Auto-Search", current_run=common_dates.utctimestamp(), status="Running")
    runtime.current().search_status = "Running"
    try:
        comicarr.app.search.engine.searchforissue()
    except Exception as e:
        runtime.current().search_status = "Error"
        job_history.job_management(
            job="Auto-Search",
            last_run_completed=common_dates.utctimestamp(),
            status="Error",
            failure=True,
            failure_message=e,
        )
        raise
    job_history.job_management(job="Auto-Search", last_run_completed=common_dates.utctimestamp(), status="Waiting")
    runtime.current().search_status = "Waiting"
