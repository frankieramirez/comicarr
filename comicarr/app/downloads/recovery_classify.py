#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Per-downloader startup classification for the durable pipeline.

Module boundary: this module is PURE-VERDICT — ``classify()`` returns a
verdict (STILL/COMPLETE/GONE/UNKNOWN) and NEVER mutates the journal.
``classify_details()`` is the same decision plus any completion evidence
(location/name/failed) the SAB/NZBGet probe already resolved.
journal.py owns transitions; recovery.py owns replay orchestration.
``apply_verdict()`` is a thin optional helper mapping a GONE verdict to an
Attention failure record; it is a deliberate no-op for
STILL/COMPLETE/UNKNOWN.

"Absent from the client" is AMBIGUOUS, never authoritatively gone. SAB/NZBGet
history is finite and operator/auto-pruned: a release that completed and was
post-processed while the app was down, then had its history row evicted, reads
as absent. Before classifying any "absent" as GONE we cross-check the
authoritative done-signals (a library row's Status shows placement / nzblog
row absent / journal stage already post_processing+).

One-off caveat: synthetic-HIGHCOUNT IssueID one-offs have a non-persisted
IssueID that diverges across restart, and nzblog() has a mid-flight
delete-then-reupsert window — so the nzblog-presence test is UNRELIABLE for
them. For those rows the journal release_key / stage is the AUTHORITATIVE
in-flight signal and nzblog-presence is ADVISORY only, so an in-flight one-off
is never misread as done / GONE.
"""

import requests
from sqlalchemy import or_, select

from comicarr.app.attention import Failure, record
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, ddl_info, issues, nzblog, storyarcs
from comicarr.app.downloads import journal
from comicarr.app.downloads.torrent import monitor as torrent_monitor

STILL = "still"
COMPLETE = "complete"
GONE = "gone"
UNKNOWN = "unknown"

VERDICTS = (STILL, COMPLETE, GONE, UNKNOWN)

FAIL_REASON_GONE = "download_gone"


def _journal_stage_done(row):
    """The journal itself can be an authoritative done-signal: if the row has
    already advanced to post_processing+ then the download obviously completed
    regardless of what the (now-evicted) client history says."""
    stage = (row or {}).get("stage")
    rank = journal.stage_rank(stage)
    pp_rank = journal.stage_rank(journal.POST_PROCESSING)
    return rank is not None and pp_rank is not None and rank >= pp_rank


def _library_status_done(issueid, story_arc=None):
    """Check completion across issue, annual, and story-arc library rows.

    Library rows use ``_PLACED_STATUSES``; 'Post-Processed' belongs to snatched
    history. This signal survives client-history eviction and is essential
    when synthetic-one-off detection suppresses the nzblog fallback, including
    annuals whose real IDs exceed the synthetic-ID floor.

    Check status only; filesystem placement belongs to has_library_placement.
    Missing rows or a lookup failure return False.
    """
    if issueid is None:
        return False
    recs = _library_rows(issueid, story_arc)
    if not recs:
        return False
    return any((rec["Status"] or "") in _PLACED_STATUSES for rec in recs)


def _nzblog_present(issueid, provider, story_arc=None):
    """True iff an nzblog row still exists for (IssueID, PROVIDER). nzblog is
    DELETED on PP success (postprocessor.py:5084/3949/4302), so its ABSENCE is
    a done-signal. Returns None when the test is not answerable.

    Story-arc scoping (correctness completion of fix #2): the reference
    postprocessor.py ~3201-3213 only does the ``"S" + IssueArcID`` nzblog
    lookup inside the story-arc branch (paired with a SARC/StoryArc
    constraint) — it NEVER widens a plain-issue lookup to the "S" form.
    Mirror that scoping here so a plain issue whose id numerically equals an
    unrelated story-arc's IssueArcID under the SAME PROVIDER cannot read the
    arc's "S"+id row as its own presence (a false-presence that would keep a
    completed plain issue open, or — via the anchor gate — mis-skip it).

    `story_arc` signal (threaded by the caller; default None ⇒ unknown):
      * True  -> this obligation IS a story arc: match plain OR "S"+id.
      * False -> plain issue: match the plain id ONLY (never "S"+id).
      * None  -> caller could not determine arc-ness. Minimally-safe fallback
        (documented): prefer the EXACT plain row; only fall back to the
        "S"+id form when NO plain row exists for (IssueID, PROVIDER). A real
        plain issue with its own nzblog row therefore never consults the arc
        row; the residual ambiguous case (plain row already PP-deleted) is
        the same one the prior unconditional-OR already accepted, so no
        existing story-arc match regresses.
    """
    if issueid is None:
        return None
    try:
        if story_arc is False:
            stmt = select(nzblog.c.IssueID).where(nzblog.c.IssueID == str(issueid))
            if provider:
                stmt = stmt.where(nzblog.c.PROVIDER == provider)
            return db.select_one(stmt) is not None

        if story_arc is True:
            stmt = select(nzblog.c.IssueID).where(
                or_(
                    nzblog.c.IssueID == str(issueid),
                    nzblog.c.IssueID == "S" + str(issueid),
                )
            )
            if provider:
                stmt = stmt.where(nzblog.c.PROVIDER == provider)
            return db.select_one(stmt) is not None

        plain_stmt = select(nzblog.c.IssueID).where(nzblog.c.IssueID == str(issueid))
        if provider:
            plain_stmt = plain_stmt.where(nzblog.c.PROVIDER == provider)
        if db.select_one(plain_stmt) is not None:
            return True
        s_stmt = select(nzblog.c.IssueID).where(nzblog.c.IssueID == "S" + str(issueid))
        if provider:
            s_stmt = s_stmt.where(nzblog.c.PROVIDER == provider)
        return db.select_one(s_stmt) is not None
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] nzblog lookup failed for %s: %s" % (issueid, e))
        return None


def waits_for_its_client(row):
    """True when a grab only looks done because its indexer has two spellings.

    The journal stores ``Name (newznab)`` and ``nzblog`` stores ``Name``, so
    ``_nzblog_present`` misses the row of a grab that is still on its way. Only
    asked when the client did not answer, and only for the client in use: with
    another one, nobody would ever answer.
    """
    ctx = runtime.current()
    usenet = "sabnzbd" if ctx.use_sabnzbd else "nzbget" if ctx.use_nzbget else None
    client = row.get("downloader_type")
    if not (row.get("issueid") and client and client in (usenet, torrent_monitor.configured_route())):
        return False
    names = [str(row["issueid"])]
    if _row_story_arc(row) is not False:
        names.append("S" + names[0])
    try:
        logged = db.select_all(select(nzblog.c.PROVIDER).where(nzblog.c.IssueID.in_(names)))
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] nzblog lookup failed for %s: %s" % (row["issueid"], e))
        return False
    provider = journal.normalize_provider(row.get("provider"))
    return bool(provider) and any(journal.normalize_provider(link["PROVIDER"]) == provider for link in logged)


_PLACED_STATUSES = ("Downloaded", "Post-Processed")


def _row_shows_placement(rec):
    if rec is None:
        return False
    if (rec["Status"] or "") in _PLACED_STATUSES:
        return True
    return bool(str(rec["Location"] or "").strip())


def _payload_story_arc(payload):
    """Tri-state arc signal from a journal payload: True (story arc), False
    (plain issue), or None when the payload carries no `mode`."""
    if isinstance(payload, dict) and "mode" in payload:
        return payload.get("mode") == "story_arc"
    return None


def _row_story_arc(row):
    """The tri-state arc signal for a journal row, read off its payload. A
    payload that will not parse yields None, which the arc-scoped lookups
    treat as "unknown" and answer by preferring the plain-issue reading."""
    try:
        return _payload_story_arc(journal.load_payload((row or {}).get("payload_json")))
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] payload parse for arc-signal failed (%s) — using prefer-plain fallback." % e)
        return None


def _library_rows(issueid, story_arc):
    """The library rows that can carry placement evidence for an obligation
    (arc scoping as documented on has_library_placement): storyarcs unless the
    obligation is known-plain, issues/annuals unless it is known-arc. Returns
    a list of (Status, Location) rows, or None when a lookup failed — callers
    must treat None as "no evidence available", never fabricate."""
    recs = []
    try:
        if story_arc is not False:
            rec = db.select_one(
                select(storyarcs.c.Status, storyarcs.c.Location).where(storyarcs.c.IssueArcID == str(issueid))
            )
            if rec is not None:
                recs.append(rec)
        if story_arc is not True:
            for table in (issues, annuals):
                rec = db.select_one(select(table.c.Status, table.c.Location).where(table.c.IssueID == str(issueid)))
                if rec is not None:
                    recs.append(rec)
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] library row lookup failed for %s: %s" % (issueid, e))
        return None
    return recs


def has_library_placement(row, payload=None):
    """True iff the LIBRARY itself shows the import happened for this
    obligation (#734). A done-signal (nzblog absent / snatched history) only
    proves the DOWNLOAD finished; successful placement additionally writes
    Location + Status='Downloaded' onto the issues/annuals row (postprocessor
    ~3214/4052/4458) or Status='Downloaded' onto the storyarcs row
    (snatch_record.foundsearch). Absent that evidence, "download complete" must not
    be conflated with "import complete".

    Arc scoping mirrors has_done_signal: payload["mode"]=="story_arc" means
    row.issueid is the IssueArcID and the storyarcs row is the authority.
    When mode is absent (e.g. a reconstructed anchor payload), check
    storyarcs first, then issues/annuals — evidence on any matching row
    counts. A lookup failure returns False (never fabricate placement)."""
    row = row or {}
    issueid = row.get("issueid")
    if issueid is None:
        return False
    if payload is None:
        payload = journal.load_payload(row.get("payload_json"))
    recs = _library_rows(issueid, _payload_story_arc(payload))
    if recs is None:
        return False
    return any(_row_shows_placement(rec) for rec in recs)


_REOPEN_SAFE_STATUSES = frozenset({"", "Snatched", "Wanted", "Failed"})


def has_neutral_library_row(issueid):
    """SQL test that is true for every row ``false_terminal_reopen_candidate``
    accepts, and for some it refuses. ``issueid`` is a column."""
    neutral = tuple(_REOPEN_SAFE_STATUSES)
    return or_(
        *(
            issueid.in_(select(key).where(or_(status.is_(None), status.in_(neutral))))
            for key, status in (
                (issues.c.IssueID, issues.c.Status),
                (annuals.c.IssueID, annuals.c.Status),
                (storyarcs.c.IssueArcID, storyarcs.c.Status),
            )
        )
    )


def false_terminal_reopen_candidate(row, payload=None):
    """#742: True iff a terminal ``post_processed`` journal row is safe to
    reopen for re-evaluation under the #736 placement contract. The pre-#736
    recovery could terminalize a row off a bare done-signal; such rows are
    structurally invisible to replay (read_open excludes terminals), so a
    startup backfill has to identify them from the library's own evidence.

    Reopenable ONLY when ALL hold:
      * the row is exactly at ``post_processed`` (never failed/manual_review/
        cancelled — those are other contracts);
      * the issueid is real (a synthetic-HIGHCOUNT one-off has no library row
        by design, so placement is unverifiable — leave terminal);
      * the library still tracks the obligation (a matching issues/annuals/
        storyarcs row exists — a removed series has nothing to recover into);
      * NO matching row shows placement evidence (same authority as
        has_library_placement); and
      * every matching row's status is placement-neutral (Snatched/Wanted/
        Failed/empty) — an operator-intent status stays untouched.

    Arc scoping mirrors has_library_placement. A lookup failure returns
    False — never reopen a terminal row on uncertainty."""
    row = row or {}
    if row.get("stage") != journal.POST_PROCESSED:
        return False
    issueid = row.get("issueid")
    if issueid is None or journal.is_synthetic_oneoff(issueid):
        return False
    if payload is None:
        payload = journal.load_payload(row.get("payload_json"))
    recs = _library_rows(issueid, _payload_story_arc(payload))
    if not recs:
        return False
    for rec in recs:
        if _row_shows_placement(rec):
            return False
        if (rec["Status"] or "") not in _REOPEN_SAFE_STATUSES:
            return False
    return True


def has_done_signal(row):
    """Cross-check the authoritative done-signals BEFORE any "absent" is
    allowed to become GONE.

    Returns True iff the release is authoritatively already complete:
      * journal stage is post_processing+, OR
      * a library row shows a placed status (see _library_status_done), OR
      * nzblog row absent (deleted on PP success).

    One-off rule: for a synthetic-HIGHCOUNT one-off the nzblog-presence test
    is UNRELIABLE (non-persisted IssueID diverges across restart; mid-flight
    delete-reupsert window). For those rows the journal release_key/stage is
    AUTHORITATIVE and nzblog-presence is ADVISORY only — so we do NOT treat
    nzblog-absence as a done-signal for one-offs (an in-flight one-off must
    not be misread as done/GONE). That rule makes _library_status_done the
    only done-signal such a row can have while its stage is still `snatched`,
    so that test must recognise both the status post-processing actually
    writes and the table it writes it to.
    """
    row = row or {}
    if _journal_stage_done(row):
        return True

    issueid = row.get("issueid")
    provider = row.get("provider")
    story_arc = _row_story_arc(row)

    if _library_status_done(issueid, story_arc):
        return True

    if journal.is_synthetic_oneoff(issueid):
        logger.fdebug(
            "[RECOVERY-CLASSIFY] one-off release_key=%s — nzblog-presence is "
            "ADVISORY only; journal stage is authoritative." % row.get("release_key")
        )
        return False

    present = _nzblog_present(issueid, provider, story_arc=story_arc)
    if present is False:
        return True
    return False


def _probe_torrent(row, payload=None):
    """Torrent: query torrentinfo() by hash. A hash NOT present in the client
    must now be an EXPLICIT NOT-FOUND ("absent") — see the service.py
    extension. A reachability failure is "unreachable". (payload accepted for
    a uniform probe signature; torrent identity is row['hash'], not payload.)"""
    h = row.get("hash")
    if not h:
        logger.warn("[RECOVERY-CLASSIFY] torrent row %s has no hash to probe." % row.get("release_key"))
        return "unreachable"
    try:
        from comicarr.app.search.service import torrentinfo

        snstat = torrentinfo(torrent_hash=h, monitor=False)
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] torrent client unreachable probing %s: %s" % (h, e))
        return "unreachable"

    if isinstance(snstat, dict) and snstat.get("snatch_status") == "NOT FOUND":
        return "absent"
    if not isinstance(snstat, dict):
        return "unreachable"

    status = snstat.get("snatch_status")
    if status == "IN PROGRESS":
        return "still"
    if status in ("MONITOR COMPLETE", "MONITOR STARTING"):
        return "complete"
    if status in ("MONITOR ERROR", "MONITOR FAIL"):
        return "unreachable"
    return "absent"


def _sab_client_id(payload, row):
    """The SABnzbd job id, when the journal actually stored one.

    ``download_info.id`` is the indexer id, not the client id, unless it
    carries SAB's ``SABnzbd_nzo_`` prefix.
    """
    payload = payload or {}
    di = payload.get("download_info") or {}
    row = row or {}
    for candidate in (payload.get("nzo_id"), di.get("nzo_id"), row.get("nzo_id")):
        if candidate not in (None, ""):
            return str(candidate)
    indexer_id = di.get("id")
    if indexer_id not in (None, "") and str(indexer_id).startswith("SABnzbd_nzo"):
        return str(indexer_id)
    return None


def _sab_history_or_queue(row, payload=None, keep_history=False):
    """SAB: still in active queue ⇒ still; in history success ⇒ complete;
    not found in either ⇒ absent. Queries the SAB queue first, then
    reuses sabnzbd.SABnzbd.historycheck() (history lookup by nzo_id) —
    the same path nzb_monitor/cdh use.

    A missing ``nzo_id`` is a property of the row, not a SAB outage. Match
    Completed history by release name before giving up (#1129). No id and no
    name is ``unprobeable``, the same distinction NZBGet already makes.

    ``keep_history`` keeps the SAB history entry (see
    ``SABnzbd.historycheck``) for callers that remove it only after they have
    durably recorded the result.
    """
    payload = payload if payload is not None else journal.load_payload(row.get("payload_json"))
    payload = payload or {}
    di = payload.get("download_info") or {}
    nzo_id = _sab_client_id(payload, row)
    names = None
    try:
        from comicarr.app.downloads import sabnzbd

        names = sabnzbd.release_names(payload, di, row)
        s = sabnzbd.SABnzbd({"queue": {"apikey": runtime.current().config.SAB_APIKEY}})
        if not nzo_id:
            if not names:
                logger.warn(
                    "[RECOVERY-CLASSIFY] SAB row %s has no nzo_id and no release name to probe."
                    % row.get("release_key")
                )
                return "unprobeable"
            slot = s.match_completed_history(
                {"nzbname": names[0], "download_info": di, "nzb_name": payload.get("nzb_name")}
            )
            if not slot or not slot.get("nzo_id"):
                logger.warn(
                    "[RECOVERY-CLASSIFY] SAB row %s has no nzo_id and no completed history match."
                    % row.get("release_key")
                )
                return "unprobeable"
            nzo_id = slot.get("nzo_id")
            logger.info(
                "[RECOVERY-CLASSIFY] SAB row %s matched completed history %s by release name."
                % (row.get("release_key"), nzo_id)
            )
        nzbinfo = {
            "nzo_id": nzo_id,
            "issueid": row.get("issueid"),
            "comicid": payload.get("comicid"),
            "nzbname": payload.get("nzbname") or payload.get("nzb_name") or (names[0] if names else None),
            "download_info": di,
            "queue": {
                "mode": "queue",
                "search": nzo_id,
                "output": "json",
                "apikey": runtime.current().config.SAB_APIKEY,
            },
        }
        # Bypass SAB's category filter: change_cat can move a live NZO out of
        # SAB_CATEGORY, which would hide it from both probes and yield GONE.
        if s.queuecheck(nzo_id, ignore_category=True):
            return "still"
        nzstat = s.historycheck(nzbinfo, ignore_category=True, keep_history=keep_history)
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] SAB unreachable probing %s: %s" % (nzo_id or row.get("release_key"), e))
        return "unreachable"
    if isinstance(nzstat, dict) and nzo_id and not nzstat.get("nzo_id"):
        nzstat = dict(nzstat)
        nzstat["nzo_id"] = nzo_id
    return nzstat


def _nzbget_history(row, payload=None):
    """NZBGet: still in the active queue ⇒ still; otherwise history lookup by
    NZBID through nzbget.NZBGet.historycheck().

    A missing NZBID is a permanent property of the row (nothing to ask the
    client), so it is ``unprobeable`` — not a transient ``unreachable``.
    Genuine historycheck failures stay ``unreachable`` (#832).
    """
    payload = payload if payload is not None else journal.load_payload(row.get("payload_json"))
    payload = payload or {}
    di = payload.get("download_info") or {}
    nzbid = payload.get("NZBID") or di.get("NZBID") or row.get("NZBID")
    if not nzbid:
        logger.warn("[RECOVERY-CLASSIFY] NZBGet row %s has no NZBID to probe." % row.get("release_key"))
        return "unprobeable"
    try:
        from comicarr.app.downloads import nzbget

        nzbinfo = {
            "NZBID": nzbid,
            "issueid": row.get("issueid"),
            "comicid": payload.get("comicid"),
            "download_info": di,
        }
        nz = nzbget.NZBGet()
        # A job still downloading is in the queue, not yet in history (#1263).
        if nz.queuecheck(nzbid):
            return "still"
        nzstat = nz.historycheck(nzbinfo)
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] NZBGet unreachable probing %s: %s" % (nzbid, e))
        return "unreachable"
    return nzstat


def _nzstat_to_raw(nzstat):
    """Map a SAB/NZBGet historycheck() return shape onto the raw probe
    vocabulary. (cdh_monitor's status mapping is the model here.)

    ``complete`` is reserved for an explicit success (status True).
    Unknown strings are unreachable, never complete.
    """
    if not isinstance(nzstat, dict):
        return "unreachable"
    status = nzstat.get("status")
    if status is True:
        return "complete"
    if status in ("queue_paused",):
        return "still"
    if status == "failed_no_auto_handling":
        return "failed_no_auto_handling"
    if status is False:
        return "absent"
    if status == "nzb removed":
        return "absent"
    if isinstance(status, str) and status.startswith("unhandled status of:"):
        return "still"
    if status == "file not found":
        return "unplaced"
    if status == "failed_in_sab":
        return "absent"
    return "unreachable"


_RAW_PROBE_STATES = frozenset(("still", "complete", "absent", "unreachable", "unprobeable"))


def _probe_evidence(raw):
    """Normalize a probe return to (raw_state, location, name, failed).

    Test probes may return a raw state string. Built-in SAB/NZBGet probes
    (and richer test probes) may return a historycheck dict; location/name/
    failed are kept so recovery can stamp nzb_folder instead of discarding
    the path historycheck already resolved.
    """
    if isinstance(raw, str):
        return raw, None, None, None, None
    if not isinstance(raw, dict):
        return "unreachable", None, None, None, None
    location = raw.get("location")
    name = raw.get("name")
    failed = raw.get("failed")
    nzo_id = raw.get("nzo_id")
    status = raw.get("status")
    if status in _RAW_PROBE_STATES:
        raw_state = status
    else:
        raw_state = _nzstat_to_raw(raw)
    return raw_state, location, name, failed, nzo_id


def _empty_details(verdict=UNKNOWN, raw_state=None):
    return {
        "verdict": verdict,
        "location": None,
        "name": None,
        "failed": None,
        "raw_state": raw_state,
    }


def _probe_nzb(row, payload=None, keep_history=False):
    if runtime.current().use_sabnzbd is True:
        return _sab_history_or_queue(row, payload=payload, keep_history=keep_history)
    if runtime.current().use_nzbget is True:
        return _nzbget_history(row, payload=payload)
    logger.warn("[RECOVERY-CLASSIFY] No NZB client enabled — cannot probe %s." % row.get("release_key"))
    return "unreachable"


def _ddl_link_alive(link):
    """Recheck a DDL source link. Alive ⇒ the download could still resume;
    dead ⇒ (combined with status=Downloading) the source is GONE. A network
    error rechecking the link is treated as 'unreachable' (do not bury a
    recoverable item on a transient outage)."""
    if not link:
        return None
    try:
        resp = requests.head(link, allow_redirects=True, timeout=15)
        code = resp.status_code
        if code == 405:
            resp = requests.get(link, stream=True, timeout=15, headers={"Range": "bytes=0-0"})
            code = resp.status_code
    except requests.RequestException as e:
        logger.warn("[RECOVERY-CLASSIFY] DDL link recheck network error (%s): %s" % (link, e))
        return None
    return code < 400


def _probe_ddl(row, payload=None):
    """DDL: ddl_info.status + source-link recheck.

    * status == 'Completed'              ⇒ complete
    * status == 'Failed'                 ⇒ absent (no done-signal ⇒ GONE)
    * status == 'Queued'                 ⇒ still (the queue survives a restart)
    * status == 'Downloading' + link OK  ⇒ still
    * status == 'Downloading' + dead link ⇒ absent (⇒ GONE)
    * ddl_info row missing               ⇒ absent
    * link recheck network error         ⇒ unreachable
    """
    payload = payload if payload is not None else journal.load_payload(row.get("payload_json"))
    payload = payload or {}
    di = payload.get("download_info") or {}
    ddl_id = payload.get("ddl_id") or payload.get("id") or di.get("id") or row.get("ddl_id")
    issueid = row.get("issueid")
    try:
        stmt = select(ddl_info)
        if ddl_id:
            stmt = stmt.where(ddl_info.c.ID == str(ddl_id))
        elif issueid is not None:
            stmt = stmt.where(ddl_info.c.issueid == str(issueid))
        else:
            return "absent"
        rec = db.select_one(stmt)
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] ddl_info lookup failed for %s: %s" % (row.get("release_key"), e))
        return "unreachable"

    if rec is None:
        return "absent"

    status = rec["status"]
    if status == "Completed":
        return "complete"
    if status == "Queued":
        return "still"
    if status == "Downloading":
        alive = _ddl_link_alive(rec["link"] or rec["mainlink"])
        if alive is None:
            return "unreachable"
        return "still" if alive else "absent"
    return "absent"


_DEFAULT_PROBES = {
    "torrent": _probe_torrent,
    "rtorrent": _probe_torrent,
    "deluge": _probe_torrent,
    "qbittorrent": _probe_torrent,
    "transmission": _probe_torrent,
    "utorrent": _probe_torrent,
    "nzb": _probe_nzb,
    "sab": _sab_history_or_queue,
    "sabnzbd": _sab_history_or_queue,
    "nzbget": _nzbget_history,
    "ddl": _probe_ddl,
    "DDL": _probe_ddl,
}

# Probes whose SAB history lookup can delete the entry it reads.
_HISTORY_CONSUMING_PROBES = frozenset({_probe_nzb, _sab_history_or_queue})


def _resolve_downloader(row, payload=None):
    payload = payload if payload is not None else journal.load_payload((row or {}).get("payload_json"))
    payload = payload or {}
    route = str(payload.get("route") or "").strip().lower()
    if route in _DEFAULT_PROBES:
        return route
    dt = (row or {}).get("downloader_type")
    if dt:
        return dt
    if payload.get("ddl") is True:
        return "ddl"
    di = payload.get("download_info") or {}
    prov = (di.get("provider") or "").lower()
    if prov == "ddl":
        return "ddl"
    if row.get("hash"):
        return "torrent"
    return "nzb"


def asks_download_client(row):
    """Whether classifying this row asks a torrent or usenet client."""
    return str(_resolve_downloader(row)).lower() != "ddl"


def classify_details(row, probes=None, payload=None, keep_history=False):
    """Classify one open journal row and return completion evidence.

    Returns ``{verdict, location, name, failed, raw_state}``. ``verdict`` is
    one of STILL/COMPLETE/GONE/UNKNOWN. ``location``/``name``/``failed`` come
    from a richer SAB/NZBGet probe result when present; they are None when
    the probe returned only a raw state string. ``raw_state`` is the
    normalized probe vocabulary (including ``unprobeable``) so callers can
    distinguish a missing client id from a transient outage. PURE: never
    mutates the journal.

    `probes` (test seam): optional {downloader_type: callable(row)->raw}
    overriding the real client-query paths. `raw` is one of
    "still"/"complete"/"absent"/"unreachable"/"unprobeable", or a
    historycheck-shaped dict with ``status`` plus optional
    ``location``/``name``/``failed``. ``unprobeable`` means this row has
    nothing to ask the client (e.g. no NZBID); it is not a transient
    outage and still receives the done-signal / history-eviction guard.

    `payload` (efficiency): the already-decoded payload_json dict, parsed once
    per replay row by the caller and threaded in to avoid re-parsing it for
    _resolve_downloader / has_done_signal. Default None ⇒ parse internally so
    existing callers/tests still work. The injectable `probes` are still
    invoked as probe(row) (the test seam's contract); the built-in probes do
    their own single internal parse.

    `keep_history`: probe SABnzbd without applying SAB_REMOVE_COMPLETED /
    SAB_REMOVE_FAILED, for callers that have not yet recorded the result.
    """
    if not row:
        return _empty_details(UNKNOWN)
    if payload is None:
        payload = journal.load_payload(row.get("payload_json"))
    rkey = row.get("release_key")
    downloader = _resolve_downloader(row, payload=payload)
    probe = (probes or _DEFAULT_PROBES).get(downloader)
    if probe is None:
        logger.warn(
            "[RECOVERY-CLASSIFY] No probe for downloader_type=%r (release_key=%s) "
            "— UNKNOWN, journal left unchanged." % (downloader, rkey)
        )
        return _empty_details(UNKNOWN)

    try:
        if keep_history and probe in _HISTORY_CONSUMING_PROBES:
            raw = probe(row, keep_history=True)
        else:
            raw = probe(row)
    except Exception as e:
        logger.warn("[RECOVERY-CLASSIFY] probe raised for %s (%s) — UNKNOWN: %s" % (rkey, downloader, e))
        return _empty_details(UNKNOWN)

    raw_state, location, name, failed, nzo_id = _probe_evidence(raw)
    details = {
        "verdict": UNKNOWN,
        "location": location,
        "name": name,
        "failed": failed,
        "nzo_id": nzo_id,
        "raw_state": raw_state,
    }
    if isinstance(raw, dict):
        details.update({key: raw[key] for key in ("client_gave_up", "fail_cause") if raw.get(key)})

    if raw_state == "still":
        logger.fdebug("[RECOVERY-CLASSIFY] %s -> still (in client)" % rkey)
        details["verdict"] = STILL
        return details
    if raw_state == "complete":
        logger.fdebug("[RECOVERY-CLASSIFY] %s -> complete (done at downloader)" % rkey)
        details["verdict"] = COMPLETE
        return details
    if raw_state == "unreachable":
        logger.warn(
            "[RECOVERY-CLASSIFY] %s -> UNKNOWN (downloader API unreachable / "
            "transient) — journal stage left unchanged." % rkey
        )
        return details
    if raw_state == "failed_no_auto_handling":
        logger.warn("[RECOVERY-CLASSIFY] %s -> failed_no_auto_handling (SAB failed, auto-handling off)" % rkey)
        details["verdict"] = GONE
        return details
    if raw_state == "unplaced":
        logger.warn(
            "[RECOVERY-CLASSIFY] %s -> UNKNOWN (downloader finished but the "
            "completed folder is unresolvable); recovery will quarantine for Import." % rkey
        )
        return details

    if has_done_signal(row):
        if raw_state == "unprobeable":
            logger.fdebug("[RECOVERY-CLASSIFY] %s unprobeable BUT done-signal present -> complete, NOT unknown." % rkey)
        else:
            logger.fdebug(
                "[RECOVERY-CLASSIFY] %s absent in client BUT done-signal present "
                "(history likely evicted while down) -> complete, NOT gone." % rkey
            )
        details["verdict"] = COMPLETE
        return details

    if raw_state == "unprobeable":
        logger.warn(
            "[RECOVERY-CLASSIFY] %s -> UNKNOWN (row has no client id to probe) — journal stage left unchanged." % rkey
        )
        return details

    logger.warn(
        "[RECOVERY-CLASSIFY] %s absent from a reachable client with NO "
        "done-signal -> GONE (will be marked failed, payload retained)." % rkey
    )
    details["verdict"] = GONE
    return details


def classify(row, probes=None, payload=None):
    """Classify one open journal row. Returns one of STILL/COMPLETE/GONE/
    UNKNOWN. PURE: never mutates the journal.

    Thin wrapper over :func:`classify_details` so existing callers and tests
    keep receiving the same verdict strings.
    """
    return classify_details(row, probes=probes, payload=payload)["verdict"]


def apply_verdict(row, verdict, conn=None):
    """Optional convenience for a caller (U6) that wants the single journal
    mutation U5 OWNS: GONE -> Attention failure (distinguishable
    fail_reason, payload retained for R9; replay never re-queues a failed
    row). For STILL/COMPLETE/UNKNOWN this is a deliberate NO-OP — those are
    the caller's / U6 replay's responsibility (re-enqueue / PP / leave
    unchanged). This keeps classify() pure and keeps replay orchestration
    OUT of this module.

    Returns True iff a journal write occurred.
    """
    if verdict != GONE:
        return False
    rkey = row.get("release_key")
    payload = journal.load_payload(row.get("payload_json"))

    di = (payload or {}).get("download_info") or {}
    ddl_id = di.get("id") or row.get("ddl_id")
    if ddl_id is not None:
        try:
            runtime.current().ddl_stuck_notified.add(ddl_id)
        except Exception as e:
            logger.warn("[RECOVERY-CLASSIFY] could not reconcile ddl_stuck_notified for %s: %s" % (ddl_id, e))
        try:
            if conn is not None:
                db.upsert_conn(conn, "ddl_info", {"status": "Failed"}, {"ID": ddl_id})
            else:
                db.upsert("ddl_info", {"status": "Failed"}, {"ID": ddl_id})
        except Exception as e:
            logger.error("[RECOVERY-CLASSIFY] could not reconcile ddl_info terminal state for %s: %s" % (ddl_id, e))

    outcome = record(
        Failure(
            release_key=rkey,
            reason=FAIL_REASON_GONE,
            payload=payload,
            issue_id=row.get("issueid"),
            provider=row.get("provider"),
            downloader_type=row.get("downloader_type"),
            nzb_name=row.get("nzbname") or (payload or {}).get("nzbname") or (payload or {}).get("filename"),
            release_id=ddl_id,
            download_hash=row.get("hash"),
        ),
        conn=conn,
    )
    if outcome.transition_won:
        logger.warn(
            "[RECOVERY-CLASSIFY] %s marked failed (reason=%s) — release blocklisted and "
            "issue re-wanted if still Snatched or Reserved (#541); replay will NOT re-queue it."
            % (rkey, FAIL_REASON_GONE)
        )
    else:
        logger.fdebug(
            "[RECOVERY-CLASSIFY] %s not marked failed (reason=%s): the journal transition was "
            "already taken by another writer; no journal write occurred here." % (rkey, FAIL_REASON_GONE)
        )
    return outcome.transition_won
