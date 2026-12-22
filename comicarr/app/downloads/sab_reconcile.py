#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Re-queue post-processing for SABnzbd jobs that finished but stayed snatched.

The in-memory NZB monitor is the live path. A restart, a category-filtered
history miss, or a journal row reconstructed without ``nzo_id`` leaves the
issue at Snatched even though SABnzbd history says Completed (#1129). This
module is the shared, idempotent way back onto the existing post-process
queue: startup recovery, the periodic sweep, and the In Flight retry all
call it. A second pass does not import twice — the journal claim inside
post-processing accepts the row once.
"""

import os

from comicarr.app.core import logger, runtime
from comicarr.app.downloads import handoff, journal

INTERVAL_MINUTES = 2
JOB_ID = "sab_completed_reconcile"

_RETRYABLE_STAGES = frozenset({journal.SNATCHED, journal.DOWNLOADED})


class RetryPostProcessError(ValueError):
    """The operator retry could not queue post-processing."""

    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


def _route(row, payload):
    """The row's handoff route, normalized the way handoff records it; "" when unset."""
    payload = payload or {}
    raw = str(payload.get("route") or payload.get("client") or (row or {}).get("downloader_type") or "").strip()
    return handoff.normalize_route(raw) if raw else ""


def row_targets_sab(row, payload=None):
    """True when this open row is a SABnzbd (or generic NZB-on-SAB) obligation."""
    route = _route(row, payload)
    if route == "sabnzbd":
        return True
    if route == "nzb":
        return bool(runtime.current().use_sabnzbd) and not bool(runtime.current().use_nzbget)
    if route == "" and bool(runtime.current().use_sabnzbd):
        return not (row or {}).get("hash")
    return False


def post_processing_enabled():
    """Whether a pp_queue worker exists to consume what this module queues."""
    return getattr(runtime.current().config, "POST_PROCESSING", False) is True


def sab_client_post_processing_enabled():
    """Post-processing is on and SABnzbd is the NZB client handing off completed jobs.

    The one definition of "SABnzbd completed-download handling is on", shared
    by the scheduler (``lifecycle.ensure_sab_completed_reconcile``) and the sweep.
    """
    config = runtime.current().config
    if config is None:
        return False
    return bool(
        post_processing_enabled()
        and getattr(config, "NZB_DOWNLOADER", None) == 0
        and getattr(config, "SAB_CLIENT_POST_PROCESSING", False)
    )


def _stalled_stop(row, payload=None):
    from comicarr.app.downloads import postprocessing

    return postprocessing.is_stalled_stop(row, payload)


def retry_postprocess_eligible(row, payload=None):
    """Whether Activity → In Flight should offer Retry post-processing.

    A post-processing run that stopped on a recoverable error (disk full,
    share offline) is retryable whatever client fetched it.
    """
    if not row or not post_processing_enabled():
        return False
    if _stalled_stop(row, payload):
        return True
    if row.get("stage") not in _RETRYABLE_STAGES:
        return False
    payload = payload or {}
    return row_targets_sab(row, payload)


def _sab_monitoring_enabled():
    return sab_client_post_processing_enabled() and bool(runtime.current().use_sabnzbd)


def _validated_item(row, payload, quarantine=False):
    """The PP queue item, or an unplaced result when the folder is not importable.

    With ``quarantine`` the rejection is also recorded as Manual Review, the
    same outcome startup recovery gives it, so the row does not sit at
    Snatched with nothing to explain it.
    """
    from comicarr.app.downloads import recovery
    from comicarr.app.downloads.pp_commands import PostProcessCommandError, configured_roots, validate_postprocess_item

    item = recovery.pp_item_from_row(row, payload)
    try:
        item = validate_postprocess_item(item, roots=configured_roots())
    except PostProcessCommandError as e:
        if quarantine:
            recovery.quarantine_invalid_completion(row, payload, e)
            logger.warn(
                "[SAB-RECONCILE] %s finished in SABnzbd but its folder is not importable: %s"
                % (row.get("release_key"), e)
            )
        return None, {"action": "unplaced", "error": str(e), "release_key": row.get("release_key")}
    return item, None


def _put_postprocess(row, item):
    runtime.current().pp_queue.put(item)
    logger.info("[SAB-RECONCILE] queued post-processing for %s (%s)." % (row.get("release_key"), item.get("nzb_name")))
    return {"action": "enqueued", "release_key": row.get("release_key")}


def queue_completed_postprocess(row):
    """Queue PP when this row's SABnzbd job is Completed, or the folder is already known.

    Safe to call repeatedly. A row that is already past ``downloaded`` is left
    alone. A snatched row advances to ``downloaded`` only when this call wins
    the journal transition, and only that winner enqueues — so two sweeps
    cannot both queue the same import.

    The SABnzbd probe is read-only. History is removed (when the settings ask
    for it) only after the row is durably ``downloaded``. A finished job that
    cannot be imported is recorded the way startup recovery records it.
    """
    from comicarr.app.downloads import recovery, recovery_classify

    if not row or not row.get("release_key"):
        return {"action": "missing"}
    current = journal.read_one(row.get("release_key"))
    if current is None:
        return {"action": "missing"}
    rkey = current.get("release_key")
    if journal.is_terminal(current.get("stage")):
        return {"action": "terminal", "release_key": rkey}
    stage = current.get("stage")
    if _stalled_stop(current):
        # The claim is kept after a stop; post-processing re-claims it within
        # its recovery bound when this queued attempt runs.
        payload = journal.load_payload(current.get("payload_json")) or {}
        item, rejected = _validated_item(current, payload)
        if rejected:
            return rejected
        return _put_postprocess(current, item)
    if stage not in _RETRYABLE_STAGES:
        return {"action": "busy", "release_key": rkey, "stage": stage}

    payload = journal.load_payload(current.get("payload_json")) or {}
    if not row_targets_sab(current, payload):
        return {"action": "not-sab", "release_key": rkey}
    if stage == journal.DOWNLOADED:
        item, rejected = _validated_item(current, payload)
        if rejected:
            return rejected
        return _put_postprocess(current, item)

    details = recovery_classify.classify_details(current, payload=payload, keep_history=True)
    verdict = details.get("verdict")
    raw_state = details.get("raw_state")
    if raw_state == "failed_no_auto_handling":
        recovery.terminalize_failed_completion(current, payload, details)
        recovery.release_sab_history(details.get("nzo_id") or payload.get("nzo_id"), True)
        logger.warn("[SAB-RECONCILE] %s failed in SABnzbd and failed-download handling is off." % rkey)
        return {"action": "failed", "release_key": rkey}
    if raw_state == "unplaced":
        recovery.quarantine_unplaced_completion(current, payload, details)
        logger.warn("[SAB-RECONCILE] %s finished in SABnzbd but its folder cannot be resolved." % rkey)
        return {"action": "unplaced", "release_key": rkey}
    if verdict != recovery_classify.COMPLETE:
        return {"action": raw_state or "not-complete", "release_key": rkey, "verdict": verdict}

    payload = recovery.merge_completion_evidence(payload, details)
    item, rejected = _validated_item(current, payload, quarantine=True)
    if rejected:
        return rejected
    # Advance before enqueue. A second sweep sees ``downloaded`` and does not
    # run this branch; post-processing then claims the row once.
    won = journal.record_transition(
        rkey,
        journal.DOWNLOADED,
        payload=payload,
        issueid=current.get("issueid"),
        provider=current.get("provider"),
        downloader_type=current.get("downloader_type"),
        nzbname=payload.get("nzb_name") or payload.get("nzbname") or current.get("nzbname"),
    )
    if not won:
        # Whoever moved the row on owns its post-processing: cdh_monitor and
        # startup recovery both queue when they advance a row to downloaded.
        latest_stage = (journal.read_one(rkey) or {}).get("stage")
        logger.fdebug("[SAB-RECONCILE] %s advanced elsewhere (stage=%s); not queueing again." % (rkey, latest_stage))
        return {"action": "not-won", "release_key": rkey, "stage": latest_stage}
    result = _put_postprocess(current, item)
    recovery.release_sab_history(details.get("nzo_id") or payload.get("nzo_id"), payload.get("failed"))
    return result


def reconcile_completed_sab_downloads():
    """Periodic sweep: Snatched SAB rows whose history is Completed.

    Downloaded rows are skipped. Startup recovery already re-queues those,
    and repeating it here would stack PP items for work the queue already has.
    """
    summary = {"checked": 0, "enqueued": 0, "skipped": 0}
    if not _sab_monitoring_enabled():
        return summary
    try:
        rows = journal.read_open()
    except Exception as e:
        logger.error("[SAB-RECONCILE] could not read open journal rows: %s" % type(e).__name__)
        return summary

    for row in rows:
        if row.get("stage") != journal.SNATCHED:
            continue
        payload = journal.load_payload(row.get("payload_json"))
        if not row_targets_sab(row, payload):
            continue
        summary["checked"] += 1
        try:
            result = queue_completed_postprocess(row)
        except Exception as e:
            logger.error(
                "[SAB-RECONCILE] %s failed; leaving it for the next pass: %s"
                % (row.get("release_key"), type(e).__name__)
            )
            summary["skipped"] += 1
            continue
        if result.get("action") == "enqueued":
            summary["enqueued"] += 1
        else:
            summary["skipped"] += 1
    if summary["checked"]:
        logger.info(
            "[SAB-RECONCILE] checked %d snatched SABnzbd row(s); queued %d for post-processing."
            % (summary["checked"], summary["enqueued"])
        )
    return summary


_RETRY_ERRORS = {
    "missing": (404, "In-flight download not found."),
    "terminal": (409, "This download is no longer in flight."),
    "busy": (409, "Post-processing is already running for this download."),
    "still": (409, "SABnzbd has not finished this download yet."),
    "unprobeable": (409, "No completed SABnzbd history entry matches this download."),
    "unreachable": (503, "SABnzbd could not be reached. Try again once it is up."),
    "unplaced": (409, "SABnzbd finished, but the completed file is not in a folder Comicarr can import."),
    "failed": (409, "SABnzbd reports this download failed, and failed-download handling is off."),
    "not-sab": (409, "Retry post-processing is available for SABnzbd downloads."),
    "not-won": (409, "This download changed while post-processing was being queued. Refresh and try again."),
    "not-complete": (409, "SABnzbd has not completed this download."),
    "absent": (409, "SABnzbd history no longer has this download."),
}


def retry_postprocess(release_key):
    """Operator retry from Activity → In Flight. Reuses the reconcile queue."""
    key = str(release_key or "").strip()
    if not key:
        raise RetryPostProcessError("release_key is required", status_code=400)
    row = journal.read_one(key)
    if row is None:
        raise RetryPostProcessError(_RETRY_ERRORS["missing"][1], status_code=404)
    if not post_processing_enabled():
        raise RetryPostProcessError("Post-processing is turned off in Settings.", status_code=409)
    result = queue_completed_postprocess(row)
    action = result.get("action")
    if action == "enqueued":
        return {"success": True, "release_key": key, "action": action}
    status_code, message = _RETRY_ERRORS.get(action, (409, "Could not retry post-processing."))
    if action == "unplaced" and result.get("error"):
        message = result["error"]
    raise RetryPostProcessError(message, status_code=status_code)


def locate_job_folder(nzb_name):
    """The folder a finished usenet job named ``nzb_name`` landed in, as Comicarr sees it.

    Rows recorded before Comicarr kept the client's path have only the job
    name. Clients put a job in a folder of that name under the completed
    directory Comicarr is told about, so look there. Returns None when no such
    folder exists.
    """
    if not nzb_name or os.sep in str(nzb_name):
        return None
    config = runtime.current().config
    for key in ("SAB_DIRECTORY", "NZBGET_DIRECTORY", "CHECK_FOLDER"):
        root = getattr(config, key, None)
        if not root or str(root) == "None":
            continue
        candidate = os.path.join(str(root), str(nzb_name))
        if os.path.isdir(candidate):
            return candidate
    return None
