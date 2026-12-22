#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Periodic second look at in-flight downloads that startup recovery left waiting.

Two kinds of row used to wait for the next restart:

* A post-processing run that stopped on a recoverable error (library disk
  full, share not mounted). The claim stays at ``post_processing``; this
  sweep re-drives it through :func:`postprocessing.recover`, which counts the
  attempt against ``MAX_RECOVERY_ATTEMPTS`` and sends the row to Manual Review
  once the bound is spent. Attempts back off: the row must have been quiet
  for ``BASE_BACKOFF_MINUTES * 2**attempts``.
* A row whose downloader (torrent client, NZBGet) could not be reached during
  the startup replay. Recovery flags it (``recovery_recheck``); this sweep
  probes it again with the replay's own rules, so a download that is still
  running goes back on its monitor queue and a finished one is imported.
"""

import datetime

from comicarr.app.core import logger, runtime
from comicarr.app.downloads import journal

INTERVAL_MINUTES = 10
JOB_ID = "inflight_recheck"
BASE_BACKOFF_MINUTES = 10
MAX_REDRIVES_PER_PASS = 3

_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def _quiet_for(row, now):
    try:
        updated = datetime.datetime.strptime(str(row.get("updated_date") or ""), _DATE_FORMAT)
    except ValueError:
        return None
    return now - updated


def _stopped_redrive_due(row, payload, now):
    from comicarr.app.downloads import postprocessing

    if not postprocessing.is_stalled_stop(row, payload):
        return False
    quiet = _quiet_for(row, now)
    if quiet is None:
        return True
    attempts = postprocessing.recovery_attempts(payload)
    return quiet >= datetime.timedelta(minutes=BASE_BACKOFF_MINUTES * (2**attempts))


def sweep(now=None):
    """Run one pass. Returns counts for logging and tests; never raises."""
    from comicarr.app.downloads import postprocessing, recovery

    summary = {"stopped": 0, "redriven": 0, "rechecked": 0}
    ctx = runtime.current()
    if getattr(ctx, "acquisition_workers_blocked", False):
        return summary
    if getattr(ctx.config, "POST_PROCESSING", False) is not True:
        return summary
    now = now or datetime.datetime.now()
    try:
        rows = journal.read_open()
    except Exception as e:
        logger.error("[INFLIGHT-SWEEP] could not read open journal rows: %s" % type(e).__name__)
        return summary

    for row in rows:
        rkey = row.get("release_key")
        payload = journal.load_payload(row.get("payload_json")) or {}
        try:
            if postprocessing.is_stalled_stop(row, payload):
                summary["stopped"] += 1
                if summary["redriven"] >= MAX_REDRIVES_PER_PASS or not _stopped_redrive_due(row, payload, now):
                    continue
                result = postprocessing.recover(rkey)
                if result.status == "busy":
                    # Another import holds the lock; the next pass tries again.
                    break
                summary["redriven"] += 1
                logger.info("[INFLIGHT-SWEEP] re-drove stopped post-processing for %s: %s" % (rkey, result.action))
            elif payload.get(recovery.RECHECK_FLAG):
                recovery.clear_recheck(rkey, row.get("stage"), payload)
                action = recovery.resolve_flagged_row(row)
                summary["rechecked"] += 1
                logger.info("[INFLIGHT-SWEEP] re-checked %s: %s" % (rkey, action))
        except Exception as e:
            logger.error("[INFLIGHT-SWEEP] %s failed; leaving it for the next pass: %s" % (rkey, type(e).__name__))
    return summary
