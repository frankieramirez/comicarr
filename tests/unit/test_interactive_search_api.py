#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Collection and polling contracts for issue-scoped Interactive search."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select

from comicarr.app.core import runtime
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.security import COOKIE_NAME, require_session
from comicarr.app.core.tables import interactive_search_sessions, metadata
from comicarr.app.search import interactive, progress
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import ReleaseCandidateEvaluation
from comicarr.app.search.interactive_sessions import (
    InteractiveSearchAuthorizationError,
    InteractiveSearchExpired,
    create_session,
    read_server_candidate,
    read_session,
)
from comicarr.app.search.providers import ProviderCandidate
from comicarr.app.search.router import router

GETCOMICS = ProviderCandidate("DDL(GetComics)", "ddl", "DDL(GetComics)")
INDEXER = ProviderCandidate("Indexer", "newznab", "newznab: Indexer", ("Indexer", "https://indexer.invalid/"))


def _collect_evaluations(monkeypatch, session, evaluations):
    values = iter(evaluations)
    with monkeypatch.context() as patch:
        patch.setattr(session, "_evaluate_entry", lambda *_args: next(values))
        session.evaluate([None] * len(evaluations), {}).selected


def _config(**overrides):
    values = {
        "ENABLE_DDL": True,
        "ENABLE_GETCOMICS": True,
        "ENABLE_EXTERNAL_SERVER": False,
        "EXPERIMENTAL": False,
        "NEWZNAB": False,
        "EXTRA_NEWZNABS": [],
        "ENABLE_TORRENT_SEARCH": False,
        "ENABLE_32P": False,
        "ENABLE_PUBLIC": False,
        "ENABLE_TORZNAB": False,
        "EXTRA_TORZNABS": [],
        "PROVIDER_ORDER": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    value = create_engine("sqlite:///%s" % (tmp_path / "interactive-api.db"))
    metadata.create_all(value)
    monkeypatch.setattr(interactive.db, "get_engine", lambda: value)
    monkeypatch.setattr(runtime.current(), "provider_blocklist", [])
    monkeypatch.setattr(search_service, "block_provider_check", lambda _name: False)
    monkeypatch.setattr(interactive.search_routes, "route_health", lambda _ctx: {"success": True, "routes": {}})
    yield value
    value.dispose()


def _evaluation(title="Candidate"):
    return ReleaseCandidateEvaluation(
        candidate={
            "title": title,
            "provider": "DDL(GetComics)",
            "source_kind": "ddl",
            "published_at": None,
            "size_bytes": None,
            "pack": False,
            "metrics": {},
        },
        verdict={
            "status": "accepted",
            "accepted": True,
            "overrideable": False,
            "reason_code": "accepted.issue",
            "reasons": [{"code": "accepted.issue", "message": "Accepted issue match"}],
            "match_kind": "standard",
        },
        reconstruction_hint={
            "provider_config_id": 200,
            "provider_type": "ddl",
            "provider_item_id": "item-1",
        },
    )


def _handoff_evaluation(title="Candidate"):
    evaluation = _evaluation(title)
    evaluation._handoff = {
        "ComicName": "Example",
        "ComicID": "series-1",
        "IssueID": "tracked-1",
        "ComicVolume": None,
        "IssueNumber": "1",
        "IssueDate": "2026-08-11",
        "comyear": "2026",
        "pack": False,
        "pack_numbers": None,
        "pack_issuelist": None,
        "modcomicname": "Example",
        "oneoff": False,
        "nzbprov": "DDL(GetComics)",
        "provider": "DDL(GetComics)",
        "nzbtitle": title,
        "nzbid": "item-1",
        "link": "https://provider.invalid/private",
        "pubdate": None,
        "size": None,
        "tmpprov": "DDL(GetComics)",
        "kind": "ddl",
        "SARC": None,
        "booktype": "Print",
        "IssueArcID": None,
        "newznab": None,
        "torznab": None,
        "downloadit": False,
        "ComicTitle": title,
        "entry": {"id": "item-1", "link": "https://provider.invalid/private"},
        "provider_stat": {"id": 200, "type": "ddl", "active": True, "hits": 0},
    }
    return evaluation


@pytest.fixture
def api_client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_session] = lambda: "alice"
    app.dependency_overrides[get_context] = lambda: AppContext(config=_config())
    client = TestClient(app)
    client.cookies.set(COOKIE_NAME, "browser-cookie")
    return client


def test_start_endpoint_binds_actor_and_browser_cookie(api_client, monkeypatch):
    captured = {}

    def start(_ctx, **kwargs):
        captured.update(kwargs)
        return {"success": True, "session_id": "opaque", "state": "queued"}

    monkeypatch.setattr(interactive, "start_search", start)

    response = api_client.post(
        "/api/search/interactive",
        json={"entity_type": "annual", "entity_id": "annual-1"},
    )

    assert response.status_code == 202
    assert response.json()["session_id"] == "opaque"
    assert captured == {
        "actor": "alice",
        "browser_session": "browser-cookie",
        "entity_type": "annual",
        "entity_id": "annual-1",
        "mode": None,
    }


def test_poll_endpoint_never_exposes_private_reconstruction(api_client, monkeypatch):
    monkeypatch.setattr(
        interactive,
        "get_search",
        lambda **_kwargs: {
            "session_id": "opaque",
            "state": "complete",
            "provider_failures": [],
            "candidates": [{"candidate_id": "candidate", "candidate": {"title": "Safe"}}],
        },
    )

    response = api_client.get("/api/search/interactive/opaque")

    assert response.status_code == 200
    assert "reconstruction" not in response.text


@pytest.mark.parametrize("error", [None, InteractiveSearchAuthorizationError, InteractiveSearchExpired])
def test_stop_endpoint_binds_the_owner_and_never_fails_on_a_gone_session(api_client, monkeypatch, error):
    captured = {}

    def stop(**kwargs):
        captured.update(kwargs)
        if error:
            raise error("gone")

    monkeypatch.setattr(interactive, "stop_search", stop)

    response = api_client.delete("/api/search/interactive/opaque")

    assert response.status_code == 200
    assert captured == {"session_id": "opaque", "actor": "alice", "browser_session": "browser-cookie"}


def test_grab_endpoint_binds_owner_and_explicit_override(api_client, monkeypatch):
    captured = {}

    def grab(_ctx, **kwargs):
        captured.update(kwargs)
        return {"success": True, "status": "submitted"}

    monkeypatch.setattr(interactive, "grab_candidate", grab)
    response = api_client.post(
        "/api/search/interactive/session-1/candidates/candidate-1/grab",
        json={"override": True},
    )

    assert response.status_code == 200
    assert captured == {
        "session_id": "session-1",
        "candidate_id": "candidate-1",
        "actor": "alice",
        "browser_session": "browser-cookie",
        "override": True,
    }


def test_grab_returns_busy_instead_of_waiting_on_a_concurrent_grab():
    acquired = interactive._GRAB_LOCK.acquire(blocking=False)
    assert acquired, "test requires the grab lock to be free"
    try:
        result = interactive.grab_candidate(
            None,
            session_id="session-1",
            candidate_id="candidate-1",
            actor="alice",
            browser_session="browser-cookie",
        )
    finally:
        interactive._GRAB_LOCK.release()

    assert result == {
        "success": False,
        "status_code": 409,
        "status": "blocked",
        "code": "grab_busy",
        "error": "Another release grab is already being processed",
    }


def _record_event_loop_presence(observed):
    try:
        asyncio.get_running_loop()
        observed["on_event_loop"] = True
    except RuntimeError:
        observed["on_event_loop"] = False


def test_grab_endpoint_runs_service_off_the_event_loop(api_client, monkeypatch):
    observed = {}

    def grab(_ctx, **_kwargs):
        _record_event_loop_presence(observed)
        return {"success": True, "status": "submitted"}

    monkeypatch.setattr(interactive, "grab_candidate", grab)

    response = api_client.post(
        "/api/search/interactive/session-1/candidates/candidate-1/grab",
        json={},
    )

    assert response.status_code == 200
    assert observed["on_event_loop"] is False


def test_start_endpoint_runs_service_off_the_event_loop(api_client, monkeypatch):
    observed = {}

    def start(_ctx, **_kwargs):
        _record_event_loop_presence(observed)
        return {"success": True, "session_id": "opaque", "state": "queued"}

    monkeypatch.setattr(interactive, "start_search", start)

    response = api_client.post(
        "/api/search/interactive",
        json={"entity_type": "issue", "entity_id": "issue-1"},
    )

    assert response.status_code == 202
    assert observed["on_event_loop"] is False


@pytest.mark.parametrize(
    ("entity_type", "mode"),
    [("issue", "want"), ("annual", "want_ann"), ("story_arc_issue", "story_arc")],
)
def test_start_validates_supported_tracked_items_and_returns_polling_resource(engine, monkeypatch, entity_type, mode):
    monkeypatch.setattr(
        interactive.search,
        "_search_source_for_issue",
        lambda *_args, **_kwargs: ({"ComicID": "series-1", "StoryArcID": "arc-1"}, mode, False),
    )
    if entity_type == "story_arc_issue":
        monkeypatch.setattr(
            interactive.db,
            "select_one",
            lambda _stmt: {"ComicID": "series-1", "StoryArcID": "arc-1"},
        )
    worker = {}

    def capture(target, **kwargs):
        worker.update({"target": target, **kwargs})

    monkeypatch.setattr(interactive, "start_background_thread", capture)

    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type=entity_type,
        entity_id="tracked-1",
    )

    assert result["success"] is True
    assert result["state"] == "queued"
    assert result["progress"] == {
        "provider_total": 1,
        "provider_completed": 0,
        "current_provider": None,
    }
    assert result["candidates"] == []
    assert worker["target"] is interactive._collect
    assert worker["kwargs"]["entity"]["entity_type"] == entity_type


def test_start_rejects_mismatched_or_missing_entity(engine, monkeypatch):
    monkeypatch.setattr(
        interactive.search,
        "_search_source_for_issue",
        lambda *_args, **_kwargs: ({"ComicID": "series-1"}, "want_ann", False),
    )

    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
    )

    assert result == {"success": False, "status_code": 404, "error": "Tracked item not found"}


def test_start_reports_blocked_when_no_provider_can_collect(engine, monkeypatch):
    monkeypatch.setattr(
        interactive.search,
        "_search_source_for_issue",
        lambda *_args, **_kwargs: ({"ComicID": "series-1"}, "want", False),
    )

    result = interactive.start_search(
        AppContext(config=_config(ENABLE_DDL=False, ENABLE_GETCOMICS=False)),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
    )

    assert result["status_code"] == 409
    assert result["status"] == "blocked"


def test_start_exposes_sanitized_route_health_block(engine, monkeypatch):
    monkeypatch.setattr(
        interactive.search,
        "_search_source_for_issue",
        lambda *_args, **_kwargs: ({"ComicID": "series-1"}, "want", False),
    )
    monkeypatch.setattr(
        interactive.search_routes,
        "route_health",
        lambda _ctx: {
            "success": False,
            "error": "client_not_ready",
            "routes": {"nzb": {"ready": False, "reason": "client_not_ready"}},
        },
    )

    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
    )

    assert result["status_code"] == 409
    assert result["error"] == "client_not_ready"
    assert result["routes"]["nzb"]["reason"] == "client_not_ready"


def test_worker_collects_every_evaluation_without_auto_snatch(engine, monkeypatch):
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        series_id="series-1",
        provider_total=2,
    )
    calls = []
    asked = []

    def manual_search(**kwargs):
        calls.append(kwargs)
        provider = interactive.search._ONLY_PROVIDER.get()
        asked.append(provider)
        if provider == "DDL(GetComics)":
            kwargs["evaluator"].evaluations.extend([_evaluation("First")])
        else:
            progress.report_provider_failure(
                "Indexer",
                "request_error",
                "https://user:pass@example.invalid/api?apikey=secret",
            )
        progress.report_provider_complete(provider)
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    interactive._collect(
        session_id=pending["session_id"],
        entity={"entity_type": "issue", "entity_id": "tracked-1", "series_id": "series-1"},
        initial_failures=[],
        provider_total=2,
        providers=[GETCOMICS, INDEXER],
    )

    result = read_session(
        engine,
        session_id=pending["session_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    assert all(call.pop("evaluator").review is True for call in calls)
    assert calls == [{"issueid": "tracked-1", "manual": True, "entity_type": "issue"}] * 2
    assert sorted(asked) == ["DDL(GetComics)", "Indexer"]
    assert result["state"] == "complete"
    assert result["progress"]["provider_completed"] == 2
    assert result["candidates"][0]["candidate"]["title"] == "First"
    assert result["provider_failures"][0]["code"] == "request_error"
    assert "secret" not in str(result)
    assert "https://" not in str(result)


def test_worker_failure_is_terminal_and_credential_safe(engine, monkeypatch):
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        provider_total=1,
    )
    monkeypatch.setattr(
        interactive.search,
        "searchforissue",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("https://host/api?token=secret")),
    )

    interactive._collect(
        session_id=pending["session_id"],
        entity={"entity_type": "issue", "entity_id": "tracked-1", "series_id": "series-1"},
        initial_failures=[],
        provider_total=1,
        providers=[GETCOMICS],
    )

    with engine.connect() as conn:
        row = conn.execute(select(interactive_search_sessions)).mappings().one()
    assert row["state"] == "failed"
    assert "secret" not in row["provider_failures_json"]
    assert "https://" not in row["provider_failures_json"]


def test_grab_refinds_exact_candidate_handoffs_once_and_replays(engine, monkeypatch):
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        series_id="series-1",
        evaluations=[_handoff_evaluation()],
    )
    candidate_id = created["candidates"][0]["candidate_id"]
    monkeypatch.setattr(
        interactive,
        "_resolve_entity",
        lambda entity_type, entity_id: (
            {"entity_type": entity_type, "entity_id": entity_id, "series_id": "series-1"},
            None,
        ),
    )
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    searches = []

    def manual_search(**kwargs):
        searches.append(kwargs)
        kwargs["evaluator"].evaluations.extend([_handoff_evaluation()])
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)
    handoffs = []

    def verify(matches, info):
        handoffs.append((matches, info))
        info["foundc"] = {
            "status": True,
            "info": {"journal_release_key": "release-1", "journal_managed": True},
        }
        return info

    monkeypatch.setattr(interactive.search, "verification", verify)
    kwargs = {
        "session_id": created["session_id"],
        "candidate_id": candidate_id,
        "actor": "alice",
        "browser_session": "browser-cookie",
    }

    first = interactive.grab_candidate(AppContext(config=_config()), **kwargs)
    replay = interactive.grab_candidate(AppContext(config=_config()), **kwargs)

    assert first == {
        "status": "submitted",
        "candidate_id": candidate_id,
        "journal_release_key": "release-1",
        "journal_managed": True,
        "success": True,
        "idempotent": False,
    }
    assert replay["success"] is True
    assert replay["idempotent"] is True
    assert len(searches) == 1
    assert len(handoffs) == 1
    assert handoffs[0][0][0]["downloadit"] is True


def test_a_grab_refused_by_the_download_limit_says_so_and_can_be_repeated(engine, monkeypatch):
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        series_id="series-1",
        evaluations=[_handoff_evaluation()],
    )
    entity = {"entity_type": "issue", "entity_id": "tracked-1", "series_id": "series-1"}
    monkeypatch.setattr(interactive, "_resolve_entity", lambda *_args: (entity, None))
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    monkeypatch.setattr(
        interactive.search,
        "searchforissue",
        lambda **kwargs: kwargs["evaluator"].evaluations.extend([_handoff_evaluation()]) or [],
    )
    answers = iter(({"status": False, "download_limited": True}, {"status": True, "info": {}}))
    monkeypatch.setattr(interactive.search, "verification", lambda _matches, _info: {"foundc": next(answers)})
    kwargs = {
        "session_id": created["session_id"],
        "candidate_id": created["candidates"][0]["candidate_id"],
        "actor": "alice",
        "browser_session": "browser-cookie",
    }

    refused = interactive.grab_candidate(AppContext(config=_config()), **kwargs)
    again = interactive.grab_candidate(AppContext(config=_config()), **kwargs)

    assert (refused["success"], refused["code"]) == (False, "download_limit_reached")
    assert "download limit" in refused["error"]
    assert again["success"] is True


def test_grab_fails_closed_when_candidate_identity_changes(engine, monkeypatch):
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        evaluations=[_handoff_evaluation()],
    )
    monkeypatch.setattr(
        interactive,
        "_resolve_entity",
        lambda entity_type, entity_id: (
            {"entity_type": entity_type, "entity_id": entity_id, "series_id": "series-1"},
            None,
        ),
    )
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})

    def changed_search(**_kwargs):
        changed = _handoff_evaluation()
        changed._handoff["nzbid"] = "different-item"
        changed.reconstruction_hint["provider_item_id"] = "different-item"
        _kwargs["evaluator"].evaluations.extend([changed])
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", changed_search)
    result = interactive.grab_candidate(
        AppContext(config=_config()),
        session_id=created["session_id"],
        candidate_id=created["candidates"][0]["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )

    assert result["success"] is False
    assert result["code"] == "candidate_changed"


def _indexer_evaluation(guid, title="Example 001 (2026)", size=1000):
    evaluation = _handoff_evaluation(title)
    evaluation.candidate.update(size_bytes=size, published_at="Wed, 10 Jun 2026 12:00:00 +0000")
    evaluation.reconstruction_hint["provider_item_id"] = guid
    return evaluation


GUID = "https://indexer.invalid/dl/abc?tok=%s"


@pytest.mark.parametrize(
    "offered, grabbed",
    [
        ([_indexer_evaluation(GUID % 2)], True),
        ([_indexer_evaluation(GUID % 2, size=2000)], False),
        ([_indexer_evaluation(GUID % 2, title="Example 001 (2026) repack")], False),
        ([_indexer_evaluation("https://indexer.invalid/dl/xyz?tok=2")], False),
        ([_indexer_evaluation(GUID % 2), _indexer_evaluation(GUID % 3)], False),
    ],
    ids=["new token", "other size", "other title", "other release", "two alike"],
)
def test_a_new_token_in_the_guid_does_not_stop_the_grab(engine, monkeypatch, offered, grabbed):
    """#1816"""
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        evaluations=[_indexer_evaluation(GUID % 1)],
    )
    monkeypatch.setattr(
        interactive,
        "_resolve_entity",
        lambda entity_type, entity_id: (
            {"entity_type": entity_type, "entity_id": entity_id, "series_id": "series-1"},
            None,
        ),
    )
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    monkeypatch.setattr(
        interactive.search, "searchforissue", lambda **kwargs: kwargs["evaluator"].evaluations.extend(offered) or []
    )
    monkeypatch.setattr(
        interactive.search, "verification", lambda _matches, info: dict(info, foundc={"status": True, "info": {}})
    )
    result = interactive.grab_candidate(
        AppContext(config=_config()),
        session_id=created["session_id"],
        candidate_id=created["candidates"][0]["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )

    assert result["success"] is grabbed, result


def test_grab_requires_and_revalidates_explicit_candidate_override(engine, monkeypatch):
    rejected = _evaluation("Candidate REPACK")
    rejected.verdict.update(
        {
            "status": "rejected",
            "accepted": False,
            "overrideable": True,
            "reason_code": "ignored.search_word",
            "match_kind": "none",
        }
    )
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="tracked-1",
        evaluations=[rejected],
    )
    candidate_id = created["candidates"][0]["candidate_id"]
    monkeypatch.setattr(
        interactive,
        "_resolve_entity",
        lambda entity_type, entity_id: (
            {"entity_type": entity_type, "entity_id": entity_id, "series_id": "series-1"},
            None,
        ),
    )
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    kwargs = {
        "session_id": created["session_id"],
        "candidate_id": candidate_id,
        "actor": "alice",
        "browser_session": "browser-cookie",
    }

    required = interactive.grab_candidate(AppContext(config=_config()), **kwargs)
    assert required["code"] == "override_required"

    reasons = []

    def revalidate(_entity, *, override_reason=None, **_kwargs):
        reasons.append(override_reason)
        return [_handoff_evaluation("Candidate REPACK")], []

    monkeypatch.setattr(interactive, "_revalidate_candidate", revalidate)

    def verify(_matches, info):
        info["foundc"] = {"status": True, "info": {"journal_release_key": "release-override"}}
        return info

    monkeypatch.setattr(interactive.search, "verification", verify)
    result = interactive.grab_candidate(AppContext(config=_config()), override=True, **kwargs)

    assert result["status"] == "submitted"
    assert reasons == ["ignored.search_word"]


def _missing_items():
    return [
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
        {"entity_type": "issue", "entity_id": "i2", "issue_number": "2"},
        {"entity_type": "issue", "entity_id": "i3", "issue_number": "3"},
        {"entity_type": "issue", "entity_id": "i10", "issue_number": "10"},
    ]


def _pack_evaluation(title="Example 001-010"):
    evaluation = _evaluation(title)
    evaluation.candidate["pack"] = True
    evaluation.verdict.update(
        {
            "reason_code": "accepted.pack",
            "reasons": [{"code": "accepted.pack", "message": "Accepted pack match"}],
            "match_kind": "pack",
        }
    )
    evaluation._handoff = {
        "ComicName": "Example",
        "ComicID": "series-1",
        "IssueID": "i1",
        "IssueNumber": "1",
        "pack": True,
        "pack_numbers": "1-10",
        "pack_issuelist": {
            "valid": True,
            "issues": [
                {"issueid": "i1", "issuenumber": "1"},
                {"issueid": "i2", "issuenumber": "2"},
                {"issueid": "i3", "issuenumber": "3"},
                {"issueid": "owned-4", "issuenumber": "4"},
            ],
        },
        "nzbprov": "DDL(GetComics)",
        "provider": "DDL(GetComics)",
        "nzbtitle": title,
        "nzbid": "pack-1",
        "link": "https://provider.invalid/pack",
        "entry": {"id": "pack-1"},
        "provider_stat": {"id": 200, "type": "ddl", "active": True, "hits": 0},
        "comyear": "2026",
        "downloadit": False,
        "oneoff": False,
        "SARC": None,
        "IssueArcID": None,
        "ComicTitle": title,
        "tmpprov": "DDL(GetComics)",
        "kind": "ddl",
        "booktype": "Print",
        "newznab": None,
        "torznab": None,
        "pubdate": None,
        "size": None,
        "modcomicname": title,
        "ComicVolume": None,
        "IssueDate": "2026-08-11",
    }
    evaluation.reconstruction_hint = {
        "provider_config_id": 200,
        "provider_type": "ddl",
        "provider_item_id": "pack-1",
    }
    return evaluation


def test_start_accepts_series_with_eligible_missing_issues(engine, monkeypatch):
    monkeypatch.setattr(
        interactive.db,
        "select_one",
        lambda _stmt: {"ComicID": "series-1", "ComicName": "Example"},
    )
    monkeypatch.setattr(interactive, "_series_missing_items", lambda *_args, **_kwargs: _missing_items())
    worker = {}
    monkeypatch.setattr(
        interactive, "start_background_thread", lambda target, **kwargs: worker.update({"target": target, **kwargs})
    )

    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
    )

    assert result["success"] is True
    assert result["entity_type"] == "series"
    assert result["entity_id"] == "series-1"
    assert result["state"] == "queued"
    assert worker["target"] is interactive._collect
    assert [item["entity_id"] for item in worker["kwargs"]["entity"]["targets"]] == [
        "i1",
        "i10",
        "i2",
        "i3",
    ]
    assert worker["kwargs"]["provider_total"] == result["progress"]["provider_total"] == 4


def test_start_rejects_series_with_no_eligible_missing_issues(engine, monkeypatch):
    monkeypatch.setattr(
        interactive.db,
        "select_one",
        lambda _stmt: {"ComicID": "series-1", "ComicName": "Example"},
    )
    monkeypatch.setattr(interactive, "_series_missing_items", lambda *_args, **_kwargs: [])

    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
    )

    assert result == {
        "success": False,
        "status_code": 409,
        "status": "blocked",
        "error": "No eligible missing issues remain to search",
    }


def test_start_rejects_unknown_series(engine, monkeypatch):
    monkeypatch.setattr(interactive.db, "select_one", lambda _stmt: None)

    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="missing",
    )

    assert result == {"success": False, "status_code": 404, "error": "Tracked item not found"}


def test_series_worker_searches_gap_starts_and_annotates_pack_coverage(engine, monkeypatch):
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        provider_total=1,
    )
    searched = []

    def _single(title, item_id):
        evaluation = _evaluation(title)
        evaluation.reconstruction_hint = {
            "provider_config_id": 200,
            "provider_type": "ddl",
            "provider_item_id": item_id,
        }
        return evaluation

    def manual_search(**kwargs):
        searched.append(kwargs)
        evaluations = [_pack_evaluation(), _single("Example 001", "item-1")]
        if kwargs["issueid"] == "i10":
            evaluations = [_single("Example 010", "item-10")]
        _collect_evaluations(monkeypatch, kwargs["evaluator"], evaluations)
        progress.report_provider_complete("DDL(GetComics)")
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    interactive._collect(
        session_id=pending["session_id"],
        entity={
            "entity_type": "series",
            "entity_id": "series-1",
            "series_id": "series-1",
            "missing": _missing_items(),
            "targets": [
                {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
                {"entity_type": "issue", "entity_id": "i10", "issue_number": "10"},
            ],
        },
        initial_failures=[],
        provider_total=1,
        providers=[GETCOMICS],
    )

    result = read_session(
        engine,
        session_id=pending["session_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    assert [call["issueid"] for call in searched] == ["i1", "i10"]
    assert all(call["manual"] is True for call in searched)
    assert result["state"] == "complete"
    pack = next(candidate for candidate in result["candidates"] if candidate["candidate"]["pack"])
    assert pack["satisfies"] == [
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
        {"entity_type": "issue", "entity_id": "i2", "issue_number": "2"},
        {"entity_type": "issue", "entity_id": "i3", "issue_number": "3"},
    ]
    titles = [candidate["candidate"]["title"] for candidate in result["candidates"]]
    assert titles[0] == "Example 001-010"
    assert "Example 001" in titles
    assert "Example 010" in titles
    assert titles.count("Example 001-010") == 1


@pytest.mark.parametrize("rejected_first", [True, False])
def test_series_worker_keeps_only_accepted_pack_coverage(engine, monkeypatch, rejected_first):
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        provider_total=1,
    )

    def _rejected_pack():
        evaluation = _pack_evaluation()
        evaluation._handoff = None
        evaluation.verdict = {
            "status": "rejected",
            "accepted": False,
            "overrideable": True,
            "reason_code": "rejected.pack_issue_absent",
            "reasons": [{"code": "rejected.pack_issue_absent", "message": "Pack does not contain the tracked item"}],
            "match_kind": "none",
        }
        return evaluation

    def manual_search(**kwargs):
        evaluations = [_rejected_pack()] if kwargs["issueid"] == "i10" else [_pack_evaluation()]
        _collect_evaluations(monkeypatch, kwargs["evaluator"], evaluations)
        progress.report_provider_complete("DDL(GetComics)")
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    targets = [
        {"entity_type": "issue", "entity_id": "i10", "issue_number": "10"},
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
    ]
    interactive._collect(
        session_id=pending["session_id"],
        entity={
            "entity_type": "series",
            "entity_id": "series-1",
            "series_id": "series-1",
            "missing": _missing_items(),
            "targets": targets if rejected_first else targets[::-1],
        },
        initial_failures=[],
        provider_total=1,
        providers=[GETCOMICS],
    )

    result = read_session(
        engine,
        session_id=pending["session_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    assert result["state"] == "complete"
    packs = [candidate for candidate in result["candidates"] if candidate["candidate"]["pack"]]
    assert len(packs) == 1
    assert packs[0]["verdict"]["accepted"] is True
    assert packs[0]["satisfies"] == [
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
        {"entity_type": "issue", "entity_id": "i2", "issue_number": "2"},
        {"entity_type": "issue", "entity_id": "i3", "issue_number": "3"},
    ]


def test_series_grab_revalidates_against_the_pack_anchor_issue(engine, monkeypatch):
    pack = _pack_evaluation()
    pack.satisfies = [
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
        {"entity_type": "issue", "entity_id": "i2", "issue_number": "2"},
    ]
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        evaluations=[pack],
    )
    resolved = []

    def resolve(entity_type, entity_id):
        resolved.append((entity_type, entity_id))
        return {"entity_type": entity_type, "entity_id": entity_id, "series_id": "series-1"}, None

    monkeypatch.setattr(interactive, "_resolve_entity", resolve)
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    searches = []

    def manual_search(**kwargs):
        searches.append(kwargs)
        kwargs["evaluator"].evaluations.extend([_pack_evaluation()])
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    def verify(matches, info):
        info["foundc"] = {"status": True, "info": {"journal_release_key": "pack-release", "journal_managed": True}}
        return info

    monkeypatch.setattr(interactive.search, "verification", verify)

    result = interactive.grab_candidate(
        AppContext(config=_config()),
        session_id=created["session_id"],
        candidate_id=created["candidates"][0]["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )

    assert result["success"] is True
    assert result["status"] == "submitted"
    assert ("issue", "i1") in resolved
    assert ("series", "series-1") not in resolved
    assert searches[0].pop("evaluator").review is True
    assert searches == [{"issueid": "i1", "manual": True, "entity_type": "issue"}]


@pytest.mark.parametrize("pack, reason, target", [(True, "year_mismatch", "i2"), (False, "issue_mismatch", "i1")])
def test_a_pack_refused_for_its_years_is_tied_to_an_issue_it_lists(pack, reason, target):
    collected = {}
    for searched_id, code in (("i1", "issue_mismatch"), ("i2", "year_mismatch"), ("i3", "issue_mismatch")):
        refused = _evaluation()
        refused.verdict.update(accepted=False, overrideable=True, reason_code=f"rejected.{code}")
        refused.satisfies = [item for item in _missing_items() if item["entity_id"] == searched_id]
        refused.reconstruction_hint.update(searched_id=searched_id, pack=pack)
        interactive._merge_series_evaluation(collected, refused)

    [merged] = collected.values()

    assert merged.verdict["reason_code"] == f"rejected.{reason}"
    assert interactive.evaluation_reconstruction(merged)["anchor_entity_id"] == target


def test_a_pack_accepted_for_an_annual_first_keeps_an_issue_that_accepted_it_too():
    collected = {}
    for searched_id in ("ann-1", "i2", "i3"):
        pack = _pack_evaluation()
        pack.satisfies = _missing_items()[:3]
        pack.reconstruction_hint["searched_id"] = searched_id
        interactive._merge_series_evaluation(collected, pack)

    [merged] = collected.values()

    assert interactive.evaluation_reconstruction(merged)["anchor_entity_id"] == "i2"


def test_a_row_stays_the_release_it_was_when_one_that_looks_alike_joins_it():
    collected = {}
    first = None
    for searched_id, number in (("ann-1", "7"), ("i2", "8")):
        pack = _pack_evaluation()
        pack.satisfies = _missing_items()[:3]
        pack.reconstruction_hint.update(searched_id=searched_id, provider_item_id=number)
        first = first or interactive._evaluation_identity(pack)
        interactive._merge_series_evaluation(collected, pack, first)

    [merged] = collected.values()

    assert interactive.evaluation_reconstruction(merged)["anchor_entity_id"] == "i2"
    assert interactive.evaluation_reconstruction(merged)["provider_item_id"] == "7"


def test_series_grab_revalidates_against_the_issue_whose_search_accepted_the_pack(engine, monkeypatch):
    # The pack lists issue 1 first, but only the search for issue 2 accepted it.
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        provider_total=1,
    )
    searched = []

    def manual_search(**kwargs):
        searched.append(kwargs["issueid"])
        evaluations = [_pack_evaluation()] if kwargs["issueid"] == "i2" else []
        _collect_evaluations(monkeypatch, kwargs["evaluator"], evaluations)
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)
    interactive._collect(
        session_id=pending["session_id"],
        entity={
            "entity_type": "series",
            "entity_id": "series-1",
            "series_id": "series-1",
            "missing": _missing_items(),
            "targets": [{"entity_type": "issue", "entity_id": i, "issue_number": i[1:]} for i in ("i1", "i2")],
        },
        initial_failures=[],
        provider_total=1,
        providers=[GETCOMICS],
    )
    session = read_session(engine, session_id=pending["session_id"], actor="alice", browser_session="browser-cookie")
    [found] = session["candidates"]
    assert [item["entity_id"] for item in found["satisfies"]] == ["i1", "i2", "i3"]

    monkeypatch.setattr(
        interactive,
        "_resolve_entity",
        lambda kind, item: ({"entity_type": kind, "entity_id": item, "series_id": "series-1"}, None),
    )
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    monkeypatch.setattr(
        interactive.search,
        "verification",
        lambda _matches, wanted: dict(wanted, foundc={"status": True, "info": {}}),
    )
    searched.clear()

    result = interactive.grab_candidate(
        AppContext(config=_config()),
        session_id=pending["session_id"],
        candidate_id=found["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )

    assert searched == ["i2"]
    assert result["status"] == "submitted"


def test_series_worker_scales_the_blocked_provider_offset_across_targets(engine, monkeypatch):
    initial_failures = [
        {"provider": "Indexer", "code": "temporarily_blocked", "detail": "Provider is temporarily blocked"}
    ]
    targets = [
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
        {"entity_type": "issue", "entity_id": "i10", "issue_number": "10"},
    ]
    # Two planned providers over two targets, one of them blocked before the
    # worker starts, so provider_total is len(plan) * len(targets).
    provider_total = 2 * len(targets)
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        provider_total=provider_total,
        provider_failures=initial_failures,
    )
    reported = []

    def manual_search(**kwargs):
        evaluation = _evaluation("Example %s" % kwargs["issueid"])
        evaluation.reconstruction_hint = {
            "provider_config_id": 200,
            "provider_type": "ddl",
            "provider_item_id": "item-%s" % kwargs["issueid"],
        }
        kwargs["evaluator"].evaluations.extend([evaluation])
        reported.append(
            read_session(
                engine,
                session_id=pending["session_id"],
                actor="alice",
                browser_session="browser-cookie",
            )["progress"]["provider_completed"]
        )
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    interactive._collect(
        session_id=pending["session_id"],
        entity={
            "entity_type": "series",
            "entity_id": "series-1",
            "series_id": "series-1",
            "missing": _missing_items(),
            "targets": targets,
        },
        initial_failures=initial_failures,
        provider_total=provider_total,
        providers=[GETCOMICS],
    )

    result = read_session(
        engine,
        session_id=pending["session_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    # One blocked provider over two targets occupies two of the four slots, so
    # the second search starts at 1 + 2 and not the unscaled 1 + 1.
    assert reported == [2, 3]
    assert result["state"] == "complete"
    assert result["progress"]["provider_total"] == provider_total
    assert result["progress"]["provider_completed"] == provider_total


def test_series_worker_marks_the_session_failed_when_every_target_fails(engine, monkeypatch):
    initial_failures = [
        {"provider": "Indexer", "code": "temporarily_blocked", "detail": "Provider is temporarily blocked"}
    ]
    targets = [
        {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"},
        {"entity_type": "issue", "entity_id": "i10", "issue_number": "10"},
    ]
    provider_total = 2 * len(targets)
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        provider_total=provider_total,
        provider_failures=initial_failures,
    )
    monkeypatch.setattr(
        interactive.search,
        "searchforissue",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("https://host/api?token=secret")),
    )

    interactive._collect(
        session_id=pending["session_id"],
        entity={
            "entity_type": "series",
            "entity_id": "series-1",
            "series_id": "series-1",
            "missing": _missing_items(),
            "targets": targets,
        },
        initial_failures=initial_failures,
        provider_total=provider_total,
        providers=[GETCOMICS],
    )

    result = read_session(
        engine,
        session_id=pending["session_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    assert result["state"] == "failed"
    assert result["candidates"] == []
    assert [failure["code"] for failure in result["provider_failures"]] == [
        "temporarily_blocked",
        "collection_failed",
    ]
    # No provider ever completed, so only the blocked provider slots count.
    assert result["progress"]["provider_completed"] == 2
    assert "secret" not in str(result)
    assert "https://" not in str(result)


def test_series_grab_rejects_a_candidate_without_a_tracked_anchor(engine, monkeypatch):
    pack = _pack_evaluation()
    pack.satisfies = []
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        evaluations=[pack],
    )
    searches = []
    monkeypatch.setattr(interactive.search, "searchforissue", lambda **kwargs: searches.append(kwargs) or [])
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})

    result = interactive.grab_candidate(
        AppContext(config=_config()),
        session_id=created["session_id"],
        candidate_id=created["candidates"][0]["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )

    assert result["success"] is False
    assert result["status_code"] == 409
    assert result["status"] == "blocked"
    assert result["error"] == "Release candidate has no tracked issue to grab against"
    assert searches == []


# ---------------------------------------------------------------------------
# Unfiltered series search (#767)
# ---------------------------------------------------------------------------


def test_start_endpoint_forwards_the_search_mode(api_client, monkeypatch):
    captured = {}

    def start(_ctx, **kwargs):
        captured.update(kwargs)
        return {"success": True, "session_id": "opaque", "state": "queued"}

    monkeypatch.setattr(interactive, "start_search", start)

    response = api_client.post(
        "/api/search/interactive",
        json={"entity_type": "series", "entity_id": "series-1", "mode": "unfiltered"},
    )

    assert response.status_code == 202
    assert captured["mode"] == "unfiltered"


def test_start_rejects_an_unknown_mode(engine):
    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        mode="everything",
    )

    assert result["success"] is False
    assert result["status_code"] == 400


def test_start_rejects_unfiltered_mode_for_non_series_items(engine):
    result = interactive.start_search(
        AppContext(config=_config()),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="issue",
        entity_id="i1",
        mode="unfiltered",
    )

    assert result["success"] is False
    assert result["status_code"] == 400
    assert "series" in result["error"]


def test_start_unfiltered_series_targets_one_anchor_and_flags_unsupported_providers(engine, monkeypatch):
    monkeypatch.setattr(
        interactive.db,
        "select_one",
        lambda _stmt: {"ComicID": "series-1", "ComicName": "Example"},
    )
    monkeypatch.setattr(interactive, "_series_missing_items", lambda *_args, **_kwargs: _missing_items())
    worker = {}
    monkeypatch.setattr(
        interactive, "start_background_thread", lambda target, **kwargs: worker.update({"target": target, **kwargs})
    )

    result = interactive.start_search(
        AppContext(
            config=_config(
                ENABLE_TORRENT_SEARCH=True,
                ENABLE_TORZNAB=True,
                EXTRA_TORZNABS=[("nyaa", "https://nyaa.test", "0", "key", "8020", "1")],
            )
        ),
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        mode="unfiltered",
    )

    assert result["success"] is True
    entity = worker["kwargs"]["entity"]
    assert entity["search_mode"] == "unfiltered"
    # One query per indexer: a single anchor target, not the gap-start fan-out.
    assert [item["entity_id"] for item in entity["targets"]] == ["i1"]
    assert worker["kwargs"]["provider_total"] == result["progress"]["provider_total"] == 2
    # The DDL provider has no bare-query seam; it is surfaced, never silent.
    unsupported = [failure for failure in result["provider_failures"] if failure["code"] == "unsupported_provider"]
    assert [failure["provider"] for failure in unsupported] == ["DDL(GetComics)"]


def test_unfiltered_worker_runs_the_bare_pass_and_tags_reconstruction(engine, monkeypatch):
    pending = interactive.create_pending_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        provider_total=1,
    )
    observed = {}

    def manual_search(**kwargs):
        observed["unfiltered"] = interactive.search.unfiltered_pass_active()
        observed["issueid"] = kwargs["issueid"]
        kwargs["evaluator"].evaluations.extend([_evaluation("Example 001")])
        progress.report_provider_complete("DDL(GetComics)")
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    interactive._collect(
        session_id=pending["session_id"],
        entity={
            "entity_type": "series",
            "entity_id": "series-1",
            "series_id": "series-1",
            "search_mode": "unfiltered",
            "missing": _missing_items(),
            "targets": [{"entity_type": "issue", "entity_id": "i1", "issue_number": "1"}],
        },
        initial_failures=[],
        provider_total=1,
        providers=[GETCOMICS],
    )

    assert observed == {"unfiltered": True, "issueid": "i1"}
    assert interactive.search.unfiltered_pass_active() is False
    result = read_session(
        engine,
        session_id=pending["session_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    assert result["state"] == "complete"
    server_candidate = read_server_candidate(
        engine,
        session_id=pending["session_id"],
        candidate_id=result["candidates"][0]["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )
    assert server_candidate["reconstruction"]["search_mode"] == "unfiltered"


def test_unfiltered_grab_revalidates_under_the_unfiltered_pass(engine, monkeypatch):
    evaluation = _handoff_evaluation("Example 001")
    evaluation.reconstruction_hint["search_mode"] = "unfiltered"
    evaluation.satisfies = [{"entity_type": "issue", "entity_id": "i1", "issue_number": "1"}]
    created = create_session(
        engine,
        actor="alice",
        browser_session="browser-cookie",
        entity_type="series",
        entity_id="series-1",
        series_id="series-1",
        evaluations=[evaluation],
    )
    monkeypatch.setattr(
        interactive,
        "_resolve_entity",
        lambda entity_type, entity_id: (
            {"entity_type": entity_type, "entity_id": entity_id, "series_id": "series-1"},
            None,
        ),
    )
    monkeypatch.setattr(interactive, "_candidate_eligibility", lambda _entity: {"status": True})
    observed = {}

    def manual_search(**kwargs):
        observed["unfiltered"] = interactive.search.unfiltered_pass_active()
        revalidated = _handoff_evaluation("Example 001")
        revalidated.reconstruction_hint["search_mode"] = "unfiltered"
        kwargs["evaluator"].evaluations.extend([revalidated])
        return []

    monkeypatch.setattr(interactive.search, "searchforissue", manual_search)

    def verify(_matches, info):
        info["foundc"] = {"status": True, "info": {"journal_release_key": "release-1"}}
        return info

    monkeypatch.setattr(interactive.search, "verification", verify)

    result = interactive.grab_candidate(
        AppContext(config=_config()),
        session_id=created["session_id"],
        candidate_id=created["candidates"][0]["candidate_id"],
        actor="alice",
        browser_session="browser-cookie",
    )

    assert result["success"] is True
    assert result["status"] == "submitted"
    assert observed == {"unfiltered": True}
