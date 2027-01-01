#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Downloads domain service — history, post-processing, DDL queue.

Module-level functions wrapping postprocessor.py (~5k lines) and
download client interactions.
"""

import datetime
import os
import re
import time
import zipfile

import rarfile
import requests

import comicarr
from comicarr.app.attention import Failure, ManualReview, record
from comicarr.app.common.dates import with_utc_offset
from comicarr.app.common.numbers import ISSUE_EXCEPTIONS
from comicarr.app.common.redaction import redacted_traceback
from comicarr.app.common.remote_artifacts import minutes_without_bytes
from comicarr.app.common.solid_rar import find_damage
from comicarr.app.core import db, logger, pacing, runtime
from comicarr.app.core.tables import annuals, comics, ddl_info, issues, nzblog, storyarcs, weekly
from comicarr.app.downloads import getcomics, nzbget, postprocessing, sabnzbd, silent_hosts
from comicarr.app.downloads import queries as dl_queries
from comicarr.app.downloads.completed_path import resolve_completed_download_file
from comicarr.app.downloads.ddl import mediafire, mega, pixeldrain
from comicarr.app.downloads.ddl_commands import DDLCommand, DDLCommandError
from comicarr.app.series import refresh as series_refresh
from comicarr.app.series import rescan as series_rescan

IN_PROGRESS_POLL_SECONDS = 5
MONITOR_OUTAGE_BUDGET_SECONDS = 30 * 60


def _maintenance_retry_delay(item):
    """Keep fenced monitor work durable without spinning a queue worker."""

    if not isinstance(item, dict):
        return 5
    try:
        attempt = int(item.get("_maintenance_retry_attempt", 0)) + 1
    except (TypeError, ValueError):
        attempt = 1
    item["_maintenance_retry_attempt"] = attempt
    from comicarr.app.acquisition.maintenance import maintenance_retry_delay

    return maintenance_retry_delay(attempt)


def _monitor_item_id(item):
    if not isinstance(item, dict):
        return None
    return (
        item.get("id")
        or item.get("ID")
        or item.get("nzo_id")
        or item.get("NZBID")
        or item.get("hash")
        or item.get("issueid")
        or item.get("nzb_name")
        or item.get("nzbname")
    )


def _is_transient_monitor_error(exc):
    """True when the next pass might succeed without changing the item."""

    if isinstance(exc, (requests.RequestException, TimeoutError, ConnectionError)):
        return True
    from sqlalchemy.exc import OperationalError

    return db.is_unavailable(exc) or (isinstance(exc, OperationalError) and "locked" in str(exc).lower())


def _record_poison_monitor_item(kind, item, error):
    """Record Attention for a poison item so the worker can continue."""
    if not isinstance(item, dict):
        return
    try:
        from comicarr.app.common.redaction import redact_sensitive_text
        from comicarr.app.downloads import journal

        rkey = item.get("journal_release_key")
        if not rkey:
            rkey = journal.release_key(
                item.get("issueid"),
                item.get("provider"),
                nzbname=item.get("nzbname") or item.get("nzb_name"),
                hash=item.get("hash"),
                discriminant=item.get("nzo_id") or item.get("NZBID") or item.get("hash") or item,
            )
        if not rkey:
            return
        payload = dict(item)
        payload["fail_detail"] = redact_sensitive_text(str(error))[:1000]
        common = {
            "release_key": rkey,
            "payload": payload,
            "issue_id": item.get("issueid"),
            "provider": item.get("provider"),
            "nzb_name": item.get("nzbname") or item.get("nzb_name"),
            "download_hash": item.get("hash"),
            "comic_id": item.get("comicid"),
        }
        if kind == "torrent":
            record(Failure(reason="torrent_monitor_item_rejected", downloader_type="torrent", **common))
        elif kind == "nzb":
            record(Failure(reason="nzb_monitor_item_rejected", downloader_type="nzb", **common))
        else:
            record(Failure(reason="postprocess_error", downloader_type=item.get("clientmode"), **common))
    except Exception as e:
        logger.error("[DOWNLOADS] Unable to record poison monitor item: %s" % type(e).__name__)


def _monitor_outage_delay(attempt):
    """Escalate client-outage backoff independently of the maintenance-fence counter."""

    from comicarr.app.acquisition.maintenance import maintenance_retry_delay

    return maintenance_retry_delay(attempt)


def _record_monitor_trouble(entry, release_key):
    """Record a torrent-monitor terminal entry without killing the worker thread."""

    try:
        record(entry)
    except Exception as e:
        logger.error(
            "[DOWNLOADS-WORKER] Unable to record %s for %s: %s"
            % (getattr(entry, "reason", type(entry).__name__), release_key, type(e).__name__),
        )


def _with_utc_offsets(rows):
    """Return the rows with the stored server times made readable in any time zone."""
    times = ("updated_date", "submit_date", "DateAdded")
    return [{**row, **{key: with_utc_offset(row[key]) for key in times if key in row}} for row in rows]


def _paginated_activity_response(key, query, **options):
    paginated = query(**options)
    return {
        key: _with_utc_offsets(paginated["results"]),
        "pagination": {
            "total": paginated["total"],
            "limit": paginated["limit"],
            "offset": paginated["offset"],
            "has_more": paginated["has_more"],
        },
    }


def _nothing_imported(release_key):
    """Why a finished post-processing run left this download unimported, or None.

    ``processed`` only means that the run reached its end. The journal row
    advances past ``post_processing`` when a file was placed.
    """
    from comicarr.app.downloads import journal

    stage = (journal.read_one(release_key) or {}).get("stage")
    if stage in (journal.MANUAL_REVIEW, journal.FAILED):
        return "Nothing was imported. The download needs your attention."
    if stage == journal.POST_PROCESSING:
        return "Nothing was imported. No file in the download matched what was grabbed, or it could not be placed."
    return None


def retry_post_processing(release_key):
    """Retry post-processing of one journaled download, for an approved caller.

    A row that already moved or started post-processing continues through
    ``postprocessing.recover``, which claims it through the journal. A finished
    SABnzbd download not yet imported is queued as Activity's own Retry button
    does. Returns ``{"success", "status", "detail"}`` where ``status`` is
    ``processed``, ``queued``, ``busy``, ``maintenance``, ``not_found``,
    ``not_retryable`` or ``failed``.
    """
    from comicarr.app.acquisition.maintenance import acquisition_paused
    from comicarr.app.downloads import journal
    from comicarr.app.downloads.sab_reconcile import RetryPostProcessError
    from comicarr.app.downloads.sab_reconcile import retry_postprocess as queue_retry

    key = str(release_key or "").strip()
    row = journal.read_one(key) if key else None
    if row is None:
        return {"success": False, "status": "not_found", "detail": "No download has release key %s." % key}
    if acquisition_paused(runtime.current().config):
        return {"success": False, "status": "maintenance", "detail": "Post-processing is paused for maintenance."}
    if row.get("stage") in (journal.MOVED, journal.POST_PROCESSING):
        result = postprocessing.recover(key)
        if result.status == "busy":
            paused = "maintenance" in str(result.detail or "")
            return {"success": False, "status": "maintenance" if paused else "busy", "detail": result.detail}
        if result.status == "processed":
            unplaced = _nothing_imported(key)
            if unplaced:
                return {"success": False, "status": "failed", "detail": unplaced}
            return {"success": True, "status": "processed", "detail": result.action}
        if result.status == "ignored":
            return {"success": False, "status": "not_retryable", "detail": "This download is no longer in flight."}
        return {"success": False, "status": "failed", "detail": result.detail or "Post-processing failed."}
    lock = runtime.current().api_lock
    if lock is not None and lock.locked():
        return {"success": False, "status": "busy", "detail": "Post-processing is busy; retry later."}
    try:
        queue_retry(key)
    except RetryPostProcessError as e:
        transient = e.status_code == 503 or "already running" in str(e)
        status = "busy" if transient else "not_retryable"
        return {"success": False, "status": status, "detail": str(e)}
    return {"success": True, "status": "queued", "detail": "Queued for post-processing."}


def get_history(limit=None, offset=None, search=None, status=None, sort=None, order="desc"):
    """Get searchable, sortable download history, optionally paginated."""
    if limit is not None:
        return _paginated_activity_response(
            "history",
            dl_queries.get_history,
            limit=limit,
            offset=offset,
            search=search,
            status=status,
            sort=sort,
            order=order,
        )
    return _with_utc_offsets(dl_queries.get_history(search=search, status=status, sort=sort, order=order))


def clear_history(status_type=None):
    """Clear download history entries."""
    dl_queries.clear_history(status_type=status_type)
    if status_type:
        logger.info("[DOWNLOADS] Cleared history entries with status: %s" % status_type)
    else:
        logger.info("[DOWNLOADS] Cleared all history entries")
    return {"success": True}


def force_process(
    nzb_name,
    nzb_folder,
    failed=False,
    issueid=None,
    comicid=None,
    ddl=False,
    oneoff=False,
):
    """Queue a download for post-processing in the background."""
    logger.info("Received API Request for PostProcessing %s [%s]. Queueing..." % (nzb_name, nzb_folder))
    runtime.current().pp_queue.put(
        {
            "nzb_name": nzb_name,
            "nzb_folder": nzb_folder,
            "issueid": issueid,
            "failed": failed,
            "oneoff": oneoff,
            "comicid": comicid,
            "apicall": True,
            "ddl": ddl,
            "source": "manual",
        }
    )
    return {"success": True, "message": "Successfully submitted request for post-processing for %s" % nzb_name}


def process_issue(comicid, folder, issueid=None):
    """Post-process a specific issue through the shared ownership seam."""
    outcome = postprocessing.run(
        {
            "nzb_name": comicid,
            "nzb_folder": folder,
            "issueid": issueid,
            "source": "manual",
            "apicall": False,
        }
    )
    if outcome.status in {"busy", "failed"}:
        return {"success": False, "error": outcome.detail, "status_code": 409 if outcome.status == "busy" else 500}
    return {"success": True, "data": outcome.value}


def get_ddl_queue(limit=None, offset=None, search=None, status=None, sort=None, order="desc"):
    """Get the active DDL download queue."""
    if limit is not None:
        return _paginated_activity_response(
            "queue",
            dl_queries.get_ddl_queue,
            limit=limit,
            offset=offset,
            search=search,
            status=status,
            sort=sort,
            order=order,
        )
    return _with_utc_offsets(dl_queries.get_ddl_queue(search=search, status=status, sort=sort, order=order))


def delete_ddl_item(item_id):
    """Remove an item from the DDL queue."""
    dl_queries.delete_ddl_item(item_id)
    logger.info("[DOWNLOADS] Removed DDL item: %s" % item_id)
    return {"success": True}


def _enqueue_ddl_queue_item(target_queue, item):
    """Hand a DDL command to the in-memory worker queue with process-local dedupe.

    ``ddl_queued`` tracks ids already handed to this process's worker (queued or
    in-flight). Skipping duplicates prevents cold-start Queued recovery from
    racing journal STILL re-enqueue of the same id, and allows live outbox
    sweeps without double-dispatching items already sitting in the queue.
    """
    item_id = None
    if isinstance(item, dict):
        item_id = item.get("id") or item.get("ID")
    if item_id and item_id in runtime.current().ddl_queued:
        return False
    target_queue.put(item)
    if item_id:
        runtime.current().ddl_queued.add(item_id)
    return True


def recover_queued_ddl_commands(queue=None):
    """Replay the durable Queued outbox before the DDL worker starts.

    Only ``Queued`` rows are eligible: ``Downloading`` rows belong to the
    pipeline journal recovery path and must never be duplicated here.
    """
    from comicarr.app.downloads import recovery

    target_queue = queue if queue is not None else runtime.current().ddl_queue
    result = {"enqueued_ids": [], "failed_ids": [], "handoff_failed_ids": []}

    for row in dl_queries.get_queued_ddl_items():
        item_id = row.get("ID")
        try:
            command = DDLCommand.from_mapping(row)
        except DDLCommandError as e:
            if item_id:
                dl_queries.update_ddl_status(item_id, "Failed")
                result["failed_ids"].append(item_id)
            logger.error("[DOWNLOADS-DDL] Invalid durable Queued item %s marked Failed: %s" % (item_id, e))
            continue

        if command.id in runtime.current().ddl_queued:
            continue
        try:
            item = command.to_queue_item()
            cut_off = recovery.cut_off_release_key(row)
            if cut_off:
                item["journal_release_key"] = cut_off
            if not _enqueue_ddl_queue_item(target_queue, item):
                continue
        except Exception as e:
            result["handoff_failed_ids"].append(command.id)
            logger.error(
                "[DOWNLOADS-DDL] Startup handoff failed for Queued item %s; row remains recoverable: %s"
                % (command.id, e)
            )
            continue

        result["enqueued_ids"].append(command.id)

    if result["enqueued_ids"]:
        logger.info("[DOWNLOADS-DDL] Recovered %d durable Queued item(s)." % len(result["enqueued_ids"]))
    return result


def put_away_waiting_ddl():
    """Let the issues of waiting direct downloads be searched for elsewhere, because direct downloads are switched off."""
    from comicarr.app.downloads import grabs

    count = 0
    try:
        waiting = dl_queries.get_queued_ddl_items()
    except Exception as e:
        logger.error("[DOWNLOADS-DDL] Could not read the waiting downloads: %s" % e)
        return
    for row in waiting:
        try:
            count += grabs.release_waiting(row)
        except Exception as e:
            logger.error("[DOWNLOADS-DDL] Could not put away the waiting download %s: %s" % (row.get("ID"), e))
    if count:
        logger.info("[DOWNLOADS-DDL] Direct downloads are off. %d waiting download(s) put away." % count)


DIRECT_DOWNLOADS_OFF = {
    "error": "Direct downloads are off. Turn them on in Settings to try this download again.",
    "code": "direct_downloads_off",
}


def requeue_ddl_item(item_id):
    """Requeue a failed DDL download."""
    try:
        item = dl_queries.get_ddl_item(item_id)
    except Exception as e:
        logger.error("[DOWNLOADS] Unable to read DDL item %s for requeue: %s" % (item_id, e))
        return {
            "success": False,
            "error": "Unable to read the durable DDL item",
            "operational_error": True,
        }
    if not item:
        return {"success": False, "error": "DDL item not found: %s" % item_id, "not_found": True}

    status = str(item.get("status") or item.get("Status") or "").strip()
    if status != "Failed":
        if not status:
            try:
                DDLCommand.from_mapping(item)
            except DDLCommandError as e:
                return {"success": False, "error": str(e), "validation_error": True}
        return {
            "success": False,
            "error": "DDL item status %s cannot be requeued" % status,
            "validation_error": True,
        }
    if getattr(runtime.current().config, "ENABLE_DDL", None) is False:
        # The worker would put it away and want its issues again instead.
        return {"success": False, **DIRECT_DOWNLOADS_OFF}

    try:
        command = DDLCommand.from_mapping(item)
    except DDLCommandError as e:
        return {"success": False, "error": str(e), "validation_error": True}

    try:
        claimed = dl_queries.claim_failed_ddl_retry(item_id)
        if not claimed:
            return {
                "success": False,
                "error": "DDL item changed before retry could be claimed",
                "validation_error": True,
            }
    except Exception as e:
        logger.error("[DOWNLOADS] Unable to update DDL item %s for requeue: %s" % (item_id, e))
        return {
            "success": False,
            "error": "Unable to update the durable DDL item",
            "operational_error": True,
        }

    try:
        if not _enqueue_ddl_queue_item(runtime.current().ddl_queue, command.to_queue_item()):
            return {
                "success": False,
                "error": "Unable to insert DDL command into the worker queue",
                "handoff_error": True,
            }
    except Exception as e:
        logger.error("[DOWNLOADS] Unable to requeue DDL item %s; durable row remains Queued: %s" % (item_id, e))
        return {
            "success": False,
            "error": "Unable to insert DDL command into the worker queue",
            "handoff_error": True,
        }

    logger.info("[DOWNLOADS] Requeued DDL item: %s" % item_id)
    return {"success": True}


def queue_ddl_download(command_values):
    """Validate, persist, and queue a complete direct-download command.

    The durable row is committed before the in-memory handoff. If the queue
    insertion fails, the row remains Queued so cold-start recovery can replay
    the command without losing it.
    """
    try:
        command = DDLCommand.from_mapping(command_values)
    except DDLCommandError as e:
        return {"success": False, "error": str(e), "validation_error": True}

    try:
        db.upsert("ddl_info", command.to_persisted_values(), {"ID": command.id})
    except Exception as e:
        logger.error("[DOWNLOADS] Unable to persist DDL item %s: %s" % (command.id, e))
        return {
            "success": False,
            "error": "Unable to persist the DDL command",
            "operational_error": True,
        }

    try:
        if not _enqueue_ddl_queue_item(runtime.current().ddl_queue, command.to_queue_item()):
            logger.info(
                "[DOWNLOADS] DDL download %s already queued in this process; durable row left unchanged" % command.id
            )
            return {"success": True, "message": "DDL download already queued: %s" % command.id}
    except Exception as e:
        logger.error("[DOWNLOADS] Unable to queue DDL item %s; durable row remains Queued: %s" % (command.id, e))
        return {
            "success": False,
            "error": "Unable to insert DDL command into the worker queue",
            "handoff_error": True,
        }

    logger.info("[DOWNLOADS] Queued DDL download: %s (site=%s)" % (command.id, command.site))
    return {"success": True, "message": "DDL download queued: %s" % command.id}


def get_issue_file_path(issue_id):
    """Resolve the on-disk file path for an issue.

    Returns (path, filename) tuple or (None, None) if not found.
    Checks primary ComicLocation and MULTIPLE_DEST_DIRS secondary.
    """
    issue = dl_queries.get_issue_file_info(issue_id)
    if not issue:
        return None, None

    if not issue.get("Location") or not issue.get("ComicLocation"):
        return None, None

    pathfile = os.path.join(issue["ComicLocation"], issue["Location"])
    if os.path.isfile(pathfile):
        return pathfile, os.path.basename(issue["Location"])

    if runtime.current().config.MULTIPLE_DEST_DIRS:
        try:
            secondary = os.path.join(
                runtime.current().config.MULTIPLE_DEST_DIRS,
                os.path.basename(issue["ComicLocation"]),
            )
            alt_path = os.path.join(secondary, issue["Location"])
            if os.path.isfile(alt_path):
                return alt_path, issue["Location"]
        except Exception:
            pass

    return None, None


def rename_param(comicid, comicname, issue, ofilename, comicyear=None, issueid=None, annualize=None, arc=False):
    from sqlalchemy import select

    from comicarr.app.common.configured import issue_words, issuedigits
    from comicarr.app.common.dates import fullmonth
    from comicarr.app.common.strings import filesafe, replace_all

    comicid = str(comicid)

    logger.fdebug(type(comicid))
    logger.fdebug(type(issueid))
    logger.fdebug("comicid: %s" % comicid)
    logger.fdebug("issue# as per cv: %s" % issue)

    if issueid is None:
        logger.fdebug("annualize is " + str(annualize))
        if arc:
            chkissue = db.select_one(
                select(storyarcs).where(storyarcs.c.ComicID == comicid, storyarcs.c.IssueNumber == issue)
            )
        else:
            chkissue = db.select_one(select(issues).where(issues.c.ComicID == comicid, issues.c.Issue_Number == issue))
            if all([chkissue is None, annualize is None, not runtime.current().config.ANNUALS_ON]):
                chkissue = db.select_one(
                    select(annuals).where(
                        annuals.c.ComicID == comicid, annuals.c.Issue_Number == issue, annuals.c.Deleted != 1
                    )
                )

        if chkissue is None:
            if arc:
                chkissue = db.select_one(
                    select(storyarcs).where(
                        storyarcs.c.ComicID == comicid, storyarcs.c.Int_IssueNumber == issuedigits(issue)
                    )
                )
            else:
                chkissue = db.select_one(
                    select(issues).where(issues.c.ComicID == comicid, issues.c.Int_IssueNumber == issuedigits(issue))
                )
                if all([chkissue is None, annualize == "yes", runtime.current().config.ANNUALS_ON]):
                    chkissue = db.select_one(
                        select(annuals).where(
                            annuals.c.ComicID == comicid,
                            annuals.c.Int_IssueNumber == issuedigits(issue),
                            annuals.c.Deleted != 1,
                        )
                    )

            if chkissue is None:
                logger.error("Invalid Issue_Number - please validate.")
                return
            else:
                logger.info("Int Issue_number compare found. continuing...")
                issueid = chkissue["IssueID"]
        else:
            issueid = chkissue["IssueID"]

    logger.fdebug("issueid is now : " + str(issueid))
    if arc:
        issuenzb = db.select_one(
            select(storyarcs).where(
                storyarcs.c.ComicID == comicid, storyarcs.c.IssueID == issueid, storyarcs.c.StoryArc == arc
            )
        )
    else:
        issuenzb = db.select_one(select(issues).where(issues.c.ComicID == comicid, issues.c.IssueID == issueid))
        if issuenzb is None:
            logger.fdebug("not an issue, checking against annuals")
            issuenzb = db.select_one(
                select(annuals).where(
                    annuals.c.ComicID == comicid, annuals.c.IssueID == issueid, annuals.c.Deleted != 1
                )
            )
            if issuenzb is None:
                logger.fdebug("Unable to rename - cannot locate issue id within db")
                return
            else:
                annualize = True

    if issuenzb is None:
        logger.fdebug("Unable to rename - cannot locate issue id within db")
        return

    if arc:
        issuenum = issuenzb["IssueNumber"]
        publisher = issuenzb["IssuePublisher"]
        series = issuenzb["ComicName"]
        seriesfilename = series
        seriesyear = issuenzb["SeriesYear"]
        arcdir = filesafe(issuenzb["StoryArc"])
        if runtime.current().config.REPLACE_SPACES:
            arcdir = arcdir.replace(" ", runtime.current().config.REPLACE_CHAR or "_")
        if runtime.current().config.STORYARCDIR:
            if runtime.current().config.STORYARC_LOCATION is None:
                storyarcd = os.path.join(runtime.current().config.DESTINATION_DIR, "StoryArcs", arcdir)
            else:
                storyarcd = os.path.join(runtime.current().config.STORYARC_LOCATION, arcdir)
            logger.fdebug("Story Arc Directory set to : " + storyarcd)
        else:
            logger.fdebug("Story Arc Directory set to : " + runtime.current().config.GRABBAG_DIR)
            storyarcd = os.path.join(runtime.current().config.DESTINATION_DIR, runtime.current().config.GRABBAG_DIR)
        comlocation = storyarcd
        comversion = None
    else:
        issuenum = issuenzb["Issue_Number"]
        comicnzb = db.select_one(select(comics).where(comics.c.ComicID == comicid))
        publisher = comicnzb["ComicPublisher"]
        series = comicnzb["ComicName"]
        if any([comicnzb["AlternateFileName"] is None, comicnzb["AlternateFileName"] == "None"]) or all(
            [comicnzb["AlternateFileName"] is not None, comicnzb["AlternateFileName"].strip() == ""]
        ):
            seriesfilename = series
        else:
            seriesfilename = comicnzb["AlternateFileName"]
            logger.fdebug(
                "Alternate File Naming has been enabled for this series. Will rename series title to : "
                + seriesfilename
            )
        seriesyear = comicnzb["ComicYear"]
        comlocation = comicnzb["ComicLocation"]
        comversion = comicnzb["ComicVersion"]

    unicodeissue = issuenum
    words = issue_words(issuenum)
    if words is not None:
        # Nothing to pad or shorten: "FCBD" would become "B". The words are put in below.
        issuenum = "0"

    if type(issuenum) == str:
        vals = {"\xbd": ".5", "\xbc": ".25", "\xbe": ".75", "\u221e": "9999999999", "\xe2": "9999999999"}
    else:
        vals = {"\xbd": ".5", "\xbc": ".25", "\xbe": ".75", "\\u221e": "9999999999", "\xe2": "9999999999"}
    x = [vals[key] for key in vals if key in issuenum]
    if x:
        # Keep the whole number of "1\xbd", or it takes the file name of "\xbd".
        whole = re.match(r"\d+", issuenum.strip()) if x[0].startswith(".") else None
        issuenum = (whole.group() if whole else "") + x[0]
        logger.fdebug("issue number formatted: %s" % issuenum)

    issue_except = "None"
    valid_spaces = (".", "-")
    for issexcept in ISSUE_EXCEPTIONS:
        if issexcept.lower() in issuenum.lower():
            logger.fdebug("ALPHANUMERIC EXCEPTION : [" + issexcept + "]")
            v_chk = [v for v in valid_spaces if v in issuenum]
            if v_chk:
                iss_space = v_chk[0]
            else:
                iss_space = ""
            if issexcept == "NOW":
                if "!" in issuenum:
                    issuenum = re.sub(r"\!", "", issuenum)
            issue_except = iss_space + issexcept
            logger.fdebug("issue_except denoted as : %s" % issue_except)
            if issuenum.lower() != issue_except.lower():
                issuenum = re.sub("[^0-9]", "", issuenum)
                if any([issuenum == "", issuenum is None]):
                    issuenum = issue_except
            break

    if "." in issuenum:
        iss_find = issuenum.find(".")
        iss_b4dec = issuenum[:iss_find]
        if iss_find == 0:
            iss_b4dec = "0"
        iss_decval = issuenum[iss_find + 1 :]
        if iss_decval.endswith("."):
            iss_decval = iss_decval[:-1]
        if int(iss_decval) == 0:
            iss = iss_b4dec
            issueno = iss
        else:
            if len(iss_decval) == 1:
                iss = iss_b4dec + "." + iss_decval
            else:
                iss = iss_b4dec + "." + iss_decval.rstrip("0")
            issueno = iss_b4dec
    else:
        iss = issuenum
        issueno = iss

    if runtime.current().config.ZERO_LEVEL is False:
        zeroadd = ""
    else:
        if any([runtime.current().config.ZERO_LEVEL_N == "none", runtime.current().config.ZERO_LEVEL_N is None]):
            zeroadd = ""
        elif runtime.current().config.ZERO_LEVEL_N == "0x":
            zeroadd = "0"
        elif runtime.current().config.ZERO_LEVEL_N == "00x":
            zeroadd = "00"

    prettycomiss = None

    if issueno.isalpha():
        prettycomiss = str(issueno)
    else:
        try:
            x = float(issuenum)
            if x < 0:
                prettycomiss = "-" + str(zeroadd) + str(issueno[1:])
            elif x == 9999999999:
                issuenum = "infinity"
            elif x >= 0:
                pass
            else:
                raise ValueError
        except ValueError:
            logger.warn("Unable to properly determine issue number [ %s]" % issueno)
            return

    if all([prettycomiss is None, len(str(issueno)) > 0]):
        if int(issueno) < 10:
            if "." in iss:
                if int(iss_decval) > 0:
                    issueno = str(iss)
                    prettycomiss = str(zeroadd) + str(iss)
                else:
                    prettycomiss = str(zeroadd) + str(int(issueno))
            else:
                prettycomiss = str(zeroadd) + str(iss)
            if issue_except != "None":
                prettycomiss = str(prettycomiss) + issue_except
        elif int(issueno) >= 10 and int(issueno) < 100:
            if any(
                [
                    runtime.current().config.ZERO_LEVEL_N == "none",
                    runtime.current().config.ZERO_LEVEL_N is None,
                    runtime.current().config.ZERO_LEVEL is False,
                ]
            ):
                zeroadd = ""
            else:
                zeroadd = "0"
            if "." in iss:
                if int(iss_decval) > 0:
                    issueno = str(iss)
                    prettycomiss = str(zeroadd) + str(iss)
                else:
                    prettycomiss = str(zeroadd) + str(int(issueno))
            else:
                prettycomiss = str(zeroadd) + str(iss)
            if issue_except != "None":
                prettycomiss = str(prettycomiss) + issue_except
        else:
            if issuenum == "infinity":
                prettycomiss = "infinity"
            else:
                if "." in iss:
                    if int(iss_decval) > 0:
                        issueno = str(iss)
                prettycomiss = str(issueno)
            if issue_except != "None":
                prettycomiss = str(prettycomiss) + issue_except
    elif len(str(issueno)) == 0:
        prettycomiss = str(issueno)

    if words is not None:
        prettycomiss = words
    elif runtime.current().config.UNICODE_ISSUENUMBER:
        prettycomiss = unicodeissue

    # The same date as an ordinary series download: cover, then release, then digital, then the series year.
    from comicarr.app.downloads.postprocess_pipeline import _issue_naming_date

    naming_date = _issue_naming_date(issuenzb)
    if naming_date is None:
        issueyear = str(seriesyear) if str(seriesyear)[:4].isdigit() else ""
        month = ""
    else:
        issueyear = naming_date[:4]
        month = naming_date[5:7].replace("-", "").strip()
    month_name = fullmonth(month) if month.isdigit() else None
    if month_name is None:
        # Empty, not "None": a skipped "$monthname" would be cut down to "name" by "$month".
        month_name = ""

    if comversion is None:
        comversion = "None"
    if comversion == "None":
        chunk_f_f = re.sub(r"\$VolumeN", "", runtime.current().config.FILE_FORMAT)
        chunk_f = re.compile(r"\s+")
        chunk_file_format = chunk_f.sub(" ", chunk_f_f)
    else:
        chunk_file_format = runtime.current().config.FILE_FORMAT

    if annualize is None:
        chunk_f_f = re.sub(r"\$Annual", "", chunk_file_format)
        chunk_f = re.compile(r"\s+")
        chunk_file_format = chunk_f.sub(" ", chunk_f_f)
    else:
        if runtime.current().config.ANNUALS_ON:
            if "annual" in series.lower():
                if "$Annual" not in chunk_file_format:
                    pass
                else:
                    chunk_f_f = re.sub(r"\$Annual", "", chunk_file_format)
                    chunk_f = re.compile(r"\s+")
                    chunk_file_format = chunk_f.sub(" ", chunk_f_f)
            else:
                if "$Annual" not in chunk_file_format:
                    prettycomiss = "Annual %s" % prettycomiss
        else:
            if "annual" in series.lower():
                if "$Annual" not in chunk_file_format:
                    pass
                else:
                    chunk_f_f = re.sub(r"\$Annual", "", chunk_file_format)
                    chunk_f = re.compile(r"\s+")
                    chunk_file_format = chunk_f.sub(" ", chunk_f_f)
            else:
                if "$Annual" not in chunk_file_format:
                    prettycomiss = "Annual %s" % prettycomiss

    filebad = [":", ",", "/", "?", "!", "'", '"', r"\*"]
    for dbd in filebad:
        if dbd in seriesfilename:
            if any([dbd == "/", dbd == "*"]):
                repthechar = "-"
            else:
                repthechar = ""
            seriesfilename = seriesfilename.replace(dbd, repthechar)

    publisher = re.sub("!", "", publisher)

    file_values = {
        # Before "$Series" so replace_all does not turn "$SeriesYear" into "<series>Year".
        "$SeriesYear": str(seriesyear) if str(seriesyear)[:4].isdigit() and str(seriesyear)[:4] != "0000" else "",
        "$Series": seriesfilename,
        "$Issue": prettycomiss,
        "$Year": issueyear,
        "$series": series.lower(),
        "$Publisher": publisher,
        "$publisher": publisher.lower(),
        "$VolumeY": "V" + str(seriesyear),
        "$VolumeN": comversion,
        "$monthname": month_name,
        "$month": month,
        "$Annual": "Annual",
    }

    stem, ext = os.path.splitext(ofilename)

    if runtime.current().config.FILE_FORMAT == "":
        nfilename = stem
    else:
        nfilename = replace_all(chunk_file_format, file_values)
        if runtime.current().config.REPLACE_SPACES:
            nfilename = nfilename.replace(" ", runtime.current().config.REPLACE_CHAR or "_")

    nfilename = re.sub(r"[\,\:]", "", nfilename) + ext.lower()

    if runtime.current().config.LOWERCASE_FILENAMES:
        nfilename = nfilename.lower()
        dst = os.path.join(comlocation, nfilename)
    else:
        dst = os.path.join(comlocation, nfilename)

    rename_this = {"destination_dir": dst, "nfilename": nfilename, "issueid": issueid, "comicid": comicid}
    return rename_this


def renamefile_readingorder(readorder):
    logger.fdebug("readingorder#: " + str(readorder))
    if int(readorder) < 10:
        readord = "00" + str(readorder)
    elif int(readorder) >= 10 and int(readorder) <= 99:
        readord = "0" + str(readorder)
    else:
        readord = str(readorder)
    return readord


def duplicate_filecheck(filename, ComicID=None, IssueID=None, StoryArcID=None, rtnval=None, came_along=False):
    """Whether ``filename`` is imported, or is a duplicate of the file that its issue has.

    ``came_along`` says that the download was for another issue, as in a pack.
    """
    from sqlalchemy import select

    from comicarr.app.downloads import library_file

    logger.info("[DUPECHECK] Duplicate check for " + filename)
    try:
        filesz = os.path.getsize(filename)
    except OSError:
        logger.warn("[DUPECHECK] File cannot be located in location specified.")
        return {"action": None}

    if IssueID:
        dupchk = db.select_one(select(issues).where(issues.c.IssueID == IssueID))
    if dupchk is None:
        dupchk = db.select_one(select(annuals).where(annuals.c.IssueID == IssueID, annuals.c.Deleted != 1))
        if dupchk is None:
            logger.info("[DUPECHECK] Unable to find corresponding Issue within the DB.")
            return {"action": None}

    series = db.select_one(select(comics).where(comics.c.ComicID == dupchk["ComicID"]))

    if dupchk["Status"] == "Downloaded" or dupchk["Status"] == "Archived":
        # Nobody waits for an archived issue that a pack brings along.
        if series and not (came_along and dupchk["Status"] == "Archived"):
            if library_file.leaves_its_folder(filename) and library_file.is_gone(series, dupchk):
                logger.info("[DUPECHECK] The library file %s is gone, so this one takes its place" % dupchk["Location"])
                return {"action": "write"}

        try:
            dupsize = dupchk["ComicSize"]
        except Exception:
            rtnval = {"action": "write"}

        if dupsize is None:
            havechk = db.select_one(select(comics).where(comics.c.ComicID == ComicID))
            if havechk:
                if havechk["Have"] > havechk["Total"]:
                    cid = [ComicID]
                    series_refresh.refresh_series_metadata(cid, calledfrom="dupechk")
                    return duplicate_filecheck(filename, ComicID, IssueID, StoryArcID, came_along=came_along)
                else:
                    if rtnval is not None:
                        return rtnval
                    else:
                        rtnval = {"action": "dont_dupe"}
                        series_rescan.rescan_series(ComicID)
                        chk1 = duplicate_filecheck(filename, ComicID, IssueID, StoryArcID, rtnval, came_along)
                        rtnval = chk1
            else:
                rtnval = {"action": "dupe_file", "to_dupe": os.path.join(series["ComicLocation"], dupchk["Location"])}
        else:
            fixed = False
            fixed_file = re.findall(r"[(]f\d{1}[)]", filename.lower())
            fixed_db_file = re.findall(r"[(]f\d{1}[)]", dupchk["Location"].lower())
            if all([fixed_file, not fixed_db_file]):
                fixed = True
                rtnval = {"action": "dupe_src", "to_dupe": os.path.join(series["ComicLocation"], dupchk["Location"])}
            elif all([fixed_db_file, not fixed_file]):
                fixed = True
                rtnval = {"action": "dupe_file", "to_dupe": filename}
            elif int(dupsize) == 0:
                if dupchk["Status"] == "Archived":
                    rtnval = {"action": "dupe_file", "to_dupe": filename}
                    return rtnval

            tmp_dupeconstraint = runtime.current().config.DUPECONSTRAINT
            if not fixed and (
                runtime.current().config.DUPECONSTRAINT == "filesize" or tmp_dupeconstraint == "filesize"
            ):
                if filesz <= int(dupsize) and int(dupsize) != 0:
                    rtnval = {"action": "dupe_file", "to_dupe": filename}
                else:
                    rtnval = {
                        "action": "dupe_src",
                        "to_dupe": os.path.join(series["ComicLocation"], dupchk["Location"]),
                    }
            if rtnval is not None and rtnval["action"] == "dupe_src":
                if edition := library_file.other_edition(filename, series, dupchk):
                    logger.info(
                        "[DUPECHECK] %s does not replace %s, because its name says %s"
                        % (filename, dupchk["Location"], edition)
                    )
                    rtnval = {"action": "dupe_file", "to_dupe": filename}
    else:
        rtnval = {"action": "write"}
    return rtnval


def reverse_the_pack_snatch(pack_id, comicid, provider="DDL"):
    from comicarr.app.downloads import grabs

    logger.info(
        "[REVERSE UNO] Reversal of issues marked as Snatched via pack download reversing due to invalid link retrieval.."
    )
    claimed = {
        issueid for issueid, packid in dict(runtime.current().pack_issueids_dont_queue).items() if pack_id == packid
    }
    # The claims are only in memory. The download history still has the pack's issues after a restart (#1895).
    reversed_count = grabs.want_again(grabs.issues_of_release(pack_id, provider, comicid, claimed))
    if reversed_count:
        logger.info("[REVERSE UNO] Reversal completed for %s issues" % reversed_count)
        try:
            from comicarr.app.activity.producers import emit_grab_cancelled_series

            emit_grab_cancelled_series(comicid, count=reversed_count)
        except Exception as e:
            logger.fdebug("[ACTIVITY] grab.cancelled @series emit skipped: %s" % e)


def _finalize_ddl_download(item, ddzstat, release_key):
    """Validate and durably hand a completed DDL artifact to PP.

    Called by handoff.perform_handoff while its maintenance lease is still
    active, so the file validation, downloaded transition and PP enqueue form
    one owned side-effect window. It never re-runs the external download.
    """
    from comicarr.app.downloads import journal

    if ddzstat.get("success") and ddzstat.get("filename") is not None:
        filecondition = check_file_condition(ddzstat.get("path"))
        if not filecondition.get("status"):
            ddzstat["success"] = False
            ddzstat["link_type_failure"] = item.get("link_type")

    if not ddzstat.get("success"):
        fail_payload = {
            "issueid": item.get("issueid"),
            "comicid": item.get("comicid"),
            "provider": "DDL",
            "ddl_id": item.get("id"),
            "filename": item.get("filename"),
            "ddl": True,
        }
        record(
            Failure(
                release_key=release_key,
                reason="ddl_download_or_artifact_validation_failed",
                payload=fail_payload,
                issue_id=item.get("issueid"),
                provider="DDL",
                downloader_type="ddl",
                nzb_name=item.get("filename"),
                release_id=item.get("id"),
                comic_id=item.get("comicid"),
            )
        )
        return False

    nzb_name = ddzstat.get("filename") or os.path.basename(ddzstat["path"])
    payload = {
        "issueid": item.get("issueid"),
        "comicid": item.get("comicid"),
        "provider": "DDL",
        "ddl_id": item.get("id"),
        "id": item.get("id"),
        "series": item.get("series"),
        "filename": item.get("filename"),
        "ddl": True,
        "nzb_folder": ddzstat["path"],
        "nzb_name": nzb_name,
        "download_info": {"provider": "DDL", "id": item.get("id")},
    }
    completed = {"status": "Completed", "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}
    narrated = []
    try:
        with db.get_engine().begin() as conn:
            db.upsert_conn(conn, "ddl_info", completed, {"ID": item["id"]})
            won = journal.record_transition(
                release_key,
                journal.DOWNLOADED,
                payload=payload,
                conn=conn,
                _activity_sink=narrated,
                issueid=item.get("issueid"),
                provider="DDL",
                downloader_type="ddl",
                nzbname=item.get("filename"),
            )
            if not won:
                current = journal.read_one(release_key)
                if not current or current.get("stage") != journal.DOWNLOADED:
                    raise RuntimeError("DDL downloaded transition did not advance the accepted obligation")
    except Exception as e:
        try:
            db.upsert("ddl_info", completed, {"ID": item["id"]})
            record(
                ManualReview(
                    release_key=release_key,
                    reason="ddl_artifact_state_persistence_error:%s" % type(e).__name__,
                    payload=payload,
                    issue_id=item.get("issueid"),
                    provider="DDL",
                    downloader_type="ddl",
                    nzb_name=item.get("filename"),
                )
            )
        except Exception as quarantine_error:
            logger.error(
                "[DOWNLOADS-DDL] unable to persist quarantine for id=%s: %s"
                % (item.get("id"), type(quarantine_error).__name__)
            )
        raise

    journal.publish_committed(narrated)
    if runtime.current().config.POST_PROCESSING is True:
        runtime.current().pp_queue.put(
            {
                "nzb_name": nzb_name,
                "nzb_folder": ddzstat["path"],
                "failed": False,
                "issueid": item.get("issueid"),
                "comicid": item.get("comicid"),
                "apicall": True,
                "ddl": True,
                "download_info": {"provider": "DDL", "id": item.get("id")},
                "journal_release_key": release_key,
            }
        )
    else:
        journal.mark_done(
            release_key,
            payload=payload,
            issueid=item.get("issueid"),
            provider="DDL",
            downloader_type="ddl",
            nzbname=item.get("filename"),
        )
    return True


_ACTIVE_DDL_ITEM = {"id": None}


def active_ddl_item_id():
    """Return the ID of the item the DDL worker is processing, or None."""
    return _ACTIVE_DDL_ITEM["id"]


def ddl_downloader(queue):
    """Run the DDL worker without allowing one poison item to stop it."""
    active_item = {"value": None}
    link_type_failure = {}
    while True:
        try:
            return _ddl_downloader_loop(queue, link_type_failure, active_item)
        except Exception as e:
            item = active_item["value"]
            item_id = None
            site = None
            if isinstance(item, dict):
                item_id = item.get("id") or item.get("ID")
                site = item.get("site")
            logger.error(
                "[DOWNLOADS-DDL] DDL worker rejected item%s (site=%s); continuing with the next command\n%s"
                % ((" id=%s" % item_id) if item_id else "", site, redacted_traceback(e))
            )
            if item_id:
                try:
                    db.upsert(
                        "ddl_info",
                        {
                            "status": "Failed",
                            "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                        },
                        {"ID": item_id},
                    )
                except Exception as status_error:
                    logger.error("[DOWNLOADS-DDL] Unable to mark failed DDL item %s: %s" % (item_id, status_error))
                try:
                    from comicarr.app.downloads import journal

                    issueid = item.get("issueid") if isinstance(item, dict) else None
                    filename = item.get("filename") if isinstance(item, dict) else None
                    rkey = journal.release_key(
                        issueid,
                        "DDL",
                        nzbname=filename,
                        hash=None,
                        discriminant=item_id,
                    )
                    existing = journal.read_one(rkey)
                    if existing and not journal.is_terminal(existing.get("stage")):
                        from comicarr.app.common.redaction import redact_sensitive_text

                        fail_detail = redact_sensitive_text(str(e))[:1000]
                        journal_payload = dict(item) if isinstance(item, dict) else {}
                        journal_payload["fail_detail"] = fail_detail
                        record(
                            Failure(
                                release_key=rkey,
                                reason="ddl-worker-rejected",
                                payload=journal_payload,
                                issue_id=issueid,
                                provider="DDL",
                                downloader_type="ddl",
                                nzb_name=filename,
                                release_id=item_id,
                            )
                        )
                except Exception as journal_error:
                    logger.error(
                        "[DOWNLOADS-DDL] Unable to close journal for rejected DDL item %s: %s"
                        % (item_id, journal_error)
                    )
                runtime.current().ddl_queued.discard(item_id)
                runtime.current().ddl_stuck_notified.discard(item_id)
                link_type_failure.pop(item_id, None)
                ddl_cleanup(item_id)
            active_item["value"] = None
        finally:
            _ACTIVE_DDL_ITEM["id"] = None


_DDL_MIRROR_NAMES = {
    "GC-Main": "GetComics server",
    "GC-Mirror": "GetComics mirror",
    "GC-Mega": "Mega",
    "GC-Media": "MediaFire",
    "GC-Pixel": "Pixeldrain",
}


def _ddl_mirror_name(item):
    if item["site"] != "DDL(GetComics)":
        return "Mega"
    return _DDL_MIRROR_NAMES.get(item["link_type"], "Pixeldrain")


def _download_ddl_link(item):
    if item["site"] == "DDL(GetComics)":
        try:
            remote_filesize = item["remote_filesize"]
        except Exception:
            try:
                from comicarr.app.common.numbers import human2bytes

                remote_filesize = human2bytes(re.sub("/s", "", item["size"][:-1]).strip())
            except Exception:
                remote_filesize = 0

        if item["link_type"] in {"GC-Main", "GC-Mirror"}:
            return getcomics.GC().downloadit(
                id=item["id"],
                link=item["link"],
                mainlink=item["mainlink"],
                resume=item["resume"],
                issueid=item["issueid"],
                remote_filesize=remote_filesize,
                link_type=item["link_type"],
            )
        if item["link_type"] == "GC-Mega":
            return mega.MegaNZ().ddl_download(item["link"], None, item["id"], item["issueid"], item["link_type"])
        if item["link_type"] == "GC-Media":
            return mediafire.MediaFire().ddl_download(item["link"], item["id"], item["issueid"])
        return pixeldrain.PixelDrain().ddl_download(item["link"], item["id"], item["issueid"])
    return mega.MegaNZ().ddl_download(item["link"], item["filename"], item["id"], item["issueid"], item["link_type"])


def _next_getcomics_mirror(item, failed_types, reload_page=True):
    """Return the command for the next untried link of this GetComics post, or None."""
    try:
        ggc = getcomics.GC(comicid=item["comicid"], issueid=item["issueid"], oneoff=item["oneoff"])
        ggc.queue_commands = False
        ggc.reload_page = reload_page
        found = ggc.parse_downloadresults(
            item["id"], item["mainlink"], item["comicinfo"], item["packinfo"], failed_types
        )
        commands = (found or {}).get("commands") or []
        # A post split into several downloads has no single next link for this one.
        if len(commands) != 1 or commands[0]["link_type"] in failed_types:
            return None
        following = commands[0]
        # The journal and the blocklist know this download by the name it was grabbed under.
        following["filename"] = item["filename"]
        values = DDLCommand.from_mapping(following).to_persisted_values(status="Downloading")
    except Exception as e:
        logger.warn("[DOWNLOADS-DDL] Could not get the next mirror for id=%s: %s" % (item["id"], type(e).__name__))
        return None
    try:
        db.upsert("ddl_info", values, {"ID": item["id"]})
    except Exception as e:
        # The row only shows which mirror is running: the download itself can go on.
        logger.warn("[DOWNLOADS-DDL] Could not save the next mirror for id=%s: %s" % (item["id"], type(e).__name__))
    return following


def _mirror_before_silent_one(item, failed_types):
    """Return the next untried link on a host that has been answering, or None to go on with ``item``."""
    silent = silent_hosts.silent()
    if item["link_type"] not in silent:
        return None
    following = _next_getcomics_mirror(item, failed_types + silent, reload_page=False)
    if following is not None:
        logger.info(
            "[DOWNLOADS-DDL] %s did not answer lately; trying %s first for id=%s"
            % (_ddl_mirror_name(item), _ddl_mirror_name(following), item["id"])
        )
    return following


def _ddl_downloader_loop(queue, link_type_failure, active_item):
    from sqlalchemy import delete

    while True:
        # Every path out of the previous item comes back here.
        _ACTIVE_DDL_ITEM["id"] = None
        if runtime.current().stopping.is_set():
            # What still waits is stored as Queued, and is queued again at the next start.
            break
        if getattr(runtime.current().config, "ENABLE_DDL", None) is False:
            # What is not put away is queued again from the database once the switch is on.
            if "exit" in [queue.get_nowait() for _ in range(queue.qsize())]:
                break
            runtime.current().ddl_queued.clear()
            put_away_waiting_ddl()
            pacing.stopped_within(5)
            continue
        if runtime.current().ddl_lock.locked():
            pacing.stopped_within(5)
        elif not runtime.current().ddl_lock.locked() and queue.qsize() >= 1:
            item = queue.get(True)
            if item == "exit":
                logger.info("Cleaning up workers for shutdown")
                break
            active_item["value"] = item
            command = DDLCommand.from_mapping(item)
            canonical_item = command.to_queue_item()
            for internal_key in ("_journal_retry", "link_type_failure", "ddl", "journal_release_key"):
                if internal_key in item:
                    canonical_item[internal_key] = item[internal_key]
            item = canonical_item
            active_item["value"] = item
            _ACTIVE_DDL_ITEM["id"] = item["id"]
            if item["id"] not in runtime.current().ddl_queued:
                runtime.current().ddl_queued.add(item["id"])
            try:
                link_type_failure[item["id"]].append(item["link_type_failure"])
            except Exception:
                pass

            logger.info("Now loading request from DDL queue: %s" % item["series"])
            ctrlval = {"ID": item["id"]}
            val = {"status": "Downloading", "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}

            from comicarr.app.acquisition.maintenance import MaintenanceBlocked
            from comicarr.app.downloads import handoff, journal

            ddl_issueid = item.get("issueid")
            ddl_payload = {key: value for key, value in item.items() if not key.startswith("_")}
            ddl_payload.update({"provider": "DDL", "ddl": True})
            ddl_rkey = item.get("journal_release_key") or journal.release_key(
                ddl_issueid,
                "DDL",
                nzbname=item.get("filename"),
                hash=None,
                discriminant=item["id"],
            )
            try:
                db.upsert("ddl_info", val, {"ID": item["id"]})
            except Exception as e:
                logger.error(
                    "[DOWNLOADS-DDL] could not persist Downloading state for id=%s; external side effect NOT started: %s"
                    % (item.get("id"), type(e).__name__)
                )
                runtime.current().ddl_queued.discard(item["id"])
                continue

            ddl_result = {}
            ddl_finalization = {"complete": False}

            def _run_ddl_side_effect(item=item, ddl_result=ddl_result):
                from_getcomics = item["site"] == "DDL(GetComics)"
                tried = []
                unanswered = None
                while True:
                    if from_getcomics:
                        item.update(_mirror_before_silent_one(item, link_type_failure.get(item["id"], [])) or {})
                    name = _ddl_mirror_name(item)
                    try:
                        result = _download_ddl_link(item)
                        unanswered = False
                    except requests.RequestException as e:
                        if not from_getcomics:
                            raise
                        # Not the text of the error: it can hold a signed link.
                        logger.warn("[DOWNLOADS-DDL] %s: %s for id=%s" % (name, type(e).__name__, item["id"]))
                        result = {"success": False, "filename": None, "path": None}
                        silent_hosts.note_failure(item["link_type"], e)
                        if unanswered is not False:
                            unanswered = e
                    if from_getcomics and result.get("success") and result.get("filename") is not None:
                        if not check_file_condition(result["path"])["status"]:
                            logger.warn("[DOWNLOADS-DDL] %s: damaged file for id=%s" % (name, item["id"]))
                            result["success"] = False
                    if result.get("success"):
                        silent_hosts.note_success(item["link_type"])
                        detail = "%s failed, used %s" % (", ".join(tried), name) if tried else None
                        break
                    tried.append(name)
                    detail = "tried %s" % ", ".join(tried)
                    if not from_getcomics:
                        break
                    failed_types = link_type_failure.setdefault(item["id"], [])
                    failed_types.append(item["link_type"])
                    following = _next_getcomics_mirror(item, failed_types)
                    if following is None:
                        if unanswered:
                            # Every request failed: that says nothing about the release.
                            raise unanswered
                        break
                    logger.warn(
                        "[DOWNLOADS-DDL] %s failed; trying %s for id=%s"
                        % (name, _ddl_mirror_name(following), item["id"])
                    )
                    # The finalizer and the rest of the worker read this same dict.
                    item.update(following)
                ddl_result["value"] = result
                return {"status": bool(result.get("success")), "ddl_id": item["id"], "handoff_detail": detail}

            def _finalize_ddl_handoff(
                _response,
                _acceptance,
                item=item,
                ddl_result=ddl_result,
                ddl_rkey=ddl_rkey,
                ddl_finalization=ddl_finalization,
            ):
                ddl_finalization["complete"] = _finalize_ddl_download(item, ddl_result["value"], ddl_rkey)

            try:
                handoff.perform_handoff(
                    ddl_rkey,
                    "ddl",
                    _run_ddl_side_effect,
                    payload=ddl_payload,
                    owner="ddl-worker",
                    issueid=ddl_issueid,
                    provider="DDL",
                    nzbname=item.get("filename"),
                    finalizer=_finalize_ddl_handoff,
                    resume_accepted=bool(item.get("journal_release_key")),
                )
            except MaintenanceBlocked:
                db.upsert(
                    "ddl_info",
                    {"status": "Queued", "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")},
                    {"ID": item["id"]},
                )
                runtime.current().ddl_queued.discard(item["id"])
                logger.info("[DOWNLOADS-DDL] Maintenance fence retained id=%s as durable Queued work." % item["id"])
                continue
            except Exception as e:
                logger.error(
                    "[DOWNLOADS-DDL] external outcome for id=%s (site=%s, link_type=%s, series=%s) requires review; "
                    "not re-downloading: %s"
                    % (item.get("id"), item.get("site"), item.get("link_type"), item.get("series"), type(e).__name__)
                )
                try:
                    current = journal.read_one(ddl_rkey)
                    if current and current.get("stage") == journal.MANUAL_REVIEW:
                        status = "Manual Review"
                    elif (ddl_result.get("value") or {}).get("success"):
                        status = "Completed"
                    elif current and current.get("stage") == journal.CANCELLED:
                        status = "Failed"
                    elif current and journal.stage_rank(current.get("stage")) >= journal.stage_rank(journal.DOWNLOADED):
                        status = "Completed"
                    else:
                        status = "Failed"
                    db.upsert(
                        "ddl_info",
                        {"status": status, "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")},
                        {"ID": item["id"]},
                    )
                except Exception as status_error:
                    logger.error(
                        "[DOWNLOADS-DDL] unable to reconcile durable status for id=%s: %s"
                        % (item.get("id"), type(status_error).__name__)
                    )
                runtime.current().ddl_queued.discard(item["id"])
                link_type_failure.pop(item["id"], None)
                continue
            ddzstat = ddl_result["value"]

            if ddl_finalization["complete"]:
                runtime.current().ddl_queued.discard(item["id"])
                runtime.current().ddl_stuck_notified.discard(item["id"])
                link_type_failure.pop(item["id"], None)
                ddl_cleanup(item["id"])
                active_item["value"] = None
                continue

            if ddzstat["success"] and ddzstat["filename"] is not None:
                filecondition = check_file_condition(ddzstat["path"])
                if not filecondition["status"]:
                    ddzstat["success"] = False
                    ddzstat["link_type_failure"] = item["link_type"]

            if ddzstat["success"] is True:
                tdnow = datetime.datetime.now()
                nval = {"status": "Completed", "updated_date": tdnow.strftime("%Y-%m-%d %H:%M")}

                ddlc_issueid = item.get("issueid")
                if ddzstat["filename"] is None:
                    ddlc_nzb_name = os.path.basename(ddzstat["path"])
                else:
                    ddlc_nzb_name = ddzstat["filename"]
                ddlc_payload = {
                    "issueid": ddlc_issueid,
                    "comicid": item.get("comicid"),
                    "provider": "DDL",
                    "id": item["id"],
                    "series": item.get("series"),
                    "filename": item.get("filename"),
                    "ddl": True,
                    "nzb_folder": ddzstat["path"],
                    "nzb_name": ddlc_nzb_name,
                    "download_info": {"provider": "DDL", "id": item["id"]},
                }
                ddlc_rkey = journal.release_key(
                    ddlc_issueid,
                    "DDL",
                    nzbname=item.get("filename"),
                    hash=None,
                    discriminant=item["id"],
                )
                try:
                    with db.get_engine().begin() as conn:
                        db.upsert_conn(conn, "ddl_info", nval, {"ID": item["id"]})
                        journal.record_transition(
                            ddlc_rkey,
                            journal.DOWNLOADED,
                            payload=ddlc_payload,
                            conn=conn,
                            issueid=ddlc_issueid,
                            provider="DDL",
                            downloader_type="ddl",
                            nzbname=item.get("filename"),
                        )
                    logger.fdebug("[DOWNLOADS-DDL] Journaled downloaded for %s" % ddlc_rkey)
                except Exception as e:
                    logger.error(
                        "[DOWNLOADS-DDL] artifact exists for id=%s but downloaded-state persistence failed; "
                        "quarantining without re-downloading: %s" % (item.get("id"), type(e).__name__)
                    )
                    try:
                        db.upsert(
                            "ddl_info",
                            {
                                "status": "Manual Review",
                                "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                            },
                            {"ID": item["id"]},
                        )
                        record(
                            ManualReview(
                                release_key=ddlc_rkey,
                                reason="ddl_artifact_state_persistence_error:%s" % type(e).__name__,
                                payload=ddlc_payload,
                                issue_id=ddlc_issueid,
                                provider="DDL",
                                downloader_type="ddl",
                                nzb_name=item.get("filename"),
                            )
                        )
                    except Exception as quarantine_error:
                        logger.error(
                            "[DOWNLOADS-DDL] unable to persist quarantine for id=%s: %s"
                            % (item.get("id"), type(quarantine_error).__name__)
                        )
                    runtime.current().ddl_queued.discard(item["id"])
                    runtime.current().ddl_stuck_notified.discard(item["id"])
                    try:
                        link_type_failure.pop(item["id"])
                    except KeyError:
                        pass
                    continue

            if all([ddzstat["success"] is True, runtime.current().config.POST_PROCESSING is True]):
                try:
                    if ddzstat["filename"] is None:
                        runtime.current().pp_queue.put(
                            {
                                "nzb_name": os.path.basename(ddzstat["path"]),
                                "nzb_folder": ddzstat["path"],
                                "failed": False,
                                "issueid": None,
                                "comicid": item["comicid"],
                                "apicall": True,
                                "ddl": True,
                                "download_info": {"provider": "DDL", "id": item["id"]},
                                "journal_release_key": ddlc_rkey,
                            }
                        )
                    else:
                        runtime.current().pp_queue.put(
                            {
                                "nzb_name": ddzstat["filename"],
                                "nzb_folder": ddzstat["path"],
                                "failed": False,
                                "issueid": item["issueid"],
                                "comicid": item["comicid"],
                                "apicall": True,
                                "ddl": True,
                                "download_info": {"provider": "DDL", "id": item["id"]},
                                "journal_release_key": ddlc_rkey,
                            }
                        )
                except Exception as e:
                    logger.error("process error: %s [%s]" % (e, ddzstat))

                runtime.current().ddl_queued.discard(item["id"])
                runtime.current().ddl_stuck_notified.discard(item["id"])
                try:
                    link_type_failure.pop(item["id"])
                except KeyError:
                    pass
                try:
                    pck_cnt = 0
                    if item["comicinfo"][0]["pack"] is True:
                        for x, y in dict(runtime.current().pack_issueids_dont_queue).items():
                            if y == item["id"]:
                                pck_cnt += 1
                                del runtime.current().pack_issueids_dont_queue[x]
                except Exception:
                    pass
                ddl_cleanup(item["id"])

            elif all([ddzstat["success"] is True, runtime.current().config.POST_PROCESSING is False]):
                ddl_cleanup(item["id"])
            else:
                if item["site"] == "DDL(GetComics)":
                    # Not for a post split into several downloads: its issues are claimed under the post's id.
                    reverse_the_pack_snatch(item["id"], item["comicid"])
                    nval = {"status": "Failed", "updated_date": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}
                    db.upsert("ddl_info", nval, ctrlval)
                    runtime.current().ddl_queued.discard(item["id"])
                    runtime.current().ddl_stuck_notified.discard(item["id"])
                    link_type_failure.pop(item["id"], None)
                    ddl_cleanup(item["id"])
                else:
                    with db.get_engine().begin() as conn:
                        conn.execute(delete(ddl_info).where(ddl_info.c.ID == item["id"]))
                    runtime.current().ddl_queued.discard(item["id"])
                    runtime.current().ddl_stuck_notified.discard(item["id"])
                    comicarr.app.search.engine.FailedMark(
                        item["issueid"],
                        item["comicid"],
                        item["id"],
                        ddzstat["filename"],
                        item["site"],
                        journal_release_key=item.get("journal_release_key"),
                    )
            active_item["value"] = None
        else:
            try:
                recover_queued_ddl_commands(queue)
            except Exception as recover_error:
                logger.error("[DOWNLOADS-DDL] Live Queued outbox sweep failed: %s" % recover_error)
            pacing.stopped_within(5)


def ddl_cleanup(id):
    tlnk = "getcomics-%s.html" % id
    try:
        os.remove(os.path.join(runtime.current().config.CACHE_DIR, "html_cache", tlnk))
    except Exception:
        logger.fdebug("[HTML-cleanup] Unable to remove html used for item from html_cache folder.")


# ddl_info status that matches a terminal journal stage.
_DDL_STATUS_FOR_TERMINAL_STAGE = {
    "failed": "Failed",
    "cancelled": "Failed",
    "manual_review": "Manual Review",
    "post_processed": "Completed",
}


def _parse_ddl_updated_date(value):
    if value in (None, ""):
        return None
    try:
        return datetime.datetime.strptime(str(value), "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None


def _notify_ddl_stuck_once(item, age_minutes):
    """Log and notify a stuck row once per process."""

    item_id = item["ID"]
    if item_id in runtime.current().ddl_stuck_notified:
        return
    runtime.current().ddl_stuck_notified.add(item_id)
    logger.warn("[DDL-HEALTH] Download stuck for %d minutes: %s (%s)" % (int(age_minutes), item.get("series"), item_id))
    if not runtime.current().config.DDL_STUCK_NOTIFY:
        return
    try:
        from comicarr.app.system.service import notify_ddl_stuck

        notify_ddl_stuck(item, int(age_minutes))
    except Exception as e:
        logger.error("[DDL-HEALTH] notification failed for %s: %s" % (item_id, e))


def _fail_stalled_ddl(ddl_row, journal_row):
    """Fail a live-link orphan through Attention, then move its row to Failed."""

    from comicarr.app.downloads import journal

    ddl_id = ddl_row["ID"]
    record(
        Failure(
            release_key=journal_row["release_key"],
            reason="ddl_stalled",
            payload=journal.load_payload(journal_row.get("payload_json")),
            issue_id=journal_row.get("issueid"),
            provider=journal_row.get("provider"),
            downloader_type=journal_row.get("downloader_type"),
            nzb_name=journal_row.get("nzbname") or ddl_row.get("filename"),
            release_id=ddl_id,
            comic_id=ddl_row.get("comicid"),
            comic_name=ddl_row.get("series"),
            issue_number=ddl_row.get("issues"),
        )
    )
    dl_queries.claim_downloading_ddl(ddl_id, "Failed")


def _reconcile_stuck_ddl_row(ddl_row, age_minutes):
    """Move one orphaned Downloading row out of Downloading.

    Uses the same anchor lookup and link verdicts as startup recovery. A row
    whose link cannot be checked is left alone and notified; the next check
    retries it.
    """

    from comicarr.app.downloads import journal, recovery, recovery_classify

    ddl_id = ddl_row["ID"]
    label = "%s (%s)" % (ddl_row.get("series"), ddl_id)
    anchors = recovery.ddl_journal_anchors(ddl_row)
    if not anchors:
        recovery.quarantine_unanchored_ddl_row(ddl_row)
        logger.warn("[DDL-HEALTH] Stuck download has no journal anchor; sent to Manual Review: %s" % label)
        return

    open_rows = [row for row in anchors if not journal.is_terminal(row.get("stage"))]
    if not open_rows:
        latest = max(anchors, key=lambda row: row.get("updated_date") or "")
        status = _DDL_STATUS_FOR_TERMINAL_STAGE.get(latest.get("stage"), "Failed")
        if dl_queries.claim_downloading_ddl(ddl_id, status):
            logger.warn("[DDL-HEALTH] Stuck download already closed in the journal; marked %s: %s" % (status, label))
        return

    journal_row = max(open_rows, key=lambda row: row.get("updated_date") or "")
    verdict = recovery_classify.classify(journal_row)
    if verdict == recovery_classify.GONE:
        recovery_classify.apply_verdict(journal_row, verdict)
        dl_queries.claim_downloading_ddl(ddl_id, "Failed")
        logger.warn("[DDL-HEALTH] Stuck download's link is dead; marked Failed: %s" % label)
    elif verdict == recovery_classify.STILL:
        _fail_stalled_ddl(ddl_row, journal_row)
        logger.warn(
            "[DDL-HEALTH] Stuck download stalled after %d minutes; marked Failed: %s" % (int(age_minutes), label)
        )
    else:
        _notify_ddl_stuck_once(ddl_row, age_minutes)


def ddl_health_check():
    """Reconcile orphaned Downloading rows past the stuck threshold.

    The worker's active item, and anything queued for this process's worker,
    is never status-changed here; it is notified once per process. A large file
    can take hours, so the active item counts from the last bytes it received.
    Every other
    Downloading row is an orphan and leaves Downloading, so it cannot be
    re-notified after a restart.
    """
    if not runtime.current().config.ENABLE_DDL:
        return

    from sqlalchemy import select

    stuck_items = db.select_all(select(ddl_info).where(ddl_info.c.status == "Downloading"))
    if not stuck_items:
        return

    threshold_minutes = runtime.current().config.DDL_STUCK_THRESHOLD
    now = datetime.datetime.now()

    for item in stuck_items:
        updated = _parse_ddl_updated_date(item.get("updated_date"))
        if updated is None:
            continue
        age_minutes = (now - updated).total_seconds() / 60
        if age_minutes <= threshold_minutes:
            continue

        item_id = item["ID"]
        if item_id == active_ddl_item_id():
            quiet_minutes = minutes_without_bytes()
            if quiet_minutes is not None:
                age_minutes = min(age_minutes, quiet_minutes)
                if age_minutes <= threshold_minutes:
                    continue
        if item_id == active_ddl_item_id() or item_id in runtime.current().ddl_queued:
            _notify_ddl_stuck_once(item, age_minutes)
            continue
        try:
            _reconcile_stuck_ddl_row(item, age_minutes)
        except Exception as e:
            logger.error("[DDL-HEALTH] Could not reconcile stuck download %s; retrying next check: %s" % (item_id, e))


def postprocess_main(queue):
    import queue as queue_module

    while True:
        try:
            item = queue.get(timeout=5)
        except queue_module.Empty:
            continue
        if item == "exit":
            logger.info("Cleaning up workers for shutdown")
            break
        try:
            outcome = postprocessing.run(item)
        except Exception as e:
            item_id = _monitor_item_id(item)
            logger.error(
                "[DOWNLOADS-PP] Post-process worker rejected item%s; continuing with the next command\n%s"
                % ((" id=%s" % item_id) if item_id else "", redacted_traceback(e))
            )
            _record_poison_monitor_item("postprocess", item, e)
            continue
        if outcome.status == "busy":
            queue.put(item)
            time.sleep(1)


def worker_main(queue):
    import queue as queue_module

    from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController
    from comicarr.app.search.service import torrentinfo

    # A torrent that is still watched is in the journal, and is queued again at the next start.
    while not runtime.current().stopping.is_set():
        try:
            item = queue.get(timeout=15)
        except queue_module.Empty:
            continue
        if item == "exit":
            logger.info("Cleaning up workers for shutdown")
            break
        delay = None
        try:
            controller = MaintenanceController()
            with controller.lease(
                "torrent-monitor",
                "download-monitor",
                entity_type="release",
                entity_id=item.get("journal_release_key") or item.get("hash"),
            ) as lease:
                controller.assert_lease_current(lease)
                if _stopped_or_replaced(item):
                    continue
                snstat = torrentinfo(torrent_hash=item["hash"], download=True, waiting=_waiting_torrents(queue))
                delay = _handle_torrent_monitor_result(item, snstat)
                item.pop("_maintenance_retry_attempt", None)
        except MaintenanceBlocked:
            queue.put(item)
            pacing.stopped_within(_maintenance_retry_delay(item))
            continue
        except Exception as e:
            item_id = _monitor_item_id(item)
            logger.error(
                "[DOWNLOADS-WORKER] Torrent monitor rejected item%s; continuing with the next command\n%s"
                % ((" id=%s" % item_id) if item_id else "", redacted_traceback(e))
            )
            if _is_transient_monitor_error(e):
                queue.put(item)
                pacing.stopped_within(_maintenance_retry_delay(item))
            else:
                _record_poison_monitor_item("torrent", item, e)
            continue
        if snstat.get("completed"):
            item["_had_early_turn"] = True
        if snstat.get("finished_waiting"):
            _bring_forward_finished(queue, snstat["finished_waiting"])
        if delay is not None:
            queue.put(item)
            pacing.stopped_within(delay)


def _stopped_or_replaced(item):
    """True when the journal says that ``item`` is no longer the download of its release.

    A stopped download stays in the client, and in the queue of the monitor. A new
    grab of the issue from the same indexer uses the same journal row, so the end
    of the old one would be taken for the end of the new one (#1891).
    """
    from comicarr.app.downloads import journal

    key = item.get("journal_release_key")
    if not key:
        return False
    try:
        row = journal.read_one(key)
    except Exception as e:
        logger.warn(
            "[DOWNLOADS] Unable to read the journal for %s, so it is still watched: %s" % (key, type(e).__name__)
        )
        return False
    if row is None:
        return False
    if row["stage"] in (journal.CANCELLED, journal.RESERVED):
        # Reserved: a newer grab is being sent. What is watched was already accepted.
        gone = True
    else:
        payload = journal.load_payload(row.get("payload_json")) or {}
        current = {"hash": row.get("hash") or payload.get("hash")}
        current.update({name: payload.get(name) for name in ("nzo_id", "NZBID")})
        gone = any(
            item.get(name) and value and str(item[name]).lower() != str(value).lower()
            for name, value in current.items()
        )
    if gone:
        logger.info(
            "[DOWNLOADS] No longer watching %s: the download was stopped or replaced by a newer one."
            % (item.get("hash") or item.get("nzo_id") or item.get("NZBID") or key)
        )
    return gone


def _waiting_torrents(queue):
    """Hashes in ``queue`` that may still go before their turn, in lower case."""
    with queue.mutex:
        waiting = [work for work in queue.queue if isinstance(work, dict) and not work.get("_had_early_turn")]
    hashes = {str(work.get("hash")).lower() for work in waiting}
    return sorted(torrent_hash for torrent_hash in hashes if len(torrent_hash) == 40)


def _bring_forward_finished(queue, finished):
    """Move the torrents that the client showed as finished to the front of ``queue``.

    Each gets one early turn, so a client that is wrong about a torrent cannot
    hold up the others, and a finished one that is sent round again, as when
    its script did not find the file yet, waits its turn as before.
    """
    first, rest = [], []
    with queue.mutex:
        if not all(isinstance(work, dict) for work in queue.queue):
            return  # Shutting down.
        for work in queue.queue:
            early = str(work.get("hash")).lower() in finished and not work.get("_had_early_turn")
            if early:
                work["_had_early_turn"] = True
            (first if early else rest).append(work)
        queue.queue.clear()
        queue.queue.extend(first + rest)


def _monitored_downloader_type(item, release_key):
    """The torrent client the journal row names. The journal refuses to change it."""
    from comicarr.app.downloads import journal

    try:
        existing = journal.read_one(release_key)
    except Exception as e:
        # Leaving the client out changes nothing on the row; a wrong one is a conflict.
        logger.warn("[DOWNLOADS-WORKER] Unable to read the journal for %s: %s" % (release_key, type(e).__name__))
        return None
    return (existing or {}).get("downloader_type") or item.get("clientmode") or "torrent"


def _handle_torrent_monitor_result(item, snstat):
    from comicarr.app.downloads import journal

    status = snstat.get("snatch_status")
    if status == "IN PROGRESS":
        item.pop("_monitor_error_attempt", None)
        item.pop("_monitor_error_started", None)
        logger.fdebug("Torrent is still downloading; scheduling another monitor pass.")
        return IN_PROGRESS_POLL_SECONDS

    payload = {
        "issueid": item.get("issueid"),
        "comicid": item.get("comicid"),
        "hash": item.get("hash"),
        "provider": item.get("provider"),
        "nzbname": item.get("nzbname"),
        "apicall": True,
        "ddl": False,
    }
    if snstat.get("error"):
        payload["error"] = snstat.get("error")
    rkey = item.get("journal_release_key") or journal.release_key(
        item.get("issueid"),
        item.get("provider"),
        nzbname=item.get("nzbname"),
        hash=item.get("hash"),
        discriminant=item.get("nzbname") or payload,
    )

    if status == "INVALID HASH":
        logger.error("[DOWNLOADS-WORKER] torrent hash is invalid for issueid=%s; marking failed." % item.get("issueid"))
        _record_monitor_trouble(
            Failure(
                release_key=rkey,
                reason="torrent_invalid_hash",
                payload=payload,
                issue_id=item.get("issueid"),
                provider=item.get("provider"),
                downloader_type=_monitored_downloader_type(item, rkey),
                nzb_name=item.get("nzbname"),
                download_hash=item.get("hash"),
                comic_id=item.get("comicid"),
            ),
            rkey,
        )
        return None

    if status == "SCRIPT ERROR":
        logger.error(
            "[DOWNLOADS-WORKER] auto-snatch script failed for issueid=%s: %s"
            % (item.get("issueid"), snstat.get("error"))
        )
        _record_monitor_trouble(
            ManualReview(
                release_key=rkey,
                reason="torrent_autosnatch_script_error",
                payload=payload,
                issue_id=item.get("issueid"),
                provider=item.get("provider"),
                downloader_type=_monitored_downloader_type(item, rkey),
                nzb_name=item.get("nzbname"),
                download_hash=item.get("hash"),
                comic_id=item.get("comicid"),
            ),
            rkey,
        )
        return None

    if status == "COPY FAILED":
        _record_monitor_trouble(
            ManualReview(
                release_key=rkey,
                reason="torrent_copy_failed",
                payload=payload,
                issue_id=item.get("issueid"),
                provider=item.get("provider"),
                downloader_type=_monitored_downloader_type(item, rkey),
                nzb_name=item.get("nzbname"),
                download_hash=item.get("hash"),
                comic_id=item.get("comicid"),
            ),
            rkey,
        )
        return None

    if status == "MONITOR ERROR":
        if not snstat.get("client_unreachable"):
            logger.warn(
                "[DOWNLOADS-WORKER] torrent monitor error for issueid=%s is not a client outage: %s"
                % (item.get("issueid"), snstat.get("error"))
            )
            return None
        try:
            attempt = int(item.get("_monitor_error_attempt", 0)) + 1
        except (TypeError, ValueError):
            attempt = 1
        item["_monitor_error_attempt"] = attempt
        started = item.get("_monitor_error_started")
        if started is None:
            started = time.monotonic()
            item["_monitor_error_started"] = started
        try:
            elapsed = time.monotonic() - float(started)
        except (TypeError, ValueError):
            elapsed = 0
            item["_monitor_error_started"] = time.monotonic()
        if elapsed >= MONITOR_OUTAGE_BUDGET_SECONDS:
            logger.error(
                "[DOWNLOADS-WORKER] torrent client unreachable for issueid=%s for %.0fs; sending to Manual Review."
                % (item.get("issueid"), elapsed)
            )
            _record_monitor_trouble(
                ManualReview(
                    release_key=rkey,
                    reason="torrent_monitor_unreachable",
                    payload=payload,
                    issue_id=item.get("issueid"),
                    provider=item.get("provider"),
                    downloader_type=_monitored_downloader_type(item, rkey),
                    nzb_name=item.get("nzbname"),
                    download_hash=item.get("hash"),
                    comic_id=item.get("comicid"),
                ),
                rkey,
            )
            return None
        delay = _monitor_outage_delay(attempt)
        logger.warn(
            "[DOWNLOADS-WORKER] torrent client unreachable for issueid=%s; retry %s in %ss (%.0fs of %ss budget)."
            % (item.get("issueid"), attempt, delay, elapsed, MONITOR_OUTAGE_BUDGET_SECONDS)
        )
        return delay

    if status == "NOT FOUND":
        logger.error(
            "[DOWNLOADS-WORKER] torrent hash not found in client for issueid=%s; marking failed." % item.get("issueid")
        )
        try:
            record(
                Failure(
                    release_key=rkey,
                    reason="torrent_hash_not_in_client",
                    payload=payload,
                    issue_id=item.get("issueid"),
                    provider=item.get("provider"),
                    downloader_type=_monitored_downloader_type(item, rkey),
                    nzb_name=item.get("nzbname"),
                    download_hash=item.get("hash"),
                    comic_id=item.get("comicid"),
                )
            )
        except Exception as e:
            logger.error(
                "[DOWNLOADS-WORKER] Unable to record failure for %s: %s" % (rkey, type(e).__name__),
            )
        return

    if status not in {"MONITOR FAIL", "MONITOR COMPLETE"}:
        logger.warn("[DOWNLOADS-WORKER] Unhandled torrent monitor status=%s; retaining journal state." % status)
        return

    copied_path = snstat.get("copied_filepath")
    payload.update({"nzb_name": os.path.basename(copied_path or ""), "nzb_folder": copied_path})
    try:
        downloader_type = _monitored_downloader_type(item, rkey)
        won = journal.record_transition(
            rkey,
            journal.DOWNLOADED,
            payload=payload,
            issueid=item.get("issueid"),
            provider=item.get("provider"),
            downloader_type=downloader_type,
            nzbname=item.get("nzbname"),
            hash=item.get("hash"),
        )
    except Exception as e:
        try:
            record(
                ManualReview(
                    release_key=rkey,
                    reason="torrent_artifact_state_persistence_error:%s" % type(e).__name__,
                    payload=payload,
                    issue_id=item.get("issueid"),
                    provider=item.get("provider"),
                    download_hash=item.get("hash"),
                )
            )
            logger.error("[DOWNLOADS-WORKER] Copied torrent artifact quarantined; PP not started.")
        except Exception as quarantine_error:
            logger.error(
                "[DOWNLOADS-WORKER] Unable to quarantine %s after %s; PP not started: %s"
                % (rkey, type(e).__name__, type(quarantine_error).__name__),
            )
        return
    if not won:
        return
    runtime.current().pp_queue.put(
        {
            "nzb_name": payload["nzb_name"],
            "nzb_folder": copied_path,
            "failed": False,
            "issueid": item.get("issueid"),
            "comicid": item.get("comicid"),
            "apicall": True,
            "ddl": False,
            "download_info": None,
            "journal_release_key": rkey,
        }
    )


def nzb_monitor(queue):
    from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController

    # A download that is still watched is in the journal, and is queued again at the next start.
    while not runtime.current().stopping.is_set():
        if runtime.current().return_nzb_queue.qsize() >= 1:
            try:
                if runtime.current().use_sabnzbd is True:
                    sab_params = {
                        "apikey": runtime.current().config.SAB_APIKEY,
                        "mode": "queue",
                        "start": 0,
                        "limit": 5,
                        "search": None,
                        "output": "json",
                    }
                    s = sabnzbd.SABnzbd(params=sab_params)
                    sabresponse = s.sender(chkstatus=True)
                    if sabresponse["status"] is False:
                        # Watched again from the start: SABnzbd's queue is asked before its
                        # history, where a job that still downloads is not listed.
                        for _ in range(runtime.current().return_nzb_queue.qsize()):
                            waiting = runtime.current().return_nzb_queue.get(True)
                            not_before = waiting.get("_not_before") if isinstance(waiting, dict) else None
                            if not_before and time.time() < not_before:
                                runtime.current().return_nzb_queue.put(waiting)
                            else:
                                queue.put(waiting)
            except Exception as e:
                logger.error("[DOWNLOADS-NZB] SAB pause probe failed; retrying later\n%s" % redacted_traceback(e))
                pacing.stopped_within(_maintenance_retry_delay({"clientmode": "sabnzbd"}))
        if queue.qsize() >= 1:
            item = queue.get(True)
            if item == "exit":
                logger.info("Cleaning up workers for shutdown")
                break
            logger.fdebug("Now monitoring NZB client id=%s" % (item.get("nzo_id") or item.get("NZBID")))
            route = item.get("clientmode")
            try:
                controller = MaintenanceController()
                with controller.lease(
                    "nzb-monitor",
                    "download-monitor",
                    entity_type="release",
                    entity_id=item.get("journal_release_key") or item.get("nzo_id") or item.get("NZBID"),
                ) as lease:
                    controller.assert_lease_current(lease)
                    if _stopped_or_replaced(item):
                        continue
                    if route == "sabnzbd" or (not route and runtime.current().use_sabnzbd is True):
                        nz = sabnzbd.SABnzbd(item)
                        nzstat = nz.processor()
                        if nzstat["status"] == sabnzbd.STOPPING:
                            continue
                    elif route == "nzbget" or (not route and runtime.current().use_nzbget is True):
                        nz = nzbget.NZBGet(timeout=nzbget.STATUS_TIMEOUT)
                        nzstat = nz.processor(item)
                    else:
                        logger.warn("There is no matching NZB completed-download handler for route=%s." % route)
                        continue
                    cdh_monitor(queue, item, nzstat, lease=lease)
            except MaintenanceBlocked:
                queue.put(item)
                pacing.stopped_within(_maintenance_retry_delay(item))
            except Exception as e:
                item_id = _monitor_item_id(item)
                logger.error(
                    "[DOWNLOADS-NZB] NZB monitor rejected item%s; continuing with the next command\n%s"
                    % ((" id=%s" % item_id) if item_id else "", redacted_traceback(e))
                )
                if _is_transient_monitor_error(e):
                    queue.put(item)
                    pacing.stopped_within(_maintenance_retry_delay(item))
                else:
                    _record_poison_monitor_item("nzb", item, e)
        else:
            pacing.stopped_within(5)


def cdh_monitor(queue, item, nzstat, lease=None):
    if lease is not None:
        return _cdh_monitor_owned(queue, item, nzstat)

    from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController

    controller = MaintenanceController()
    try:
        with controller.lease(
            "nzb-monitor",
            "download-monitor",
            entity_type="release",
            entity_id=item.get("journal_release_key") or item.get("nzo_id") or item.get("NZBID"),
        ) as owned_lease:
            controller.assert_lease_current(owned_lease)
            return _cdh_monitor_owned(queue, item, nzstat)
    except MaintenanceBlocked:
        queue.put(item)
        return


def _cdh_job_identity(item, nzstat):
    """Issue/provider/nzb identity shared by CDH terminalize and ManualReview."""
    di = {}
    if isinstance(nzstat, dict):
        di = nzstat.get("download_info") or {}
    if not isinstance(di, dict) or not di:
        fallback = item.get("download_info") or {}
        di = fallback if isinstance(fallback, dict) else {}
    issueid = (nzstat or {}).get("issueid") or item.get("issueid") or di.get("issueid")
    provider = item.get("provider") or di.get("provider")
    nzbname = (nzstat or {}).get("name") or item.get("nzbname") or di.get("nzbname")
    download_hash = item.get("hash") or di.get("hash")
    return {
        "di": di,
        "issueid": issueid,
        "provider": provider,
        "nzbname": nzbname,
        "hash": download_hash,
        "comicid": (nzstat or {}).get("comicid") or item.get("comicid") or di.get("comicid"),
    }


def _cdh_resolve_release_key(item, nzstat):
    """Prefer a propagated journal key; else derive the same way 1047 / Process do."""
    from comicarr.app.downloads import failed as failed_mod

    ident = _cdh_job_identity(item, nzstat)
    return failed_mod.resolve_failed_release_key(
        journal_release_key=item.get("journal_release_key"),
        issueid=ident["issueid"],
        provider=ident["provider"],
        nzbname=ident["nzbname"],
        hash=ident["hash"],
        discriminant=ident["di"] or None,
    )


def _cdh_record_entry(entry):
    """Record a terminal CDH outcome; never raise back into the monitor loop."""
    try:
        record(entry)
    except Exception as e:
        logger.error(
            "[DOWNLOADS-CDH] Unable to record %s for %s: %s"
            % (type(entry).__name__, entry.release_key, type(e).__name__)
        )


def _cdh_terminalize_no_auto_handling(item, nzstat, known_nzb_id):
    """Drain OPEN_STAGES when SAB failed and FAILED_DOWNLOAD_HANDLING is off.

    Shared with PR 1047's ``failed_no_auto_handling`` status: both go through
    ``failed.terminalize_failed_download`` so merge order 1030 → 1047 → 1025
    keeps a single journal transition.
    """
    from comicarr.app.downloads import next_release

    ident = _cdh_job_identity(item, nzstat)
    rkey = _cdh_resolve_release_key(item, nzstat)
    if rkey is None:
        logger.fdebug(
            "[DOWNLOADS-CDH] journal terminalize skipped — release_key not resolvable "
            "(nzo_id=%s issueid=%s provider=%s)" % (known_nzb_id, ident["issueid"], ident["provider"])
        )
        return False
    try:
        return next_release.close_failed_download(
            rkey,
            client_gave_up=nzstat.get("client_gave_up", False),
            issueid=ident["issueid"],
            provider=ident["provider"],
            nzbname=ident["nzbname"],
            hash=ident["hash"],
            payload={
                "issueid": ident["issueid"],
                "comicid": ident["comicid"],
                "provider": ident["provider"],
                "nzbname": ident["nzbname"],
                "failed": True,
                "nzo_id": known_nzb_id,
            },
        )
    except Exception as e:
        logger.error("[DOWNLOADS-CDH] Unable to terminalize %s: %s" % (rkey, type(e).__name__))
        return False


def _grabbed_release(item):
    """The indexer and release id that the download history has for this item's journal row, or {}."""
    from sqlalchemy import select

    from comicarr.app.downloads import journal

    # The row's own provider is cleared when post-processing claims it; the payload keeps it.
    row = journal.read_one(item.get("journal_release_key")) or {}
    payload = journal.load_payload(row.get("payload_json")) or {}
    provider = journal.normalize_provider(payload.get("provider"))
    grabs = [
        grab
        for grab in db.select_all(select(nzblog).where(nzblog.c.IssueID == str(payload.get("issueid"))))
        if provider and journal.normalize_provider(grab["PROVIDER"]) == provider
    ]
    # Two history rows for one indexer cannot be told apart, so neither is used.
    if len(grabs) != 1 or not grabs[0]["ID"]:
        return {}
    return {"provider": grabs[0]["PROVIDER"], "id": grabs[0]["ID"]}


def run_failed_processor(item):
    """Hand a failed download to ``FailedProcessor`` and return its message, or None."""
    import queue

    from comicarr.app.downloads import failed as failed_mod

    info = item["download_info"]
    from_history = "id" not in info
    if from_history:
        # The SABnzbd sweep, startup recovery and "Retry post-processing" queue a
        # journal row, which has no indexer id; the download history has it. Without
        # exactly one history row for that indexer, the lookup below fails as before
        # and the download goes to review.
        info = _grabbed_release(item)
    messages = queue.Queue()
    failed_mod.FailedProcessor(
        nzb_name=item["nzb_name"],
        nzb_folder=item["nzb_folder"],
        queue=messages,
        prov=info["provider"],
        id=info["id"],
        issueid=item.get("issueid"),
        comicid=item.get("comicid"),
        journal_release_key=item.get("journal_release_key"),
        fail_cause=item.get("fail_cause"),
    ).Process()
    message = None if messages.empty() else messages.get_nowait()
    if from_history and postprocessing._mode(message) != "retry":
        from comicarr.app.downloads import journal

        # FailedProcessor can stop without a result, for example when the issue is
        # gone. Nothing follows the download on these routes, so it goes to review
        # now, as before, instead of after the re-drives run out. A retry is only
        # asked for once the failure is recorded, and is always passed on.
        if not journal.is_terminal(journal.read_one(item["journal_release_key"])["stage"]):
            raise LookupError("failed download handling stopped for %s" % item["journal_release_key"])
    return message


def terminalize_unhandled_failed_download(item):
    """Close the journal for a failed download that failed handling leaves alone.

    Prefer the claim key; fall back under the release-key rules from
    ``download_info`` and the issue identity. Returns the fail reason written,
    or None when no release key resolves.
    """
    from comicarr.app.downloads import failed as failed_mod
    from comicarr.app.downloads import next_release

    info = item.get("download_info") if isinstance(item.get("download_info"), dict) else {}
    issueid = item.get("issueid") or info.get("issueid")
    provider = info.get("provider")
    nzbname = item.get("nzb_name") or info.get("nzbname")
    download_hash = info.get("hash")
    rkey = failed_mod.resolve_failed_release_key(
        journal_release_key=item.get("journal_release_key"),
        issueid=issueid,
        provider=provider,
        nzbname=nzbname,
        hash=download_hash,
        discriminant=info or None,
    )
    if rkey is None:
        logger.fdebug(
            "[DOWNLOADS-PP] journal terminalize skipped, release_key not resolvable "
            "(issueid=%s provider=%s)" % (issueid, provider)
        )
        return None
    return next_release.close_failed_download(
        rkey,
        issueid=issueid,
        provider=provider,
        nzbname=nzbname,
        hash=download_hash,
        payload={
            "issueid": issueid,
            "comicid": item.get("comicid") or info.get("comicid"),
            "provider": provider,
            "nzbname": nzbname,
            "failed": True,
        },
    )


def _cdh_prepare_failed_job(item, nzstat):
    """Fill name/location/download_info so the success+failed PP path can retry."""
    ident = _cdh_job_identity(item, nzstat)
    di = dict(ident["di"])
    if not di.get("provider") and ident["provider"]:
        di["provider"] = ident["provider"]
    if not di.get("nzbname") and ident["nzbname"]:
        di["nzbname"] = ident["nzbname"]
    if not di.get("id"):
        di["id"] = item.get("nzo_id") or item.get("NZBID")
    nzstat.setdefault("name", ident["nzbname"] or "")
    nzstat.setdefault("location", "")
    nzstat.setdefault("issueid", ident["issueid"])
    nzstat.setdefault("comicid", ident["comicid"])
    nzstat.setdefault("apicall", True)
    nzstat.setdefault("ddl", False)
    nzstat["download_info"] = di
    nzstat["failed"] = True
    nzstat["status"] = True


def _cdh_manual_review_kwargs(item, nzstat, known_nzb_id, status):
    ident = _cdh_job_identity(item, nzstat)
    rkey = _cdh_resolve_release_key(item, nzstat)
    if not rkey:
        return None
    return {
        "release_key": rkey,
        "payload": {
            "issueid": ident["issueid"],
            "comicid": ident["comicid"],
            "nzo_id": known_nzb_id,
            "nzstat_status": status,
            "nzb_folder": nzstat.get("expected_folder") if isinstance(nzstat, dict) else None,
        },
        "issue_id": ident["issueid"],
        "provider": ident["provider"],
        "downloader_type": item.get("clientmode") or "nzb",
        "nzb_name": ident["nzbname"],
        "comic_id": ident["comicid"],
    }


def _cdh_row_already_advanced(item, nzstat):
    """True when this job's journal row is already downloaded or further along, or has another job by now.

    The completed-download sweep and startup recovery can claim a finished job
    (and remove its SAB history, or post-processing can move its file) while the
    live monitor still holds it. The monitor's later "nzb removed" or "file not
    found" then describes work that already happened, not a missing download.
    """
    from comicarr.app.downloads import journal, next_release

    rkey = _cdh_resolve_release_key(item, nzstat)
    if not rkey:
        return False
    try:
        if next_release.is_about_an_earlier_download(rkey, item):
            return True
        row = journal.read_one(rkey)
    except Exception as e:
        logger.warn("[DOWNLOADS-CDH] could not read journal for %s: %s" % (rkey, type(e).__name__))
        return False
    if not row:
        return False
    return (journal.stage_rank(row.get("stage")) or 0) >= journal.stage_rank(journal.DOWNLOADED)


def _cdh_record_terminal_outcome(item, nzstat):
    """Route non-success SAB/NZBGet statuses to attention, failure, or requeue.

    File-not-found and ``nzb removed`` are ManualReview. ``failed_no_auto_handling``
    (PR 1047) and ``failed_in_sab`` with handling off terminalize through
    ``failed.terminalize_failed_download``. ``failed_in_sab`` with handling on
    falls through so FailedProcessor / FAILED_AUTO can retry. Unhandled
    staging statuses requeue onto return_nzb_queue without sleeping under
    the maintenance lease. Returns True when the status was consumed.
    """
    status = nzstat.get("status") if isinstance(nzstat, dict) else None
    known_nzb_id = item.get("nzo_id") or item.get("NZBID")
    if status in ("file not found", "nzb removed") and _cdh_row_already_advanced(item, nzstat):
        logger.info(
            "[DOWNLOADS-CDH] %s: %s, but the journal row is already downloaded or later; "
            "another path claimed it, so no Manual Review." % (known_nzb_id, status)
        )
        return True
    if status == "file not found":
        logger.warn("Unable to complete post-processing call due to not finding file. [%s]" % item)
        fields = _cdh_manual_review_kwargs(item, nzstat, known_nzb_id, status)
        if fields:
            _cdh_record_entry(ManualReview(reason="sab_completed_file_not_found", **fields))
        return True
    if status == "nzb removed":
        logger.warn("NZB seems to have been removed from queue: %s" % known_nzb_id)
        fields = _cdh_manual_review_kwargs(item, nzstat, known_nzb_id, status)
        if fields:
            _cdh_record_entry(ManualReview(reason="sab_job_missing_from_client", **fields))
        return True
    if status in ("failed_no_auto_handling", "failed_in_sab"):
        handling_on = bool(getattr(runtime.current().config, "FAILED_DOWNLOAD_HANDLING", False))
        if status == "failed_in_sab" and handling_on:
            logger.warn("Failure returned from SAB for %s; failed-download handling is on — retrying." % known_nzb_id)
            _cdh_prepare_failed_job(item, nzstat)
            return False
        logger.warn(
            "SAB reported failure for %s and failed-download handling is off; terminalizing journal." % known_nzb_id
        )
        _cdh_terminalize_no_auto_handling(item, nzstat, known_nzb_id)
        return True
    if "unhandled status" in str(status).lower():
        delay = _maintenance_retry_delay(item) if isinstance(item, dict) else 5
        logger.warn("NZB %s has unhandled status %s; requeueing with %ss backoff." % (known_nzb_id, status, delay))
        if isinstance(item, dict):
            item["_not_before"] = time.time() + delay
        runtime.current().return_nzb_queue.put(item)
        return True
    return False


def _bring_forward_unlisted(queue, unfinished):
    """Move work that NZBGet did not list as unfinished to the front of ``queue``.

    Returns whether there is any. A job that was in neither the queue nor the
    history last time keeps its place, so jobs deleted in NZBGet do not add
    requests. This only changes the order: the monitor still asks NZBGet about
    each job before it acts on it.
    """

    def keeps_its_place(work):
        return isinstance(work, dict) and (str(work.get("NZBID")) in unfinished or work.get("_not_found"))

    with queue.mutex:
        waiting = list(queue.queue)
        first = [work for work in waiting if not keeps_its_place(work)]
        queue.queue.clear()
        queue.queue.extend(first + [work for work in waiting if keeps_its_place(work)])
    return bool(first)


def _cdh_monitor_owned(queue, item, nzstat):

    known_nzb_id = item.get("nzo_id") or item.get("NZBID")
    if _cdh_record_terminal_outcome(item, nzstat):
        return
    if nzstat["status"] == "queue_paused":
        if runtime.current().use_sabnzbd is True:
            runtime.current().return_nzb_queue.put(item)
    elif nzstat["status"] == nzbget.STILL_DOWNLOADING:
        # Back of the line. The answer lists every unfinished job, so go on
        # without a wait when it shows that another one may have finished.
        item.pop("_not_found", None)
        if not _bring_forward_unlisted(queue, nzstat.get("unfinished", ())):
            pacing.stopped_within(10)
        runtime.current().nzb_queue.put(item)
    elif nzstat["status"] is False:
        logger.info("Download %s failed. Requeue NZB to check later..." % known_nzb_id)
        item["_not_found"] = not nzstat.get("unreachable")
        pacing.stopped_within(5)
        if item not in queue.queue:
            runtime.current().nzb_queue.put(item)
    elif nzstat["status"] is True:
        if nzstat["failed"] is False:
            resolved = resolve_completed_download_file(nzstat["location"], nzstat.get("name"))
            if resolved is None:
                logger.warn("Unable to locate completed download file under %s" % nzstat.get("location"))
                nzstat["failed"] = True
            else:
                filecondition = check_file_condition(resolved)
                if not filecondition["status"]:
                    logger.warn(
                        "%s was refused: %s" % (os.path.basename(resolved), filecondition.get("quality") or "damaged")
                    )
                    nzstat["failed"] = True
        if nzstat["failed"] is False:
            logger.info("File successfully downloaded - now initiating completed downloading handling.")
        else:
            logger.info("File failed - now initiating completed failed downloading handling.")
        di = nzstat.get("download_info") or {}
        cdh_journal_release_key = None
        try:
            from comicarr.app.downloads import journal

            journal_payload = {
                "issueid": nzstat.get("issueid"),
                "comicid": nzstat.get("comicid"),
                "provider": di.get("provider"),
                "hash": di.get("hash"),
                "nzb_name": nzstat["name"],
                "nzb_folder": nzstat["location"],
                "apicall": nzstat.get("apicall"),
                "failed": nzstat.get("failed"),
                "ddl": False,
                "download_info": nzstat.get("download_info"),
            }
            if nzstat.get("fail_cause"):
                journal_payload["fail_cause"] = nzstat["fail_cause"]
            rkey = item.get("journal_release_key") or journal.release_key(
                nzstat.get("issueid"),
                di.get("provider"),
                nzbname=di.get("nzbname") or nzstat.get("name"),
                hash=di.get("hash"),
                discriminant=di.get("nzbname") or di.get("provider") or journal_payload,
            )
            existing = journal.read_one(rkey)
            downloader_type = (existing or {}).get("downloader_type") or item.get("clientmode") or "nzb"
            won = journal.record_transition(
                rkey,
                journal.DOWNLOADED,
                payload=journal_payload,
                issueid=nzstat.get("issueid"),
                provider=di.get("provider"),
                downloader_type=downloader_type,
                # The client's name for a finished job can be that of its file.
                nzbname=di.get("nzbname") or (existing or {}).get("nzbname") or nzstat.get("name"),
                hash=di.get("hash"),
            )
            cdh_journal_release_key = rkey
            logger.fdebug("[DOWNLOADS-CDH] Journaled downloaded for %s" % rkey)
        except Exception as e:
            if item.get("journal_release_key"):
                try:
                    record(
                        ManualReview(
                            release_key=item["journal_release_key"],
                            reason="nzb_artifact_state_persistence_error:%s" % type(e).__name__,
                            payload=journal_payload,
                            issue_id=nzstat.get("issueid"),
                            provider=di.get("provider"),
                        )
                    )
                except Exception:
                    pass
                logger.error("[DOWNLOADS-CDH] Artifact state was not durable; PP not started.")
                return
            logger.error("[DOWNLOADS-CDH] Legacy unjournaled downloaded transition failed: %s" % type(e).__name__)

        if item.get("journal_release_key") and not won:
            return

        try:
            pp_item = {
                "nzb_name": nzstat["name"],
                "nzb_folder": nzstat["location"],
                "failed": nzstat["failed"],
                "issueid": nzstat["issueid"],
                "comicid": nzstat["comicid"],
                "apicall": nzstat["apicall"],
                "ddl": False,
                "download_info": nzstat["download_info"],
                "journal_release_key": cdh_journal_release_key,
            }
            if nzstat["failed"] and nzstat.get("fail_cause"):
                pp_item["fail_cause"] = nzstat["fail_cause"]
            runtime.current().pp_queue.put(pp_item)
        except Exception as e:
            logger.error("process error: %s" % e)
    return


def lookupthebitches(
    filelist,
    folder,
    nzbname,
    nzbid,
    prov,
    hash,
    pulldate,
    journal_release_key=None,
    journal_managed=False,
):
    from sqlalchemy import select

    from comicarr.app.downloads import snatch_record
    from comicarr.app.series.service import listLibrary

    watchlist = listLibrary()
    matchlist = []
    dt = datetime.datetime.strptime(pulldate, "%Y-%m-%d")
    weeknumber = dt.strftime("%U")
    year = dt.strftime("%Y")
    for f in filelist:
        file = re.sub(folder, "", f).strip()
        pp = comicarr.app.library.filechecker.FileChecker(justparse=True, file=file)
        parsedinfo = pp.listFiles()
        if parsedinfo["parse_status"] == "success":
            dyncheck = re.sub(r"[\|\s]", "", parsedinfo["dynamic_name"].lower()).strip()
            check = db.select_one(
                select(weekly).where(
                    weekly.c.DynamicName == dyncheck,
                    weekly.c.weeknumber == weeknumber,
                    weekly.c.year == year,
                    weekly.c.STATUS != "Downloaded",
                )
            )
            if check is not None:
                matchlist.append(
                    {
                        "comicname": check["COMIC"],
                        "comicid": check["ComicID"],
                        "issueid": check["IssueID"],
                    }
                )

    if len(matchlist) > 0:
        for x in matchlist:
            if all([x["comicid"] not in watchlist, runtime.current().config.PACK_0DAY_WATCHLIST_ONLY is False]):
                oneoff = True
                mode = "pullwant"
            elif all([x["comicid"] not in watchlist, runtime.current().config.PACK_0DAY_WATCHLIST_ONLY is True]):
                continue
            else:
                oneoff = False
                mode = "want"
            snatch_record.record_release_link(
                x["issueid"], nzbname, x["comicname"], provider=prov, nzb_id=nzbid, one_off=oneoff
            )
            snatch_record.record_snatch(
                x["comicid"],
                x["issueid"],
                mode=mode,
                provider=prov,
                hash=hash,
                journal_release_key=journal_release_key,
                journal_managed=journal_managed,
            )


magic_numbers = {
    "PDF": bytes([0x25, 0x50, 0x44, 0x46]),
    "ZIP": bytes([0x50, 0x4B, 0x03, 0x04]),
    "RAR": bytes([0x52, 0x61, 0x72, 0x21, 0x1A, 0x07]),
    "7Z": bytes([0x37, 0x7A, 0xBC, 0xAF, 0x27, 0x1C]),
}


_RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"


def check_file_condition(file_path):
    """Whether the archive at ``file_path`` can be read in full.

    ``untested`` is True when a RAR could not be read here, such as without a
    working tool. That says nothing about the file.
    """
    logger.fdebug(f"Checking file condition of {file_path}")
    max_number_length = max(len(m) for m in (_RAR5_MAGIC, *magic_numbers.values()))
    try:
        with open(file_path, "rb") as file:
            header = file.read(max_number_length)
    except Exception as e:
        logger.error(f"Could not open {file_path} to check for file type")
        return {"status": False, "type": "unknown", "quality": f"Failed to open file to check quality {e}."}

    if header.startswith(magic_numbers["ZIP"]):
        try:
            with zipfile.ZipFile(file_path, mode="r") as zf:
                test_result = zf.testzip()
                if test_result is not None:
                    return {"status": False, "type": "ZIP", "quality": f"CRC error in file {test_result}."}
        except Exception as e:
            return {"status": False, "type": "ZIP", "quality": f"Error processing zip compressed file: {e}."}
        return {"status": True, "type": "ZIP", "quality": "Good condition."}
    elif header.startswith(magic_numbers["RAR"]):
        try:
            blocks = []
            with rarfile.RarFile(file_path, mode="r", info_callback=blocks.append) as rarf:
                members = [member for member in rarf.infolist() if member.is_file()]
                if not members:
                    return {"status": False, "type": "RAR", "quality": "No readable files in the archive."}
                if header.startswith(_RAR5_MAGIC) and not any(
                    block.type == rarfile.RAR_BLOCK_ENDARC for block in blocks
                ):
                    # Older RAR versions may leave the end marker out, so it says nothing there.
                    return {"status": False, "type": "RAR", "quality": "The archive is cut off."}
                test_result = find_damage(rarf, file_path, members)
                if test_result is not None:
                    return {"status": False, "type": "RAR", "quality": f"CRC error in file {test_result}."}
        except Exception as e:
            condition = {"status": False, "type": "RAR", "quality": f"Error processing rar compressed file: {e}."}
            return {**condition, "untested": True} if isinstance(e, (rarfile.RarCannotExec, OSError)) else condition
        return {"status": True, "type": "RAR", "quality": "Good condition."}
    elif header.startswith(magic_numbers["7Z"]):
        return {"status": True, "type": "7Z", "quality": "File is using 7zip compression."}
    elif header.startswith(magic_numbers["PDF"]):
        return {"status": True, "type": "PDF", "quality": "PDF file.  No quality checks performed."}
    else:
        return {"status": False, "type": "unknown", "quality": "Unknown file type, unknown condition"}


# Least recently scanned files are forgotten past this many.
_MAX_REMEMBERED_FILES = 20_000


def _file_identity(file_path):
    """What changes when a file's bytes do, as far as its metadata can tell."""
    try:
        info = os.stat(file_path)
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def check_and_remember(file_path):
    """``check_file_condition``, remembering a pass for ``unchanged_since_it_passed``.

    A failure is not remembered: it can be a disk or mount that recovers, and
    is reported on every scan.
    """
    passed = runtime.current().passed_file_checks
    passed.pop(file_path, None)
    # Taken before the read, so a write during it makes the file count as changed.
    identity = _file_identity(file_path)
    condition = check_file_condition(file_path)
    if condition["status"] and identity is not None:
        passed[file_path] = identity
        if len(passed) > _MAX_REMEMBERED_FILES:
            passed.pop(next(iter(passed)), None)
    return condition


def unchanged_since_it_passed(file_path):
    """True when a folder scan can leave out the full read this time.

    Metadata does not show every damaged file, so what relies on this has to
    check the file again before importing it.
    """
    passed = runtime.current().passed_file_checks
    identity = passed.pop(file_path, None)
    if identity is None or identity != _file_identity(file_path):
        return False
    passed[file_path] = identity
    return True
