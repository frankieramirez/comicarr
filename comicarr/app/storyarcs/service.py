#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Story Arcs domain service — arc CRUD, reading list, upcoming.

Module-level functions (not classes) — matches existing codebase style.
"""

import datetime
import os
import random
import re
import time

import requests

import comicarr
from comicarr.app.common import configured as configured
from comicarr.app.common import placement
from comicarr.app.common import strings as common_strings
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import comics, issues, storyarcs
from comicarr.app.core.workers import start_background_thread
from comicarr.app.library import filers
from comicarr.app.metadata import cv
from comicarr.app.storyarcs import queries as arc_queries
from comicarr.app.storyarcs import service as storyarcs_service

ALLOWED_ARC_STATUSES = {"Wanted", "Read", "Skipped"}


def arc_image(cv_arc_id):
    """The picture saved for an arc when it was added, or None."""
    cache = runtime.current().config.CACHE_DIR
    try:
        number = int(cv_arc_id)
    except (TypeError, ValueError):
        return None
    if not cache:
        return None
    path = os.path.join(cache, "storyarcs", "%d-banner.jpg" % number)
    return path if os.path.isfile(path) else None


def _build_arc_summary(row):
    """Build a summary dict from an arc row with aggregated stats."""
    total = row["Total"] or 0
    have = row["Have"] or 0
    try:
        percent = round((have * 100.0) / total, 1) if total > 0 else 0
    except (ZeroDivisionError, TypeError):
        percent = 0

    min_year = row["min_year"]
    max_year = row["max_year"]
    if min_year is None or max_year is None:
        span_years = None
    elif min_year == max_year:
        span_years = str(max_year)
    else:
        span_years = "%s - %s" % (min_year, max_year)

    return {
        "StoryArcID": row["StoryArcID"],
        "StoryArc": row["StoryArc"],
        "TotalIssues": total,
        "Have": have,
        "Total": total,
        "percent": percent,
        "SpanYears": span_years,
        "CV_ArcID": row["CV_ArcID"],
        "Publisher": row["Publisher"],
        "ArcImage": os.path.basename(image) if (image := arc_image(row["CV_ArcID"])) else None,
    }


def list_arcs(custom_only=False):
    """List all story arcs with aggregated stats and computed fields."""
    rows = arc_queries.list_arcs(custom_only=custom_only)
    return [_build_arc_summary(row) for row in rows]


def get_arc_detail(arc_id):
    """Get a single story arc with summary stats and all issues."""
    arc_row = arc_queries.get_arc_stats(arc_id)
    if arc_row is None:
        return None

    arc_summary = _build_arc_summary(arc_row)
    issues = arc_queries.get_arc_issues(arc_id)

    return {"arc": arc_summary, "issues": issues, "missing": _missing_series_groups(arc_id)}


def delete_arc(arc_id, arc_name=None, delete_type=None):
    """Delete an entire story arc."""
    arc_queries.delete_arc(arc_id, arc_name=arc_name, delete_type=delete_type)
    logger.info("[DELETE-ARC] Removed %s from Story Arcs" % arc_id)
    return {"success": True}


def delete_arc_issue(issue_arc_id, manual=None):
    """Remove a single issue from a story arc (soft-delete by default)."""
    if not arc_queries.soft_delete_arc_issue(issue_arc_id, manual=manual):
        return {"success": False, "status_code": 404, "error": "Arc issue not found: %s" % issue_arc_id}
    logger.info("[DELETE-ARC] Removed %s from the Story Arc" % issue_arc_id)
    return {"success": True}


def set_issue_status(issue_arc_id, status):
    """Update the status of a single arc issue. "Unread" brings back what it was before it was read."""
    if status == "Unread":
        if not arc_queries.set_issue_unread(issue_arc_id):
            return {"success": False, "status_code": 404, "error": "Arc issue not found: %s" % issue_arc_id}
        return {"success": True}
    if status not in ALLOWED_ARC_STATUSES:
        return {"success": False, "error": "Invalid status"}

    if not arc_queries.set_issue_status(issue_arc_id, status):
        return {"success": False, "status_code": 404, "error": "Arc issue not found: %s" % issue_arc_id}
    return {"success": True}


def want_all_issues(arc_id, audit_identity):
    """Mark all eligible arc issues as Wanted and trigger search.

    Restores the original ``want_all_issues`` → ``_read_get_wanted`` flow so
    arc issues whose series is not in the library still get a one-off search
    and the toast count includes those rows. Dual-write of library Status +
    AcquisitionIntent happens in ``_read_get_wanted``.
    """
    mismatched = arc_queries.count_wanted_intent_divergence()
    if mismatched:
        logger.warn("[STORYARC] %s library issue(s) have Status=Wanted but skipped/ignored intent" % mismatched)
    queued, skipped = arc_queries.want_all_issues(arc_id)
    if queued > 0:
        start_background_thread(
            _read_get_wanted,
            args=(arc_id, audit_identity),
            name="StoryArcWantedSearch",
        )
    return {"success": True, "data": {"queued": queued, "skipped": skipped}}


def get_missing_series(arc_id):
    """Series in the arc that are not in the library, with needed-issue counts."""
    if arc_queries.get_arc_stats(arc_id) is None:
        return None
    return _missing_series_groups(arc_id)


def _missing_series_groups(arc_id):
    groups = {}
    ordered = []
    for row in arc_queries.get_missing_series_rows(arc_id):
        comic_id = (row["ComicID"] or "").strip()
        key = comic_id or (row["ComicName"] or "").strip().lower()
        if not key:
            continue
        group = groups.get(key)
        if group is None:
            group = {
                "series_name": row["ComicName"] or "Unknown series",
                "comic_id": comic_id,
                "series_year": row["SeriesYear"],
                "publisher": row["Publisher"],
                "issue_count": 0,
                "issue_numbers": [],
            }
            groups[key] = group
            ordered.append(group)
        group["issue_count"] += 1
        group["issue_numbers"].append(row["IssueNumber"])
        if not group["series_year"] and row["SeriesYear"]:
            group["series_year"] = row["SeriesYear"]
        if not group["publisher"] and row["Publisher"]:
            group["publisher"] = row["Publisher"]
    return ordered


def resolve_missing_series(arc_id):
    """Attach a ComicVine volume match to each missing arc series."""
    groups = get_missing_series(arc_id)
    if groups is None:
        return None

    from comicarr.app.search import mb

    for group in groups:
        match = None
        if group["comic_id"]:
            match = {
                "comic_id": group["comic_id"],
                "name": group["series_name"],
                "year": group["series_year"],
                "publisher": group["publisher"],
                "image": None,
            }
        else:
            try:
                found = mb.findComic(group["series_name"], None, None, limit=5)
            except Exception as e:
                logger.error("[STORYARC] ComicVine lookup failed for '%s': %s" % (group["series_name"], e))
                found = None
            results = found.get("results") if isinstance(found, dict) else found
            if results:
                top = results[0]
                comic_id = _normalize_comic_id(top.get("comicid"))
                if comic_id:
                    match = {
                        "comic_id": comic_id,
                        "name": top.get("name"),
                        "year": top.get("comicyear"),
                        "publisher": top.get("publisher"),
                        "image": top.get("comicimage"),
                    }
        group["match"] = match
    return groups


def _normalize_comic_id(comic_id):
    if comic_id in (None, ""):
        return None
    comic_id = str(comic_id).strip()
    if comic_id.startswith("4050-"):
        comic_id = re.sub("4050-", "", comic_id).strip()
    try:
        from comicarr.app.metadata import metron

        if metron.is_metron_id(comic_id):
            cv_id = metron.get_cv_id(comic_id)
            if not cv_id:
                return None
            comic_id = str(cv_id).strip()
    except Exception as e:
        logger.error("[STORYARC] Metron resolution failed for %s: %s" % (comic_id, e))
        return None
    return comic_id or None


def add_missing_series(arc_id, additions):
    """Queue confirmed missing series for import and spawn the want worker."""
    arc_row = arc_queries.get_arc_stats(arc_id)
    if arc_row is None:
        return {"success": False, "error": "Story arc not found"}

    comic_ids = []
    for addition in additions or []:
        if not isinstance(addition, dict):
            continue
        series_name = str(addition.get("series_name") or "").strip()
        comic_id = _normalize_comic_id(addition.get("comic_id"))
        if not series_name or not comic_id or comic_id in comic_ids:
            continue
        arc_queries.link_unlinked_series_rows(arc_id, series_name, comic_id)
        comic_ids.append(comic_id)

    if not comic_ids:
        return {"success": False, "error": "No valid series to add"}

    from comicarr.app.series import add as series_add

    series_add.queue_series_adds(
        [{"comicid": comic_id, "comicname": None, "seriesyear": None} for comic_id in comic_ids]
    )

    start_background_thread(
        _want_issues_after_imports,
        args=(arc_id, comic_ids, arc_row["StoryArc"]),
        name="ArcAddMissing",
    )

    logger.info("[STORYARC] Queued %d missing series for arc %s" % (len(comic_ids), arc_id))
    return {"success": True, "queued": len(comic_ids)}


_SERIES_ADD_TIMEOUT = 900
_SERIES_ADD_POLL = 5


def _wait_for_series_added(comic_id):
    """Block until a queued import leaves the Loading state."""
    deadline = time.time() + _SERIES_ADD_TIMEOUT
    while time.time() < deadline:
        row = arc_queries.get_comic_status(comic_id)
        if row is not None and row["Status"] != "Loading":
            return True
        time.sleep(_SERIES_ADD_POLL)
    return False


def _want_issues_after_imports(arc_id, comic_ids, arc_name):
    try:
        for comic_id in comic_ids:
            if not _wait_for_series_added(comic_id):
                logger.warn("[STORYARC] Timed out waiting for series %s to finish adding" % comic_id)
        summary = _want_arc_issues(arc_id, "storyarc-add-missing")
        logger.info(
            "[STORYARC] Add-missing for %s: %d wanted, %d unresolved"
            % (arc_name, summary["wanted"], summary["unresolved"])
        )
        try:
            from comicarr.app.activity.producers import emit_arc_activity

            emit_arc_activity("add", "succeeded", arc_id, arc_name)
        except Exception as e:
            logger.fdebug("[ACTIVITY] add.succeeded @arc emit skipped: %s" % e)
    except Exception as e:
        logger.error("[STORYARC] Add-missing worker failed for %s: %s" % (arc_id, e))
        try:
            from comicarr.app.activity.producers import emit_arc_activity

            emit_arc_activity(
                "add",
                "failed",
                arc_id,
                arc_name,
                reason_code="import_failed",
                reason_detail=str(e)[:200],
            )
        except Exception as emit_error:
            logger.fdebug("[ACTIVITY] add.failed @arc emit skipped: %s" % emit_error)


def _want_arc_issues(arc_id, audit_identity):
    """Mark every acquirable arc issue Wanted, linking real IssueIDs.

    Rows whose issue exists in the library take that issue's identity; newly
    wanted issues get a search queued. Rows still without a library issue are
    only marked Wanted in the arc. Add-missing does not override an earlier
    explicit Skip or Ignore on the library issue.
    """
    from comicarr.app.series import queries as series_queries

    wanted = 0
    unresolved = 0
    skipped = 0
    for row in arc_queries.get_arc_rows(arc_id):
        if row["Status"] in ("Downloaded", "Archived", "Snatched"):
            skipped += 1
            continue

        issue = None
        if row["IssueID"]:
            issue = arc_queries.find_library_issue(issue_id=row["IssueID"])
        if issue is None and row["ComicID"]:
            issue = arc_queries.find_library_issue(
                comic_id=row["ComicID"],
                int_issue_number=configured.issuedigits(row["IssueNumber"]),
            )

        if issue is None:
            unresolved += 1
            arc_queries.set_arc_issue_fields(row["IssueArcID"], {"Status": "Wanted"})
            continue

        fields = {"IssueID": issue["IssueID"], "ComicID": issue["ComicID"]}
        intent = str(issue.get("AcquisitionIntent") or "").strip().lower()
        declined = intent in ("skipped", "ignored") or str(issue["Status"]).strip().lower() in ("skipped", "ignored")
        if issue["Status"] in ("Downloaded", "Archived", "Snatched"):
            fields["Status"] = issue["Status"]
            skipped += 1
        elif declined:
            fields["Status"] = issue["Status"]
            skipped += 1
        else:
            fields["Status"] = "Wanted"
            already_wanted = issue["Status"] == "Wanted"
            if already_wanted:
                skipped += 1
            else:
                series_queries.set_issue_status(issue["IssueID"], "Wanted", audit_identity, table="issues")
                wanted += 1
                _enqueue_arc_search(issue)
        if row["IssueNumber"]:
            fields["Int_IssueNumber"] = configured.issuedigits(row["IssueNumber"])
        arc_queries.set_arc_issue_fields(row["IssueArcID"], fields)
    return {"wanted": wanted, "unresolved": unresolved, "skipped": skipped}


def _enqueue_arc_search(issue):
    from comicarr.app.search.commands import enqueue_search_command

    try:
        enqueue_search_command(
            {
                "issueid": issue["IssueID"],
                "comicid": issue["ComicID"],
                "comicname": issue["ComicName"],
                "seriesyear": issue["ComicYear"],
                "issuenumber": issue["Issue_Number"],
                "booktype": issue["Type"],
            },
            trigger="storyarc_wanted",
        )
    except Exception as e:
        logger.error("[STORYARC] Failed to queue search for %s: %s" % (issue["IssueID"], e))


def refresh_arc(arc_id):
    """Refresh a story arc from ComicVine in the background."""
    arc_row = arc_queries.get_arc_for_refresh(arc_id)
    if arc_row is None:
        return {"success": False, "error": "Story arc not found"}

    start_background_thread(
        _add_story_arc,
        kwargs={
            "arcid": arc_row["StoryArcID"],
            "cvarcid": arc_row["CV_ArcID"],
            "storyarcname": arc_row["StoryArc"],
            "storyarcissues": None,
            "arclist": None,
            "arcrefresh": True,
        },
        name="StoryArcRefresh",
    )

    return {"success": True, "message": "Refreshing %s from ComicVine" % arc_row["StoryArc"]}


def add_arc(params):
    """Add a story arc found in arc search, in the background.

    The arc search page posted here for a long time with no route behind it,
    so adding an arc always failed (#1503).
    """
    from comicarr.app.search import mb

    cvarcid = str(params.get("cvarcid") or params.get("arcid") or "").strip()
    name = str(params.get("storyarcname") or "").strip()
    arclist = str(params.get("arclist") or "").strip()
    if not cvarcid or not name:
        return {"success": False, "error": "Story arc ID and name are required"}
    # Search does not know which arcs are tracked. A refresh keeps their issues
    # as they are; a second add would list each issue twice.
    tracked = arc_queries.get_arc_id_by_comicvine_id(cvarcid)
    if tracked:
        return refresh_arc(tracked)
    if not arclist:
        # Arc search results never carry the issue list; ComicVine gives it per arc.
        arcinfo = mb.storyarcinfo(cvarcid)
        if arcinfo is None:
            return {"success": False, "error": "ComicVine did not return this story arc. Try again later."}
        arclist = arcinfo["arclist"]
    if not arclist:
        return {"success": False, "error": "ComicVine lists no issues for this story arc"}
    try:
        issues = int(params.get("storyarcissues") or 0)
    except (TypeError, ValueError):
        issues = 0
    # The worker reads no more issues than this count.
    issues = issues or len(arclist.split("|"))

    start_background_thread(
        _add_story_arc,
        kwargs={
            "arcid": str(params.get("arcid") or cvarcid),
            "cvarcid": cvarcid,
            "storyarcname": name,
            "storyarcissues": issues,
            "arclist": arclist,
            "storyarcpublisher": params.get("storyarcpublisher"),
            "image": params.get("image"),
        },
        name="StoryArcAdd",
    )
    return {"success": True, "message": "Adding %s from ComicVine" % name}


def _read_get_wanted(StoryArcID, audit_identity):
    """Queue story arc issues as Wanted and add to search queue.

    Extracted from WebInterface.ReadGetWanted — standalone, no CherryPy deps.
    Library issues dual-write AcquisitionIntent with Status via
    ``set_issue_status`` so Want all actually wants skipped/ignored rows.
    """
    stupdate = []
    add_to_search_queue = []
    wantedlist = db.raw_select_all(
        "SELECT * FROM storyarcs WHERE StoryArcID=? AND COALESCE(Manual, '') != 'deleted' AND Status NOT IN ('Downloaded', 'Archived', 'Snatched', 'Read')",
        [StoryArcID],
    )
    if wantedlist is not None:
        for want in wantedlist:
            issuechk = db.raw_select_one(
                "SELECT a.Type, a.ComicYear as SeriesYear, b.ComicName, b.Issue_Number, b.ComicID, b.IssueID FROM comics as a INNER JOIN issues as b on a.ComicID = b.ComicID WHERE b.IssueID=?",
                [want["IssueArcID"]],
            )
            SARC = want["StoryArc"]
            IssueArcID = want["IssueArcID"]
            if issuechk is None:
                s_comicid = want["ComicID"]
                s_issueid = want["IssueArcID"]
                actual_issueid = None
                BookType = want["Type"]
                stdate = want["ReleaseDate"]
                issdate = want["IssueDate"]
                logger.fdebug("-- NOT a watched series queue.")
                logger.fdebug("%s -- #%s" % (want["ComicName"], want["IssueNumber"]))
                logger.fdebug("Story Arc %s : queueing the selected issue..." % SARC)
                logger.fdebug("IssueArcID : %s" % IssueArcID)
                logger.fdebug("ComicID: %s --- IssueID: %s" % (s_comicid, s_issueid))
                logger.fdebug("ReleaseDate: %s --- IssueDate: %s" % (stdate, issdate))
                issueyear = want["IssueYEAR"]
                logger.fdebug("IssueYear: %s" % issueyear)
                if issueyear is None or issueyear == "None":
                    try:
                        logger.fdebug("issdate:" + str(issdate))
                        issueyear = issdate[:4]
                        if not issueyear.startswith("19") and not issueyear.startswith("20"):
                            issueyear = stdate[:4]
                    except Exception as e:
                        logger.fdebug("[STORYARC] Error parsing issue year: %s" % e)
                        issueyear = stdate[:4]

                passinfo = {
                    "issueid": s_issueid,
                    "comicname": want["ComicName"],
                    "seriesyear": want["SeriesYear"],
                    "comicid": s_comicid,
                    "issuenumber": want["IssueNumber"],
                    "booktype": BookType,
                }
            else:
                s_comicid = issuechk["ComicID"]
                s_issueid = issuechk["IssueID"]
                actual_issueid = None
                logger.fdebug("-- watched series queue.")
                logger.fdebug("%s --- #%s" % (issuechk["ComicName"], issuechk["Issue_Number"]))
                passinfo = {
                    "issueid": s_issueid,
                    "comicname": issuechk["ComicName"],
                    "seriesyear": issuechk["SeriesYear"],
                    "comicid": s_comicid,
                    "issuenumber": issuechk["Issue_Number"],
                    "booktype": issuechk["Type"],
                }

            add_to_search_queue.append(passinfo)

            logger.fdebug(
                "Marking %s #%s (%s) as Wanted for future searches."
                % (want["ComicName"], want["IssueNumber"], want["SeriesYear"])
            )
            stupdate.append({"Status": "Wanted", "IssueArcID": IssueArcID, "IssueID": actual_issueid})

    watchlistchk = db.raw_select_all(
        "SELECT * FROM storyarcs WHERE StoryArcID=? AND COALESCE(Manual, '') != 'deleted' AND Status='Wanted'",
        [StoryArcID],
    )
    if watchlistchk is not None:
        for watchchk in watchlistchk:
            logger.fdebug("Watchlist hit - %s" % watchchk["ComicName"])
            issuechk = db.raw_select_one(
                "SELECT a.Type, a.ComicYear as SeriesYear, b.ComicName, b.Issue_Number, b.ComicID, b.IssueID FROM comics as a INNER JOIN issues as b on a.ComicID = b.ComicID WHERE b.IssueID=?",
                [watchchk["IssueArcID"]],
            )
            SARC = watchchk["StoryArc"]
            IssueArcID = watchchk["IssueArcID"]
            if issuechk is None:
                try:
                    s_comicid = watchchk["ComicID"]
                except Exception as e:
                    logger.fdebug("[STORYARC] Error getting ComicID: %s" % e)
                    s_comicid = None

                try:
                    s_issueid = watchchk["IssueArcID"]
                except Exception as e:
                    logger.fdebug("[STORYARC] Error getting IssueArcID: %s" % e)
                    s_issueid = None

                actual_issueid = None
                logger.fdebug("-- NOT a watched series queue.")
                logger.fdebug("%s -- #%s" % (watchchk["ComicName"], watchchk["IssueNumber"]))
                logger.fdebug("Story Arc : %s queueing up the selected issue..." % SARC)
                logger.fdebug("IssueArcID : %s" % IssueArcID)
                try:
                    issueyear = watchchk["IssueYEAR"]
                    logger.fdebug("issueYEAR : %s" % issueyear)
                except Exception as e:
                    logger.fdebug("[STORYARC] Error getting IssueYEAR: %s" % e)
                    try:
                        issueyear = watchchk["IssueDate"][:4]
                    except Exception as e:
                        logger.fdebug("[STORYARC] Error getting IssueDate year: %s" % e)
                        issueyear = watchchk["ReleaseDate"][:4]

                passinfo = {
                    "issueid": s_issueid,
                    "comicname": watchchk["ComicName"],
                    "seriesyear": watchchk["SeriesYear"],
                    "comicid": s_comicid,
                    "issuenumber": watchchk["IssueNumber"],
                    "booktype": watchchk["Type"],
                }

            else:
                s_comicid = issuechk["ComicID"]
                s_issueid = issuechk["IssueID"]
                actual_issueid = issuechk["IssueID"]
                logger.fdebug("-- watched series queue.")
                logger.fdebug("%s -- #%s" % (issuechk["ComicName"], issuechk["Issue_Number"]))
                passinfo = {
                    "issueid": s_issueid,
                    "comicname": issuechk["ComicName"],
                    "seriesyear": issuechk["SeriesYear"],
                    "comicid": s_comicid,
                    "issuenumber": issuechk["Issue_Number"],
                    "booktype": issuechk["Type"],
                }

            add_to_search_queue.append(passinfo)

            stupdate.append({"Status": "Wanted", "IssueArcID": IssueArcID, "IssueID": actual_issueid})

    if len(stupdate) > 0:
        from comicarr.app.series import queries as series_queries

        logger.fdebug("%s issues need to get updated to Wanted Status" % len(stupdate))
        for st in stupdate:
            ctrlVal = {"IssueArcID": st["IssueArcID"]}
            newVal = {"Status": st["Status"]}
            db.upsert("storyarcs", newVal, ctrlVal)
            if st["IssueID"]:
                series_queries.set_issue_status(st["IssueID"], "Wanted", audit_identity, table="issues")
    for item in add_to_search_queue:
        from comicarr.app.search.commands import enqueue_search_command

        enqueue_search_command(item, trigger="storyarc_wanted")


def _arc_watchlist(StoryArcID=None):
    """Search watchlist for matches belonging to a story arc.

    Extracted from WebInterface.ArcWatchlist — standalone, no CherryPy deps.
    """
    from comicarr.app.library import filechecker

    if StoryArcID:
        ArcWatch = db.raw_select_all("SELECT * FROM storyarcs WHERE StoryArcID=?", [StoryArcID])
    else:
        ArcWatch = db.raw_select_all("SELECT * FROM storyarcs")

    if ArcWatch is None:
        logger.info("No Story Arcs to search")
    else:
        arcname = ArcWatch[0]["StoryArc"]
        arcdir = common_strings.filesafe(arcname)
        if StoryArcID is None:
            StoryArcID = ArcWatch[0]["StoryArcID"]
        arcpub = ArcWatch[0]["Publisher"]
        if arcpub is None:
            arcpub = ArcWatch[0]["IssuePublisher"]

        logger.info("arcpub: %s" % arcpub)
        dstloc = storyarcs_service.arcformat(arcdir, storyarcs_service.spantheyears(StoryArcID), arcpub)

        if dstloc is not None:
            if not os.path.isdir(dstloc):
                if runtime.current().config.STORYARCDIR:
                    logger.info("Story Arc Directory [%s] does not exist! - attempting to create now." % dstloc)
                else:
                    logger.info(
                        "Story Arc Grab-Bag Directory [%s] does not exist! - attempting to create now." % dstloc
                    )
                checkdirectory = filechecker.validateAndCreateDirectory(dstloc, True)
                if not checkdirectory:
                    logger.warn("Error trying to validate/create directory. Aborting this process at this time.")
                    return

            if all([runtime.current().config.CVINFO, runtime.current().config.STORYARCDIR]):
                if not os.path.isfile(os.path.join(dstloc, "cvinfo")) or runtime.current().config.CV_ONETIMER:
                    logger.fdebug("Generating cvinfo file for story-arc.")
                    with open(os.path.join(dstloc, "cvinfo"), "w") as text_file:
                        if any([ArcWatch[0]["StoryArcID"] == ArcWatch[0]["CV_ArcID"], ArcWatch[0]["CV_ArcID"] is None]):
                            cvinfo_arcid = ArcWatch[0]["StoryArcID"]
                        else:
                            cvinfo_arcid = ArcWatch[0]["CV_ArcID"]
                        text_file.write(str(cvinfo_arcid))


def _add_story_arc(
    arcid,
    arcrefresh=False,
    cvarcid=None,
    arclist=None,
    storyarcname=None,
    storyarcpublisher=None,
    storyarcissues=None,
    image=None,
):
    """Add or refresh a story arc from ComicVine.

    Extracted from WebInterface.addStoryArc — standalone, no CherryPy deps.
    """
    from comicarr.app.library import filechecker
    from comicarr.app.search import mb

    module = "[STORY ARC]"
    iss_arcids = []

    if cvarcid is None:
        arc_chk = db.raw_select_all("SELECT * FROM storyarcs WHERE StoryArcID=?", [arcid])
    else:
        arc_chk = db.raw_select_all("SELECT * FROM storyarcs WHERE CV_ArcID=?", [cvarcid])

    if not arc_chk:
        if arcrefresh:
            logger.warn(
                module
                + " Unable to retrieve Story Arc ComicVine ID from the db. Unable to refresh Story Arc at this time."
            )
            return
        else:
            logger.fdebug(
                module + " No match in db based on ComicVine ID. Making sure and checking against Story Arc Name."
            )
            arc_chk = db.raw_select_all("SELECT * FROM storyarcs WHERE StoryArc=?", [storyarcname])
            if arc_chk:
                logger.warn(module + " " + storyarcname + " already exists on your Story Arc Watchlist!")
                return
    else:
        if arcrefresh:
            logger.info(
                module
                + "["
                + str(arcid)
                + "] Successfully found Story Arc ComicVine ID [4045-"
                + str(cvarcid)
                + "] within db. Preparing to refresh Story Arc."
            )
            for issarc in arc_chk:
                iss_arcids.append(
                    {"IssueArcID": issarc["IssueArcID"], "IssueID": issarc["IssueID"], "Manual": issarc["Manual"]}
                )
            arcinfo = mb.storyarcinfo(cvarcid)
            if arcinfo:
                arclist = arcinfo["arclist"]
            else:
                logger.warn(module + " Unable to retrieve issue details at this time. Something is probably wrong.")
                return

    if not os.path.isdir(os.path.join(runtime.current().config.CACHE_DIR, "storyarcs")):
        checkdirectory = filechecker.validateAndCreateDirectory(
            os.path.join(runtime.current().config.CACHE_DIR, "storyarcs"), True
        )
        if not checkdirectory:
            logger.warn("Error trying to validate/create cache storyarc directory. Aborting this process at this time.")
            return

    coverfile = os.path.join(runtime.current().config.CACHE_DIR, "storyarcs", str(cvarcid) + "-banner.jpg")

    if runtime.current().config.CVAPI_RATE is None or runtime.current().config.CVAPI_RATE < 2:
        time.sleep(2)
    else:
        time.sleep(runtime.current().config.CVAPI_RATE)

    logger.info("Attempting to retrieve the comic image for series")
    if arcrefresh:
        imageurl = arcinfo["comicimage"]
    else:
        imageurl = image

    logger.info("imageurl: %s" % imageurl)
    if imageurl and imageurl.startswith("http"):
        try:
            r = requests.get(
                imageurl,
                params=None,
                stream=True,
                verify=runtime.current().config.CV_VERIFY,
                headers=runtime.current().cv_headers,
            )
        except Exception:
            logger.warn("Unable to download image from CV URL link - possibly no arc picture is present: %s" % imageurl)
        else:
            logger.fdebug("comic image retrieval status code: %s" % r.status_code)

            if str(r.status_code) != "200":
                logger.warn(
                    "Unable to download image from CV URL link: %s [Status Code returned: %s]"
                    % (imageurl, r.status_code)
                )
            else:
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    from io import BytesIO

                    buf = BytesIO(r.content)
                    gzip.GzipFile(fileobj=buf)

                with open(coverfile, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024):
                        if chunk:
                            f.write(chunk)
                            f.flush()

    arc_results = cv.getComic(comicid=None, rtype="issue", arcid=arcid, arclist=arclist)
    if not arc_results:
        logger.warn("%s ComicVine did not return the full issue list for %s" % (module, storyarcname))
        return
    logger.fdebug("%s Arcresults: %s" % (module, arc_results))
    logger.fdebug("%s Arclist: %s" % (module, arclist))
    if len(arc_results) > 0:
        issuedata = []
        if storyarcissues is None:
            storyarcissues = len(arc_results["issuechoice"])
        if arcid is None:
            storyarcid = str(random.randint(1000, 9999)) + str(storyarcissues)
        else:
            storyarcid = arcid
        n = 0
        cidlist = ""
        iscnt = int(storyarcissues)
        while n <= iscnt:
            try:
                arcval = arc_results["issuechoice"][n]
            except IndexError:
                break
            comicname = arcval["ComicName"]
            st_d = comicarr.app.library.filechecker.FileChecker(watchcomic=comicname)
            st_dyninfo = st_d.dynamic_replace(comicname)
            dynamic_name = re.sub(r"[\|\s]", "", st_dyninfo["mod_seriesname"].lower()).strip()

            issname = arcval["Issue_Name"]
            issid = str(arcval["IssueID"])
            comicid = str(arcval["ComicID"])
            cid_count = cidlist.count(comicid) + 1
            a_end = 0
            i = 0
            while i < cid_count:
                a = cidlist.find(comicid, a_end)
                a_end = cidlist.find("|", a)
                if a_end == -1:
                    a_end = len(cidlist)
                a_length = cidlist[a : a_end - 1]

                if a == -1 and len(a_length) != len(comicid):
                    if n == 0:
                        cidlist += str(comicid)
                    else:
                        cidlist += "|" + str(comicid)
                    break
                i += 1

            st_issueid = None
            manual_mod = None
            if arcrefresh:
                for aid in iss_arcids:
                    if aid["IssueID"] == issid:
                        st_issueid = aid["IssueArcID"]
                        manual_mod = aid["Manual"]
                        break

            if st_issueid is None:
                st_issueid = str(storyarcid) + "_" + issid
            issnum = arcval["Issue_Number"]
            issdate = str(arcval["Issue_Date"])
            digitaldate = str(arcval["Digital_Date"])
            storedate = str(arcval["Store_Date"])

            int_issnum = configured.issuedigits(issnum)

            findorder = arclist.find(issid)
            if findorder != -1:
                ros = arclist.find("|", findorder + 1)
                if ros != -1:
                    roslen = arclist[findorder:ros]
                else:
                    roslen = arclist[findorder:]
                rosre = re.sub(issid, "", roslen)
                readingorder = int(re.sub(r"[\,\|]", "", rosre).strip())
            else:
                readingorder = 0
            logger.fdebug("[%s] issueid: %s - findorder#: %s" % (readingorder, issid, findorder))

            issuedata.append(
                {
                    "ComicID": comicid,
                    "IssueID": issid,
                    "StoryArcID": storyarcid,
                    "IssueArcID": st_issueid,
                    "ComicName": comicname,
                    "DynamicName": dynamic_name,
                    "IssueName": issname,
                    "Issue_Number": issnum,
                    "IssueDate": issdate,
                    "ReleaseDate": storedate,
                    "DigitalDate": digitaldate,
                    "ReadingOrder": readingorder,
                    "Int_IssueNumber": int_issnum,
                    "Manual": manual_mod,
                }
            )
            n += 1
        comicid_results = cv.getComic(comicid=None, rtype="comicyears", comicidlist=cidlist)
        logger.fdebug("%s Initiating issue updating - just the info" % module)

        for AD in issuedata:
            seriesYear = "None"
            issuePublisher = "None"
            seriesVolume = "None"

            if AD["IssueName"] is None:
                IssueName = "None"
            else:
                IssueName = AD["IssueName"][:70]

            for cid in comicid_results:
                if cid["ComicID"] == AD["ComicID"]:
                    seriesYear = cid["SeriesYear"]
                    issuePublisher = cid["Publisher"]
                    seriesVolume = cid["Volume"]
                    bookType = cid["Type"]
                    seriesAliases = cid["Aliases"]
                    if storyarcpublisher is None:
                        storyarcpublisher = issuePublisher
                    break

            newCtrl = {"IssueID": AD["IssueID"], "StoryArcID": AD["StoryArcID"]}
            newVals = {
                "ComicID": AD["ComicID"],
                "IssueArcID": AD["IssueArcID"],
                "StoryArc": storyarcname,
                "ComicName": AD["ComicName"],
                "Volume": seriesVolume,
                "DynamicComicName": AD["DynamicName"],
                "IssueName": IssueName,
                "IssueNumber": AD["Issue_Number"],
                "Publisher": storyarcpublisher,
                "TotalIssues": storyarcissues,
                "ReadingOrder": AD["ReadingOrder"],
                "IssueDate": AD["IssueDate"],
                "ReleaseDate": AD["ReleaseDate"],
                "DigitalDate": AD["DigitalDate"],
                "SeriesYear": seriesYear,
                "IssuePublisher": issuePublisher,
                "CV_ArcID": arcid,
                "Int_IssueNumber": AD["Int_IssueNumber"],
                "Type": bookType,
                "Aliases": seriesAliases,
                "Manual": AD["Manual"],
            }

            db.upsert("storyarcs", newVals, newCtrl)

    logger.fdebug(module + " Now searching your watchlist for matches belonging to this story arc.")
    _arc_watchlist(storyarcid)
    if arcrefresh:
        logger.info("%s Successfully Refreshed %s" % (module, storyarcname))
        try:
            from comicarr.app.activity.producers import emit_arc_activity

            emit_arc_activity("refresh", "succeeded", storyarcid, storyarcname)
        except Exception as e:
            logger.fdebug("[ACTIVITY] refresh.succeeded @arc emit skipped: %s" % e)
    else:
        logger.info("%s Successfully Added %s" % (module, storyarcname))
        try:
            from comicarr.app.activity.producers import emit_arc_activity

            emit_arc_activity("add", "succeeded", storyarcid, storyarcname)
        except Exception as e:
            logger.fdebug("[ACTIVITY] add.succeeded @arc emit skipped: %s" % e)


def get_readlist():
    """Get all reading list entries."""
    return arc_queries.get_readlist()


def add_to_readlist(issue_id):
    """Add an issue to the reading list."""
    from comicarr.app.storyarcs import readinglist

    read = readinglist.Readinglist(IssueID=issue_id)
    result = read.addtoreadlist()
    if result is not None:
        return {"success": result.get("status") == "success", "message": result.get("message", "")}
    return {"success": True}


def remove_from_readlist(issue_id):
    """Remove an issue from the reading list."""
    arc_queries.remove_readlist_issue(issue_id)
    logger.info("[DELETE-READ-ISSUE] Removed %s from Reading List" % issue_id)
    return {"success": True}


def clear_read_issues():
    """Remove all issues marked as Read from the reading list."""
    arc_queries.remove_all_read()
    logger.info("[DELETE-ALL-READ] Removed all Read issues from Reading List")
    return {"success": True}


def get_current_week(today=None):
    """Return the application current Sunday-based week and year."""
    today = today or datetime.date.today()
    if today.strftime("%U") == "00":
        weekday = 0 if today.isoweekday() == 7 else today.isoweekday()
        sunday = today - datetime.timedelta(days=weekday)
        return sunday.strftime("%U"), sunday.strftime("%Y")

    return today.strftime("%U"), today.strftime("%Y")


def get_upcoming(include_downloaded=False, week=None, year=None, *, preview_limit=None):
    """Get upcoming issues for one Sunday-based week, the current one by default.

    Each row carries ``attention``: the Needs attention reason for that issue,
    or ``None``, so Releases can say which of this week's issues need the
    operator without a second request.
    """
    if week is None or year is None:
        week, year = get_current_week()

    rows = [dict(row) for row in arc_queries.get_upcoming(week, year, include_downloaded=include_downloaded)]
    # Library rows only append. If a visible download needs progress, keep
    # the full week's ID set to share the queue cache with Releases.
    if preview_limit is None or len(rows) < preview_limit or _snatched_ids(rows[:preview_limit]):
        rows.extend(_library_releases(rows, week, year, include_downloaded))
    if preview_limit is not None and not _snatched_ids(rows[:preview_limit]):
        rows = rows[:preview_limit]

    reasons = _attention_reasons() if rows else {}
    for row in rows:
        reason = reasons.get(str(row.get("IssueID") or ""))
        row["attention"] = reason[0] if reason else None
        row["attention_reason"] = reason[1] if reason else None
    _attach_progress(rows)
    return rows if preview_limit is None else rows[:preview_limit]


def _library_releases(pull_rows, week, year, include_downloaded):
    """This week's library releases the pull list does not already carry.

    The pull list only knows a week once its source publishes it, and manga
    never reaches it, so a monitored series' own store dates fill the rest.
    """
    from comicarr.app.weekly.service import week_sunday

    try:
        sunday = week_sunday(week, year)
    except (TypeError, ValueError):
        return []
    saturday = sunday + datetime.timedelta(days=6)
    seen = {str(row.get("IssueID") or "") for row in pull_rows}
    seen_numbers = {(str(row.get("ComicID") or ""), str(row.get("IssueNumber") or "")) for row in pull_rows}
    extra = []
    for row in arc_queries.get_library_releases(
        sunday.isoformat(), saturday.isoformat(), include_downloaded=include_downloaded
    ):
        row = dict(row)
        issue_id = str(row.get("IssueID") or "")
        number = (str(row.get("ComicID") or ""), str(row.get("IssueNumber") or ""))
        if issue_id in seen or number in seen_numbers:
            continue
        seen.add(issue_id)
        extra.append(row)
    return extra


def _snatched_ids(rows):
    return [row.get("IssueID") for row in rows if str(row.get("Status") or "").lower() == "snatched"]


def _attach_progress(rows):
    """Stamp in-flight rows with download progress and finished rows with when.

    ``download`` is ``{phase, percent, time_left}`` for a release with an open
    download (``percent`` is None when its client can't say), and
    ``downloaded_at`` is the newest successful import or download event.
    """
    from comicarr.app.downloads.progress import progress_by_issue

    in_flight = _snatched_ids(rows)
    progress = progress_by_issue(in_flight) if in_flight else {}
    done = [
        str(row.get("IssueID")) for row in rows if str(row.get("Status") or "").lower() in ("downloaded", "archived")
    ]
    finished = _finished_at(done) if done else {}
    for row in rows:
        issue_id = str(row.get("IssueID") or "")
        row["download"] = progress.get(issue_id)
        row["downloaded_at"] = finished.get(issue_id)


def _finished_at(issue_ids):
    from sqlalchemy import func, select

    from comicarr.app.core.tables import activity_events

    try:
        found = db.select_all(
            select(activity_events.c.subject_id, func.max(activity_events.c.created_at).label("at"))
            .where(activity_events.c.subject_id.in_(issue_ids))
            .where(activity_events.c.activity.in_(("import", "download")))
            .where(activity_events.c.status == "succeeded")
            .group_by(activity_events.c.subject_id)
        )
    except Exception as e:
        logger.fdebug("[UPCOMING] Download times unavailable: %s" % e)
        return {}
    return {str(row["subject_id"]): row["at"] for row in found or []}


def _attention_reasons():
    """Map issue id to its newest Needs attention reason phrase."""
    from comicarr.app import attention

    try:
        view = attention.read()
    except Exception as e:
        logger.warn("[UPCOMING] Needs attention unavailable for releases: %s" % e)
        return {}
    reasons = {}
    for group in view.groups:
        for member in group.members:
            if member.issue_id and member.issue_id not in reasons:
                reasons[member.issue_id] = (group.reason_phrase, group.base_reason)
    return reasons


def listStoryArcs():
    library = {}
    from sqlalchemy import select

    stmt = select(storyarcs.c.CV_ArcID).distinct()
    rows = db.select_all(stmt)
    for row in rows:
        library[row["CV_ArcID"]] = {"comicid": row["CV_ArcID"]}
    return library


def updatearc_locs(storyarcid, arc_issues):
    from sqlalchemy import select

    from comicarr.app.downloads.service import rename_param, renamefile_readingorder

    module = "[UPDATEARC-LOCS]"
    issueid_list = []
    for x in arc_issues:
        issueid_list.append(x["IssueID"])
    stmt = (
        select(
            comics.c.ComicID,
            comics.c.ComicLocation,
            issues.c.ComicID.label("issue_ComicID"),
            issues.c.Status,
            issues.c.IssueID,
            issues.c.Location,
        )
        .select_from(comics.join(issues, comics.c.ComicID == issues.c.ComicID))
        .where(issues.c.IssueID.in_(issueid_list))
    )
    chkthis = db.select_all(stmt)
    update_iss = []
    if chkthis is None:
        return
    else:
        for chk in chkthis:
            if chk["Status"] == "Downloaded":
                pathsrc = os.path.join(chk["ComicLocation"], chk["Location"])
                if not os.path.exists(pathsrc):
                    try:
                        if all(
                            [
                                runtime.current().config.MULTIPLE_DEST_DIRS is not None,
                                runtime.current().config.MULTIPLE_DEST_DIRS != "None",
                            ]
                        ):
                            if os.path.exists(
                                os.path.join(
                                    runtime.current().config.MULTIPLE_DEST_DIRS, os.path.basename(chk["ComicLocation"])
                                )
                            ):
                                secondary_folders = os.path.join(
                                    runtime.current().config.MULTIPLE_DEST_DIRS, os.path.basename(chk["ComicLocation"])
                                )
                            else:
                                ff = filers.FileHandlers(ComicID=chk["ComicID"])
                                secondary_folders = ff.secondary_folders(chk["ComicLocation"])

                            pathsrc = os.path.join(secondary_folders, chk["Location"])
                        else:
                            logger.fdebug(
                                module
                                + " file does not exist in location: "
                                + pathsrc
                                + ". Cannot validate location - some options will not be available for this item."
                            )
                            continue
                    except Exception:
                        continue

                arcinfo = None
                for la in arc_issues:
                    if la["IssueID"] == chk["IssueID"]:
                        arcinfo = la
                        break

                if arcinfo is None:
                    continue

                if arcinfo["Publisher"] is None:
                    arcpub = arcinfo["IssuePublisher"]
                else:
                    arcpub = arcinfo["Publisher"]

                grdst = arcformat(arcinfo["StoryArc"], spantheyears(arcinfo["StoryArcID"]), arcpub)
                if grdst is not None:
                    logger.info("grdst:" + grdst)
                    dfilename = chk["Location"]
                    if runtime.current().config.RENAME_FILES:
                        renamed_file = rename_param(
                            arcinfo["ComicID"],
                            arcinfo["ComicName"],
                            arcinfo["IssueNumber"],
                            chk["Location"],
                            issueid=arcinfo["IssueID"],
                            arc=arcinfo["StoryArc"],
                        )
                        if renamed_file:
                            dfilename = renamed_file["nfilename"]

                    if runtime.current().config.READ2FILENAME:
                        readord = renamefile_readingorder(arcinfo["ReadingOrder"])
                        dfilename = str(readord) + "-" + dfilename

                    pathdst = os.path.join(grdst, dfilename)

                    logger.fdebug("Destination Path : " + pathdst)
                    logger.fdebug("Source Path : " + pathsrc)
                    if not os.path.isdir(grdst):
                        logger.fdebug("[ARC-DIRECTORY] Arc directory doesn't exist. Creating: %s" % grdst)
                        comicarr.app.library.filechecker.validateAndCreateDirectory(grdst, create=True)

                    logger.info(
                        "["
                        + runtime.current().config.ARC_FILEOPS.upper()
                        + "] "
                        + pathsrc
                        + " into directory : "
                        + pathdst
                    )

                    try:
                        placement.place(pathsrc, pathdst, placement.Purpose.ARC, on_existing=placement.OnExisting.SKIP)
                    except (OSError, IOError):
                        logger.fdebug(
                            "["
                            + runtime.current().config.ARC_FILEOPS.upper()
                            + "] Failure "
                            + pathsrc
                            + " - check directories and manually re-run."
                        )
                        continue
                    updateloc = pathdst
                else:
                    updateloc = pathsrc

                update_iss.append({"IssueID": chk["IssueID"], "Location": updateloc})

    for ui in update_iss:
        logger.info(ui["IssueID"] + " to update location to: " + ui["Location"])
        db.upsert("storyarcs", {"Location": ui["Location"]}, {"IssueID": ui["IssueID"], "StoryArcID": storyarcid})


def ensure_arc_directory(path):
    """Create a story-arc folder with the configured permissions; False on failure."""
    from comicarr.app.library import filechecker

    return filechecker.validateAndCreateDirectory(path, True, module="[STORY-ARC]")


def spantheyears(storyarcid):
    from sqlalchemy import Integer, case, cast, func, select

    year_expr = case(
        (
            (storyarcs.c.IssueDate.isnot(None)) & (storyarcs.c.IssueDate != "0000-00-00"),
            cast(func.substr(storyarcs.c.IssueDate, 1, 4), Integer),
        ),
    )
    stmt = (
        select(
            func.min(year_expr).label("min_year"),
            func.max(year_expr).label("max_year"),
            func.min(storyarcs.c.SeriesYear).label("fallback_year"),
        )
        .where(storyarcs.c.StoryArcID == storyarcid)
        .where(func.coalesce(storyarcs.c.Manual, "") != "deleted")
    )
    row = db.select_one(stmt)

    min_year = row["min_year"]
    max_year = row["max_year"]

    if min_year is None or max_year is None:
        return row["fallback_year"]
    elif min_year == max_year:
        return str(max_year)
    else:
        return "%s - %s" % (min_year, max_year)


def arcformat(arc, spanyears, publisher, config=None):
    from comicarr.app.common.strings import filesafe, replace_all

    if config is None:
        config = runtime.current().config

    arcdir = filesafe(arc)
    if publisher is None:
        publisher = "None"

    values = {"$arc": arcdir, "$spanyears": spanyears, "$publisher": publisher}

    tmp_folderformat = config.ARC_FOLDERFORMAT

    if tmp_folderformat is not None:
        if publisher == "None":
            chunk_f_f = re.sub(r"\$publisher", "", tmp_folderformat)
            chunk_f = re.compile(r"\s+")
            tmp_folderformat = chunk_f.sub(" ", chunk_f_f)

    if any([tmp_folderformat == "", tmp_folderformat is None]):
        arcpath = replace_all("$arc ($spanyears)", values)
    else:
        arcpath = replace_all(tmp_folderformat, values)

    if config.REPLACE_SPACES:
        arcpath = arcpath.replace(" ", config.REPLACE_CHAR or "_")

    if arcpath.startswith("/"):
        arcpath = arcpath[1:]

    if config.STORYARCDIR is True:
        if config.STORYARC_LOCATION is None:
            dstloc = os.path.join(config.DESTINATION_DIR, "StoryArcs", arcpath)
        else:
            dstloc = os.path.join(config.STORYARC_LOCATION, arcpath)
    elif config.COPY2ARCDIR is True:
        logger.warn("Story arc directory is not configured. Defaulting to grabbag directory: " + config.GRABBAG_DIR)
        dstloc = os.path.join(config.GRABBAG_DIR, arcpath)
    else:
        dstloc = None

    return dstloc
