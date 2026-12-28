#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Issue-scoped provider collection for Interactive release search."""

from __future__ import annotations

import copy
import queue
import secrets
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field

from sqlalchemy import select

from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.core import db, logger
from comicarr.app.core.tables import comics, storyarcs
from comicarr.app.core.workers import start_background_thread
from comicarr.app.search import engine as search
from comicarr.app.search import progress, search_history
from comicarr.app.search import routes as search_routes
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import OBSERVED_LIMIT, EvaluationSession
from comicarr.app.search.evaluation_handoff import handoff_matches
from comicarr.app.search.interactive_sessions import (
    InteractiveCandidateConflict,
    claim_server_candidate,
    complete_search_session,
    create_pending_session,
    evaluation_reconstruction,
    finish_candidate_claim,
    read_session,
    release_candidate_claim,
    update_search_progress,
)
from comicarr.app.search.providers import effective_provider_plan, provider_host
from comicarr.app.series import queries as series_queries

_ENTITY_TYPES = frozenset({"issue", "annual", "story_arc_issue", "series"})
_SEARCH_MODES = frozenset({"review", "unfiltered"})
_UNFILTERED_PROVIDER_KINDS = frozenset({"newznab", "torznab"})
# At most 3 searches x 8 addresses ask at once; further searches wait their turn.
MAX_PARALLEL_SEARCHES = 3
MAX_PARALLEL_HOSTS = 8
PUBLISH_INTERVAL_SECONDS = 1
_SEARCH_SLOTS = threading.BoundedSemaphore(MAX_PARALLEL_SEARCHES)
_GRAB_LOCK = threading.Lock()
MAX_SERIES_SEARCH_TARGETS = 8
_ISSUE_NUMBER_STEP = 1000


def _series_missing_items(ctx, series_id):
    """Eligible missing issues for a series-scoped Interactive release search."""

    from comicarr.app.search.bulk import selection_from_detail
    from comicarr.app.series.service import get_comic_detail

    return selection_from_detail(get_comic_detail(ctx, series_id))


def _ordered_missing(missing):
    from comicarr.app.common.configured import issuedigits

    return sorted(
        missing or [],
        key=lambda item: (
            str(item.get("entity_type") or ""),
            issuedigits(item.get("issue_number")),
            str(item.get("entity_id") or ""),
        ),
    )


def _search_targets(missing, *, limit=MAX_SERIES_SEARCH_TARGETS):
    """Eligible missing items to query live, preferring each range start.

    Every eligible item is searched when the set fits the bound. Larger
    series keep range starts first so packs are still discovered.
    """

    from comicarr.app.common.configured import issuedigits

    ordered = _ordered_missing(missing)
    starts = []
    previous_type = None
    previous_number = None
    for item in ordered:
        number = issuedigits(item.get("issue_number"))
        entity_type = item.get("entity_type")
        if previous_type != entity_type or previous_number is None or number - previous_number > _ISSUE_NUMBER_STEP:
            starts.append(item)
            if len(starts) >= limit:
                return starts
        previous_type = entity_type
        previous_number = number
    seen = {(item["entity_type"], str(item["entity_id"])) for item in starts}
    targets = list(starts)
    for item in ordered:
        key = (item["entity_type"], str(item["entity_id"]))
        if key in seen:
            continue
        targets.append(item)
        if len(targets) >= limit:
            break
    return targets


def _resolve_entity(entity_type, entity_id):
    entity_type = str(entity_type or "").strip().lower()
    entity_id = str(entity_id or "").strip()
    if entity_type not in _ENTITY_TYPES or not entity_id:
        return None, {"success": False, "status_code": 400, "error": "Unsupported tracked item"}
    if entity_type == "series":
        row = db.select_one(select(comics).where(comics.c.ComicID == entity_id))
        if row is None:
            return None, {"success": False, "status_code": 404, "error": "Tracked item not found"}
        return {
            "entity_type": "series",
            "entity_id": entity_id,
            "series_id": entity_id,
            "comic_name": row.get("ComicName"),
        }, None
    if entity_type == "story_arc_issue":
        row = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == entity_id))
        mode = "story_arc" if row is not None else None
    else:
        row, mode, _oneoff = search._search_source_for_issue(entity_id, entity_type=entity_type)
    expected_mode = {"issue": "want", "annual": "want_ann", "story_arc_issue": "story_arc"}[entity_type]
    if row is None or mode != expected_mode:
        return None, {"success": False, "status_code": 404, "error": "Tracked item not found"}
    if entity_type in {"issue", "annual"}:
        series_id = row.get("ComicID")
    else:
        series_id = row.get("ComicID") or row.get("StoryArcID")
    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "issue_id": row.get("IssueID") if entity_type == "story_arc_issue" else entity_id,
        "series_id": series_id,
        "release_date": row.get("ReleaseDate"),
        "issue_date": row.get("IssueDate"),
        "digital_date": row.get("DigitalDate"),
    }, None


def _resolve_grab_entity(candidate):
    """Resolve the tracked item used to revalidate and hand off a candidate."""

    reconstruction = candidate.get("reconstruction") or {}
    if candidate.get("entity_type") == "series":
        anchor_type = reconstruction.get("anchor_entity_type")
        anchor_id = reconstruction.get("anchor_entity_id")
        if not anchor_type or not anchor_id:
            return None, {
                "success": False,
                "status_code": 409,
                "error": "Release candidate has no tracked issue to grab against",
            }
        return _resolve_entity(anchor_type, anchor_id)
    return _resolve_entity(candidate["entity_type"], candidate["entity_id"])


def _provider_plan(ctx, series_id=None):
    return effective_provider_plan(
        ctx.config,
        is_blocked=search_service.block_provider_check,
        override=series_queries.get_comic_provider_override(series_id),
    )


def start_search(ctx, *, actor, browser_session, entity_type, entity_id, mode=None):
    """Validate one tracked item or series, create polling state, and start collection."""

    mode = str(mode or "review").strip().lower()
    if mode not in _SEARCH_MODES:
        return {"success": False, "status_code": 400, "error": "Unsupported search mode"}
    if mode == "unfiltered" and str(entity_type or "").strip().lower() != "series":
        return {
            "success": False,
            "status_code": 400,
            "error": "Unfiltered search is only available for a series",
        }
    entity, error = _resolve_entity(entity_type, entity_id)
    if error:
        return error
    if entity["entity_type"] == "series":
        missing = _series_missing_items(ctx, entity["entity_id"])
        if not missing:
            return {
                "success": False,
                "status_code": 409,
                "status": "blocked",
                "error": "No eligible missing issues remain to search",
            }
        entity["missing"] = missing
        if mode == "unfiltered":
            entity["search_mode"] = "unfiltered"
            entity["targets"] = _ordered_missing(missing)[:1]
        else:
            entity["targets"] = _search_targets(missing)
    route_health = search_routes.route_health(ctx)
    if not route_health.get("success"):
        return {
            "success": False,
            "status_code": 409,
            "status": "blocked",
            "error": route_health.get("error") or "No complete acquisition route is ready",
            "routes": route_health.get("routes") or {},
        }
    plan = _provider_plan(ctx, entity["series_id"])
    executable = [provider for provider in plan if not provider.blocked]
    if not executable:
        return {
            "success": False,
            "status_code": 409,
            "status": "blocked",
            "error": "No enabled search provider is currently available",
        }
    initial_failures = [
        {"provider": provider.name, "code": "temporarily_blocked", "detail": "Provider is temporarily blocked"}
        for provider in plan
        if provider.blocked
    ]
    if mode == "unfiltered":
        initial_failures += [
            {
                "provider": provider.name,
                "code": "unsupported_provider",
                "detail": "This provider cannot run a single unfiltered series query",
            }
            for provider in plan
            if not provider.blocked and provider.kind not in _UNFILTERED_PROVIDER_KINDS
        ]
    provider_total = len(plan) * max(1, len(entity.get("targets") or [entity]))
    try:
        pending = create_pending_session(
            db.get_engine(),
            actor=actor,
            browser_session=browser_session,
            entity_type=entity["entity_type"],
            entity_id=entity["entity_id"],
            series_id=entity["series_id"],
            provider_total=provider_total,
            provider_failures=initial_failures,
        )
    except InteractiveCandidateConflict as e:
        return {
            "success": False,
            "status_code": 409,
            "status": "conflict",
            "error": str(e),
        }
    try:
        start_background_thread(
            _collect,
            kwargs={
                "session_id": pending["session_id"],
                "entity": entity,
                "initial_failures": initial_failures,
                "provider_total": provider_total,
                "providers": executable,
            },
            name="InteractiveReleaseSearch",
            registry=getattr(ctx, "background_workers", None),
        )
    except Exception as e:
        update_search_progress(
            db.get_engine(),
            session_id=pending["session_id"],
            state="failed",
            provider_failures=initial_failures
            + [{"provider": "Search", "code": "worker_unavailable", "detail": redact_sensitive_text(e)}],
        )
        return {"success": False, "status_code": 503, "error": "Interactive search worker is unavailable"}
    pending["success"] = True
    return pending


def _evaluation_identity(evaluation):
    reconstruction = evaluation_reconstruction(evaluation)
    return tuple(
        str(reconstruction.get(key))
        for key in (
            "provider_config_id",
            "provider_type",
            "provider_name",
            "source_kind",
            "provider_item_digest",
            "pack",
        )
    )


def _union_satisfies(existing, incoming):
    merged = list(existing.satisfies or [])
    seen = {(item["entity_type"], str(item["entity_id"])) for item in merged}
    for item in incoming.satisfies or []:
        key = (item["entity_type"], str(item["entity_id"]))
        if key in seen:
            continue
        merged.append(item)
        seen.add(key)
    existing.satisfies = merged


def _verdict_rank(evaluation):
    verdict = evaluation.verdict or {}
    if verdict.get("accepted"):
        return 0
    if verdict.get("overrideable"):
        return 1
    return 2


def _merge_series_evaluation(collected, evaluation, identity):
    existing = collected.get(identity)
    if existing is None:
        collected[identity] = evaluation
        return
    # Rejected targets can supply an override anchor, but do not prove pack coverage.
    rank = _verdict_rank(evaluation)
    existing_rank = _verdict_rank(existing)
    if rank < existing_rank:
        collected[identity] = evaluation
    elif rank == existing_rank == 0:
        _union_satisfies(existing, evaluation)


def _order_series_evaluations(collected):
    """``(identity, evaluation)`` pairs, best coverage first."""
    return sorted(
        collected.items(),
        key=lambda item: (
            0 if (item[1].verdict or {}).get("accepted") else 1,
            -len(item[1].satisfies or []),
            0 if item[1].candidate.get("pack") else 1,
        ),
    )


def _record_failure(failures, provider, code, detail):
    """Add a provider failure once; a repeat for the same provider and code is dropped.

    A search sends one request per query variant, so an unreachable provider
    would otherwise report the same failure for every variant it tried.
    """
    key = (str(provider).casefold(), str(code))
    if any((str(item.get("provider")).casefold(), str(item.get("code"))) == key for item in failures):
        return False
    failures.append({"provider": provider, "code": code, "detail": redact_sensitive_text(detail)})
    return True


@dataclass(eq=False)
class _Share:
    """One provider's part of the search for one tracked item.

    Its worker fills it in and sets ``done`` last; the collector reads it only then.
    """

    target: dict
    provider: object
    evaluator: EvaluationSession
    failures: list = field(default_factory=list)
    found: list = field(default_factory=list)
    observed: list = field(default_factory=list)
    label: str | None = None
    completed: bool = False
    error: dict | None = None
    done: bool = False


def _ask_provider(share, *, unfiltered):
    """Run the ordinary item search against one provider and keep what it found."""

    def on_complete(provider):
        share.completed = True
        share.label = provider

    def on_failure(provider, code, detail):
        share.failures.append((provider, code, detail))
        share.label = provider

    target = share.target
    try:
        with (
            search.only_provider(share.provider.name),
            search.unfiltered_series_pass() if unfiltered else nullcontext(),
            progress.report_progress(on_provider_complete=on_complete, on_provider_failure=on_failure),
        ):
            result = search.searchforissue(
                issueid=target["entity_id"],
                evaluator=share.evaluator,
                manual=True,
                entity_type=target["entity_type"] if target["entity_type"] != "story_arc_issue" else None,
            )
        if isinstance(result, dict) and result.get("status") == "IN PROGRESS":
            share.error = {"provider": "Search", "code": "search_busy", "detail": "Another search is already running"}
        for evaluation in share.evaluator.evaluations:
            if unfiltered:
                evaluation.reconstruction_hint = dict(evaluation.reconstruction_hint or {}, search_mode="unfiltered")
            share.found.append((_evaluation_identity(evaluation), evaluation))
        share.observed = share.evaluator.take_observed()
    except Exception as e:
        logger.error(
            "[INTERACTIVE-SEARCH] Collection from %s failed: %s" % (share.provider.name, redact_sensitive_text(e))
        )
        share.error = {
            "provider": share.provider.name,
            "code": "collection_failed",
            "detail": redact_sensitive_text(e),
        }
    finally:
        share.done = True


def _found_so_far(shares, *, series):
    """``(key, evaluation)`` pairs as one search asking the providers in turn would list them.

    A key names the same release in every publication of the session.
    """
    found = [item for share in shares if share.done for item in share.found]
    if not series:
        seen = Counter()
        keyed = []
        for identity, evaluation in found:
            seen[identity] += 1
            keyed.append(((identity, seen[identity]), evaluation))
        return keyed
    collected = {}
    for identity, evaluation in found:
        # Merging widens an evaluation's coverage, and the next publication merges again.
        _merge_series_evaluation(collected, copy.copy(evaluation), identity)
    return _order_series_evaluations(collected)


def _failures_so_far(initial_failures, shares):
    failures = list(initial_failures)
    for share in shares:
        if not share.done:
            continue
        for failure in share.failures:
            _record_failure(failures, *failure)
        if share.error:
            failures.append(share.error)
    return failures


def _record_history(targets, shares):
    """Save per item what all its providers returned, as one search over all of them would."""
    for target in targets:
        observed = [item for share in shares if share.target is target for item in share.observed]
        search_history.record(target.get("issue_id", target["entity_id"]), observed[:OBSERVED_LIMIT])


def _collect(*, session_id, entity, initial_failures, provider_total, providers):
    """Ask every provider, different addresses at the same time, and publish as they answer.

    Providers that share an address are asked by one worker, in the order a
    single search would ask them.
    """
    series = entity.get("entity_type") == "series"
    engine = db.get_engine()
    if series:
        missing = entity.get("missing") or []
        targets = entity.get("targets") or _search_targets(missing)
        eligible = {(item["entity_type"], str(item["entity_id"])): item for item in missing}
    else:
        targets = [entity]
    unfiltered = entity.get("search_mode") == "unfiltered"
    blocked_count = sum(1 for failure in initial_failures if failure.get("code") == "temporarily_blocked")
    blocked_offset = blocked_count * max(1, len(targets))
    shares = [
        _Share(
            target,
            provider,
            EvaluationSession(review=True, searched_item=target, eligible=eligible)
            if series
            else EvaluationSession(review=True),
        )
        for target in targets
        for provider in {provider.name: provider for provider in providers}.values()
    ]
    by_host = defaultdict(list)
    for share in shares:
        by_host[provider_host(share.provider)].append(share)

    answers = queue.SimpleQueue()
    candidate_ids = defaultdict(lambda: secrets.token_urlsafe(24))

    def ask_host(host_shares):
        for share in host_shares:
            _ask_provider(share, unfiltered=unfiltered)
            answers.put(share)

    def snapshot():
        completed = sum(1 for share in shares if share.done and share.completed)
        return {
            "session_id": session_id,
            "provider_completed": min(provider_total, completed + blocked_offset),
            "provider_failures": _failures_so_far(initial_failures, shares),
        }

    def publish(**overrides):
        found = _found_so_far(shares, series=series)
        complete_search_session(
            engine,
            **{
                **snapshot(),
                "evaluations": [evaluation for _key, evaluation in found],
                "candidate_ids": [candidate_ids[key] for key, _evaluation in found],
                **overrides,
            },
        )

    update_search_progress(engine, state="running", **snapshot())
    with (
        _SEARCH_SLOTS,
        ThreadPoolExecutor(
            max_workers=min(MAX_PARALLEL_HOSTS, max(1, len(by_host))), thread_name_prefix="InteractiveProvider"
        ) as pool,
    ):
        for host_shares in by_host.values():
            pool.submit(ask_host, host_shares)
        waiting = len(shares)
        current = None
        unpublished = False
        next_publish = 0
        while waiting:
            try:
                answer = answers.get(timeout=max(0, next_publish - time.monotonic()) if unpublished else None)
                waiting -= 1
                current = answer.label or current
                unpublished = True
            except queue.Empty:
                pass
            if waiting and unpublished and time.monotonic() >= next_publish:
                try:
                    publish(state="running", current_provider=current)
                except Exception as e:
                    logger.warn("[INTERACTIVE-SEARCH] Partial results not published: %s" % redact_sensitive_text(e))
                unpublished = False
                next_publish = time.monotonic() + PUBLISH_INTERVAL_SECONDS
    _record_history(targets, shares)
    if all(share.error for share in shares) and not any(share.found for share in shares):
        update_search_progress(engine, state="failed", **snapshot())
        return
    publish(provider_completed=provider_total)


def get_search(*, session_id, actor, browser_session):
    return read_session(
        db.get_engine(),
        session_id=session_id,
        actor=actor,
        browser_session=browser_session,
    )


def _same_candidate_identity(stored, current):
    keys = (
        "provider_config_id",
        "provider_type",
        "provider_name",
        "source_kind",
        "provider_item_digest",
        "pack",
    )
    if any(str(stored.get(key)) != str(current.get(key)) for key in keys):
        return False
    stored_id = stored.get("provider_item_id")
    return stored_id in (None, "") or str(stored_id) == str(current.get("provider_item_id"))


def _revalidate_candidate(entity, *, override_reason=None, unfiltered=False):
    evaluator = EvaluationSession(review=True, override_reason=override_reason)
    with search.unfiltered_series_pass() if unfiltered else nullcontext():
        result = search.searchforissue(
            issueid=entity["entity_id"],
            evaluator=evaluator,
            manual=True,
            entity_type=entity["entity_type"] if entity["entity_type"] != "story_arc_issue" else None,
        )
    return evaluator.evaluations, result


def _verification_info(match, entity_type):
    return {
        "foundc": {"status": False},
        "nzbprov": match["nzbprov"],
        "RSS": "no",
        "ComicName": match["ComicName"],
        "ComicID": match["ComicID"],
        "IssueID": match["IssueID"],
        "IssueNumber": match["IssueNumber"],
        "ComicYear": match["comyear"],
        "SARC": match.get("SARC"),
        "IssueArcID": match.get("IssueArcID"),
        "oneoff": match.get("oneoff", False),
        "smode": {
            "issue": "want",
            "annual": "want_ann",
            "story_arc_issue": "story_arc",
        }[entity_type],
    }


def _candidate_eligibility(entity):
    candidate = series_queries.get_search_candidate_state(
        entity["entity_id"],
        entity_type=entity["entity_type"],
    )
    if candidate is None:
        return {"status": False, "reason": "tracked item no longer exists"}
    return search.searchforissue_checker(
        entity["entity_id"],
        entity.get("release_date"),
        entity.get("issue_date"),
        entity.get("digital_date"),
        {
            "candidate": candidate,
            "entity_type": entity["entity_type"],
        },
    )


def _release_with_error(engine, candidate, *, error, status_code=409, code="candidate_changed"):
    release_candidate_claim(engine, candidate=candidate)
    return {
        "success": False,
        "status_code": status_code,
        "status": "blocked",
        "code": code,
        "error": error,
    }


def _candidate_provider(plan, candidate):
    """The planned provider a candidate came from, or None when the plan has no such name.

    The name is part of the candidate's identity, so no other provider can hold it.
    """
    name = candidate["reconstruction"].get("provider_name")
    return name if any(provider.name == name for provider in plan) else None


def grab_candidate(
    ctx,
    *,
    session_id,
    candidate_id,
    actor,
    browser_session,
    override=False,
):
    """Re-find, revalidate, and journal-handoff one owned release candidate."""

    if not _GRAB_LOCK.acquire(blocking=False):
        return {
            "success": False,
            "status_code": 409,
            "status": "blocked",
            "code": "grab_busy",
            "error": "Another release grab is already being processed",
        }
    try:
        engine = db.get_engine()
        claim = claim_server_candidate(
            engine,
            session_id=session_id,
            candidate_id=candidate_id,
            actor=actor,
            browser_session=browser_session,
        )
        if not claim["claimed"]:
            outcome = dict(claim.get("outcome") or {"status": claim["state"]})
            outcome.update({"success": claim["state"] == "submitted", "idempotent": True})
            return outcome

        candidate = claim["candidate"]
        public = candidate["public"]
        verdict = public.get("verdict") or {}
        if not verdict.get("accepted"):
            if not verdict.get("overrideable"):
                return _release_with_error(
                    engine,
                    candidate,
                    error="Release candidate cannot be overridden",
                )
            if not override:
                return _release_with_error(
                    engine,
                    candidate,
                    error="Release candidate requires an explicit override",
                    code="override_required",
                )
            override_reason = verdict.get("reason_code")
        else:
            override_reason = None

        entity, error = _resolve_grab_entity(candidate)
        if error:
            return _release_with_error(engine, candidate, error=error["error"], status_code=error["status_code"])

        eligibility = _candidate_eligibility(entity)
        if not eligibility.get("status"):
            return _release_with_error(
                engine,
                candidate,
                error="Tracked item is no longer eligible for acquisition",
                code="item_not_eligible",
            )

        route_health = search_routes.route_health(ctx)
        if not route_health.get("success"):
            return _release_with_error(
                engine,
                candidate,
                error=route_health.get("error") or "No complete acquisition route is ready",
                code="route_unavailable",
            )
        plan = _provider_plan(ctx, entity["series_id"])
        if not any(not provider.blocked for provider in plan):
            return _release_with_error(
                engine,
                candidate,
                error="No enabled search provider is currently available",
                code="provider_unavailable",
            )

        try:
            with search.only_provider(_candidate_provider(plan, candidate)):
                evaluations, search_result = _revalidate_candidate(
                    entity,
                    override_reason=override_reason,
                    unfiltered=(candidate.get("reconstruction") or {}).get("search_mode") == "unfiltered",
                )
        except Exception as e:
            logger.error("[INTERACTIVE-GRAB] Candidate revalidation failed: %s" % redact_sensitive_text(e))
            return _release_with_error(
                engine,
                candidate,
                error="Release candidate could not be revalidated",
                status_code=502,
                code="revalidation_failed",
            )
        if isinstance(search_result, dict) and search_result.get("status") == "IN PROGRESS":
            return _release_with_error(
                engine,
                candidate,
                error="Another search is already running",
                code="search_busy",
            )

        matches = [
            evaluation
            for evaluation in evaluations
            if _same_candidate_identity(
                candidate["reconstruction"],
                evaluation_reconstruction(evaluation),
            )
        ]
        handoff_candidates = handoff_matches(matches, manual_grab=True) if len(matches) == 1 else []
        if not handoff_candidates:
            return _release_with_error(
                engine,
                candidate,
                error="Release candidate is no longer uniquely available under the current provider configuration",
                code="candidate_changed",
            )

        match = handoff_candidates[0]
        info = _verification_info(match, entity["entity_type"])
        try:
            result = search.verification([match], info)
        except Exception as e:
            logger.error("[INTERACTIVE-GRAB] Handoff outcome is ambiguous: %s" % redact_sensitive_text(e))
            outcome = {
                "status": "manual_review",
                "candidate_id": candidate_id,
                "code": "handoff_outcome_ambiguous",
                "error": "Handoff outcome requires manual review",
                "status_code": 500,
            }
            finish_candidate_claim(engine, candidate=candidate, state="manual_review", outcome=outcome)
            return dict(outcome, success=False)

        found = (result or {}).get("foundc") or {}
        handoff = found.get("info") or {}
        if not found.get("status"):
            outcome = {
                "status": "failed",
                "candidate_id": candidate_id,
                "code": "handoff_rejected",
                "error": "Release handoff was not accepted",
                "status_code": 502,
            }
            finish_candidate_claim(engine, candidate=candidate, state="failed", outcome=outcome)
            return dict(outcome, success=False)

        outcome = {
            "status": "submitted",
            "candidate_id": candidate_id,
            "journal_release_key": handoff.get("journal_release_key"),
            "journal_managed": bool(handoff.get("journal_managed")),
        }
        outcome = finish_candidate_claim(engine, candidate=candidate, state="submitted", outcome=outcome)
        return dict(outcome, success=True, idempotent=False)
    finally:
        _GRAB_LOCK.release()
