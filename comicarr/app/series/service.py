#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Series domain service — comic CRUD, issue management, imports.

Module-level functions (not classes) — matches existing codebase style.
"""

import datetime
import json
import os
import queue
import re
import shutil
import threading

import sqlalchemy

import comicarr
from comicarr.app.acquisition.evidence import has_verified_library_file, verified_library_files
from comicarr.app.acquisition.models import AcquisitionIntent, Fulfillment
from comicarr.app.acquisition.policy import (
    EligibilityInput,
    effective_intent,
    evaluate_eligibility,
    project_legacy_state,
)
from comicarr.app.common import series_kind
from comicarr.app.common.filesystem import is_path_within_allowed_dirs
from comicarr.app.common.library_roots import is_strict_library_descendant, library_scan_dir
from comicarr.app.common.strings import filesafe, foldersafe
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, comics, issues, storyarcs, weekly
from comicarr.app.core.workers import start_background_thread
from comicarr.app.metadata.cover_thumbs import remove_thumbs
from comicarr.app.search.providers import effective_provider_plan, parse_provider_override
from comicarr.app.series import location as series_locations
from comicarr.app.series import queries as series_queries

_COMIC_SCAN_START_LOCK = threading.Lock()
_MANGA_SCAN_START_LOCK = threading.Lock()
# How long "Scan now" waits to hear how many files are still arriving.
_INBOX_LISTING_SECONDS = 2

_DISPLAY_BY_FULFILLMENT = {
    Fulfillment.RESERVED: "Reserved",
    Fulfillment.SNATCHED: "Snatched",
    Fulfillment.DOWNLOADED: "Downloaded",
    Fulfillment.ARCHIVED: "Archived",
    Fulfillment.FAILED: "Failed",
    Fulfillment.COVERED: "Covered",
}
_DISPLAY_BY_INTENT = {
    AcquisitionIntent.WANTED: "Wanted",
    AcquisitionIntent.SKIPPED: "Skipped",
    AcquisitionIntent.IGNORED: "Ignored",
}
_DATE_SOURCE_NAMES = {
    "release_date": "releaseDate",
    "digital_date": "digitalDate",
    "issue_date": "issueDate",
}


def _row_value(row, *keys):
    for key in keys:
        if key in row:
            return row[key]
    return None


def _optional_text(value):
    if value is None:
        return None
    value = str(value).strip()
    return value if value and value.lower() != "none" else None


def _display_state(projection):
    if projection.fulfillment in _DISPLAY_BY_FULFILLMENT:
        return _DISPLAY_BY_FULFILLMENT[projection.fulfillment]
    if projection.intent in _DISPLAY_BY_INTENT:
        return _DISPLAY_BY_INTENT[projection.intent]
    if projection.fulfillment is Fulfillment.MISSING:
        # Wanted, released or not: effective_intent has taken out what is not.
        return "Missing"
    return "Unknown"


def _stored_location(row):
    return _optional_text(_row_value(row, "location", "Location"))


def project_issue_state(
    row,
    *,
    series_status,
    today=None,
    annual=False,
    series_location=None,
    retained_locations=(),
    verified_file=None,
):
    """Return one canonical intent, fulfillment, eligibility, and UI projection.

    ``verified_file`` is the file check's answer when the caller already has it.
    """
    values = dict(row)
    legacy_status = _row_value(values, "status", "Status")
    acquisition_intent = _row_value(values, "acquisitionIntent", "AcquisitionIntent")
    projection = project_legacy_state(acquisition_intent, legacy_status)
    intent = effective_intent(projection, legacy_status)

    fulfillment = projection.fulfillment
    if verified_file is None:
        verified_file = has_verified_library_file(series_location, _stored_location(values), retained_locations)
    if verified_file and fulfillment is not Fulfillment.ARCHIVED:
        fulfillment = Fulfillment.DOWNLOADED
        evidence = "verified_location"
    elif fulfillment is Fulfillment.DOWNLOADED:
        fulfillment = Fulfillment.UNKNOWN
        evidence = "unverified_downloaded"
    elif legacy_status is not None and str(legacy_status).strip():
        evidence = "legacy_status"
    else:
        evidence = "none"

    normalized_series_status = str(series_status or "").strip().lower()
    decision = evaluate_eligibility(
        EligibilityInput(
            series_active=normalized_series_status in {"active", "loading", "paused"},
            paused=normalized_series_status == "paused",
            intent=intent,
            fulfillment=fulfillment,
            release_date=_row_value(values, "releaseDate", "ReleaseDate"),
            digital_date=_row_value(values, "digitalDate", "DigitalDate"),
            issue_date=_row_value(values, "issueDate", "IssueDate"),
        ),
        today=today,
    )
    display_state = _display_state(projection.__class__(intent, fulfillment, projection.intent_is_explicit))
    owned = fulfillment.is_owned
    in_flight = fulfillment.is_in_flight
    covered = fulfillment is Fulfillment.COVERED
    missing = not owned and not in_flight and not covered
    monitored = intent not in {AcquisitionIntent.SKIPPED, AcquisitionIntent.IGNORED}
    selected_date = decision.selected_date.isoformat() if decision.selected_date else None
    date_source = _DATE_SOURCE_NAMES.get(decision.date_source, decision.date_source)

    values.update(
        {
            "legacyStatus": legacy_status,
            "rawAcquisitionIntent": acquisition_intent,
            "acquisitionIntent": projection.intent.value,
            "intentExplicit": projection.intent_is_explicit,
            "fulfillment": fulfillment.value,
            "fulfillmentEvidence": evidence,
            "displayState": display_state,
            "eligible": decision.eligible,
            "eligibilityReason": decision.reason,
            "eligibilityDate": selected_date,
            "eligibilityDateSource": date_source,
            "eligibility": {
                "eligible": decision.eligible,
                "reason": decision.reason,
                "date": selected_date,
                "source": date_source,
            },
            "owned": owned,
            "covered": covered,
            "physicalOwned": bool(verified_file),
            "archived": fulfillment is Fulfillment.ARCHIVED,
            "inFlight": in_flight,
            "missing": missing,
            "monitored": monitored,
            "future": decision.reason == "future",
            "deferred": missing and not decision.eligible,
            "annual": bool(annual),
        }
    )
    return values


def _issue_summary(projected):
    total = len(projected)
    owned = sum(bool(row["owned"]) for row in projected)
    return {
        "total": total,
        "issues": sum(not row["annual"] for row in projected),
        "annuals": sum(bool(row["annual"]) for row in projected),
        "owned": owned,
        "covered": sum(bool(row.get("covered")) for row in projected),
        "physicalOwned": sum(bool(row["physicalOwned"]) for row in projected),
        "archived": sum(bool(row["archived"]) for row in projected),
        "inFlight": sum(bool(row["inFlight"]) for row in projected),
        "missing": sum(bool(row["missing"]) for row in projected),
        "monitored": sum(bool(row["monitored"]) for row in projected),
        # The two halves of ``missing``: what auto-search goes after, and what
        # it leaves alone. Wanted and the dashboard count the first.
        "wantedMissing": sum(bool(row["missing"] and row["monitored"]) for row in projected),
        "notWanted": sum(bool(row["missing"] and not row["monitored"]) for row in projected),
        "wanted": sum(row["displayState"] == "Wanted" for row in projected),
        "skipped": sum(row["acquisitionIntent"] == AcquisitionIntent.SKIPPED.value for row in projected),
        "ignored": sum(row["acquisitionIntent"] == AcquisitionIntent.IGNORED.value for row in projected),
        "failed": sum(row["fulfillment"] == Fulfillment.FAILED.value for row in projected),
        "unknown": sum(row["fulfillment"] == Fulfillment.UNKNOWN.value for row in projected),
        "future": sum(bool(row["future"]) for row in projected),
        "eligible": sum(bool(row["eligible"]) for row in projected),
        "deferred": sum(bool(row["deferred"]) for row in projected),
        "completionPercent": round((owned / total) * 100) if total else 0,
    }


def project_issue_collection(
    rows, *, series_status, today=None, annual=False, series_location=None, retained_locations=()
):
    """Project a homogeneous issue collection and its internally consistent summary."""
    verified = verified_library_files(series_location, map(_stored_location, rows), retained_locations)
    projected = [
        project_issue_state(
            row,
            series_status=series_status,
            today=today,
            annual=annual,
            series_location=series_location,
            retained_locations=retained_locations,
            verified_file=_stored_location(row) in verified,
        )
        for row in rows
    ]
    return projected, _issue_summary(projected)


def _start_library_scan(scanner, status_attr, worker, start_lock, scan_label, scan_dir, thread_name, registry):
    """Reserve and launch a scanner without allowing a second hand-off worker."""
    with start_lock:
        if getattr(scanner, status_attr) == "scanning" or scanner._SCAN_LOCK.locked():
            return {"success": False, "error": "A library scan is already in progress"}

        previous_status = getattr(scanner, status_attr)
        setattr(scanner, status_attr, "scanning")
        try:
            logger.info("[%s-SCAN] Starting %s library scan for: %s" % (scan_label.upper(), scan_label, scan_dir))
            start_background_thread(worker, name=thread_name, registry=registry)
            return {"success": True, "message": "%s scan started for: %s" % (scan_label.capitalize(), scan_dir)}
        except Exception as e:
            setattr(scanner, status_attr, previous_status)
            logger.error("[%s-SCAN] Error: %s" % (scan_label.upper(), e))
            return {"success": False, "error": "Failed to start %s scan: %s" % (scan_label, str(e))}


def _remove_comic_location(comic_location):
    """Remove a validated ComicLocation without following directory symlinks.

    Symlinks and regular files are unlinked in place. Real directories use
    rmtree. Other special nodes are skipped so DB cleanup can still proceed.
    """
    if os.path.islink(comic_location) or os.path.isfile(comic_location):
        os.unlink(comic_location)
        return "unlinked"
    if os.path.isdir(comic_location):
        shutil.rmtree(comic_location)
        return "removed"
    return "skipped"


# ComicVine does not say that a series ended. Few late issues take longer than a year.
ENDED_DAYS = 365


def with_shown_status(rows):
    """Series rows as the pages show them: ``Ended`` instead of ``Active`` once a series is over.

    Only for what a person looks at. ``Ended`` is never stored, and every job
    goes on with the stored status.
    """
    cutoff = (datetime.date.today() - datetime.timedelta(days=ENDED_DAYS)).isoformat()
    for row in rows:
        published, kept_going = row.pop("ComicPublished", None), row.pop("ForceContinuing", None)
        if row.get("Status") != "Active" or kept_going == 1:
            continue
        if series_kind.is_manga(row):
            # MangaDex and MyAnimeList say so themselves.
            over = published == "Ended"
        else:
            latest = str(row.get("LatestDate") or "")[:10]
            over = len(latest) == 10 and "1900" < latest < cutoff
        if over:
            row["Status"] = "Ended"
    return rows


def list_comics(ctx, limit=None, offset=None, name=None, kind=None, status=None, publisher=None, shown=False):
    """List all comics, optionally paginated and filtered by name, kind, status and publisher.

    Filters apply only with a ``limit``; the unpaginated form lists everything.
    ``shown`` gives the status that the pages show instead of the stored one.
    """
    if limit is not None:
        paginated = series_queries.list_comics_paginated(
            limit, offset=offset or 0, name=name, kind=kind, status=status, publisher=publisher
        )
        rows = [series_queries.with_library_cover_src(row) for row in paginated["results"]]
        return {
            "comics": with_shown_status(rows) if shown else rows,
            "pagination": {
                "total": paginated["total"],
                "limit": paginated["limit"],
                "offset": paginated["offset"],
                "has_more": paginated["has_more"],
            },
        }
    rows = [series_queries.with_library_cover_src(row) for row in series_queries.list_comics()]
    return with_shown_status(rows) if shown else rows


def list_matching_comics(ctx, name=None, kind=None, status=None, publisher=None):
    """Every series that passes the filters of :func:`list_comics`."""
    return series_queries.list_comics_paginated(None, name=name, kind=kind, status=status, publisher=publisher)[
        "results"
    ]


def list_comic_names(ctx):
    """Every series as id, name and owned/total counts."""
    return series_queries.list_comic_names()


def get_comic_detail(ctx, comic_id):
    """Get a single comic with its issues and annuals."""
    rows, raw_override = series_queries.get_comic_with_override(comic_id)
    comic = [series_queries.with_library_cover_src(row) for row in rows]
    issue_rows = series_queries.get_issues(comic_id)

    annuals_on = getattr(ctx.config, "ANNUALS_ON", False) if ctx.config else False
    annual_rows = series_queries.get_annuals(comic_id) if annuals_on else []
    series_status = comic[0].get("Status") if comic else None
    series_location = comic[0].get("ComicLocation") if comic else None
    retained = series_locations.retained_locations(comic[0]) if comic else []
    projected_issues, _ = project_issue_collection(
        issue_rows,
        series_status=series_status,
        series_location=series_location,
        retained_locations=retained,
    )
    projected_annuals, _ = project_issue_collection(
        annual_rows,
        series_status=series_status,
        annual=True,
        series_location=series_location,
        retained_locations=retained,
    )
    comic_row = comic[0] if comic else None
    manga = None
    if comic_row and series_kind.is_manga(comic_row):
        # Volumes are not issues (ADR-0004): the chapters an owned volume
        # holds read as Covered, and the volume list rides alongside.
        from comicarr.app.manga.volumes import series_view

        projected_issues, manga_volumes, manga_progress = series_view(comic_id, projected_issues)
        manga = {"volumes": manga_volumes, "progress": manga_progress}
    summary = _issue_summary(projected_issues + projected_annuals)
    override = parse_provider_override(raw_override)

    return {
        "comic": comic,
        "issues": projected_issues,
        "annuals": projected_annuals,
        "summary": summary,
        "manga": manga,
        "providerLinks": series_kind.provider_page_links(comic_row) if comic_row else [],
        "searchProviders": {
            "available": [provider.name for provider in effective_provider_plan(ctx.config)] if ctx.config else [],
            "override": override,
            # What search uses for this series: the plan with the override applied.
            "effective": (
                [provider.name for provider in effective_provider_plan(ctx.config, override=override)]
                if ctx.config
                else []
            ),
        },
    }


ISSUE_DISPLAY_STATES = (
    "Wanted",
    "Missing",
    "Skipped",
    "Ignored",
    "Reserved",
    "Snatched",
    "Downloaded",
    "Archived",
    "Failed",
    "Covered",
    "Unknown",
)


def issue_release_date(row):
    """The first parseable of release, digital and cover date, as eligibility picks it; ISO or None."""
    for key in ("releaseDate", "digitalDate", "issueDate"):
        try:
            return datetime.date.fromisoformat(str(row.get(key) or "").strip()[:10]).isoformat()
        except ValueError:
            continue
    return None


def list_series_issues(ctx, comic_id, only=None, limit=25, offset=0):
    """One page of a series' projected issues and annuals, newest first, optionally those that pass ``only``.

    Returns None when no series has ``comic_id``; otherwise ``{"issues", "total"}``
    where ``total`` counts every row that passes. No ``limit`` gives every row.
    """
    detail = get_comic_detail(ctx, comic_id)
    if not detail["comic"]:
        return None
    rows = sorted(
        detail["issues"] + detail["annuals"],
        key=lambda row: (issue_release_date(row) or "", str(row.get("id") or "")),
        reverse=True,
    )
    if only:
        rows = [row for row in rows if only(row)]
    offset = max(0, int(offset or 0))
    return {"issues": rows[offset : offset + limit if limit is not None else None], "total": len(rows)}


def get_issue_state(ctx, issue_id):
    """One issue or annual projected like the series page shows it, with its series row; or None."""
    found = series_queries.get_issue_row(issue_id)
    if found is None:
        return None
    table, row = found
    comic = series_queries.get_comic(row.get("comicId"))
    series = comic[0] if comic else {}
    projected = project_issue_state(
        row,
        series_status=series.get("Status"),
        annual=table == "annuals",
        series_location=series.get("ComicLocation"),
        retained_locations=series_locations.retained_locations(series) if series else [],
    )
    return {"issue": projected, "series": series or None}


def add_comic(ctx, comic_id, folder=None):
    """Add a comic to the watchlist (queued on the mass-add worker)."""
    if comic_id.startswith("4050-"):
        comic_id = re.sub("4050-", "", comic_id).strip()

    from comicarr.app.series import add as series_add

    try:
        location = series_locations.folder_for_new_series(comic_id, folder, ctx.config)
    except series_locations.SeriesLocationError as e:
        return {"success": False, "error": e.detail, "status": e.status}

    try:
        watch = {"comicid": comic_id, "comicname": None, "seriesyear": None}
        if location:
            watch["location"] = location
        series_add.queue_series_adds([watch])
    except Exception as e:
        logger.error("[SERIES] Error adding comic %s: %s" % (comic_id, e))
        return {"success": False, "error": "Could not queue this series. The log has the reason."}

    return {"success": True, "message": "Successfully queued up adding id: %s" % comic_id}


def get_add_status(comic_id):
    """What became of the last add of a series, for a page that missed the reports.

    ``adding`` while it waits or runs. ``failed`` comes with the event that said
    so. ``missing`` is neither in the library nor on its way there: it was
    deleted, or a restart emptied the queue.

    ``comic_id`` is the series' ID in the library, which the answer to a Search add
    names. A Metron ID is not one.
    """
    from comicarr.app.activity.queries import get_last_series_add
    from comicarr.app.series import add_workers

    comic_id = re.sub("^4050-", "", comic_id)
    if add_workers.is_add_pending(comic_id):
        return {"status": "adding"}
    event = get_last_series_add(comic_id)
    if event and event["status"] == "failed":
        return {"status": "failed", "event": event}
    row = db.select_one(sqlalchemy.select(comics.c.ComicName, comics.c.Status).where(comics.c.ComicID == comic_id))
    name = str(row["ComicName"] or "") if row else ""
    # The log forgets a failure after a while, the row it left stays.
    if row is None or name.startswith("Fetch failed"):
        return {"status": "missing"}
    # "Loading" is a refresh, or an add that a restart interrupted: before its
    # name was known, or after it reported its start.
    if row["Status"] == "Loading" and (name.startswith("Comic ID:") or (event and event["status"] == "started")):
        return {"status": "missing"}
    return {"status": "added"}


def delete_comic(ctx, comic_id, delete_directory=False):
    """Delete a comic series with optional directory deletion."""
    from comicarr.app.series import add_workers

    if comic_id.startswith("4050-"):
        comic_id = re.sub("4050-", "", comic_id).strip()

    comic = series_queries.get_comic_for_delete(comic_id)
    if not comic:
        return {"success": False, "error": "ComicID %s not found in watchlist" % comic_id}
    if add_workers.is_being_added(comic_id):
        return {
            "success": False,
            "status": 409,
            "error": "%s is still being added. Try again when it finishes." % comic["ComicName"],
        }

    logger.fdebug("Deletion request received for %s (%s) [%s]" % (comic["ComicName"], comic["ComicYear"], comic_id))

    try:
        if delete_directory and comic.get("ComicLocation"):
            comic_location = comic["ComicLocation"]
            if not is_strict_library_descendant(comic_location, ctx.config):
                logger.error(
                    "[SERIES-DELETE] Refusing to delete Comic Location (%s): "
                    "not a strict descendant of a configured library root" % comic_location
                )
                return {
                    "success": False,
                    "error": "Unable to safely delete the directory for ComicID: %s" % comic_id,
                }

            if os.path.lexists(comic_location):
                action = _remove_comic_location(comic_location)
                if action == "skipped":
                    logger.fdebug(
                        "[SERIES-DELETE] Comic Location (%s) is not a regular file, "
                        "symlink, or directory; skipping filesystem removal" % comic_location
                    )
                else:
                    logger.fdebug("[SERIES-DELETE] Comic Location (%s) successfully %s" % (comic_location, action))
            else:
                logger.fdebug("[SERIES-DELETE] Comic Location (%s) does not exist" % comic_location)

        series_queries.delete_comic(comic_id)

    except Exception as e:
        logger.error("Unable to delete ComicID: %s. Error: %s" % (comic_id, e))
        return {"success": False, "error": "Unable to delete ComicID: %s" % comic_id}

    remove_thumbs(getattr(ctx.config, "CACHE_DIR", None), comic_id)
    logger.fdebug(
        "[SERIES-DELETE] Successfully deleted %s (%s) [%s]" % (comic["ComicName"], comic["ComicYear"], comic_id)
    )
    return {
        "success": True,
        "message": "Successfully deleted %s (%s) [%s]" % (comic["ComicName"], comic["ComicYear"], comic_id),
    }


def update_search_settings(
    ctx,
    comic_id,
    allow_packs=None,
    ignore_type=None,
    bare_number_mode=None,
    monitor_mode=None,
):
    """Update the per-series search flags (#633, #689, #691).

    ``allow_packs`` gates pack/bundle release matching; ``ignore_type`` lets
    results through the booktype-mismatch check in release evaluation.
    ``bare_number_mode`` is volumes/chapters/auto; ``monitor_mode`` is
    blended/volumes/chapters. Omitted fields are left untouched.
    """
    from comicarr.app.manga.acquisition import MONITOR_MODES, normalize_monitor_mode
    from comicarr.app.manga.bare_numbers import MODES as BARE_MODES
    from comicarr.app.manga.bare_numbers import normalize_mode

    existing = series_queries.get_comic_search_settings(comic_id)
    if not existing:
        return {"success": False, "error": "ComicID %s not found in watchlist" % comic_id}

    values = {}
    if allow_packs is not None:
        values["AllowPacks"] = "1" if allow_packs else "0"
    if ignore_type is not None:
        values["IgnoreType"] = 1 if ignore_type else 0
    if bare_number_mode is not None:
        if str(bare_number_mode).strip().lower() not in BARE_MODES:
            return {"success": False, "error": "bare_number_mode must be auto, volumes, or chapters"}
        values["BareNumberMode"] = normalize_mode(bare_number_mode)
    if monitor_mode is not None:
        if str(monitor_mode).strip().lower() not in MONITOR_MODES:
            return {"success": False, "error": "monitor_mode must be blended, volumes, or chapters"}
        values["MonitorMode"] = normalize_monitor_mode(monitor_mode)

    if not values:
        return {"success": False, "error": "No search settings provided"}

    series_queries.update_comic_search_settings(comic_id, values)
    logger.fdebug("[SERIES] Updated search settings for %s: %s" % (comic_id, values))
    updated = series_queries.get_comic_search_settings(comic_id)
    return {
        "success": True,
        "settings": {
            "allow_packs": updated["AllowPacks"] in (1, "1"),
            "ignore_type": bool(updated["IgnoreType"]),
            "bare_number_mode": normalize_mode(updated.get("BareNumberMode")),
            "monitor_mode": normalize_monitor_mode(updated.get("MonitorMode")),
        },
    }


def update_provider_override(ctx, comic_id, order, exclude):
    """Set a Series' search provider override, or clear it when both lists are empty."""
    if not series_queries.get_comic_search_settings(comic_id):
        return {"success": False, "error": "ComicID %s not found in watchlist" % comic_id}

    override = parse_provider_override({"order": order, "exclude": exclude})
    series_queries.update_comic_provider_override(comic_id, json.dumps(override) if override else None)
    logger.fdebug("[SERIES] Search provider override for %s: %s" % (comic_id, override))
    return {"success": True, "provider_override": override}


def _series_text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _paths_equal(left, right):
    if not left or not right:
        return False
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _location_under_manga_dest(location, manga_dest):
    if not location or not manga_dest:
        return False
    return is_path_within_allowed_dirs(location, [manga_dest])


def _manga_destination():
    # Lazy import: comicarr.app.config.ini imports this module during init.
    from comicarr.app.config.ini import get_manga_destination

    return get_manga_destination()


def manga_series_location(series_name, manga_dest):
    """Return ``<manga_dest>/<foldersafe(series_name)>``, or None if either is missing."""
    folder = foldersafe(series_name) if series_name else ""
    folder = str(folder).strip() if folder else ""
    dest = _series_text(manga_dest)
    if not dest or not folder:
        return None
    return os.path.join(dest, folder)


def manga_location_for_reclassify(existing, manga_dest):
    """Decide whether switching to manga must also rewrite ComicLocation.

    Returns ``(new_location_or_None, warning_or_None)``. A None location means
    leave the stored path unchanged — either it already satisfies the manga
    destination contract, or we cannot compute a valid replacement.
    """
    series_name = _series_text((existing or {}).get("ComicName"))
    old_location = _series_text((existing or {}).get("ComicLocation"))
    comic_id = (existing or {}).get("ComicID")

    if _location_under_manga_dest(old_location, manga_dest):
        return None, None

    new_location = manga_series_location(series_name, manga_dest)
    if new_location is None:
        if not _series_text(manga_dest):
            return None, (
                "[SERIES] Manga series %s has no manga destination configured. "
                "ComicLocation was left at %s." % (comic_id, old_location or "(unset)")
            )
        return None, (
            "[SERIES] Manga series %s has no usable name. "
            "ComicLocation was left at %s." % (comic_id, old_location or "(unset)")
        )

    if old_location and not _paths_equal(old_location, new_location):
        return new_location, (
            "[SERIES] Manga series %s (%s): ComicLocation is now %s "
            "(under the manga destination). Files already at %s were not moved."
            % (series_name, comic_id, new_location, old_location)
        )
    return new_location, None


def persist_manga_location_if_needed(existing, manga_dest=None):
    """Rewrite and persist ComicLocation when it would fail the manga dest check.

    Used by manga post-processing so an already-manga series that still points
    at the comics tree is repaired without another operator click. A folder
    the operator chose is never repaired. Returns ``(location_to_use, did_repoint)``.
    """
    if series_locations.is_location_override(existing):
        return _series_text((existing or {}).get("ComicLocation")), False
    dest = manga_dest if manga_dest is not None else _manga_destination()
    new_location, warning = manga_location_for_reclassify(existing, dest)
    if warning:
        logger.warn(warning)
    old_location = _series_text((existing or {}).get("ComicLocation"))
    if new_location is None:
        return old_location, False
    comic_id = (existing or {}).get("ComicID")
    if comic_id:
        series_queries.update_comic_content_kind(
            comic_id,
            (existing or {}).get("ContentType") or "manga",
            comic_location=new_location,
        )
    return new_location, True


def _magazine_destination():
    return _series_text(getattr(runtime.current().config, "MAGAZINE_DESTINATION_DIR", None))


def magazine_location_for_reclassify(existing, magazine_dest):
    """Return the folder a Series moves to when cataloged as Magazine, or None to keep it.

    The Series keeps its folder name and moves under the magazine root. None
    means no magazine root is set, or the folder is already under it.
    """
    dest = _series_text(magazine_dest)
    if not dest:
        return None
    current = _series_text((existing or {}).get("ComicLocation"))
    if current and is_path_within_allowed_dirs(current, [dest], strict=True):
        return None
    folder = os.path.basename(os.path.normpath(current)) if current else None
    if not folder:
        name = (existing or {}).get("ComicName")
        folder = str(filesafe(name)).strip() if name else ""
    if not folder:
        return None
    return os.path.join(dest, folder)


def _relocate_magazine(ctx, comic_id, existing):
    """Move a newly cataloged magazine to its automatic folder under the magazine root.

    Goes through the Series folder flow so files already on disk stay readable
    from their old folder. Returns the new folder, or None when nothing moved.
    """
    if not magazine_location_for_reclassify(existing, _magazine_destination()):
        return None
    try:
        result = series_locations.change_series_location(ctx, comic_id, None, move_files=False)
    except series_locations.SeriesLocationError as e:
        logger.warn("[SERIES] %s was cataloged as Magazine but kept its folder: %s" % (comic_id, e))
        return None
    return result.get("comic_location")


def update_content_kind(ctx, comic_id, content_type):
    """Persist an operator-controlled comic, manga or magazine classification.

    Content kind is independent of provider identity and legacy publication
    ``Type``. The write always updates ``ContentType``. Switching to manga also
    repoints ``ComicLocation`` under the manga destination when the stored path
    would be refused by manga post-processing, and switching to magazine moves
    the Series to its automatic folder under ``MAGAZINE_DESTINATION_DIR`` when
    that is set, keeping earlier files readable where they are; neither happens
    when the operator chose the folder. Existing files are not moved.
    """
    if content_type not in series_kind.CONTENT_KINDS:
        return {"success": False, "error": "Content kind must be comic, manga or magazine"}

    existing = series_queries.get_comic_content_kind(comic_id)
    if not existing:
        return {"success": False, "error": "ComicID %s not found in watchlist" % comic_id}

    new_location = None
    if content_type == "manga" and not series_locations.is_location_override(existing):
        new_location, warning = manga_location_for_reclassify(existing, _manga_destination())
        if warning:
            logger.warn(warning)

    if new_location is not None:
        series_queries.update_comic_content_kind(
            comic_id, content_type, comic_location=new_location, set_by=series_kind.OPERATOR_KIND_SET_BY
        )
    else:
        series_queries.update_comic_content_kind(comic_id, content_type, set_by=series_kind.OPERATOR_KIND_SET_BY)

    if content_type == series_kind.MAGAZINE_CONTENT_TYPE and not series_locations.is_location_override(existing):
        new_location = _relocate_magazine(ctx, comic_id, existing)

    updated = series_queries.get_comic_content_kind(comic_id)
    canonical = updated["ContentType"] if updated else content_type
    current_location = _series_text((updated or {}).get("ComicLocation")) or new_location
    logger.fdebug("[SERIES] Updated content kind for %s: %s" % (comic_id, canonical))
    result = {
        "success": True,
        "content_type": canonical,
        "location_repointed": new_location is not None,
    }
    if current_location:
        result["comic_location"] = current_location
    previous_location = _series_text((existing or {}).get("ComicLocation"))
    if new_location is not None and previous_location and not _paths_equal(previous_location, new_location):
        result["previous_location"] = previous_location
    return result


def get_series_status(ctx, comic_id):
    """A series' live Status, or None when it does not exist."""
    return series_queries.get_comic_status(comic_id)


def get_issue_status(ctx, issue_id):
    """An issue's or annual's live status as ``{"entity_type", "status"}``, or None."""
    found = series_queries.get_issue_status(issue_id)
    if found is None:
        return None
    table, status = found
    return {"entity_type": "annual" if table == "annuals" else "issue", "status": status}


def pause_comic(ctx, comic_id):
    """Set comic status to Paused."""
    if not series_queries.pause_comic(comic_id):
        return {"success": False, "status_code": 404, "error": "Series not found: %s" % comic_id}
    return {"success": True}


def resume_comic(ctx, comic_id):
    """Set comic status to Active."""
    if not series_queries.resume_comic(comic_id):
        return {"success": False, "status_code": 404, "error": "Series not found: %s" % comic_id}
    return {"success": True}


def refresh_comic(ctx, comic_id):
    """Refresh comic metadata in the background."""
    from comicarr.app.series import add as series_add
    from comicarr.app.series import add_workers, watchlist_refresh

    id_list = [cid.strip() for cid in comic_id.split(",") if cid.strip()]

    watch = []
    already_added = []
    notfound = []

    for cid in id_list:
        if cid.startswith("4050-"):
            cid = re.sub("4050-", "", cid).strip()

        chkdb = series_queries.get_comic_for_refresh(cid)
        if not chkdb:
            notfound.append({"comicid": cid})
        elif watchlist_refresh.refresh_is_queued(cid) or add_workers.is_being_added(cid):
            already_added.append({"comicid": cid, "comicname": chkdb["ComicName"]})
        else:
            watch.append(
                {
                    "comicid": cid,
                    "comicname": chkdb["ComicName"],
                    "seriesyear": chkdb["ComicYear"],
                }
            )

    if notfound:
        return {"success": False, "error": "Unable to locate IDs for Refreshing: %s" % notfound}

    asked_for = [series["comicid"] for series in already_added + watch]
    if not watch:
        if already_added:
            add_workers.refresh_sooner(asked_for)
            return {"success": True, "message": "Already queued for refresh"}
        return {"success": False, "error": "No comics to refresh"}

    try:
        series_add.refresh_series(watch)
        add_workers.refresh_sooner(asked_for)
    except Exception as e:
        logger.warn("[SERIES-REFRESH] Unable to refresh: %s" % e)
        return {"success": False, "error": "Unable to refresh: %s" % str(e)}

    return {"success": True, "message": "Refresh submitted for %s" % comic_id}


def queue_issue(ctx, issue_id, audit_identity):
    """Mark an issue as Wanted and trigger search."""
    from comicarr.app.search.commands import enqueue_search_command

    if not series_queries.queue_issue(issue_id, audit_identity):
        return {"success": False, "status_code": 404, "error": "Issue not found: %s" % issue_id}
    command = enqueue_search_command({"issueid": issue_id}, trigger="issue_wanted")
    return {"success": True, "run_id": command.run_id}


def unqueue_issue(ctx, issue_id, audit_identity):
    """Mark an issue as Skipped."""
    if not series_queries.unqueue_issue(issue_id, audit_identity):
        return {"success": False, "status_code": 404, "error": "Issue not found: %s" % issue_id}
    return {"success": True}


_SETTABLE_ISSUE_STATUSES = {"wanted": "Wanted", "skipped": "Skipped", "ignored": "Ignored", "archived": "Archived"}


def _parse_issue_status(status, entity_type):
    """Return ``(canonical status, entity type or None, error or None)``."""
    canonical = _SETTABLE_ISSUE_STATUSES.get(str(status or "").strip().lower())
    if canonical is None:
        return None, None, "status must be one of: %s" % ", ".join(sorted(_SETTABLE_ISSUE_STATUSES))
    normalized_type = str(entity_type or "").strip().lower()
    if normalized_type not in ("", "issue", "annual"):
        return None, None, "entity_type must be 'issue' or 'annual'"
    return canonical, normalized_type or None, None


def set_issue_status(ctx, issue_id, status, audit_identity, entity_type=None):
    """Set one issue/annual's operator status without any search side-effects."""
    canonical, normalized_type, error = _parse_issue_status(status, entity_type)
    if error:
        return {"success": False, "status_code": 400, "error": error}
    table = series_queries.find_issue_status_target(issue_id, normalized_type)
    if table is None:
        return {"success": False, "status_code": 404, "error": "Issue not found: %s" % issue_id}
    if not series_queries.set_issue_status(issue_id, canonical, audit_identity, table=table):
        return {"success": False, "status_code": 404, "error": "Issue not found: %s" % issue_id}
    return {
        "success": True,
        "issue_id": str(issue_id),
        "status": canonical,
        "entity_type": "annual" if table == "annuals" else "issue",
    }


def bulk_set_issue_status(ctx, issue_ids, status, audit_identity, entity_type=None, only_from_status=None):
    """Set one operator status on many issues/annuals; an unknown id fails alone.

    So does a row whose Status is not in ``only_from_status``, when that is given.
    """
    canonical, normalized_type, error = _parse_issue_status(status, entity_type)
    if error:
        return {"success": False, "status_code": 400, "error": error}
    targets = series_queries.find_issue_status_targets(issue_ids, normalized_type)
    updated = series_queries.set_issue_statuses(targets, canonical, audit_identity, only_from_status)
    results = [
        {"id": issue_id, "success": True}
        if issue_id in updated
        else {"id": issue_id, "success": False, "error": "Issue not found: %s" % issue_id}
        for issue_id in issue_ids
    ]
    succeeded = sum(1 for result in results if result["success"])
    return {"success": succeeded > 0, "updated": succeeded, "total": len(results), "results": results}


def _wanted_issue_selection(issue_id):
    row = db.select_one(sqlalchemy.select(issues).where(issues.c.IssueID == issue_id))
    if row is None or row.get("Status") != "Wanted":
        return None, {"success": False, "error": "Wanted issue not found", "status_code": 404}
    if series_queries.get_comic_status(row["ComicID"]) == "Paused":
        return None, {
            "success": False,
            "status": "series_paused",
            "error": "This series is paused. Resume it to search for this issue.",
            "status_code": 409,
        }
    return [
        {
            "entity_type": "issue",
            "entity_id": str(row["IssueID"]),
            "issue_number": row.get("Issue_Number"),
            "source": {
                "status": row.get("Status"),
                "intent": row.get("AcquisitionIntent"),
                "location": row.get("Location"),
                "release_date": row.get("ReleaseDate"),
                "digital_date": row.get("DigitalDate"),
                "issue_date": row.get("IssueDate"),
            },
        }
    ], {"success": True, "comicId": str(row["ComicID"]), "issueId": str(row["IssueID"])}


def preview_wanted_issue(issue_id, *, actor, session_id):
    """Mint a session-bound, one-item preview for an already Wanted issue."""
    selection, result = _wanted_issue_selection(issue_id)
    if not result["success"]:
        return result
    from comicarr.app.search.bulk import create_preview

    result.update(
        create_preview(
            db.get_engine(),
            series_id=result["comicId"],
            actor=actor,
            session_id=session_id,
            selection=selection,
        )
    )
    return result


def search_wanted_issue(issue_id, audit_identity, *, preview_token, fingerprint, session_id):
    """Confirm exactly one Wanted item through the durable search ledger."""
    if not preview_token or not fingerprint or not session_id:
        return {"success": False, "error": "a current Wanted issue preview is required", "status_code": 400}

    from comicarr.app.search.bulk import SearchMissingConfirmationError, SearchMissingStalePreview, confirm_preview

    selection, preview = _wanted_issue_selection(issue_id)
    if not preview["success"]:
        return preview
    try:
        result = confirm_preview(
            db.get_engine(),
            series_id=preview["comicId"],
            actor=audit_identity,
            session_id=session_id,
            preview_token=preview_token,
            supplied_fingerprint=fingerprint,
            current_selection=selection,
            trigger="issue_wanted",
            scope_type="issue",
            scope_id=issue_id,
        )
    except SearchMissingStalePreview as e:
        return {"success": False, "status": "stale_preview", "error": str(e), "status_code": 409}
    except SearchMissingConfirmationError as e:
        return {"success": False, "status": "invalid_preview", "error": str(e), "status_code": 409}
    return {
        "success": True,
        "status": "accepted" if not result["dispatch_error"] else "pending_dispatch",
        "accepted": result["accepted"],
        "run_id": result["run_id"],
        "idempotent": result["idempotent"],
        "message": "Queued one Wanted issue for search",
    }


def search_wanted_issue_now(issue_id, *, actor, session_id):
    """Preview and confirm one Wanted issue through the ledger in one call.

    For callers whose confirmation already happened outside Comicarr, such as
    an MCP client's own approval prompt. The ledger, fingerprint check and
    maintenance fence are the same ones the two-step browser flow uses.
    """
    preview = preview_wanted_issue(issue_id, actor=actor, session_id=session_id)
    if not preview.get("success"):
        return preview
    return search_wanted_issue(
        issue_id,
        actor,
        preview_token=preview["preview_token"],
        fingerprint=preview["fingerprint"],
        session_id=session_id,
    )


def search_all_missing_now(ctx, comic_id, *, actor, session_id):
    """Preview and confirm a series' missing-issue search in one call.

    The one-call counterpart of ``preview_search_all_missing`` plus
    ``search_all_missing(confirm=True)``, for an already-approved caller.
    """
    preview = preview_search_all_missing(ctx, comic_id, actor=actor, session_id=session_id)
    if not preview.get("success"):
        return preview
    if not preview.get("preview_token"):
        # Nothing eligible: no token was minted, and there is nothing to confirm.
        return {
            "success": True,
            "status": "noop",
            "accepted": 0,
            "run_id": None,
            "message": "No eligible missing issues to search",
            "preview": preview,
        }
    return search_all_missing(
        ctx,
        comic_id,
        actor,
        confirm=True,
        preview_token=preview["preview_token"],
        fingerprint=preview["fingerprint"],
        session_id=session_id,
    )


def _search_missing_preview_state(ctx, comic_id):
    """Build the current public preview and private CAS selection once."""
    detail = get_comic_detail(ctx, comic_id)
    comic_rows = detail.get("comic") or []
    comic = comic_rows[0] if isinstance(comic_rows, list) and comic_rows else comic_rows
    if not comic:
        return None, {"success": False, "error": "Series not found", "status_code": 404}

    def _issue_id(row):
        return row.get("id") or row.get("issueId") or row.get("IssueID")

    def _issue_number(row):
        return row.get("number") or row.get("issueNumber") or row.get("Issue_Number")

    rows = list(detail.get("issues") or []) + list(detail.get("annuals") or [])
    eligible = [row for row in rows if row.get("eligible") and not row.get("owned") and not row.get("inFlight")]
    excluded = []
    for row in rows:
        if row in eligible:
            continue
        reason = row.get("eligibilityReason") or ("owned" if row.get("owned") else "excluded")
        if row.get("owned"):
            reason = "owned"
        elif row.get("inFlight"):
            reason = "in_flight"
        elif row.get("acquisitionIntent") == AcquisitionIntent.SKIPPED.value:
            reason = "explicit_skip"
        elif row.get("acquisitionIntent") == AcquisitionIntent.IGNORED.value:
            reason = "explicit_ignore"
        elif row.get("future"):
            reason = "future"
        excluded.append(
            {
                "issueId": _issue_id(row),
                "issueNumber": _issue_number(row),
                "reason": reason,
                "displayState": row.get("displayState"),
            }
        )

    route = {"viable": True, "reason": None}
    try:
        from comicarr.app.search.health import blocking_route_reason, get_search_health

        health = get_search_health(
            ctx.config,
            provider_blocklist=getattr(ctx, "provider_blocklist", None) or runtime.current().provider_blocklist,
            routes_only=True,
        )
        routes = health.get("routes") or {}
        viable = bool(health.get("viable_route")) or any(
            bool((routes.get(name) or {}).get("ready") or (routes.get(name) or {}).get("viable"))
            for name in ("ddl", "nzb", "torrent")
        )
        if not viable:
            route = {"viable": False, "reason": blocking_route_reason(routes)}
    except Exception as e:
        logger.warn("[SERIES] Route readiness unavailable for bulk search preview: %s" % e)
        route = {"viable": False, "reason": "route_health_unavailable"}

    from comicarr.app.search.bulk import selection_from_detail

    summary = detail.get("summary") or {}
    return selection_from_detail(detail), {
        "success": True,
        "comicId": comic_id,
        "eligibleCount": len(eligible),
        "excludedCount": len(excluded),
        "eligible": [
            {
                "issueId": _issue_id(row),
                "issueNumber": _issue_number(row),
                "entityType": "annual" if row.get("annual") else "issue",
                "displayState": row.get("displayState"),
                "eligibilityReason": row.get("eligibilityReason"),
            }
            for row in eligible
        ],
        "excluded": excluded,
        "route": route,
        "summary": summary,
        "canSearch": bool(eligible) and bool(route.get("viable")),
    }


def preview_search_all_missing(ctx, comic_id, *, actor=None, session_id=None):
    """Preview eligible work and, for browsers, mint a one-shot confirm token."""
    selection, preview = _search_missing_preview_state(ctx, comic_id)
    if not preview.get("success"):
        return preview
    if actor is not None or session_id is not None:
        if not actor or not session_id:
            return {
                "success": False,
                "error": "authenticated session is required for bulk search preview",
                "status_code": 401,
            }
        if selection:
            from comicarr.app.search.bulk import SearchMissingError, create_preview

            try:
                token = create_preview(
                    db.get_engine(),
                    series_id=comic_id,
                    actor=actor,
                    session_id=session_id,
                    selection=selection,
                )
            except SearchMissingError:
                return {
                    "success": False,
                    "error": "%d missing issues are too many for one search. Set some to Skipped first."
                    % len(selection),
                    "status_code": 413,
                }
            preview.update(token)
    return preview


def search_all_missing(
    ctx,
    comic_id,
    audit_identity,
    *,
    confirm=False,
    preview_token=None,
    fingerprint=None,
    session_id=None,
):
    """Create one durable, session-bound series search from a fresh preview."""
    if not confirm:
        return {"success": False, "error": "explicit confirmation is required", "status_code": 400}
    if not preview_token or not fingerprint or not session_id:
        return {
            "success": False,
            "error": "a current bulk search preview token is required",
            "status_code": 400,
        }

    from comicarr.app.search.bulk import (
        SearchMissingConfirmationError,
        SearchMissingStalePreview,
        confirm_preview,
        read_preview,
    )

    try:
        stored_preview = read_preview(
            db.get_engine(),
            actor=audit_identity,
            session_id=session_id,
            preview_token=preview_token,
            supplied_fingerprint=fingerprint,
        )
        if stored_preview["series_id"] != str(comic_id):
            raise SearchMissingConfirmationError("bulk search preview belongs to a different series")
    except SearchMissingConfirmationError as e:
        return {
            "success": False,
            "status": "invalid_preview",
            "error": str(e),
            "status_code": 409,
        }

    selection, preview = _search_missing_preview_state(ctx, comic_id)
    if not preview.get("success"):
        return preview

    if stored_preview["state"] == "accepted":
        try:
            result = confirm_preview(
                db.get_engine(),
                series_id=comic_id,
                actor=audit_identity,
                session_id=session_id,
                preview_token=preview_token,
                supplied_fingerprint=fingerprint,
                current_selection=selection,
            )
        except SearchMissingConfirmationError as e:
            return {
                "success": False,
                "status": "invalid_preview",
                "error": str(e),
                "status_code": 409,
            }
        return {
            "success": True,
            "status": "accepted" if not result["dispatch_error"] else "pending_dispatch",
            "accepted": result["accepted"],
            "rejected": preview.get("excludedCount") or 0,
            "run_id": result["run_id"],
            "idempotent": True,
            "message": (
                "Queued %s missing issue(s) for search" % result["accepted"]
                if not result["dispatch_error"]
                else "Search is durable but waiting for queue handoff retry"
            ),
            "preview": preview,
        }

    if not preview.get("route", {}).get("viable"):
        return {
            "success": False,
            "error": preview.get("route", {}).get("reason") or "no_viable_acquisition_route",
            "status": "blocked",
            "status_code": 409,
            "preview": preview,
        }
    if not selection:
        return {
            "success": True,
            "status": "noop",
            "accepted": 0,
            "rejected": preview.get("excludedCount") or 0,
            "run_id": None,
            "message": "No eligible missing issues to search",
            "preview": preview,
        }

    try:
        result = confirm_preview(
            db.get_engine(),
            series_id=comic_id,
            actor=audit_identity,
            session_id=session_id,
            preview_token=preview_token,
            supplied_fingerprint=fingerprint,
            current_selection=selection,
        )
    except SearchMissingStalePreview as e:
        return {
            "success": False,
            "status": "stale_preview",
            "error": str(e),
            "status_code": 409,
            "preview": preview,
        }
    except SearchMissingConfirmationError as e:
        return {
            "success": False,
            "status": "invalid_preview",
            "error": str(e),
            "status_code": 409,
        }

    return {
        "success": True,
        "status": "accepted" if not result["dispatch_error"] else "pending_dispatch",
        "accepted": result["accepted"],
        "rejected": preview.get("excludedCount") or 0,
        "run_id": result["run_id"],
        "idempotent": result["idempotent"],
        "message": "Queued %s missing issue(s) for search" % result["accepted"],
        "preview": preview,
    }


def _attach_wanted_acquisition_annotations(rows):
    """Stamp each Wanted row with its latest search run-item annotation.

    Membership is unchanged (``Status == 'Wanted'``). Annotation is derived
    solely from the latest ``acquisition_run_items`` search row for that
    IssueID so closed runs stay sticky until a newer run supersedes them.
    """
    if not rows:
        return rows
    entity_ids = [row.get("IssueID") for row in rows if row.get("IssueID")]
    latest = series_queries.get_latest_search_items_by_entity_ids(entity_ids)
    for row in rows:
        issue_id = row.get("IssueID")
        item = latest.get(str(issue_id)) if issue_id is not None else None
        if item is None:
            row["acquisition"] = None
            continue
        row["acquisition"] = {
            "state": item["state"],
            "attempt_count": item["attempt_count"],
            "reason": item["reason"],
            "run_id": item["run_id"],
            "entity_type": item["entity_type"],
            "updated_at": item["updated_at"],
            "completed_at": item["completed_at"],
        }
    return rows


def get_wanted(ctx, limit=None, offset=None, include_story_arcs=False, search=None, comic_id=None):
    """Get all wanted issues, optionally with story arcs and annuals.

    ``search`` filters ComicName / Issue_Number before pagination so the
    returned rows and pagination metadata describe the same result set.

    Each returned row also carries a live-and-sticky ``acquisition`` annotation
    from the latest search run item for that IssueID (or ``null`` when never
    searched). Membership filtering is unchanged.
    """
    if limit is not None:
        paginated = series_queries.get_wanted_issues(limit=limit, offset=offset, search=search, comic_id=comic_id)
        result = {
            "issues": _attach_wanted_acquisition_annotations(paginated["results"]),
            "pagination": {
                "total": paginated["total"],
                "limit": paginated["limit"],
                "offset": paginated["offset"],
                "has_more": paginated["has_more"],
            },
        }
    else:
        result = {
            "issues": _attach_wanted_acquisition_annotations(
                series_queries.get_wanted_issues(search=search, comic_id=comic_id)
            ),
        }

    if include_story_arcs:
        upcoming_storyarcs = getattr(ctx.config, "UPCOMING_STORYARCS", False) if ctx.config else False
        if upcoming_storyarcs:
            result["story_arcs"] = _attach_wanted_acquisition_annotations(series_queries.get_wanted_storyarc_issues())

    annuals_on = getattr(ctx.config, "ANNUALS_ON", False) if ctx.config else False
    if annuals_on:
        result["annuals"] = _attach_wanted_acquisition_annotations(series_queries.get_wanted_annuals())

    return result


def get_wanted_by_series(ctx, limit=50, offset=0, search=None, state="all", kind="all", sort="problems"):
    """Wanted folded by series, paginated over series rather than issues."""
    from comicarr.app.series import wanted_groups, wanted_pacing

    rows = _attach_wanted_acquisition_annotations(series_queries.get_wanted_issues(search=search))
    grouped = wanted_groups.group_wanted(rows, state=state, kind=kind, sort=sort)
    # Pacing is about the whole Wanted list, whatever the filter shows.
    every_row = rows if not search else series_queries.get_wanted_issues()
    pacing, eta = wanted_pacing.pacing(every_row, config=getattr(ctx, "config", None))
    series = grouped["series"]
    for group in series:
        hours = eta.get(str(group.get("comicid")))
        group["eta_hours"] = round(hours, 1) if hours is not None else None
    total = len(series)
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    page = series[offset : offset + limit]
    return {
        "series": page,
        "counts": grouped["counts"],
        "pacing": pacing,
        "pagination": {
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(page) < total,
        },
    }


def import_confidence_bar(ctx=None):
    """The auto-import confidence bar; the Import page's Confident tab uses the same one."""
    config = getattr(ctx, "config", None) or runtime.current().config
    try:
        return int(getattr(config, "AUTO_IMPORT_CONFIDENCE", 80) or 80)
    except (TypeError, ValueError):
        return 80


def get_import_pending(ctx, limit=50, offset=0, include_ignored=False, bucket=None, search=None):
    """Get pending import files grouped by DynamicName/Volume."""
    threshold = import_confidence_bar(ctx)
    result = series_queries.get_import_pending(
        limit=limit,
        offset=offset,
        include_ignored=include_ignored,
        bucket=bucket,
        threshold=threshold,
        search=search,
    )
    result.setdefault("summary", {})["confidence_bar"] = threshold
    return result


def update_import_metadata(ctx, imp_id, issue_number):
    """Update editable file-level metadata on a pending import row."""
    if imp_id is None or not str(imp_id).strip():
        return {"success": False, "error": "Missing impID"}
    if issue_number is None or not str(issue_number).strip():
        return {"success": False, "error": "Issue number cannot be blank"}

    imp_id = str(imp_id).strip()
    issue_number = str(issue_number).strip()
    row = series_queries.get_import_row(imp_id)
    if not row:
        return {"success": False, "error": "Import record not found: %s" % imp_id, "not_found": True}
    if row.get("Status") == "Imported":
        return {"success": False, "error": "Imported records cannot be edited", "imported": True}

    series_queries.update_import_issue_number(imp_id, issue_number)
    return {"success": True, "imp_id": imp_id, "issue_number": issue_number}


def ignore_import(ctx, imp_ids, ignore=True):
    """Mark import files as ignored or unignored."""
    updated = 0
    for imp_id in imp_ids:
        imp_id = imp_id.strip()
        if not imp_id:
            continue
        series_queries.ignore_import(imp_id, ignore=ignore)
        updated += 1

    return {"updated": updated, "ignored": ignore}


def delete_import(ctx, imp_ids):
    """Delete import records."""
    deleted = 0
    for imp_id in imp_ids:
        imp_id = imp_id.strip()
        if not imp_id:
            continue
        series_queries.delete_import(imp_id)
        deleted += 1

    return {"deleted": deleted}


def refresh_import(ctx):
    """Trigger an import inbox scan in the background.

    ``arriving`` in the answer is the number of files the scan leaves alone
    because they are still being copied; 0 also when a slow folder takes too
    long to tell.
    """
    from comicarr.app.imports import importinbox

    import_dir = getattr(runtime.current().config, "IMPORT_DIR", None) if runtime.current().config else None
    if not import_dir:
        return {"success": False, "error": "Import directory not configured"}

    try:
        logger.info("[IMPORT-INBOX] Starting import inbox scan for: %s" % import_dir)
        arriving = queue.SimpleQueue()

        def scan():
            try:
                importinbox.inboxScan(tell_arriving=arriving.put)
            finally:
                arriving.put(0)

        start_background_thread(scan, name="API-InboxScan", registry=ctx.background_workers)
        try:
            still_arriving = arriving.get(timeout=_INBOX_LISTING_SECONDS)
        except queue.Empty:
            still_arriving = 0
        return {
            "success": True,
            "message": "Import inbox scan started for: %s" % import_dir,
            "arriving": still_arriving,
        }
    except Exception as e:
        logger.error("[IMPORT-INBOX] Error: %s" % e)
        return {"success": False, "error": "Failed to start import scan: %s" % str(e)}


def manga_library_scan(ctx):
    """Trigger a manga library scan in the background."""
    from comicarr.app.manga import mangasync

    manga_dir = library_scan_dir(runtime.current().config, "manga")
    if not manga_dir:
        return {"success": False, "error": "Set a manga folder in Settings, General first"}
    if not os.path.isdir(manga_dir):
        return {"success": False, "error": "Manga folder not found: %s" % manga_dir}

    return _start_library_scan(
        mangasync,
        "MANGA_SCAN_STATUS",
        mangasync.mangaScan,
        _MANGA_SCAN_START_LOCK,
        "manga",
        manga_dir,
        "API-MangaScan",
        ctx.background_workers,
    )


def manga_scan_progress():
    """Progress of the current or last manga library scan."""
    from comicarr.app.manga import mangasync

    return mangasync.get_scan_progress()


def manga_scan_confirm(ctx, selected_ids, scan_id):
    """Confirm and import selected manga series from scan results."""
    from comicarr.app.manga import mangasync

    if not selected_ids:
        return {"success": False, "error": "No series selected"}

    if not scan_id:
        return {"success": False, "error": "Missing scan_id"}

    return mangasync.import_selected_manga(selected_ids, scan_id)


def comic_scan_progress():
    """Progress of the current or last comic library scan."""
    from comicarr.app.series import comicsync

    return comicsync.get_scan_progress()


def comic_library_scan(ctx):
    """Trigger a comic library scan in the background."""
    from comicarr.app.series import comicsync

    comic_dir = library_scan_dir(runtime.current().config, "comic")
    if not comic_dir:
        return {"success": False, "error": "Set a library folder in Settings, General first"}
    if not os.path.isdir(comic_dir):
        return {"success": False, "error": "Comic folder not found: %s" % comic_dir}

    return _start_library_scan(
        comicsync,
        "COMIC_SCAN_STATUS",
        comicsync.comicScan,
        _COMIC_SCAN_START_LOCK,
        "comic",
        comic_dir,
        "API-ComicScan",
        ctx.background_workers,
    )


def comic_scan_confirm(ctx, selected_ids, scan_id, chosen_folders=None):
    """Confirm and import selected comic series from scan results."""
    from comicarr.app.series import comicsync

    if not selected_ids:
        return {"success": False, "error": "No series selected"}

    if not scan_id:
        return {"success": False, "error": "Missing scan_id"}

    return comicsync.import_selected_series(selected_ids, scan_id, chosen_folders)


def ComicSort(comicorder=None, sequence=None, imported=None):
    from sqlalchemy import select

    if sequence:
        i = 0
        comicsort = db.select_all(select(comics).order_by(comics.c.ComicSortName))
        comicorderlist = []
        comicorder = {}
        comicidlist = []
        if sequence == "update":
            runtime.current().comic_sort["SortOrder"] = None
            runtime.current().comic_sort["LastOrderNo"] = None
            runtime.current().comic_sort["LastOrderID"] = None
        for csort in comicsort:
            if csort["ComicID"] is None:
                pass
            if csort["ComicID"] not in comicidlist:
                if sequence == "startup":
                    comicorderlist.append({"ComicID": csort["ComicID"], "ComicOrder": i})
                elif sequence == "update":
                    comicorderlist.append(
                        {
                            "ComicID": csort["ComicID"],
                            "ComicOrder": i,
                        }
                    )

                comicidlist.append(csort["ComicID"])
                i += 1
        if sequence == "startup":
            if i == 0:
                comicorder["SortOrder"] = {"ComicID": "99999", "ComicOrder": 1}
                comicorder["LastOrderNo"] = 1
                comicorder["LastOrderID"] = 99999
            else:
                comicorder["SortOrder"] = comicorderlist
                comicorder["LastOrderNo"] = i - 1
                comicorder["LastOrderID"] = comicorder["SortOrder"][i - 1]["ComicID"]
            if i < 0:
                i == 0
            logger.info("Sucessfully ordered " + str(i - 1) + " series in your watchlist.")
            return comicorder
        elif sequence == "update":
            runtime.current().comic_sort["SortOrder"] = comicorderlist
            if i == 0:
                placemnt = 1
            else:
                placemnt = int(i - 1)
            try:
                runtime.current().comic_sort["LastOrderNo"] = placemnt
                runtime.current().comic_sort["LastOrderID"] = runtime.current().comic_sort["SortOrder"][placemnt][
                    "ComicID"
                ]
            except Exception:
                comicorder["SortOrder"] = {"ComicID": "99999", "ComicOrder": 1}
                runtime.current().comic_sort["LastOrderNo"] = 1
                runtime.current().comic_sort["LastOrderID"] = 99999
            return
    else:
        sortedapp = []
        if comicorder["LastOrderNo"] == "999":
            lastorderval = int(comicorder["LastOrderNo"]) + 1
        else:
            lastorderval = 999
        sortedapp.append({"ComicID": imported, "ComicOrder": lastorderval})
        runtime.current().comic_sort["SortOrder"] = sortedapp
        runtime.current().comic_sort["LastOrderNo"] = lastorderval
        runtime.current().comic_sort["LastOrderID"] = imported
        return


def updateComicLocation():
    from sqlalchemy import select

    from comicarr.app.common.strings import filesafe, replace_all

    if runtime.current().config.NEWCOM_DIR is not None:
        logger.info("Performing a one-time mass update to Comic Location")
        checkdirectory = comicarr.app.library.filechecker.validateAndCreateDirectory(
            runtime.current().config.NEWCOM_DIR, create=True
        )
        if not checkdirectory:
            logger.warn("Error trying to validate/create directory. Aborting this process at this time.")
            return
        dirlist = db.select_all(select(comics))
        comloc = []

        if dirlist is not None:
            for dl in dirlist:
                u_comicnm = dl["ComicName"]
                comicname_folder = filesafe(u_comicnm)

                publisher = re.sub("!", "", dl["ComicPublisher"])
                year = dl["ComicYear"]

                if dl["Corrected_Type"] is not None:
                    booktype = dl["Corrected_Type"]
                else:
                    booktype = dl["Type"]
                if booktype == "Print" or all([booktype != "Print", runtime.current().config.FORMAT_BOOKTYPE is False]):
                    chunk_fb = re.sub(r"\$Type", "", runtime.current().config.FOLDER_FORMAT)
                    chunk_b = re.compile(r"\s+")
                    chunk_folder_format = chunk_b.sub(" ", chunk_fb)
                else:
                    chunk_folder_format = runtime.current().config.FOLDER_FORMAT

                comversion = dl["ComicVersion"]
                if comversion is None:
                    comversion = "None"
                if comversion == "None":
                    chunk_f_f = re.sub(r"\$VolumeN", "", chunk_folder_format)
                    chunk_f = re.compile(r"\s+")
                    chunk_folder = chunk_f.sub(" ", chunk_f_f)
                else:
                    chunk_folder = chunk_folder_format

                imprint = dl["PublisherImprint"]
                if any([imprint is None, imprint == "None"]):
                    chunk_f_f = re.sub(r"\$Imprint", "", chunk_folder)
                    chunk_f = re.compile(r"\s+")
                    folderformat = chunk_f.sub(" ", chunk_f_f)
                else:
                    folderformat = chunk_folder

                values = {
                    "$Series": comicname_folder,
                    "$Publisher": publisher,
                    "$Imprint": imprint,
                    "$Year": year,
                    "$series": comicname_folder.lower(),
                    "$publisher": publisher.lower(),
                    "$VolumeY": "V" + str(year),
                    "$VolumeN": comversion,
                    "$Type": booktype,
                }

                ccdir = re.sub(r"[\\|/]", "%&", runtime.current().config.NEWCOM_DIR)
                ddir = re.sub(r"[\\|/]", "%&", runtime.current().config.DESTINATION_DIR)
                dlc = re.sub(r"[\\|/]", "%&", dl["ComicLocation"])

                if runtime.current().config.FFTONEWCOM_DIR:
                    if runtime.current().config.FOLDER_FORMAT == "":
                        comlocation = re.sub(ddir, ccdir, dlc).strip()
                    else:
                        first = replace_all(folderformat, values)
                        if runtime.current().config.REPLACE_SPACES:
                            first = first.replace(" ", runtime.current().config.REPLACE_CHAR or "_")
                        comlocation = os.path.join(runtime.current().config.NEWCOM_DIR, first).strip()

                else:
                    comlocation = re.sub(ddir, ccdir, dlc).strip()

                try:
                    com_done = re.sub("%&", os.sep.encode().decode("unicode-escape"), comlocation).strip()
                except Exception as e:
                    logger.warn("[%s] error during conversion: %s" % (comlocation, e))
                    com_done = comlocation.replace("%&", os.sep).strip()

                comloc.append({"comlocation": com_done, "origlocation": dl["ComicLocation"], "comicid": dl["ComicID"]})

            if len(comloc) > 0:
                if runtime.current().config.FFTONEWCOM_DIR:
                    logger.info(
                        "FFTONEWCOM_DIR is enabled. Applying the existing folder format to ALL directories regardless of existing location paths"
                    )
                else:
                    logger.info(
                        "FFTONEWCOM_DIR is not enabled. I will keep existing subdirectory paths, and will only change the actual Comic Location in the path."
                    )
                    logger.fdebug(" (ie. /mnt/Comics/Marvel/Hush-(2012) to /mnt/mynewLocation/Marvel/Hush-(2012) ")

                for cl in comloc:
                    ctrlVal = {"ComicID": cl["comicid"]}
                    newVal = {"ComicLocation": cl["comlocation"]}
                    db.upsert("comics", newVal, ctrlVal)
                    logger.fdebug("Updated : " + cl["origlocation"] + " .: TO :. " + cl["comlocation"])
                logger.info(
                    "Updated " + str(len(comloc)) + " series to a new Comic Location as specified in the config.ini"
                )
            else:
                logger.fdebug(
                    "Failed in updating the Comic Locations. Check Folder Format string and/or log the issue."
                )
        else:
            logger.info(
                "There are no series in your watchlist to Update the locations. Not updating anything at this time."
            )
        runtime.current().config.writeconfig(values={"locmove": False})
    else:
        logger.info("No new ComicLocation path specified - not updating. Set NEWCOMD_DIR in config.ini")
    return


def publisher_recency_days(publisher):
    """How long a series stays on the weekly watchlist after its latest issue."""
    name = (publisher or "").lower()
    if any(major in name for major in ("marvel", "dc", "darkhorse")):
        return runtime.current().config.BIGGIE_PUB
    return runtime.current().config.INDIE_PUB


def checkthepub(ComicID):
    from sqlalchemy import select

    pubchk = db.select_one(select(comics).where(comics.c.ComicID == ComicID))
    if pubchk is None:
        logger.fdebug(
            "No publisher information found to aid in determining series..defaulting to base check of 55 days."
        )
        return runtime.current().config.BIGGIE_PUB
    return publisher_recency_days(pubchk["ComicPublisher"])


_havetotals_cache = None
_havetotals_cache_time = 0


def havetotals(refreshit=None):
    global _havetotals_cache, _havetotals_cache_time
    import time

    from sqlalchemy import delete, func, select

    from comicarr.app.common.dates import today

    now = time.monotonic()
    if _havetotals_cache is not None and (now - _havetotals_cache_time) < 30 and not refreshit:
        return _havetotals_cache

    comics_list = []

    if refreshit is None:
        if runtime.current().config.ANNUALS_ON:
            totals = (
                select(annuals.c.ComicID, func.count(annuals.c.IssueID).label("TotalAnnuals"))
                .group_by(annuals.c.ComicID)
                .subquery()
            )
            stmt = (
                select(comics, func.coalesce(totals.c.TotalAnnuals, 0).label("TotalAnnuals"))
                .outerjoin(totals, totals.c.ComicID == comics.c.ComicID)
                .order_by(comics.c.ComicSortName, comics.c.ComicID)
            )
            comiclist = db.select_all(stmt)
        else:
            stmt = select(comics).order_by(comics.c.ComicSortName, comics.c.ComicID)
            comiclist = db.select_all(stmt)
    else:
        comiclist = []
        stmt = (
            select(
                comics.c.ComicID,
                comics.c.Have,
                comics.c.Total,
                func.count(annuals.c.IssueID).label("TotalAnnuals"),
            )
            .outerjoin(annuals, annuals.c.ComicID == comics.c.ComicID)
            .where(comics.c.ComicID == refreshit)
            .group_by(comics.c.ComicID, comics.c.Have, comics.c.Total)
        )
        comicref = db.select_one(stmt)
        comiclist.append(
            {
                "ComicID": comicref["ComicID"],
                "Have": comicref["Have"],
                "Total": comicref["Total"],
                "TotalAnnuals": comicref["TotalAnnuals"],
            }
        )

    for comic in comiclist:
        try:
            totalissues = comic["Total"]
            haveissues = comic["Have"]
        except TypeError:
            logger.warn(
                "[Warning] ComicID: "
                + str(comic["ComicID"])
                + " is incomplete - Removing from DB. You should try to re-add the series."
            )
            with db.get_engine().begin() as conn:
                conn.execute(
                    delete(comics).where(comics.c.ComicID == comic["ComicID"], comics.c.ComicName.like("Comic ID%"))
                )
                conn.execute(
                    delete(issues).where(issues.c.ComicID == comic["ComicID"], issues.c.ComicName.like("Comic ID%"))
                )
            continue

        if not haveissues:
            haveissues = 0

        if refreshit is not None:
            if haveissues > totalissues:
                return True
            else:
                return False

        if any([haveissues == "None", haveissues is None]):
            haveissues = 0
        if any([totalissues == "None", totalissues is None]):
            totalissues = 0

        try:
            percent = (haveissues * 100.0) / totalissues
            if percent > 100:
                percent = 101
        except (ZeroDivisionError, TypeError):
            percent = 0
            totalissues = "?"

        if comic["LatestDate"] is None:
            logger.warn(
                comic["ComicName"]
                + " has not finished loading. Nulling some values so things display properly until they can populate."
            )
            recentstatus = "Loading"
        elif comic["ComicPublished"] is None or comic["ComicPublished"] == "" or comic["LatestDate"] is None:
            recentstatus = "Unknown"
        elif comic["ForceContinuing"] == 1:
            recentstatus = "Continuing"
        elif "present" in comic["ComicPublished"].lower() or (today()[:4] in comic["LatestDate"]):
            if "Err" in comic["LatestDate"]:
                recentstatus = "Loading"
            else:
                latestdate = comic["LatestDate"]
                if "-" in latestdate[:3]:
                    st_date = latestdate.find("-")
                    st_remainder = latestdate[st_date + 1 :]
                    st_year = latestdate[:st_date]
                    year = "20" + st_year
                    latestdate = str(year) + "-" + str(st_remainder)
                c_date = datetime.date(int(latestdate[:4]), int(latestdate[5:7]), 1)
                n_date = datetime.date.today()
                recentchk = (n_date - c_date).days
                if comic["NewPublish"] is True:
                    recentstatus = "Continuing"
                else:
                    if recentchk < 55:
                        recentstatus = "Continuing"
                    else:
                        recentstatus = "Ended"
        else:
            recentstatus = "Ended"

        if recentstatus == "Loading":
            cpub = comic["ComicPublished"]
        else:
            try:
                cpub = re.sub("(N)", "", comic["ComicPublished"]).strip()
            except Exception as e:
                if comic["cv_removed"] == 0:
                    logger.warn(
                        "[Error: %s] No Publisher found for %s - you probably want to Refresh the series when you get a chance."
                        % (e, comic["ComicName"])
                    )
                cpub = None

        comictype = comic["Type"]
        try:
            if (
                any([comictype == "None", comictype is None, comictype == "Print"])
                and all(
                    [comic["Corrected_Type"] != "TPB", comic["Corrected_Type"] != "GN", comic["Corrected_Type"] != "HC"]
                )
            ) or all([comic["Corrected_Type"] is not None, comic["Corrected_Type"] == "Print"]):
                comictype = None
            else:
                if comic["Corrected_Type"] is not None:
                    comictype = comic["Corrected_Type"]
        except Exception:
            comictype = None

        if any([comic["ComicVersion"] is None, comic["ComicVersion"] == "None", comic["ComicVersion"] == ""]):
            cversion = None
        else:
            cversion = comic["ComicVersion"]

        if comic["ComicImage"] is None:
            comicImage = "cache/%s.jpg" % comic["ComicID"]
        else:
            comicImage = comic["ComicImage"]

        comics_list.append(
            {
                "ComicID": comic["ComicID"],
                "ComicName": comic["ComicName"],
                "ComicSortName": comic["ComicSortName"],
                "ComicPublisher": comic["ComicPublisher"],
                "ComicYear": comic["ComicYear"],
                "ComicImage": comicImage,
                "LatestIssue": comic["LatestIssue"],
                "IntLatestIssue": comic["intLatestIssue"],
                "LatestDate": comic["LatestDate"],
                "ComicVolume": cversion,
                "ComicPublished": cpub,
                "PublisherImprint": comic["PublisherImprint"],
                "Status": comic["Status"],
                "recentstatus": recentstatus,
                "percent": percent,
                "totalissues": totalissues,
                "haveissues": haveissues,
                "DateAdded": comic["LastUpdated"],
                "Type": comic["Type"],
                "Corrected_Type": comic["Corrected_Type"],
                "displaytype": comictype,
                "cv_removed": comic["cv_removed"],
            }
        )

    if not refreshit:
        _havetotals_cache = comics_list
        _havetotals_cache_time = now

    return comics_list


def listPull(weeknumber, year):
    from sqlalchemy import select

    library = {}
    rows = db.select_all(
        select(weekly.c.ComicID).where(weekly.c.weeknumber == str(weeknumber), weekly.c.year == str(year))
    )
    for row in rows:
        library[row["ComicID"]] = row["ComicID"]
    return library


def haveit_for_series_id(library, series_id):
    """Return library membership for this exact series ID, or ``"No"``.

    Add Series marks a ComicVine result as already added only when this
    ComicID is in the library. A ``name:title:year`` alias must not mark a
    different ComicVine series as added (#867).
    """
    if not series_id:
        return "No"
    entry = library.get(series_id)
    if entry is None:
        return "No"
    return entry


def listLibrary(comicid=None):
    from sqlalchemy import select

    library = {}
    if comicid is None:
        if runtime.current().config.ANNUALS_ON is True:
            stmt = (
                select(
                    comics.c.ComicID,
                    annuals.c.ReleaseComicID,
                    comics.c.Status,
                    comics.c.ComicName,
                    comics.c.ComicYear,
                    comics.c.MalID,
                    comics.c.MangaDexID,
                )
                .outerjoin(annuals, comics.c.ComicID == annuals.c.ComicID)
                .order_by(comics.c.ComicID)
            )
        else:
            stmt = select(
                comics.c.ComicID,
                comics.c.Status,
                comics.c.ComicName,
                comics.c.ComicYear,
                comics.c.MalID,
                comics.c.MangaDexID,
            ).order_by(comics.c.ComicID)
    else:
        cleaned_id = re.sub("4050-", "", comicid).strip()
        if runtime.current().config.ANNUALS_ON is True:
            stmt = (
                select(
                    comics.c.ComicID,
                    annuals.c.ReleaseComicID,
                    comics.c.Status,
                    comics.c.ComicName,
                    comics.c.ComicYear,
                    comics.c.MalID,
                    comics.c.MangaDexID,
                )
                .outerjoin(annuals, comics.c.ComicID == annuals.c.ComicID)
                .where(comics.c.ComicID == cleaned_id)
            )
        else:
            stmt = select(
                comics.c.ComicID,
                comics.c.Status,
                comics.c.ComicName,
                comics.c.ComicYear,
                comics.c.MalID,
                comics.c.MangaDexID,
            ).where(comics.c.ComicID == cleaned_id)

    rows = series_queries.first_row_per_series(db.select_all(stmt))
    for row in rows:
        library[row["ComicID"]] = {"comicid": row["ComicID"], "status": row["Status"]}
        try:
            if row["ReleaseComicID"] is not None:
                library[row["ReleaseComicID"]] = {"comicid": row["ComicID"], "status": row["Status"]}
        except Exception:
            pass
        try:
            name = row["ComicName"]
            year = row["ComicYear"]
            if name and year:
                # Provider-crosswalk alias for Metron / manga search. ComicVine
                # Add Series must not use this key — same-title series collide (#867).
                name_key = "name:" + name.lower().strip() + ":" + str(year).strip()
                library[name_key] = {"comicid": row["ComicID"], "status": row["Status"]}
        except Exception:
            pass
        try:
            mal_id = row.get("MalID")
            if mal_id:
                mal_key = series_kind.add_prefix(mal_id, series_kind.SeriesProvider.MYANIMELIST)
                library[mal_key] = {"comicid": row["ComicID"], "status": row["Status"]}
            mangadex_id = row.get("MangaDexID")
            if mangadex_id:
                mangadex_key = series_kind.add_prefix(mangadex_id, series_kind.SeriesProvider.MANGADEX)
                library[mangadex_key] = {"comicid": row["ComicID"], "status": row["Status"]}
        except Exception as e:
            logger.fdebug("[SERIES] Cross-index by MAL/MangaDex ID failed for %s: %s" % (row.get("ComicID"), e))

    return library


def incr_snatched(ComicID):
    from sqlalchemy import select

    incr_count = db.select_one(select(comics.c.Have).where(comics.c.ComicID == ComicID))
    logger.fdebug("Incrementing HAVE count total to : " + str(incr_count["Have"] + 1))
    newCtrl = {"ComicID": ComicID}
    newVal = {"Have": incr_count["Have"] + 1}
    db.upsert("comics", newVal, newCtrl)
    return


def get_issue_title(IssueID=None, ComicID=None, IssueNumber=None, IssueArcID=None):
    from sqlalchemy import select

    from comicarr.app.common.configured import issuedigits

    if IssueID:
        issue = db.select_one(select(issues).where(issues.c.IssueID == IssueID))
        if issue is None:
            issue = db.select_one(select(annuals).where(annuals.c.IssueID == IssueID))
            if issue is None:
                logger.fdebug("Unable to locate given IssueID within the db. Assuming Issue Title is None.")
                return None
    else:
        issue = db.select_one(
            select(issues).where(issues.c.ComicID == ComicID, issues.c.Int_IssueNumber == issuedigits(IssueNumber))
        )
        if issue is None:
            issue = db.select_one(select(annuals).where(annuals.c.IssueID == IssueID))
            if issue is None:
                if IssueArcID:
                    issue = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == IssueArcID))
                    if issue is None:
                        logger.fdebug("Unable to locate given IssueID within the db. Assuming Issue Title is None.")
                        return None
                else:
                    logger.fdebug("Unable to locate given IssueID within the db. Assuming Issue Title is None.")
                    return None

    return issue["IssueName"]


def latestdate_fix():
    from sqlalchemy import select

    from comicarr.app.common.strings import filesafe

    datefix = []
    cnupdate = []
    comiclist = db.select_all(select(comics))
    for cl in comiclist:
        if cl["ComicName_Filesafe"] is None:
            cnupdate.append({"comicid": cl["ComicID"], "comicname_filesafe": filesafe(cl["ComicName"])})
        latestdate = cl["LatestDate"]
        try:
            if latestdate[8:] == "":
                if len(latestdate) <= 7:
                    finddash = latestdate.find("-")
                    if finddash != 4:
                        lat_month = latestdate[:finddash]
                        lat_year = latestdate[finddash + 1 :]
                    else:
                        lat_month = latestdate[finddash + 1 :]
                        lat_year = latestdate[:finddash]

                    latestdate = (lat_year) + "-" + str(lat_month) + "-01"
                    datefix.append({"comicid": cl["ComicID"], "latestdate": latestdate})
        except Exception:
            datefix.append({"comicid": cl["ComicID"], "latestdate": "0000-00-00"})

    if len(datefix) > 0:
        logger.info(
            "Preparing to correct/fix "
            + str(len(datefix))
            + " series that have incorrect values given for the Latest Date field."
        )
        for df in datefix:
            newCtrl = {"ComicID": df["comicid"]}
            newVal = {"LatestDate": df["latestdate"]}
            db.upsert("comics", newVal, newCtrl)
    if len(cnupdate) > 0:
        logger.info(
            "Preparing to update " + str(len(cnupdate)) + " series on your watchlist for use with non-ascii characters"
        )
        for cn in cnupdate:
            newCtrl = {"ComicID": cn["comicid"]}
            newVal = {"ComicName_Filesafe": cn["comicname_filesafe"]}
            db.upsert("comics", newVal, newCtrl)

    return


def issue_status(IssueID):
    from sqlalchemy import select

    IssueID = str(IssueID)

    isschk = db.select_one(select(issues).where(issues.c.IssueID == IssueID))
    if isschk is None:
        isschk = db.select_one(select(annuals).where(annuals.c.IssueID == IssueID, annuals.c.Deleted != 1))
        if isschk is None:
            isschk = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == IssueID))
            if isschk is None:
                logger.warn("Unable to retrieve IssueID from db. This is a problem. Aborting.")
                return False

    if any([isschk["Status"] == "Downloaded", isschk["Status"] == "Snatched"]):
        return True
    else:
        return False


def want_manga_volume(comic_id, volume_number):
    """Let the searches look for a volume again after Stop wanting."""
    from comicarr.app.manga import volumes

    identity = volumes.volume_id(comic_id, volume_number)
    if identity is None or volumes.find_volume(identity) is None:
        return {"success": False, "error": "Volume not found", "code": "volume_not_found"}
    volumes.want_volume(identity, True, only_from_status=[volumes.IGNORED])
    return {"success": True}


def set_manga_volume_end(comic_id, volume_number, last_chapter):
    """Record the chapter an operator says a manga volume ends at; None clears it."""
    from comicarr.app.manga.volumes import set_volume_end

    comic = series_queries.get_comic(comic_id)
    if not comic:
        return {"success": False, "error": "Series not found", "code": "series_not_found"}
    if not series_kind.is_manga(comic[0]):
        return {"success": False, "error": "Only a manga series has volumes", "code": "not_manga"}
    try:
        end = set_volume_end(comic_id, volume_number, last_chapter)
    except ValueError:
        return {
            "success": False,
            "error": "Give a volume number and a last chapter above zero",
            "code": "invalid_volume_end",
        }
    return {"success": True, "last_chapter": end}
