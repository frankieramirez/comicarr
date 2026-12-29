#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Daily retention sweep for the unbounded operational ledgers.

Public entrypoint: ``run_ledger_retention(now=...)``. The scheduler job id is
``ledger_retention`` (display name **Ledger Retention**). Parameters are module
constants only — no operator knobs (#464). Eligibility and delete order match
#463; journal stage/resolution predicates come from
``comicarr.app.downloads.journal``.
"""

from __future__ import annotations

import datetime
import time

from sqlalchemy import and_, delete, exists, func, or_, select, true

from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.core import logger, runtime
from comicarr.app.core.db import get_engine
from comicarr.app.core.tables import (
    acquisition_maintenance_events,
    acquisition_maintenance_leases,
    acquisition_run_items,
    acquisition_runs,
    ai_activity_log,
    nzblog,
    pipeline_journal,
    snatched,
)
from comicarr.app.downloads.journal import (
    FAILED,
    MANUAL_REVIEW,
    POST_PROCESSED,
    RESOLVED_STATUSES,
)

# Each batch is its own transaction, and other writers get their turn between two of them.
DELETE_BATCH_SIZE = 500
SMALLEST_BATCH_SIZE = 50
# A batch that held the database longer than this makes the next one smaller.
BATCH_SECONDS = 0.1
PAUSE_SECONDS = 0.05

ITEMS_AGE_DAYS = 90
ITEMS_KEEP_NEWEST = 50_000

RUNS_AGE_DAYS = 90
RUNS_KEEP_NEWEST = 2_000

JOURNAL_AGE_DAYS = 365

MAINTENANCE_AGE_DAYS = 90
MAINTENANCE_KEEP_NEWEST = 5_000

# Nothing reads a released lease. Watching one torrent leaves 17,000 a day.
LEASES_AGE_DAYS = 1

AI_AGE_DAYS = 90
AI_KEEP_NEWEST = 10_000

_NONTERMINAL_ITEM_STATES = (ItemOutcome.ACCEPTED.value, ItemOutcome.RUNNING.value)


def run_ledger_retention(now=None):
    """Run one shared daily ledger retention pass.

    Delete order (#463):

    1. Eligible terminal ``acquisition_run_items``
    2. Eligible completed ``acquisition_runs`` with zero remaining items
    3. Eligible ``pipeline_journal`` terminals
    4. ``acquisition_maintenance_events``
    5. ``ai_activity_log``
    6. Released ``acquisition_maintenance_leases``

    Rows go in short transactions, so a stop or an error keeps what is already
    deleted and the next day's pass carries on from there.

    Fail-soft: log any error and return ``None`` without raising so the process
    and scheduler stay up. Returns a per-table deleted-row summary on success.
    """
    try:
        when = _as_utc_datetime(now)
        engine = get_engine()
        summary = {
            "acquisition_run_items": 0,
            "acquisition_runs": 0,
            "pipeline_journal": 0,
            "acquisition_maintenance_events": 0,
            "ai_activity_log": 0,
            "acquisition_maintenance_leases": 0,
        }
        logger.info("[LEDGER-RETENTION] Starting sweep (now=%s)" % when.isoformat())
        summary["acquisition_run_items"] = _purge_acquisition_run_items(engine, when)
        summary["acquisition_runs"] = _purge_acquisition_runs(engine, when)
        summary["pipeline_journal"] = _purge_pipeline_journal(engine, when)
        summary["acquisition_maintenance_events"] = _purge_maintenance_events(engine, when)
        summary["ai_activity_log"] = _purge_ai_activity_log(engine, when)
        summary["acquisition_maintenance_leases"] = _purge_released_leases(engine, when)
        logger.info(
            "[LEDGER-RETENTION] Sweep %s: items=%s runs=%s journal=%s "
            "maintenance=%s ai=%s leases=%s"
            % (
                "stopped early" if runtime.current().stopping.is_set() else "complete",
                summary["acquisition_run_items"],
                summary["acquisition_runs"],
                summary["pipeline_journal"],
                summary["acquisition_maintenance_events"],
                summary["ai_activity_log"],
                summary["acquisition_maintenance_leases"],
            )
        )
        return summary
    except Exception as e:
        logger.error("[LEDGER-RETENTION] Sweep failed: %s" % e)
        return None


def _purge_acquisition_run_items(engine, when):
    age_expr = func.coalesce(acquisition_run_items.c.completed_at, acquisition_run_items.c.updated_at)
    eligible = acquisition_run_items.c.state.notin_(_NONTERMINAL_ITEM_STATES)
    # An open run counts its items again each time one of them ends.
    run_is_open = exists(
        select(1).where(
            acquisition_runs.c.run_id == acquisition_run_items.c.run_id,
            acquisition_runs.c.completed_at.is_(None),
        )
    )
    cutoff = _iso_cutoff(when, ITEMS_AGE_DAYS)
    return _batched_hybrid_delete(
        engine,
        table=acquisition_run_items,
        pk_col=acquisition_run_items.c.item_id,
        age_expr=age_expr,
        eligible_clause=eligible,
        cutoff=cutoff,
        keep_newest=ITEMS_KEEP_NEWEST,
        spared=run_is_open,
    )


def _purge_acquisition_runs(engine, when):
    age_expr = func.coalesce(acquisition_runs.c.completed_at, acquisition_runs.c.updated_at)
    has_items = exists(select(1).where(acquisition_run_items.c.run_id == acquisition_runs.c.run_id))
    eligible = and_(
        acquisition_runs.c.completed_at.isnot(None),
        ~has_items,
    )
    cutoff = _iso_cutoff(when, RUNS_AGE_DAYS)
    return _batched_hybrid_delete(
        engine,
        table=acquisition_runs,
        pk_col=acquisition_runs.c.run_id,
        age_expr=age_expr,
        eligible_clause=eligible,
        cutoff=cutoff,
        keep_newest=RUNS_KEEP_NEWEST,
    )


def _purge_pipeline_journal(engine, when):
    eligible = or_(
        pipeline_journal.c.stage == POST_PROCESSED,
        and_(
            pipeline_journal.c.stage.in_((FAILED, MANUAL_REVIEW)),
            pipeline_journal.c.status.in_(RESOLVED_STATUSES),
        ),
    )
    cutoff = _journal_cutoff(when, JOURNAL_AGE_DAYS)
    return _batched_age_only_delete(
        engine,
        table=pipeline_journal,
        pk_col=pipeline_journal.c.release_key,
        age_expr=pipeline_journal.c.updated_date,
        eligible_clause=eligible,
        cutoff=cutoff,
        keep=_rebuilt_at_start,
    )


def _rebuilt_at_start(conn, release_keys):
    """The journal rows without which a start would take their download for a lost one.

    Startup recovery opens a grab again when its ``snatched`` and ``nzblog`` rows
    say that it is on its way and the journal does not know it. Both stay behind
    after a failed download that was ignored or retried.
    """
    row = pipeline_journal.c
    ids = {
        key: {str(issue_id), key.split("|", 1)[0]}
        for key, issue_id in conn.execute(select(row.release_key, row.issueid).where(row.release_key.in_(release_keys)))
    }
    issue_ids = set().union(*ids.values())
    grabs = conn.execute(
        select(snatched.c.IssueID, snatched.c.Provider, snatched.c.Status).where(
            snatched.c.IssueID.in_(issue_ids), snatched.c.Status.in_(("Snatched", "Downloaded", "Post-Processed"))
        )
    ).all()
    finished = {(grab.IssueID, grab.Provider) for grab in grabs if grab.Status != "Snatched"}
    waiting = {grab.IssueID for grab in grabs if (grab.IssueID, grab.Provider) not in finished}
    logged = set()
    if waiting:
        names = waiting | {"S" + issue_id for issue_id in waiting}
        logged = set(conn.execute(select(nzblog.c.IssueID).where(nzblog.c.IssueID.in_(names))).scalars())
    # Recovery does not ask ``nzblog`` about a one-off.
    return {
        key
        for key, own in ids.items()
        if any(
            key.startswith("oneoff|") or issue_id in logged or "S" + issue_id in logged for issue_id in own & waiting
        )
    }


def _purge_maintenance_events(engine, when):
    cutoff = _iso_cutoff(when, MAINTENANCE_AGE_DAYS)
    return _batched_hybrid_delete(
        engine,
        table=acquisition_maintenance_events,
        pk_col=acquisition_maintenance_events.c.event_id,
        age_expr=acquisition_maintenance_events.c.created_at,
        eligible_clause=true(),
        cutoff=cutoff,
        keep_newest=MAINTENANCE_KEEP_NEWEST,
    )


def _purge_ai_activity_log(engine, when):
    cutoff = _iso_cutoff(when, AI_AGE_DAYS)
    return _batched_hybrid_delete(
        engine,
        table=ai_activity_log,
        pk_col=ai_activity_log.c.id,
        age_expr=ai_activity_log.c.timestamp,
        eligible_clause=true(),
        cutoff=cutoff,
        keep_newest=AI_KEEP_NEWEST,
    )


def _purge_released_leases(engine, when):
    """An open lease stays whatever its age: the maintenance fence waits for it."""
    leases = acquisition_maintenance_leases.c
    return _delete_in_batches(
        engine,
        table=acquisition_maintenance_leases,
        pk_col=leases.lease_id,
        expired=leases.released_at < _iso_cutoff(when, LEASES_AGE_DAYS),
        # Lease ids are random, so their order would jump all over the table.
        walk_col=leases.released_at,
    )


def _batched_hybrid_delete(engine, table, pk_col, age_expr, eligible_clause, cutoff, keep_newest, spared=None):
    """Delete eligible rows older than *cutoff* and outside the newest N, but none that *spared* selects.

    Hybrid formula (#464): delete only when
    ``eligible AND age > horizon AND not in newest N eligible (age DESC, pk DESC)``.
    """
    expired = and_(eligible_clause, age_expr < cutoff)
    if keep_newest:
        # Everything that sorts after the Nth newest row is outside the newest N.
        nth_newest = (
            select(age_expr, pk_col)
            .where(eligible_clause)
            .order_by(age_expr.desc(), pk_col.desc())
            .offset(int(keep_newest) - 1)
            .limit(1)
        )
        with engine.connect() as conn:
            last_kept = conn.execute(nth_newest).first()
        if last_kept is None or last_kept[0] is None:
            return 0
        age, pk = last_kept
        expired = and_(expired, or_(age_expr < age, and_(age_expr == age, pk_col < pk)))
    if spared is not None:
        expired = and_(expired, ~spared)
    return _delete_in_batches(engine, table, pk_col, expired)


def _batched_age_only_delete(engine, table, pk_col, age_expr, eligible_clause, cutoff, keep=None):
    """Delete eligible rows older than *cutoff* (no newest-N floor)."""
    return _delete_in_batches(engine, table, pk_col, and_(eligible_clause, age_expr < cutoff), keep=keep)


def _delete_in_batches(engine, table, pk_col, expired, walk_col=None, keep=None):
    """Delete the rows *expired* selects, a short transaction at a time, until dry or the app stops.

    Each lookup starts where the last one ended in the order of *walk_col* (the
    key, unless given), so a long sweep passes over the table once.
    ``keep(conn, keys)`` names the keys of a batch to leave alone.
    """
    walk_col = pk_col if walk_col is None else walk_col
    stopping = runtime.current().stopping
    size = smallest = min(SMALLEST_BATCH_SIZE, DELETE_BATCH_SIZE)
    reached = None
    deleted_total = 0
    while not stopping.is_set():
        candidates = select(pk_col, walk_col).where(expired).order_by(walk_col).limit(size)
        if reached is not None:
            candidates = candidates.where(pk_col > reached if walk_col is pk_col else walk_col >= reached)
        with engine.connect() as conn:
            rows = conn.execute(candidates).all()
            keys = [row[0] for row in rows]
            if keep is not None and keys:
                kept = keep(conn, keys)
                keys = [key for key in keys if key not in kept]
        if not rows:
            break
        reached = rows[-1][1]
        started = time.monotonic()
        deleted = 0
        if keys:
            with engine.begin() as conn:
                # The condition again: another thread may have reopened a row since the lookup.
                deleted = conn.execute(delete(table).where(pk_col.in_(keys), expired)).rowcount
        held = time.monotonic() - started
        deleted_total += deleted
        if len(rows) < size or (walk_col is not pk_col and not deleted):
            break
        size = max(size // 2, smallest) if held > BATCH_SECONDS else min(size * 2, DELETE_BATCH_SIZE)
        stopping.wait(max(PAUSE_SECONDS, held))
    return deleted_total


def _as_utc_datetime(now):
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if not isinstance(now, datetime.datetime):
        raise TypeError("now must be a datetime or None")
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def _iso_cutoff(when, days):
    """Cutoff string for tables that store UTC ISO timestamps."""
    return (when - datetime.timedelta(days=int(days))).isoformat()


def _journal_cutoff(when, days):
    """Cutoff for pipeline_journal.updated_date (``YYYY-MM-DD HH:MM:SS``)."""
    return (when - datetime.timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
