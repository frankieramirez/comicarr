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

import queue
import secrets
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field

from sqlalchemy import select

from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.core import db, logger
from comicarr.app.core.tables import comics, storyarcs
from comicarr.app.core.workers import start_background_thread
from comicarr.app.search import download_limits, progress, search_history
from comicarr.app.search import engine as search
from comicarr.app.search import routes as search_routes
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import OBSERVED_LIMIT, EvaluationSession, one_per_release
from comicarr.app.search.evaluation_handoff import handoff_matches
from comicarr.app.search.interactive_sessions import (
    InteractiveCandidateConflict,
    claim_server_candidate,
    complete_search_session,
    create_pending_session,
    evaluation_reconstruction,
    finish_candidate_claim,
    lookalike_digest,
    other_candidates,
    provider_item_digest,
    provider_item_stable_digest,
    read_session,
    release_candidate_claim,
    search_is_wanted,
    stop_session,
    update_search_progress,
)
from comicarr.app.search.providers import effective_provider_plan, provider_address, provider_host
from comicarr.app.series import queries as series_queries

_ENTITY_TYPES = frozenset({"issue", "annual", "story_arc_issue", "series"})
_SEARCH_MODES = frozenset({"review", "unfiltered"})
_UNFILTERED_PROVIDER_KINDS = frozenset({"newznab", "torznab"})
# At most 3 item searches ask 8 addresses each at once. A further one waits a
# moment for its turn and then asks only 2, so searches that hang never stop it.
MAX_PARALLEL_SEARCHES = 3
MAX_PARALLEL_HOSTS = 8
PARALLEL_HOSTS_WITHOUT_TURN = 2
# Prowlarr and Jackett take requests for different indexers at the same time and
# keep the pace of each one themselves. All searches together ask one of them for
# this many, to go easy on a small server.
MAX_PARALLEL_PER_HOST = 4
MAX_SEARCH_WAIT_SECONDS = 5
# After this a search or grab goes ahead beside the one that is still asking the address.
MAX_ADDRESS_WAIT_SECONDS = 30
_SEARCH_SLOTS = threading.BoundedSemaphore(MAX_PARALLEL_SEARCHES)
_ADDRESS_LOCKS = {}
_HOST_SLOTS = {}
_GRAB_LOCK = threading.Lock()
PLACES_PER_PROVIDER = 100_000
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
        # A pack refused for its years does list the searched issue, so it is the better one to override.
        hint = evaluation.reconstruction_hint or {}
        return 1 if hint.get("pack") and verdict.get("reason_code") == "rejected.year_mismatch" else 2
    return 3


def _lists_searched_item(evaluation):
    # An annual can accept a pack that lists only issues.
    searched_id = (evaluation.reconstruction_hint or {}).get("searched_id")
    return any(str(item["entity_id"]) == searched_id for item in evaluation.satisfies or [])


def _known_identities(collected, evaluations):
    """The identity to collect each evaluation of one search under: that of an earlier search, if it has one.

    A release whose GUID is new in each answer is the one of an earlier search that looks alike. Each of
    those stands for one release of this search only, so two that look alike in one search stay two.
    """
    identities = [_evaluation_identity(evaluation) for evaluation in evaluations]
    taken = {identity for identity in identities if identity in collected}
    kept = {known: evaluation_reconstruction(other) for known, other in collected.items()}
    for place, evaluation in enumerate(evaluations):
        if identities[place] not in kept:
            current = evaluation_reconstruction(evaluation)
            alike = (known for known, other in kept.items() if known not in taken and _same_lookalike(other, current))
            identities[place] = next(alike, identities[place])
            kept.setdefault(identities[place], current)
        taken.add(identities[place])
    return identities


def _merge_series_evaluation(collected, evaluation, identity=None):
    identity = identity or _evaluation_identity(evaluation)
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
        if not _lists_searched_item(existing) and _lists_searched_item(evaluation):
            # The row stays the release that a person sees in it, also when one that looks alike joins it.
            item_id = (existing.reconstruction_hint or {}).get("provider_item_id")
            existing.reconstruction_hint = dict(evaluation.reconstruction_hint, provider_item_id=item_id)
        _union_satisfies(existing, evaluation)


def _order_series_evaluations(collected):
    evaluations = list(collected.values())
    evaluations.sort(
        key=lambda evaluation: (
            0 if (evaluation.verdict or {}).get("accepted") else 1,
            -len(evaluation.satisfies or []),
            0 if evaluation.candidate.get("pack") else 1,
        )
    )
    return evaluations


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


@contextmanager
def _address_turns(providers, scope=""):
    """Wait until no other Interactive pass is asking an address of these providers.

    A series search also takes turns under a scope of its own, one item at a time,
    so two of them do not ask their providers closer together than one does. That
    scope asks nothing itself, so it takes no place at the host.

    Held for a whole pass, so the next one on that address reads the cooldown,
    last request time and failure this one left behind. Sorted, so two passes
    over several addresses cannot wait for each other. A provider that hangs
    must not hold up later searches and grabs, so the wait has an end.
    """
    deadline = time.monotonic() + MAX_ADDRESS_WAIT_SECONDS
    with ExitStack() as held:
        addresses = sorted({provider_address(provider) for provider in providers})
        turns = [_ADDRESS_LOCKS.setdefault((scope, address), threading.Lock()) for address in addresses]
        if not scope:
            for host in sorted({provider_host(provider) for provider in providers}):
                turns.append(_HOST_SLOTS.setdefault(host, threading.BoundedSemaphore(MAX_PARALLEL_PER_HOST)))
        for turn in turns:
            if turn.acquire(timeout=max(0, deadline - time.monotonic())):
                held.callback(turn.release)
        yield


@contextmanager
def _parallel_hosts():
    """How many addresses a search may ask at the same time."""
    turn = _SEARCH_SLOTS.acquire(timeout=MAX_SEARCH_WAIT_SECONDS)
    try:
        yield MAX_PARALLEL_HOSTS if turn else PARALLEL_HOSTS_WITHOUT_TURN
    finally:
        if turn:
            _SEARCH_SLOTS.release()


@dataclass(eq=False)
class _Share:
    """What one provider contributes to an item search.

    Only its worker writes it until the collector takes it from the queue.
    """

    position: int
    name: str | None
    providers: list
    evaluator: EvaluationSession = field(default_factory=lambda: EvaluationSession(review=True))
    failures: list = field(default_factory=list)
    found: list = field(default_factory=list)
    searched: bool = False
    crashed: bool = False


def _shares(providers):
    """One share per provider, or a single one for all when two of them have the same name."""
    names = [provider.name for provider in providers]
    if len(set(names)) < len(names):
        return [_Share(0, None, list(providers))]
    return [_Share(position, provider.name, [provider]) for position, provider in enumerate(providers)]


def _ask_share(entity, share, wanted, unfiltered=False):
    """Run the ordinary item search against one share's provider.

    ``wanted`` is asked once the address is free: the wait for it can be long
    enough for the person to start the search again.
    """
    try:
        with (
            _address_turns(share.providers),
            search.only_provider(share.name),
            search.unfiltered_series_pass() if unfiltered else nullcontext(),
            progress.report_progress(on_provider_failure=lambda *failure: share.failures.append(failure)),
        ):
            if not wanted():
                return
            result = search.searchforissue(
                issueid=entity["entity_id"],
                evaluator=share.evaluator,
                manual=True,
                entity_type=entity["entity_type"] if entity["entity_type"] != "story_arc_issue" else None,
            )
        # A dict says why nothing was asked, as when the provider was blocked meanwhile.
        share.searched = result is not None and not isinstance(result, dict)
    except Exception as e:
        logger.error("[INTERACTIVE-SEARCH] Collection failed: %s" % redact_sensitive_text(e))
        share.failures.append((share.name or "Search", "collection_failed", str(e)))
        share.crashed = True
    # A release keeps the id and the place it is first published with.
    share.found = [
        (secrets.token_urlsafe(24), share.position * PLACES_PER_PROVIDER + index, evaluation)
        for index, evaluation in enumerate(one_per_release(share.evaluator.evaluations))
    ]


def _save_history(item_id, shares):
    """Save the search history of one item once all its shares have answered."""
    observed = [item for share in shares for item in share.evaluator.take_observed()]
    # A search over all providers at once has saved its own history.
    if observed or any(share.searched and share.name is not None for share in shares):
        search_history.record(item_id, observed[:OBSERVED_LIMIT])


def _collect(*, session_id, entity, initial_failures, provider_total, providers):
    """Ask different addresses at the same time and publish what each provider found.

    Providers on one address are asked by one worker, in provider order. The
    indexers of one Prowlarr or Jackett share a few workers. A series search asks
    for up to eight items, so it keeps asking its providers one after another: at
    the same time, each would get those searches back to back, and an indexer that
    limits its request rate would refuse the later ones.
    """
    if entity.get("entity_type") == "series":
        _collect_series(
            session_id=session_id,
            entity=entity,
            initial_failures=initial_failures,
            provider_total=provider_total,
            providers=providers,
        )
        return
    engine = db.get_engine()
    shares = _shares(providers)
    by_host = defaultdict(lambda: defaultdict(list))
    for share in shares:
        provider = share.providers[0]
        by_host[provider_host(provider)][provider_address(provider)].append(share)
    # Every host gets its first worker before any host gets a second one.
    waiting = [deque(by_address.values()) for by_address in by_host.values()]
    workers = [in_turns for nth in range(MAX_PARALLEL_PER_HOST) for in_turns in waiting if len(in_turns) > nth]
    answers = queue.SimpleQueue()
    answered = []
    # Set when the session expired or the person started the search again.
    unwanted = threading.Event()

    def wanted():
        if not search_is_wanted(engine, session_id):
            unwanted.set()
        return not unwanted.is_set()

    def ask_host(in_turns):
        while True:
            try:
                in_turn = in_turns.popleft()
            except IndexError:
                return
            for share in in_turn:
                try:
                    if not unwanted.is_set():
                        _ask_share(entity, share, wanted)
                finally:
                    answers.put(share)

    def progress_so_far():
        failures = list(initial_failures)
        for share in answered:
            for failure in share.failures:
                _record_failure(failures, *failure)
        return {
            "session_id": session_id,
            "provider_completed": min(provider_total, len(answered) + len(initial_failures)),
            "provider_failures": failures,
        }

    def publish(**changes):
        found = [item for share in answered for item in share.found]
        return complete_search_session(
            engine,
            **{
                **progress_so_far(),
                "evaluations": [evaluation for _id, _place, evaluation in found],
                "places": [(candidate_id, place) for candidate_id, place, _evaluation in found],
                **changes,
            },
        )

    update_search_progress(engine, state="running", **progress_so_far())
    with (
        _parallel_hosts() as at_once,
        ThreadPoolExecutor(max_workers=min(at_once, len(workers)), thread_name_prefix="InteractiveProvider") as pool,
    ):
        for in_turns in workers:
            pool.submit(ask_host, in_turns)
        while len(answered) < len(shares):
            share = answers.get()
            answered.append(share)
            answered.sort(key=lambda share: share.position)
            if len(answered) < len(shares) and answers.empty():
                try:
                    if not publish(state="running", current_provider=share.providers[-1].execution_name):
                        unwanted.set()
                except Exception as e:
                    logger.warn("[INTERACTIVE-SEARCH] Partial results not published: %s" % redact_sensitive_text(e))
    if unwanted.is_set():
        return
    if all(share.crashed for share in shares):
        update_search_progress(engine, state="failed", **progress_so_far())
        return
    _save_history(entity.get("issue_id", entity["entity_id"]), shares)
    publish(provider_completed=provider_total)


def _collect_series(*, session_id, entity, initial_failures, provider_total, providers):
    """Search up to eight items, one provider after another, and publish after each answer.

    The order and the pace of the requests are those of one search over all
    providers for each item in turn, and so is the final list.
    """
    engine = db.get_engine()
    missing = entity.get("missing") or []
    targets = entity.get("targets") or _search_targets(missing)
    eligible = {(item["entity_type"], str(item["entity_id"])): item for item in missing}
    unfiltered = entity.get("search_mode") == "unfiltered"
    blocked_count = sum(1 for failure in initial_failures if failure.get("code") == "temporarily_blocked")
    completed = blocked_count * max(1, len(targets))
    asks = [(target, _shares(providers)) for target in targets]
    in_turn = [share for _target, shares in asks for share in shares]
    failures = list(initial_failures)
    collected = {}
    candidate_ids = defaultdict(lambda: secrets.token_urlsafe(24))
    published = 0

    def progress_so_far():
        asking = next(iter(in_turn), None)
        return {
            "session_id": session_id,
            "provider_completed": min(provider_total, completed),
            "provider_failures": failures,
            "current_provider": asking and asking.providers[0].execution_name,
        }

    def publish(**changes):
        nonlocal published
        identities = {id(evaluation): identity for identity, evaluation in collected.items()}
        evaluations = _order_series_evaluations(collected)
        # A claimed row keeps its place, so each list starts after the one before it.
        first = published * PLACES_PER_PROVIDER
        published += 1
        return complete_search_session(
            engine,
            **{
                **progress_so_far(),
                "evaluations": evaluations,
                "places": [
                    (candidate_ids[identities[id(evaluation)]], first + index)
                    for index, evaluation in enumerate(evaluations)
                ],
                "rewrite": True,
                **changes,
            },
        )

    def is_wanted():
        return search_is_wanted(engine, session_id)

    update_search_progress(engine, state="running", **progress_so_far())
    for target, shares in asks:
        with _address_turns(providers, "series"):
            for share in shares:
                share.evaluator = EvaluationSession(review=True, searched_item=target, eligible=eligible)
                _ask_share(target, share, is_wanted, unfiltered)
                in_turn.pop(0)
                known = len(failures)
                for failure in share.failures:
                    _record_failure(failures, *failure)
                evaluations = one_per_release(share.evaluator.evaluations)
                for evaluation in evaluations:
                    evaluation.reconstruction_hint = dict(
                        evaluation.reconstruction_hint or {},
                        searched_id=str(target["entity_id"]),
                        **({"search_mode": "unfiltered"} if unfiltered else {}),
                    )
                identities = _known_identities(collected, evaluations)
                for identity, evaluation in zip(identities, evaluations, strict=True):
                    before = collected.get(identity)
                    _merge_series_evaluation(collected, evaluation, identity)
                    if before is not None and collected[identity] is not before:
                        # It has another verdict and goes to another issue now. A person who
                        # still looks at the earlier row did not agree to that.
                        candidate_ids.pop(identity, None)
                if not share.crashed:
                    completed += len(share.providers)
                if not in_turn:
                    break
                try:
                    if evaluations or len(failures) > known:
                        going_on = publish(state="running")
                    else:
                        going_on = update_search_progress(engine, state="running", **progress_so_far())
                    if not going_on:
                        return
                except Exception as e:
                    logger.warn("[INTERACTIVE-SEARCH] Partial results not published: %s" % redact_sensitive_text(e))
        _save_history(target["entity_id"], shares)
    if not collected and all(share.crashed for _target, shares in asks for share in shares):
        update_search_progress(engine, state="failed", **progress_so_far())
        return
    publish(provider_completed=provider_total)


def stop_search(*, session_id, actor, browser_session):
    """Ask no further provider for a search whose results nobody is looking at any more."""
    stop_session(db.get_engine(), session_id=session_id, actor=actor, browser_session=browser_session)


def get_search(*, session_id, actor, browser_session):
    return read_session(
        db.get_engine(),
        session_id=session_id,
        actor=actor,
        browser_session=browser_session,
    )


def _same_provider(stored, current):
    keys = ("provider_config_id", "provider_type", "provider_name", "source_kind", "pack")
    return all(str(stored.get(key)) == str(current.get(key)) for key in keys)


def _same_release(stored, current):
    """The same release under a GUID whose query changed, as with a token that is new in each answer."""
    digest = stored.get("release_digest")
    return bool(digest) and digest == current.get("release_digest") and _same_provider(stored, current)


def _same_candidate_identity(stored, current):
    if not _same_provider(stored, current):
        return False
    if str(stored.get("provider_item_digest")) != str(current.get("provider_item_digest")):
        return False
    stored_id = stored.get("provider_item_id")
    return stored_id in (None, "") or str(stored_id) == str(current.get("provider_item_id"))


def _same_lookalike(stored, current):
    """The same title and size from the same Newznab or Torznab provider, whose GUID is new in each answer."""
    digest = stored.get("lookalike_digest")
    feed = stored.get("provider_type") in ("newznab", "torznab")
    return bool(digest) and feed and digest == current.get("lookalike_digest") and _same_provider(stored, current)


def _lookalike(engine, candidate):
    """The title and size to find the chosen release by, unless another result of its search has the same."""
    stored = candidate.get("reconstruction") or {}
    if not _same_lookalike(stored, stored):
        return None
    try:
        twin = any(_same_lookalike(stored, other) for other in other_candidates(engine, candidate))
    except Exception as e:
        # The release can still have its GUID, which needs no other result.
        logger.warn("[INTERACTIVE-GRAB] Other results of the search not read: %s" % redact_sensitive_text(e))
        return None
    return None if twin else stored["lookalike_digest"]


def _revalidate_candidate(
    entity, *, override_reason=None, item_digest=None, stable_digest=None, lookalike=None, unfiltered=False
):
    # Overriding every release could accept another one first, and a GetComics search stops there.
    evaluator = EvaluationSession(
        review=True,
        override_reason=override_reason,
        overridden=lambda item_id, candidate: (
            provider_item_digest(item_id) == item_digest
            or (stable_digest is not None and provider_item_stable_digest(item_id) == stable_digest)
            or (lookalike is not None and lookalike_digest(item_id, candidate) == lookalike)
        ),
    )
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
            lookalike = _lookalike(engine, candidate)
            asked = _candidate_provider(plan, candidate)
            with (
                _address_turns([provider for provider in plan if asked in (None, provider.name)]),
                search.only_provider(asked),
            ):
                evaluations, search_result = _revalidate_candidate(
                    entity,
                    override_reason=override_reason,
                    item_digest=(candidate.get("reconstruction") or {}).get("provider_item_digest"),
                    stable_digest=(candidate.get("reconstruction") or {}).get("provider_item_stable_digest"),
                    lookalike=lookalike,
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

        offered = [(evaluation, evaluation_reconstruction(evaluation)) for evaluation in evaluations]
        stored = candidate["reconstruction"]
        matches = [evaluation for evaluation, current in offered if _same_candidate_identity(stored, current)]
        if not matches:
            matches = [evaluation for evaluation, current in offered if _same_release(stored, current)]
        if not matches and lookalike:
            matches = one_per_release(evaluation for evaluation, current in offered if _same_lookalike(stored, current))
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
        if not found.get("status") and found.get("download_limited"):
            return _release_with_error(
                engine,
                candidate,
                error="The indexer's download limit is reached, so it refused the download for now",
                status_code=502,
                code=download_limits.REASON,
            )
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
