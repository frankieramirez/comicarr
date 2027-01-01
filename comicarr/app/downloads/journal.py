#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Forward-only durable pipeline journal facade.

This module is the single owner of:

  1. The legal stage lattice + the terminal predicate (is_terminal/mark_done),
     consumed by U4 (PP-consumer atomic claim) and U6 (startup replay).
  2. record_transition() — a monotonic, conditional advance-only write:
     UPDATE ... WHERE release_key=? AND stage_rank < :new_rank, plus an
     insert-if-absent, the pair run inside ONE begin() block so it is atomic
     against concurrent writers. A regressing or post-terminal write is a
     logged no-op (NOT db.upsert's blind ON CONFLICT DO UPDATE, which is
     last-writer-wins). The return value tells the caller whether it "won"
     the advance — the U4 atomic claim depends on this signal.
  3. The sole release_key derivation used by U2/U4/U6. Divergent derivation
     between the snatch seam and the PP-consumer guard silently voids
     exactly-once, so this is a hard cross-unit contract.
  4. read_open() / mark_failed() / mark_done() helpers.

Module boundary: this facade owns ONLY transitions, the monotonic guard,
release_key derivation, and the terminal predicate. Per-downloader
classification lives in U5's recovery_classify.py — it does NOT belong here.
"""

import hashlib
import json
import re
import time
import uuid

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from comicarr.app.common.dates import now
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import pipeline_journal

RESERVED = "reserved"
SNATCHED = "snatched"
DOWNLOADED = "downloaded"
POST_PROCESSING = "post_processing"
MOVED = "moved"
POST_PROCESSED = "post_processed"
MANUAL_REVIEW = "manual_review"
FAILED = "failed"
CANCELLED = "cancelled"

STAGE_RANK = {
    RESERVED: 5,
    SNATCHED: 10,
    DOWNLOADED: 20,
    POST_PROCESSING: 30,
    MOVED: 40,
    POST_PROCESSED: 50,
    MANUAL_REVIEW: 55,
    FAILED: 60,
    CANCELLED: 65,
}

TERMINAL_STAGES = (POST_PROCESSED, MANUAL_REVIEW, FAILED, CANCELLED)

OPEN_STAGES = (RESERVED, SNATCHED, DOWNLOADED, POST_PROCESSING, MOVED)

BAND_STAGES = (FAILED, MANUAL_REVIEW)

STATUS_RETRIED = "retried"
STATUS_IGNORED = "ignored"
STATUS_IMPORTED = "imported"
RESOLVED_STATUSES = (STATUS_RETRIED, STATUS_IGNORED, STATUS_IMPORTED)

_RESNATCH_STAGES = (RESERVED, SNATCHED)

_SUPERSEDABLE_TERMINALS = (FAILED, MANUAL_REVIEW, CANCELLED)

_CONFLICT_REASON = "immutable_payload_conflict"

HIGHCOUNT_FLOOR = 900000


def is_terminal(stage):
    """Return True if the given stage is terminal (no legal forward move)."""
    return stage in TERMINAL_STAGES


def stage_rank(stage):
    """Return the integer rank for a stage, or None if the stage is unknown."""
    return STAGE_RANK.get(stage)


def _issued_highcount():
    """The last synthetic IssueID ``snatch_record.nzblog`` handed out, or None."""
    try:
        value = getattr(runtime.current().config, "HIGHCOUNT", None)
        value = int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None
    if value is None or value < HIGHCOUNT_FLOOR:
        return None
    return value


def is_synthetic_oneoff(issueid):
    """True when the IssueID cannot key a release across restart.

    That is a missing IssueID, or one ``snatch_record.nzblog`` synthesised for a
    one-off. nzblog counts those up from HIGHCOUNT_FLOOR and keeps the last
    one in CONFIG.HIGHCOUNT, so only IDs inside that issued window are
    synthetic. A real ComicVine IssueID above the window (current issues are
    past 1,000,000) keys as ``issueid|provider`` like any other (#1261).
    """
    if issueid is None or str(issueid).strip() == "":
        return True
    try:
        value = int(str(issueid).strip())
    except (TypeError, ValueError):
        return False
    if value < HIGHCOUNT_FLOOR:
        return False
    issued = _issued_highcount()
    return issued is not None and value <= issued


def normalize_provider(provider):
    """Canonicalize a provider label so the SAME logical provider produces a
    byte-identical token at every seam.

    The snatch seam passes an RSS-stripped `tmpprov` (search.py:1678/1694) or a
    raw `nzbprov`; the downloaded seam reads `download_info['provider']` (the
    raw `nzbprov`); anchor reconstruction reads `snatched.Provider`. These can
    differ by an `[RSS]` suffix, a `(newznab)`/`(torznab)` type-label suffix
    (search.py's `tmpprov` carries it, the raw `nzbprov` does not — #745),
    surrounding whitespace, or case. Stripping the `[RSS]` marker and the
    trailing type label, collapsing whitespace and lowercasing makes the four
    seams converge on one token. The search also cuts a `[local]` or
    `[nzbhydra]` ending off a Newznab name before it builds `tmpprov` (#1699),
    so those go too. None/empty normalizes to "" (stable)."""
    if provider is None:
        return ""
    p = str(provider)
    p = re.sub(r"\[RSS\]", "", p, flags=re.IGNORECASE)
    p = re.sub(r"(\s*\((?:newznab|torznab)\))+\s*$", "", p, flags=re.IGNORECASE)
    p = re.sub(r"\s*\[(?:local|nzbhydra)\]\s*$", "", p, flags=re.IGNORECASE)
    p = re.sub(r"\s+", " ", p).strip()
    return p.lower()


def release_key(issueid, provider, nzbname=None, hash=None, discriminant=None):
    """Derive the stable release identity for a pipeline item.

    SINGLE-DERIVATION INVARIANT (P0-1): the key MUST be byte-identical at all
    four seams — the snatch seam (snatch_record.foundsearch), the downloaded seam
    (cdh_monitor / worker_main / ddl_downloader), the PP-consumer atomic claim,
    and U6 anchor reconstruction. A divergence orphans the snatched row and
    voids exactly-once in the mid-pipeline crash window.

    The release NAME is NOT reproducible across those seams: the snatch seam
    has the search-time `nzbname`, while the NZB downloaded seam only has the
    SAB-reported `nzstat['name']` (a different string), the torrent
    snatched_queue item carries no name at all, and `snatched.FolderName` is
    never written. A perfectly byte-identical name is therefore genuinely
    unavailable at one seam, so per the plan's documented robust fallback the
    NON-one-off key drops the name component entirely and keys on
    f"{issueid}|{normalize_provider(provider)}" only — reproducible from
    durable storage (snatched.IssueID/Provider, nzblog (IssueID, PROVIDER)) at
    every seam.

    One-off fallback (synthetic-HIGHCOUNT / missing issueid — not reproducible
    across restart, see snatch_record.nzblog): key on
    f"oneoff|{normalize_provider(provider)}|{nzbname-or-hash}|{discriminant}"
    where `discriminant` is a collision-resistant value (downloader id or a
    hash of the payload) supplied by the caller. This guarantees two distinct
    one-offs from the same provider with empty/equal nzbname produce DIFFERENT
    keys. An unavoidable collision (no discriminant available) is logged
    loudly — never silently coalesced.
    """
    prov = normalize_provider(provider)

    if is_synthetic_oneoff(issueid):
        rel = (nzbname or hash or "").strip()
        disc = _coerce_discriminant(discriminant)
        if not disc:
            logger.warn(
                "[JOURNAL] One-off release_key built with NO collision-resistant "
                "discriminant (provider=%s nzbname/hash=%r) — distinct one-offs "
                "from this provider with equal nzbname may collide onto one row." % (prov, rel)
            )
        return "oneoff|%s|%s|%s" % (prov, rel, disc)

    if "ddl" in prov and discriminant:
        return "%s|%s|ddl:%s" % (issueid, prov, _coerce_discriminant(discriminant))
    return "%s|%s" % (issueid, prov)


def import_attempt_key(issueid, provider, *, attempt_id=None):
    """Fresh key for an Attention import so the band row stays immutable.

    Snatch identity remains ``issueid|provider``. Import attempts append
    ``|import:<id>`` so a prior ``post_processed`` row on the snatch key, or
    the historical provider-less ``issueid|`` key, cannot refuse the new claim.
    """
    base = release_key(issueid, provider)
    disc = _coerce_discriminant(attempt_id) or uuid.uuid4().hex[:16]
    return "%s|import:%s" % (base, disc)


def _coerce_discriminant(discriminant):
    """Normalize a caller-supplied discriminant to a short stable token.

    Accepts a plain scalar (downloader id / hash string) or a dict (a queue
    payload) — for a dict we hash a stable JSON projection so two distinct
    payloads yield different tokens.
    """
    if discriminant is None:
        return ""
    if isinstance(discriminant, dict):
        try:
            blob = json.dumps(discriminant, sort_keys=True, default=str)
        except (TypeError, ValueError):
            blob = repr(sorted(discriminant.items(), key=lambda kv: str(kv[0])))
        return hashlib.sha1(blob.encode("utf-8", "replace")).hexdigest()[:16]
    return str(discriminant).strip()


def derive_release_key(item):
    """Convenience: derive release_key from a queue-item dict.

    Recognizes the common identity fields across snatched_queue / pp_queue /
    torrent items. The discriminant for one-offs falls back to a hash of the
    whole item so two distinct one-off payloads cannot coalesce.
    """
    issueid = item.get("issueid") or item.get("IssueID") or item.get("ID")
    provider = item.get("provider") or item.get("Provider") or item.get("PROVIDER")
    nzbname = item.get("nzbname") or item.get("NZBName") or item.get("nzb_name")
    h = item.get("hash") or item.get("Hash")
    discriminant = h or item.get("downloader_id") or item
    return release_key(issueid, provider, nzbname=nzbname, hash=h, discriminant=discriminant)


_PAYLOAD_KEYS = frozenset(
    {
        "issueid",
        "comicid",
        "provider",
        "downloader_type",
        "route",
        "client",
        "clientmode",
        "nzo_id",
        "NZBID",
        "hash",
        "ddl_id",
        "id",
        "nzbname",
        "nzb_name",
        "nzb_folder",
        "filename",
        "series",
        "site",
        "mode",
        "comicname",
        "issuenumber",
        "failed",
        "apicall",
        "ddl",
        "oneoff",
        "journal_release_key",
        "attention_release_key",
        "download_info",
        "fail_detail",
        "fail_cause",
        # A person chose this release in Interactive Search.
        "picked",
        # The last import run found no issue for the file.
        "unmatched",
        # And that was because no comic in it can be read.
        "unreadable",
        # A person named the file that is the issue.
        "file_chosen",
        # What happened on the way to a successful handoff, such as a failed mirror.
        "handoff_detail",
        # Where an imported download still is, because it could not be removed.
        "download_kept",
        "recovery_count",
        # The last import run found the library folder empty: its disk is probably gone.
        "library_missing",
        # How often a stop cut this direct download off (recovery.MAX_DDL_RESTARTS).
        "ddl_restarts",
        # Set when startup recovery could not reach the downloader; the
        # in-flight sweep probes the row again (recovery.recheck).
        "recovery_recheck",
        # An owed story-arc copy (#1225): what recovery needs to make it from
        # the placed library file without the download.
        "arc_copy",
        "arc_only",
        "issuearcid",
        "library_file",
        # With "library_file": the size of a file on its way into the library.
        "library_size",
        "arc_destination",
        "story_arc",
        "story_arc_id",
        "reading_order",
        "publisher",
    }
)
_DOWNLOAD_INFO_KEYS = frozenset({"provider", "id", "nzo_id", "NZBID", "hash", "nzbname", "clientmode"})
_IMMUTABLE_PAYLOAD_KEYS = frozenset(
    {
        "issueid",
        "comicid",
        "provider",
        "downloader_type",
        "route",
        "client",
        "clientmode",
        "nzo_id",
        "NZBID",
        "hash",
        "ddl_id",
        "id",
    }
)
_MAX_PAYLOAD_STRING = 2048
_MAX_PAYLOAD_BYTES = 16 * 1024


def _bounded_scalar(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:_MAX_PAYLOAD_STRING]


def sanitize_payload(payload):
    """Return the bounded, secret-safe reconstruction projection.

    Unknown keys are discarded rather than recursively persisted. This makes
    API keys, cookies, authorization headers, signed URLs, provider links and
    raw sender responses non-persistable by construction.
    """
    if payload is None:
        return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            logger.warn("[JOURNAL] discarded non-object payload string")
            return {}
    if not isinstance(payload, dict):
        logger.warn("[JOURNAL] discarded non-object payload of type %s" % type(payload).__name__)
        return {}

    clean = {}
    for key, value in payload.items():
        if key not in _PAYLOAD_KEYS:
            continue
        if key == "download_info":
            if not isinstance(value, dict):
                continue
            nested = {
                nested_key: _bounded_scalar(nested_value)
                for nested_key, nested_value in value.items()
                if nested_key in _DOWNLOAD_INFO_KEYS
            }
            if nested:
                clean[key] = nested
            continue
        clean[key] = _bounded_scalar(value)
    bounded = {}
    for key, value in clean.items():
        candidate = {**bounded, key: value}
        if len(json.dumps(candidate, default=str).encode("utf-8")) > _MAX_PAYLOAD_BYTES:
            logger.warn("[JOURNAL] payload reached the %d-byte reconstruction cap" % _MAX_PAYLOAD_BYTES)
            break
        bounded[key] = value
    return bounded


def _merge_payload(existing, incoming):
    merged = dict(existing or {})
    for key, value in (incoming or {}).items():
        old = merged.get(key)
        values_match = normalize_provider(old) == normalize_provider(value) if key == "provider" else old == value
        if key in _IMMUTABLE_PAYLOAD_KEYS and old not in (None, "") and value not in (None, "") and not values_match:
            return merged, key
        if key == "download_info" and isinstance(value, dict):
            nested = dict(merged.get(key) or {})
            for nested_key, nested_value in value.items():
                old_nested = nested.get(nested_key)
                values_match = (
                    normalize_provider(old_nested) == normalize_provider(nested_value)
                    if nested_key == "provider"
                    else old_nested == nested_value
                )
                if (
                    nested_key in _IMMUTABLE_PAYLOAD_KEYS
                    and old_nested not in (None, "")
                    and nested_value not in (None, "")
                    and not values_match
                ):
                    return merged, "download_info.%s" % nested_key
                nested[nested_key] = nested_value
            merged[key] = nested
        elif value is not None:
            merged[key] = value
    return merged, None


def _dump_payload(payload):
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload
    try:
        return json.dumps(payload, default=str)
    except (TypeError, ValueError) as e:
        logger.warn("[JOURNAL] payload_json could not be serialized cleanly: %s" % e)
        return json.dumps({"_repr": repr(payload)})


def load_payload(payload_json):
    """Inverse of the internal payload serialization. Returns None on absence
    or any decode failure (a corrupt payload must not abort replay)."""
    if not payload_json:
        return None
    try:
        return json.loads(payload_json)
    except (TypeError, ValueError) as e:
        logger.warn("[JOURNAL] payload_json could not be decoded: %s" % e)
        return None


def _now():
    return now()


def _try_reset_terminal_attempt(conn, key, stage, new_rank, upd_values):
    """RE-SNATCH special case: a fresh RESERVED or SNATCHED write observed
    against a supersedable terminal row is a NEW in-flight obligation that
    legitimately supersedes the closed attempt — reset the row.

    Supersedable means a terminal `failed` row, a `manual_review` row an
    operator has already resolved, a `cancelled` row (for RESERVED only), or a
    `post_processed` row whose issue is
    no longer in the library (Status is not Downloaded/Archived, or the
    verified file is gone). See ``_SUPERSEDABLE_TERMINALS`` for the failed /
    manual_review split; an unresolved manual_review row is left terminal on
    purpose. post_processed stays blocking while the library still holds the
    issue so a completed grab cannot be re-reserved from the same provider.

    WHY this does NOT weaken the monotonic stale-replay guard: replay never
    issues a fresh RESERVED/SNATCHED transition (the snatch seam and DDL
    handoff do, only from a real new grab; replay re-enqueues still
    non-terminal items, never a first-stage write). So a re-snatch stage
    seen against a terminal row is always a genuine new obligation, never a
    stale replay — resetting is correct here and the monotonic guard is left
    fully intact for every other stage.

    SNATCHED is included because the NZB/torrent snatch path
    (snatch_record.foundsearch) writes SNATCHED directly against
    ``issueid|provider`` without an intervening RESERVED. Without that gate,
    a same-provider operator/auto retry returns ``won=False`` and narrates
    nothing (#483 / #437 amendment).

    This helper remains the re-snatch path only — operator band exits stamp
    R9 status without calling it (#437 / #483). Widening the stage gate does
    not change that: nothing but a fresh RESERVED/SNATCHED write reaches here.

    Returns True iff THIS call won the reset. The UPDATE carries the same
    stage/status predicate the caller matched on, so two concurrent re-snatch
    writers racing one terminal row yield exactly one True — the loser's gated
    UPDATE matches 0 rows and it falls back to the monotonic no-op.
    """
    if stage not in _RESNATCH_STAGES:
        return False

    previous_row = conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == key)).fetchone()
    previous = previous_row._mapping.get("stage") if previous_row is not None else None
    allow_post_processed = previous == POST_PROCESSED and not _library_holds_issue(
        conn, previous_row._mapping.get("issueid") if previous_row is not None else None
    )
    reset = conn.execute(
        update(pipeline_journal)
        .where(pipeline_journal.c.release_key == key)
        .where(_supersedable_terminal_predicate(stage, allow_post_processed=allow_post_processed))
        .values(fail_reason=None, status=None, hash=None, **upd_values)
    )
    if reset.rowcount:
        logger.warn(
            "[JOURNAL] release_key=%s reset from terminal %s -> %s "
            "(new submission supersedes closed attempt)" % (key, previous, stage)
        )
        return True
    return False


def _supersedable_terminal_predicate(stage, *, allow_post_processed=False):
    """SQL for "this terminal row may be superseded by a fresh ``stage`` write"."""

    clauses = [
        pipeline_journal.c.stage == FAILED,
        and_(
            pipeline_journal.c.stage == MANUAL_REVIEW,
            pipeline_journal.c.status.in_(RESOLVED_STATUSES),
        ),
    ]
    if stage == RESERVED:
        # A new grab reserves first. A late SNATCHED belongs to the grab that
        # was stopped while it was being sent, and must not revive it.
        clauses.append(pipeline_journal.c.stage == CANCELLED)
        # Needs you does not show a conflict, so nobody could ever resolve the row (#1892).
        clauses.append(
            and_(
                pipeline_journal.c.stage == MANUAL_REVIEW,
                pipeline_journal.c.fail_reason.like(_CONFLICT_REASON + ":%"),
            )
        )
    if allow_post_processed:
        clauses.append(pipeline_journal.c.stage == POST_PROCESSED)
    return or_(*clauses)


def _library_holds_issue(conn, issueid):
    """True when the obligation's library row still holds a verified file.

    Resolves issues (with ComicID), then undeleted annuals, then story arcs,
    then a leftover issues row. Unknown ids fail closed (still blocking).
    Folders kept after a series move count via ``retained_locations``.
    """
    if issueid in (None, ""):
        return True
    from comicarr.app.acquisition.evidence import has_verified_library_file
    from comicarr.app.core.tables import annuals, comics, issues, storyarcs
    from comicarr.app.series.location import retained_locations

    issue_id = str(issueid)

    def _fetch(stmt):
        return conn.execute(stmt).fetchone()

    found = _fetch(
        select(issues.c.Status, issues.c.Location, issues.c.ComicID).where(
            issues.c.IssueID == issue_id,
            issues.c.ComicID.is_not(None),
        )
    )
    if found is None:
        found = _fetch(
            select(annuals.c.Status, annuals.c.Location, annuals.c.ComicID).where(
                annuals.c.IssueID == issue_id,
                or_(annuals.c.Deleted.is_(None), annuals.c.Deleted != 1),
            )
        )
    if found is None:
        found = _fetch(
            select(storyarcs.c.Status, storyarcs.c.Location, storyarcs.c.ComicID).where(
                storyarcs.c.IssueArcID == issue_id
            )
        )
    if found is None:
        found = _fetch(select(issues.c.Status, issues.c.Location, issues.c.ComicID).where(issues.c.IssueID == issue_id))
    if found is None:
        return True
    mapping = found._mapping
    if str(mapping.get("Status") or "") not in {"Downloaded", "Archived"}:
        return False
    series = _fetch(select(comics).where(comics.c.ComicID == str(mapping.get("ComicID") or "")))
    if series is None:
        return True
    series_map = dict(series._mapping)
    return has_verified_library_file(
        series_map.get("ComicLocation"),
        mapping.get("Location"),
        retained_locations(series_map),
    )


def _is_supersedable_terminal(mapping, new_stage, *, conn=None):
    """Python mirror of :func:`_supersedable_terminal_predicate`."""

    stage = mapping.get("stage")
    if stage == FAILED:
        return True
    if stage == MANUAL_REVIEW and mapping.get("status") in RESOLVED_STATUSES:
        return True
    if stage == MANUAL_REVIEW and str(mapping.get("fail_reason") or "").startswith(_CONFLICT_REASON + ":"):
        return new_stage == RESERVED
    if stage == CANCELLED:
        return new_stage == RESERVED
    if stage == POST_PROCESSED:
        if conn is None:
            return False
        return not _library_holds_issue(conn, mapping.get("issueid"))
    return False


def _apply_transition(conn, key, stage, new_rank, fields, payload, when, only_at_stage=False):
    """Run the UPDATE-then-conditional-INSERT pair on an open connection.

    Returns True iff this call advanced (won) the row. Atomicity vs concurrent
    writers comes from the caller running this inside a single transaction.
    """
    existing_row = conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == key)).fetchone()
    if only_at_stage and (existing_row is None or existing_row._mapping["stage"] != stage):
        return False
    existing_payload = (
        sanitize_payload(load_payload(existing_row._mapping.get("payload_json"))) if existing_row is not None else None
    )
    new_attempt = (
        existing_row is not None
        and _is_supersedable_terminal(existing_row._mapping, stage, conn=conn)
        and stage in _RESNATCH_STAGES
    )
    if new_attempt:
        existing_payload = {
            key_name: value
            for key_name, value in (existing_payload or {}).items()
            if key_name in {"issueid", "comicid", "provider", "nzbname", "comicname", "issuenumber", "mode"}
        }
    merged_payload, conflict = _merge_payload(existing_payload, payload)
    if existing_row is not None and not conflict:
        values = existing_row._mapping
        conflict_fields = (
            ("issueid", "provider")
            if new_attempt
            else (
                "issueid",
                "provider",
                "downloader_type",
                "hash",
            )
        )
        for field_name in conflict_fields:
            incoming = fields.get(field_name)
            current = values.get(field_name)
            values_match = (
                normalize_provider(incoming) == normalize_provider(current)
                if field_name == "provider"
                else str(incoming) == str(current)
            )
            if incoming not in (None, "") and current not in (None, "") and not values_match:
                conflict = field_name
                break
    payload_json = _dump_payload(merged_payload) if merged_payload is not None else None

    if conflict and existing_row is not None:
        reason = "%s:%s" % (_CONFLICT_REASON, conflict)
        quarantined = conn.execute(
            update(pipeline_journal)
            .where(pipeline_journal.c.release_key == key)
            .where(pipeline_journal.c.stage.notin_(TERMINAL_STAGES))
            .values(
                stage=MANUAL_REVIEW,
                stage_rank=STAGE_RANK[MANUAL_REVIEW],
                status=MANUAL_REVIEW,
                fail_reason=reason,
                updated_date=when,
                payload_json=_dump_payload(existing_payload),
            )
        )
        if quarantined.rowcount:
            from comicarr.app.attention._reconciliation import reconcile_excluded

            mapping = existing_row._mapping
            try:
                reconcile_excluded(
                    reason,
                    issueid=mapping.get("issueid") or fields.get("issueid"),
                    provider=mapping.get("provider") or fields.get("provider"),
                    nzbname=mapping.get("nzbname") or fields.get("nzbname"),
                    hash=mapping.get("hash") or fields.get("hash"),
                    payload=existing_payload,
                    conn=conn,
                    strict=True,
                )
            except Exception as e:
                logger.error("[JOURNAL] band reconciliation after immutable conflict %s: %s" % (key, e))
            logger.error("[JOURNAL] quarantined release_key=%s: %s" % (key, reason))
        return False

    if existing_row is not None and int(existing_row._mapping["stage_rank"]) == new_rank:
        if existing_row._mapping.get("stage") in TERMINAL_STAGES:
            return False
        previous_json = _dump_payload(existing_payload) if existing_payload is not None else None
        if payload_json != previous_json:
            conn.execute(
                update(pipeline_journal)
                .where(pipeline_journal.c.release_key == key)
                .where(pipeline_journal.c.stage_rank == new_rank)
                .values(payload_json=payload_json, updated_date=when)
            )
            logger.fdebug("[JOURNAL] enriched same-stage payload for release_key=%s stage=%s" % (key, stage))
        return False

    upd_values = {
        "stage": stage,
        "stage_rank": new_rank,
        "updated_date": when,
    }
    upd_values.update(fields)
    if payload_json is not None:
        upd_values["payload_json"] = payload_json

    result = conn.execute(
        update(pipeline_journal)
        .where(pipeline_journal.c.release_key == key)
        .where(pipeline_journal.c.stage.notin_(TERMINAL_STAGES))
        .where(pipeline_journal.c.stage_rank < new_rank)
        .values(**upd_values)
    )
    if result.rowcount:
        return True

    existing = conn.execute(
        select(pipeline_journal.c.stage, pipeline_journal.c.stage_rank).where(pipeline_journal.c.release_key == key)
    ).fetchone()

    if existing is None:
        ins_values = {
            "release_key": key,
            "stage": stage,
            "stage_rank": new_rank,
            "updated_date": when,
            "payload_json": payload_json,
        }
        ins_values.update(fields)
        try:
            conn.execute(pipeline_journal.insert().values(**ins_values))
            return True
        except IntegrityError:
            retry = conn.execute(
                update(pipeline_journal)
                .where(pipeline_journal.c.release_key == key)
                .where(pipeline_journal.c.stage.notin_(TERMINAL_STAGES))
                .where(pipeline_journal.c.stage_rank < new_rank)
                .values(**upd_values)
            )
            if retry.rowcount:
                return True
            if _try_reset_terminal_attempt(conn, key, stage, new_rank, upd_values):
                return True
            logger.fdebug(
                "[JOURNAL] first-writer race resolved: release_key=%s stage=%s "
                "(rank=%d) lost the INSERT to a concurrent writer; row already "
                "at/ahead — returning lost (CAS contract preserved)." % (key, stage, new_rank)
            )
            return False

    if (existing[0] in _SUPERSEDABLE_TERMINALS or existing[0] == POST_PROCESSED) and _try_reset_terminal_attempt(
        conn, key, stage, new_rank, upd_values
    ):
        return True

    logger.fdebug(
        "[JOURNAL] no-op: release_key=%s requested stage=%s (rank=%d) but row "
        "is already at stage=%s (rank=%s) — monotonic guard rejected regression."
        % (key, stage, new_rank, existing[0], existing[1])
    )
    return False


def _prior_context(conn, release_key):
    """Return (stage_rank, issueid, provider) for an existing journal row, or Nones."""
    row = conn.execute(
        select(
            pipeline_journal.c.stage_rank,
            pipeline_journal.c.issueid,
            pipeline_journal.c.provider,
        ).where(pipeline_journal.c.release_key == release_key)
    ).fetchone()
    if row is None:
        return None, None, None
    m = row._mapping
    return m.get("stage_rank"), m.get("issueid"), m.get("provider")


def _emit_activity_for_won_transition(
    stage,
    release_key,
    fields,
    payload,
    *,
    prior_rank,
    prior_issueid,
    prior_provider,
    conn=None,
):
    """Best-effort narrative emit after a won journal advance (#484).

    Returns the activity payload (or None). Never raises into the journal path
    — a narrative failure must not undo a durable stage transition. When
    ``conn`` is supplied the insert co-commits; the caller publishes after
    their commit (or the facade-owned path publishes after its begin() exits).
    """
    try:
        from comicarr.app.activity.producers import emit_for_journal_stage

        issueid = fields.get("issueid") if fields else None
        if issueid in (None, ""):
            issueid = prior_issueid
        if issueid in (None, "") and isinstance(payload, dict):
            issueid = payload.get("issueid")
        provider = fields.get("provider") if fields else None
        if provider in (None, ""):
            provider = prior_provider
        if provider in (None, "") and isinstance(payload, dict):
            provider = payload.get("provider")
        fail_reason = fields.get("fail_reason") if fields else None

        return emit_for_journal_stage(
            stage,
            release_key=release_key,
            issueid=issueid,
            provider=provider,
            fail_reason=fail_reason,
            payload=payload,
            prior_stage_rank=prior_rank,
            conn=conn,
            won=True,
        )
    except Exception as e:
        logger.fdebug("[JOURNAL] activity emit skipped for release_key=%s stage=%s: %s" % (release_key, stage, e))
        return None


def record_transition(release_key, stage, payload=None, conn=None, _activity_sink=None, only_at_stage=False, **fields):
    """Forward-only conditional advance for one release_key.

    Implemented as a monotonic conditional update plus insert-if-absent, the
    pair run atomically inside one transaction. A regressing or post-terminal
    write is a logged no-op.

    Return contract: returns True iff THIS call advanced the row (the caller
    "won"). False means the write was a no-op because the row was already at
    or beyond `stage` (a regression, a terminal row, or a concurrent winner).
    The U4 PP-consumer atomic claim relies on exactly one concurrent
    downloaded -> post_processing caller getting True.

    When this call wins, the matching Activity Center cell is co-committed
    (or written in the same own-transaction) and published after durability
    on the facade-owned path (#484 / ADR §7).

    `conn`: optional caller-supplied Connection. When given, the write joins
    the caller's transaction (so it rolls back with it) — used by the DDL/PP
    sites that need the journal write inside their own explicit begin() block.
    When None, this opens its own transaction with the same 5-retry-on-locked
    -then-RAISES discipline as db.upsert (a write exhausting the retry cap
    surfaces; it is never silently swallowed).

    `only_at_stage`: add `payload` to a row that is still at `stage`, and do
    nothing otherwise. Such a write never creates, advances or reopens a row.

    Optional `fields` (e.g. issueid, provider, downloader_type, nzbname, hash,
    fail_reason) are written alongside the stage so a row is reconstructable.
    """
    new_rank = STAGE_RANK.get(stage)
    if new_rank is None:
        raise ValueError("[JOURNAL] unknown stage %r — not in the legal lattice" % (stage,))

    payload = sanitize_payload(payload)
    when = _now()

    if conn is not None:
        prior_rank, prior_issueid, prior_provider = _prior_context(conn, release_key)
        won = _apply_transition(conn, release_key, stage, new_rank, fields, payload, when, only_at_stage)
        if won:
            logger.fdebug("[JOURNAL] advanced release_key=%s -> stage=%s (caller txn)" % (release_key, stage))
            activity_payload = _emit_activity_for_won_transition(
                stage,
                release_key,
                fields,
                payload,
                prior_rank=prior_rank,
                prior_issueid=prior_issueid,
                prior_provider=prior_provider,
                conn=conn,
            )
            if activity_payload is not None and _activity_sink is not None:
                _activity_sink.append(activity_payload)
        return won

    attempt = 0
    while attempt < 5:
        try:
            activity_payload = None
            with db.get_engine().begin() as own_conn:
                prior_rank, prior_issueid, prior_provider = _prior_context(own_conn, release_key)
                won = _apply_transition(own_conn, release_key, stage, new_rank, fields, payload, when, only_at_stage)
                if won:
                    activity_payload = _emit_activity_for_won_transition(
                        stage,
                        release_key,
                        fields,
                        payload,
                        prior_rank=prior_rank,
                        prior_issueid=prior_issueid,
                        prior_provider=prior_provider,
                        conn=own_conn,
                    )
            if won:
                logger.fdebug("[JOURNAL] advanced release_key=%s -> stage=%s" % (release_key, stage))
                if activity_payload:
                    try:
                        from comicarr.app.activity.events import publish_activity

                        publish_activity(activity_payload)
                    except Exception as e:
                        logger.fdebug("[JOURNAL] activity publish skipped: %s" % e)
            return won
        except OperationalError as e:
            err_msg = str(e)
            if "locked" in err_msg or "unable to open" in err_msg:
                logger.warn(
                    "[JOURNAL] Database locked during transition (release_key=%s "
                    "stage=%s), retry %d: %s" % (release_key, stage, attempt + 1, e)
                )
                attempt += 1
                time.sleep(1)
            else:
                logger.error(
                    "[JOURNAL] Database error during transition (release_key=%s stage=%s): %s" % (release_key, stage, e)
                )
                raise
    logger.error(
        "[JOURNAL] transition write FAILED after 5 retries (release_key=%s "
        "stage=%s) — surfacing." % (release_key, stage)
    )
    raise OperationalError(
        "Journal transition on %s -> %s failed after 5 retries" % (release_key, stage),
        None,
        None,
    )


def publish_committed(payloads):
    """Announce the rows ``record_transition(conn=..., _activity_sink=payloads)`` wrote. Call after the commit."""
    from comicarr.app.activity.events import publish_activity

    for payload in payloads:
        publish_activity(payload)


def mark_failed(release_key, fail_reason, payload=None, conn=None, _activity_sink=None, **fields):
    """Advance a row to the terminal `failed` stage, retaining payload/reason
    so a future manual-retry layer (R9) can act on it."""
    return record_transition(
        release_key,
        FAILED,
        payload=payload,
        conn=conn,
        _activity_sink=_activity_sink,
        fail_reason=fail_reason,
        **fields,
    )


def mark_done(release_key, payload=None, conn=None, **fields):
    """Advance a row to the terminal `post_processed` stage (idempotently —
    a row already terminal is a logged no-op)."""
    return record_transition(
        release_key,
        POST_PROCESSED,
        payload=payload,
        conn=conn,
        **fields,
    )


def close_imported(row):
    """Close a ``snatched`` grab whose comic another record already imported and told of. Returns whether it did.

    Does nothing if the grab was stopped or sent again since ``row`` was read.
    """
    with db.get_engine().begin() as conn:
        closed = conn.execute(
            update(pipeline_journal)
            .where(pipeline_journal.c.release_key == row["release_key"])
            .where(pipeline_journal.c.stage == SNATCHED)
            .where(pipeline_journal.c.payload_json == row["payload_json"])
            .values(stage=POST_PROCESSED, stage_rank=STAGE_RANK[POST_PROCESSED], updated_date=_now())
        )
    return bool(closed.rowcount)


def mark_manual_review(release_key, reason, payload=None, conn=None, _activity_sink=None, **fields):
    """Quarantine an obligation whose safe automatic continuation is unknown."""
    return record_transition(
        release_key,
        MANUAL_REVIEW,
        payload=payload,
        conn=conn,
        _activity_sink=_activity_sink,
        status=MANUAL_REVIEW,
        fail_reason=str(reason)[:1000],
        **fields,
    )


def read_open():
    """Return all journal rows still representing an in-flight obligation:
    stage in {reserved, snatched, downloaded, post_processing, moved}. Excludes
    post_processed, manual_review and failed (terminal) rows.

    Ordered oldest-`updated_date`-first: the U6 inline-PP re-drive cap
    (_MAX_INLINE_PP_REDRIVE_PER_PASS) deterministically defers rows past the
    cap each pass; without a stable oldest-first order it would skip the SAME
    rows every restart (cap starvation). Oldest obligations drain first; the
    newest are deferred to the next pass."""
    rows = db.select_all(
        select(pipeline_journal)
        .where(pipeline_journal.c.stage.in_(OPEN_STAGES))
        .order_by(pipeline_journal.c.updated_date)
    )
    return rows


def read_one(release_key):
    """Cheap point lookup of a single journal row by release_key (used by the
    U6 replay snapshot-then-recheck), or None."""
    return db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == release_key))


def migrate_release_key_provider_format():
    """One-shot #745 key-format reconciliation (idempotent, safe every boot).

    normalize_provider now strips the trailing `(newznab)`/`(torznab)` type
    label, so keys derived BEFORE the fix (snatch seam passed the labelled
    `tmpprov`) no longer reproduce from the same durable inputs: anchor
    reconstruction and the downloaded-seam fallback would re-derive the new
    form, miss the existing row, and either duplicate or re-drive an
    obligation that already advanced. Rewrite the provider segment of every
    stored key (terminal rows included — read_one on a terminal row is what
    stops a re-drive) through the current normalizer.

    A collision (old-form and new-form rows both present) is left alone and
    logged loudly — never silently coalesced. Post-fix derivations cannot
    produce a labelled segment, so after the first pass this is a no-op scan.

    Returns the number of rewritten rows.
    """
    try:
        rows = db.select_all(select(pipeline_journal.c.release_key))
    except Exception as e:
        logger.error("[JOURNAL] #745 key migration could not read journal rows: %s" % type(e).__name__)
        return 0
    renames = []
    for row in rows:
        key = row.get("release_key") or ""
        parts = key.split("|")
        if len(parts) < 2:
            continue
        new_prov = normalize_provider(parts[1])
        if new_prov == parts[1]:
            continue
        renames.append((key, "|".join([parts[0], new_prov] + parts[2:])))
    migrated = 0
    for old_key, new_key in renames:
        try:
            with db.get_engine().begin() as conn:
                collision = conn.execute(
                    select(pipeline_journal.c.release_key).where(pipeline_journal.c.release_key == new_key)
                ).fetchone()
                if collision is not None:
                    logger.warn(
                        "[JOURNAL] #745 key migration collision: %r already exists — "
                        "leaving %r unmigrated (operator attention may be required)." % (new_key, old_key)
                    )
                    continue
                result = conn.execute(
                    update(pipeline_journal)
                    .where(pipeline_journal.c.release_key == old_key)
                    .values(release_key=new_key)
                )
                migrated += int(bool(result.rowcount))
        except Exception as e:
            logger.error(
                "[JOURNAL] #745 key migration failed for %r — SKIPPED (resumable next start): %s"
                % (old_key, type(e).__name__)
            )
    if migrated:
        logger.info("[JOURNAL] #745 key migration rewrote %d journal release_key(s)." % migrated)
    return migrated


def reopen_false_terminal(release_key):
    """#742 backfill: demote ONE falsely-terminal ``post_processed`` row back
    to ``snatched`` so startup replay re-evaluates it under the #736 library
    placement contract.

    This is the single sanctioned BACKWARD write in the lattice, and it is
    deliberately not a record_transition path: the monotonic guard exists to
    reject exactly this shape of write from every live seam. The gate is the
    stage predicate — only a row currently at exactly ``post_processed`` can
    be demoted, so failed/manual_review/cancelled terminals (other contracts)
    and open rows are untouchable, and the write is race-safe against a
    concurrent re-snatch (whose reset leaves the stage != post_processed).
    The CALLER (recovery's #742 scan) owns the evidence check
    (recovery_classify.false_terminal_reopen_candidate); this helper is pure
    mechanism. status/fail_reason are cleared so the reopened row replays as
    a clean open obligation; the payload is retained for reconstruction.

    Returns True iff a row was demoted."""
    if release_key in (None, ""):
        return False
    with db.get_engine().begin() as conn:
        result = conn.execute(
            update(pipeline_journal)
            .where(pipeline_journal.c.release_key == release_key)
            .where(pipeline_journal.c.stage == POST_PROCESSED)
            .values(
                stage=SNATCHED,
                stage_rank=STAGE_RANK[SNATCHED],
                status=None,
                fail_reason=None,
                updated_date=_now(),
            )
        )
        won = bool(result.rowcount)
    if won:
        logger.fdebug("[JOURNAL] demoted release_key=%s post_processed -> snatched (#742 backfill)." % release_key)
    return won


def stamp_resolution(release_key, status, *, increment_retry=False, conn=None):
    """Stamp an R9 resolution status without rewriting stage / stage_rank.

    Legal only on band stages (``failed`` / ``manual_review``) that are not
    already resolved. Returns True iff this call wrote the stamp.
    """
    if status not in RESOLVED_STATUSES:
        raise ValueError("[JOURNAL] unknown resolution status %r" % (status,))
    if release_key in (None, ""):
        return False

    when = _now()

    def _write(active_conn):
        row = active_conn.execute(
            select(pipeline_journal).where(pipeline_journal.c.release_key == release_key)
        ).fetchone()
        if row is None:
            return False
        mapping = row._mapping
        if mapping.get("stage") not in BAND_STAGES:
            return False
        if mapping.get("status") in RESOLVED_STATUSES:
            return False
        values = {"status": status, "updated_date": when}
        if increment_retry:
            current = mapping.get("retry_count")
            try:
                values["retry_count"] = int(current or 0) + 1
            except (TypeError, ValueError):
                values["retry_count"] = 1
        result = active_conn.execute(
            update(pipeline_journal)
            .where(pipeline_journal.c.release_key == release_key)
            .where(pipeline_journal.c.stage.in_(BAND_STAGES))
            .where(
                or_(
                    pipeline_journal.c.status.is_(None),
                    pipeline_journal.c.status.notin_(RESOLVED_STATUSES),
                )
            )
            .values(**values)
        )
        return bool(result.rowcount)

    if conn is not None:
        return _write(conn)

    attempt = 0
    while attempt < 5:
        try:
            with db.get_engine().begin() as own_conn:
                return _write(own_conn)
        except OperationalError as e:
            err_msg = str(e)
            if "locked" in err_msg or "unable to open" in err_msg:
                logger.warn(
                    "[JOURNAL] Database locked during stamp_resolution "
                    "(release_key=%s status=%s), retry %d: %s" % (release_key, status, attempt + 1, e)
                )
                attempt += 1
                time.sleep(1)
            else:
                raise
    logger.error("[JOURNAL] stamp_resolution FAILED after 5 retries (release_key=%s status=%s)" % (release_key, status))
    raise OperationalError(
        "Journal stamp_resolution on %s -> %s failed after 5 retries" % (release_key, status),
        None,
        None,
    )


def reopen_failed(release_key, reason, new_reason):
    """Give a settled failure a new reason, so that a person is asked about it. True when this call did it.

    Only while the row is still that failure: another grab may have taken it over.
    """
    when = _now()
    row = pipeline_journal.c
    with db.get_engine().begin() as conn:
        changed = conn.execute(
            update(pipeline_journal)
            .where(row.release_key == release_key, row.stage == FAILED)
            .where(row.fail_reason == reason, row.status == STATUS_RETRIED)
            .values(fail_reason=new_reason, status=None, updated_date=when)
        )
        if not changed.rowcount:
            return False
        found = conn.execute(select(pipeline_journal).where(row.release_key == release_key)).one()._mapping
        narrated = _emit_activity_for_won_transition(
            FAILED,
            release_key,
            {"fail_reason": new_reason},
            load_payload(found["payload_json"]),
            prior_rank=None,
            prior_issueid=found["issueid"],
            prior_provider=found["provider"],
            conn=conn,
        )
    publish_committed([narrated] if narrated else [])
    return True


def reopen_queued(release_key, reason):
    """Return a torrent that was told as waiting in its client's queue to ``snatched``. True when this call did it.

    It was never over, and has started. Only while the row is still that entry
    and nobody resolved it. The wait for a torrent that stops counts from now.
    """
    row = pipeline_journal.c
    with db.get_engine().begin() as conn:
        changed = conn.execute(
            update(pipeline_journal)
            .where(row.release_key == release_key, row.stage == FAILED, row.fail_reason == reason, row.status.is_(None))
            .values(stage=SNATCHED, stage_rank=STAGE_RANK[SNATCHED], fail_reason=None, updated_date=_now())
        )
    return bool(changed.rowcount)
