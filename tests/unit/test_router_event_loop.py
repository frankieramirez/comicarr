#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Async routes must dispatch blocking service work off the event loop (#733)."""

import asyncio
from types import SimpleNamespace

import anyio.to_thread
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from comicarr.app.ai import service as ai_service
from comicarr.app.ai.router import router as ai_router
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.security import COOKIE_NAME, create_session_token, require_opds_auth, require_session
from comicarr.app.main import create_app
from comicarr.app.series import service as series_service
from comicarr.app.series.router import router as series_router
from comicarr.app.storyarcs.router import router as storyarcs_router
from comicarr.app.system import service as system_service


def _on_event_loop():
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(series_router)
    app.include_router(storyarcs_router)
    app.include_router(ai_router)
    app.dependency_overrides[require_session] = lambda: "alice"
    app.dependency_overrides[get_context] = lambda: AppContext(config=SimpleNamespace())
    return TestClient(app)


def test_search_all_missing_runs_service_off_the_event_loop(client, monkeypatch):
    observed = {}

    def search_all_missing(_ctx, _comic_id, **_kwargs):
        observed["on_event_loop"] = _on_event_loop()
        return {"success": True, "run_id": "run-1"}

    monkeypatch.setattr(series_service, "search_all_missing", search_all_missing)

    response = client.post("/api/series/123/search-missing", json={"confirm": True})

    assert response.status_code == 200
    assert observed["on_event_loop"] is False


def test_search_one_wanted_issue_runs_service_off_the_event_loop(client, monkeypatch):
    observed = {}

    def search_wanted_issue(_issue_id, _actor, **_kwargs):
        observed["on_event_loop"] = _on_event_loop()
        return {"success": True, "run_id": "run-1"}

    monkeypatch.setattr(series_service, "search_wanted_issue", search_wanted_issue)

    response = client.post("/api/series/issues/456/search", json={})

    assert response.status_code == 200
    assert observed["on_event_loop"] is False


def test_generate_story_arc_runs_ai_pipeline_off_the_event_loop(client, monkeypatch):
    from comicarr.app.ai import story_arcs

    observed = {}

    def generate_reading_order(_description):
        observed["on_event_loop"] = _on_event_loop()
        return {"success": True, "issues": [{"series": "X-Men", "issue": "1"}]}

    monkeypatch.setattr(story_arcs, "generate_reading_order", generate_reading_order)
    monkeypatch.setattr(story_arcs, "enrich_with_providers", lambda issues: issues)
    monkeypatch.setattr(story_arcs, "map_to_library", lambda issues: issues)

    response = client.post("/api/storyarcs/generate", json={"description": "Dark Phoenix Saga"})

    assert response.status_code == 200
    assert observed["on_event_loop"] is False


def test_save_generated_arc_runs_service_off_the_event_loop(client, monkeypatch):
    from comicarr.app.ai import story_arcs

    observed = {}

    def save_arc(_arc_name, _issues):
        observed["on_event_loop"] = _on_event_loop()
        return {"success": True}

    monkeypatch.setattr(story_arcs, "save_arc", save_arc)

    response = client.post(
        "/api/storyarcs/generate/save",
        json={"arc_name": "Dark Phoenix Saga", "issues": [{"series": "X-Men", "issue": "1"}]},
    )

    assert response.status_code == 200
    assert observed["on_event_loop"] is False


def test_ai_connection_test_runs_off_the_event_loop(client, monkeypatch):
    observed = {}

    def test_connection(*_args):
        observed["on_event_loop"] = _on_event_loop()
        return {"success": True}

    monkeypatch.setattr(ai_service, "test_connection", test_connection)

    response = client.post("/api/ai/test", json={"base_url": "http://ai.example", "api_key": "k", "model": "m"})

    assert response.status_code == 200
    assert observed["on_event_loop"] is False


def test_ai_status_poll_runs_off_the_event_loop(client, monkeypatch):
    """Every page polls this, and it queries the database."""
    observed = {}

    def get_ai_status():
        observed["on_event_loop"] = _on_event_loop()
        return {}

    monkeypatch.setattr(ai_service, "get_ai_status", get_ai_status)

    assert client.get("/api/ai/status").status_code == 200
    assert observed["on_event_loop"] is False


@pytest.fixture
def signed_in():
    """The real app, and a request function that sends a valid session cookie."""
    app = create_app()
    config = SimpleNamespace(HTTP_USERNAME="alice", HTTP_PASSWORD="secret")
    app.state.ctx = AppContext(config=config, jwt_secret_key=b"k" * 32, jwt_generation="g", setup_token=None)
    session = create_session_token("alice", b"k" * 32, "g")

    async def request(method, url, token=session, **kwargs):
        cookies = {COOKIE_NAME: token} if token else {}
        headers = {"X-Requested-With": "ComicarrFrontend"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", cookies=cookies, headers=headers
        ) as http:
            return await asyncio.wait_for(http.request(method, url, **kwargs), timeout=5)

    return request


def _dependencies(dependant):
    for child in dependant.dependencies:
        yield child
        yield from _dependencies(child)


def test_only_the_opds_password_check_takes_a_worker_thread_as_a_dependency():
    """A sync dependency costs every request a thread hop and one of the 40 worker threads.

    The OPDS check stays sync: bcrypt would hold up the event loop.
    """
    routes = [route for route in create_app().routes if hasattr(route, "dependant")]
    dependencies = [dep for route in routes for dep in _dependencies(route.dependant)]
    in_threads = {dep.call for dep in dependencies if not dep.is_coroutine_callable}

    assert {get_context, require_session} <= {dep.call for dep in dependencies}
    assert in_threads == {require_opds_auth}


def test_a_signed_in_request_takes_one_worker_thread(signed_in, monkeypatch):
    calls = []
    run_sync = anyio.to_thread.run_sync

    async def counted(func, *args, **kwargs):
        calls.append(func)
        return await run_sync(func, *args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", counted)
    monkeypatch.setattr(system_service, "get_safe_config", lambda ctx: {"ok": not _on_event_loop()})

    response = asyncio.run(signed_in("GET", "/api/config"))

    assert response.json() == {"ok": True}
    assert len(calls) == 1


def test_sign_in_checks_answer_while_every_worker_thread_is_taken(signed_in, monkeypatch):
    monkeypatch.setattr(system_service, "update_provider_order", lambda ctx, body: {"success": True})

    async def main():
        limiter = anyio.to_thread.current_default_thread_limiter()
        slow_calls = [object() for _ in range(int(limiter.total_tokens))]
        for call in slow_calls:
            limiter.acquire_on_behalf_of_nowait(call)
        try:
            return (
                await signed_in("GET", "/api/auth/check-session"),
                await signed_in("GET", "/api/auth/check-session", token="forged"),
                await signed_in("GET", "/api/auth/check-setup", token=None),
                await signed_in("PUT", "/api/config/provider-order", json={"order": []}),
                await signed_in("PUT", "/api/config/provider-order", token="forged", json={"order": []}),
                await signed_in("GET", "/api/config", token=None),
                await signed_in("GET", "/api/comics", token=None),
            )
        finally:
            for call in slow_calls:
                limiter.release_on_behalf_of(call)

    session, forged, setup, saved, refused, no_session, no_key = asyncio.run(main())

    assert session.json() == {"success": True, "authenticated": True, "username": "alice"}
    assert forged.json() == {"success": True, "authenticated": False}
    assert setup.json() == {"success": True, "needs_setup": False}
    assert (saved.status_code, saved.json()) == (200, {"success": True})
    assert [r.status_code for r in (refused, no_session, no_key)] == [401, 401, 401]
