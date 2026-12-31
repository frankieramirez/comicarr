#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


"""The MCP endpoint at /mcp: gating, authentication and list_series (#1302)."""

import asyncio
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from comicarr.app.core.db import get_engine
from comicarr.app.core.tables import comics, issues
from comicarr.app.mcp import server as mcp_server
from comicarr.app.mcp.contracts import ContractError
from comicarr.app.system.service import login_rate_limiter
from tests.mcp_harness import INIT, KEY, STREAM_HEADERS, http, make_app, mcp_client, seed_library, teardown_library


@pytest.fixture(autouse=True)
def _library(tmp_path, monkeypatch):
    seed_library(tmp_path, monkeypatch)
    yield
    teardown_library()


@pytest.fixture
def app():
    return make_app()


@pytest.mark.asyncio
async def test_tools_list_and_list_series_through_the_sdk_client(app):
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        tools = (await mcp.list_tools()).tools
        tool = next(t for t in tools if t.name == "list_series")
        assert tool.title == "List series"
        assert tool.annotations.read_only_hint is True
        assert sorted(tool.output_schema["required"]) == ["next_offset", "series", "total"]

        result = await mcp.call_tool("list_series", {})
        assert not result.is_error
        page = result.structured_content
        assert page["total"] == 4 and page["next_offset"] is None
        assert [s["name"] for s in page["series"]] == ["Dandadan", "Paper Girls", "Saga", "Wired"]
        saga = page["series"][2]
        assert saga == {
            "series_id": "1001",
            "name": "Saga",
            "year": "2012",
            "publisher": "Image",
            "kind": "comic",
            "status": "Active",
            "have": 60,
            "total": 66,
            "latest_issue": "66",
        }
        assert result.content[0].text == "4 of 4 series."


@pytest.mark.asyncio
async def test_list_series_filters_and_pages(app):
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        page = (await mcp.call_tool("list_series", {"limit": 2})).structured_content
        assert (len(page["series"]), page["total"], page["next_offset"]) == (2, 4, 2)
        page = (await mcp.call_tool("list_series", {"limit": 2, "offset": 2})).structured_content
        assert [s["name"] for s in page["series"]] == ["Saga", "Wired"] and page["next_offset"] is None

        manga = (await mcp.call_tool("list_series", {"kind": "manga"})).structured_content
        assert [(s["name"], s["kind"]) for s in manga["series"]] == [("Dandadan", "manga")]
        comic = (await mcp.call_tool("list_series", {"kind": "comic"})).structured_content
        assert [s["name"] for s in comic["series"]] == ["Paper Girls", "Saga", "Wired"]
        magazine = (await mcp.call_tool("list_series", {"kind": "magazine"})).structured_content
        assert [(s["name"], s["kind"]) for s in magazine["series"]] == [("Wired", "magazine")]
        paused = (await mcp.call_tool("list_series", {"status": "Paused"})).structured_content
        assert [s["name"] for s in paused["series"]] == ["Paper Girls"]
        named = (await mcp.call_tool("list_series", {"name": "GIRL"})).structured_content
        assert [s["name"] for s in named["series"]] == ["Paper Girls"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, found",
    [
        ("Paper Girls (2015)", ["1002"]),
        ("the paper-girls", ["1002"]),
        ("PaperGirls", ["1002"]),
        ("Saga 2012", ["1001"]),
        ("Saga (2013)", []),
        ("P.A.", []),  # "Paper" begins so, but it is another word
        ("The", []),
        ("100%", []),
    ],
)
async def test_list_series_finds_a_name_typed_in_another_way(app, name, found):
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        page = (await mcp.call_tool("list_series", {"name": name})).structured_content
        assert ([s["series_id"] for s in page["series"]], page["total"]) == (found, len(found))
        paused = (await mcp.call_tool("list_series", {"name": name, "kind": "manga"})).structured_content
        assert paused["total"] == 0


@pytest.mark.asyncio
async def test_list_series_pages_through_names_typed_in_another_way(app):
    with get_engine().begin() as conn:
        for number in range(3):
            conn.execute(comics.insert().values(ComicID="200%d" % number, ComicName="X-Men %d" % number))
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        first = (await mcp.call_tool("list_series", {"name": "X Men", "limit": 2})).structured_content
        last = (await mcp.call_tool("list_series", {"name": "X Men", "limit": 2, "offset": 2})).structured_content
        past = (await mcp.call_tool("list_series", {"name": "X Men", "limit": 2, "offset": 4})).structured_content
    assert (len(first["series"]), first["total"], first["next_offset"]) == (2, 3, 2)
    assert (len(last["series"]), last["total"], last["next_offset"]) == (1, 3, None)
    assert (past["series"], past["total"], past["next_offset"]) == ([], 3, None)


@pytest.mark.asyncio
async def test_list_series_filters_by_publisher_and_counts_by_group(app):
    with get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "1002").values(ComicPublisher="Image"))
        conn.execute(issues.update().where(issues.c.IssueID == "5001").values(Status="Wanted"))
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        image = (await mcp.call_tool("list_series", {"publisher": "image"})).structured_content
        assert [s["name"] for s in image["series"]] == ["Paper Girls", "Saga"]
        assert (image["groups"], image["totals"]) == ([], None)

        by_publisher = (await mcp.call_tool("list_series", {"group_by": "publisher"})).structured_content
        by_kind = (await mcp.call_tool("list_series", {"group_by": "kind", "limit": 1})).structured_content
        active = (await mcp.call_tool("list_series", {"group_by": "status", "status": "Active"})).structured_content
    assert by_publisher["series"] == []
    assert by_publisher["groups"] == [
        {"name": "Image", "series": 2, "have": 90, "total": 96, "wanted": 1, "complete": 1},
        {"name": "Unknown", "series": 2, "have": 11, "total": 155, "wanted": 0, "complete": 0},
    ]
    assert by_publisher["totals"] == {
        "name": "all",
        "series": 4,
        "have": 101,
        "total": 251,
        "wanted": 1,
        "complete": 1,
    }
    assert ([g["name"] for g in by_kind["groups"]], by_kind["total"], by_kind["next_offset"]) == (["comic"], 3, 1)
    assert by_kind["totals"]["series"] == 4
    assert [(g["name"], g["series"]) for g in active["groups"]] == [("Active", 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("more", [{}, {"group_by": "publisher"}])
async def test_list_series_does_not_claim_that_no_series_has_ended(app, more):
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        result = await mcp.call_tool("list_series", {"status": "Ended", **more})
    assert result.is_error and result.structured_content["code"] == "invalid_argument"
    assert "does not store which series have ended" in result.structured_content["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, field",
    [({"kind": "comics"}, "kind"), ({"status": "Dormant"}, "status"), ({"limit": 101}, "limit")],
)
async def test_an_unknown_filter_value_is_invalid_argument(app, arguments, field):
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        result = await mcp.call_tool("list_series", arguments)
    assert result.is_error
    assert result.structured_content == {
        "code": "invalid_argument",
        "message": "Invalid value for %s." % field,
        "retryable": False,
    }
    assert str(next(iter(arguments.values()))) not in result.content[0].text


@pytest.mark.asyncio
async def test_a_contract_error_keeps_its_code_and_a_crash_is_internal_without_its_text(app):
    @app.state.mcp.server.tool(name="get_gone")
    def get_gone() -> str:
        raise ContractError("not_found", "No series 42.")

    @app.state.mcp.server.tool(name="get_crash")
    def get_crash() -> str:
        raise RuntimeError("secret path /srv/comics")

    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        gone = await mcp.call_tool("get_gone", {})
        crash = await mcp.call_tool("get_crash", {})
    assert gone.is_error and gone.structured_content == {
        "code": "not_found",
        "message": "No series 42.",
        "retryable": False,
    }
    assert crash.is_error and crash.structured_content["code"] == "internal"
    assert crash.structured_content["retryable"] is True
    assert "secret" not in crash.content[0].text and "secret" not in str(crash.structured_content)


@pytest.mark.asyncio
async def test_x_api_key_header_also_authenticates(app):
    async with mcp_client(app, **{"X-Api-Key": KEY}) as mcp:
        assert (await mcp.call_tool("list_series", {})).structured_content["total"] == 4


@pytest.mark.asyncio
async def test_disabled_answers_404_before_auth_and_never_the_spa(app):
    app.state.ctx.config.MCP_ENABLED = False
    async with http(app) as client:
        response = await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)
        assert response.status_code == 404
        assert response.json() == {"detail": "Not Found"}
        assert (await client.get("/mcp")).status_code == 404


@pytest.mark.asyncio
async def test_toggling_mcp_enabled_applies_without_restart(app):
    async with http(app, Authorization="Bearer " + KEY) as client:
        assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 200
        app.state.ctx.config.MCP_ENABLED = False
        assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 404
        app.state.ctx.config.MCP_ENABLED = True
        assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 200


@pytest.mark.asyncio
async def test_setup_gate_answers_503_before_first_run_setup(app):
    app.state.ctx.setup_token = "pending"
    async with http(app, Authorization="Bearer " + KEY) as client:
        assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 503


@pytest.mark.asyncio
async def test_bad_key_is_401_and_missing_key_is_401(app):
    async with http(app) as client:
        bad = await client.post("/mcp", json=INIT, headers={**STREAM_HEADERS, "Authorization": "Bearer nope"})
        assert bad.status_code == 401
        bad_x = await client.post("/mcp", json=INIT, headers={**STREAM_HEADERS, "X-Api-Key": "nope"})
        assert bad_x.status_code == 401
        assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 401


@pytest.mark.asyncio
async def test_foreign_origin_is_403_and_own_origin_is_allowed(app):
    async with http(app, Authorization="Bearer " + KEY) as client:
        foreign = await client.post("/mcp", json=INIT, headers={**STREAM_HEADERS, "Origin": "https://evil.example"})
        assert foreign.status_code == 403
        own = await client.post("/mcp", json=INIT, headers={**STREAM_HEADERS, "Origin": "http://testserver"})
        assert own.status_code == 200


@pytest.mark.asyncio
async def test_five_failed_keys_lock_the_ip_out_with_429(app):
    async with http(app) as client:
        for _ in range(5):
            bad = await client.post("/mcp", json=INIT, headers={**STREAM_HEADERS, "Authorization": "Bearer nope"})
            assert bad.status_code == 401
        good = await client.post("/mcp", json=INIT, headers={**STREAM_HEADERS, "Authorization": "Bearer " + KEY})
        assert good.status_code == 429
    assert login_rate_limiter().is_locked_out("127.0.0.1")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.asyncio
async def test_real_uvicorn_streams_through_all_three_middleware_layers(app):
    """The design's owed proof: SSE through SetupGate, CSRF and SecurityHeaders under uvicorn."""

    @asynccontextmanager
    async def lifespan(_app):
        async with app.state.mcp.run():
            yield

    app.router.lifespan_context = lifespan
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.05)
        url = "http://127.0.0.1:%d/mcp" % port
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + KEY}) as client:
            raw = await client.post(url, json=INIT, headers=STREAM_HEADERS)
            assert raw.status_code == 200
            assert raw.headers["content-type"].startswith("text/event-stream")
            assert raw.headers["x-frame-options"] == "DENY"
            async with Client(streamable_http_client(url, http_client=client)) as mcp:
                result = await mcp.call_tool("list_series", {"limit": 1})
                assert result.structured_content["total"] == 4
    finally:
        server.should_exit = True
        thread.join(10)


@pytest.mark.asyncio
async def test_the_endpoint_serves_again_after_its_lifespan_restarts(app):
    for _ in range(2):
        async with http(app, Authorization="Bearer " + KEY) as client:
            assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 200


def _add_series(**row):
    from comicarr.app.core.db import get_engine
    from comicarr.app.core.tables import comics

    with get_engine().begin() as conn:
        conn.execute(comics.insert().values(**row))


@pytest.mark.asyncio
async def test_an_accented_name_matches_as_typed_and_case_insensitively_in_ascii(app):
    _add_series(ComicID="1004", ComicName="Éclair", ComicSortName="Eclair", Status="Ended", ContentType="comic")
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        for typed in ("Éclair", "CLAIR", "clair"):
            page = (await mcp.call_tool("list_series", {"name": typed})).structured_content
            assert [s["series_id"] for s in page["series"]] == ["1004"], typed


@pytest.mark.asyncio
async def test_paging_through_tied_sort_names_returns_every_series_once(app):
    for series_id in ("2003", "2001", "2002"):
        _add_series(ComicID=series_id, ComicName="Annual", ComicSortName="Annual", ContentType="comic")
    seen = []
    async with mcp_client(app, Authorization="Bearer " + KEY) as mcp:
        offset = 0
        while offset is not None:
            page = (
                await mcp.call_tool("list_series", {"name": "Annual", "limit": 1, "offset": offset})
            ).structured_content
            seen += [s["series_id"] for s in page["series"]]
            offset = page["next_offset"]
    assert seen == ["2001", "2002", "2003"]


def _in_new_process(code):
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


def test_the_app_starts_and_answers_while_mcp_is_off_without_the_mcp_library():
    """The library takes a second of CPU time at each start, and most installs have MCP off."""
    assert (
        _in_new_process("""
import asyncio, sys, types
import comicarr.app.main as main

app = main.create_app()
app.state.ctx = types.SimpleNamespace(config=types.SimpleNamespace(MCP_ENABLED=False), setup_token=None)
sent = []

async def ask():
    async def send(message):
        sent.append(message)
    async with app.state.mcp.run():
        await app.state.mcp({"type": "http", "headers": []}, None, send)

asyncio.run(ask())
assert sent[0]["status"] == 404 and sent[1]["body"] == b'{"detail": "Not Found"}', sent
print(*[name for name in ("mcp", "mcp_types", "openai") if name in sys.modules])
""")
        == []
    )


@pytest.mark.asyncio
async def test_the_first_requests_after_switching_mcp_on_share_one_load(app, monkeypatch):
    builds = []
    build = mcp_server._build_server

    def slow_build(get_ctx):
        builds.append(threading.current_thread())
        time.sleep(0.2)
        return build(get_ctx)

    monkeypatch.setattr(mcp_server, "_build_server", slow_build)
    app.state.ctx.config.MCP_ENABLED = False
    async with http(app, Authorization="Bearer " + KEY) as client:

        def post():
            return client.post("/mcp", json=INIT, headers=STREAM_HEADERS)

        assert (await post()).status_code == 404
        assert builds == []
        app.state.ctx.config.MCP_ENABLED = True
        gives_up = asyncio.create_task(post())
        await asyncio.sleep(0.05)
        waiting = [asyncio.create_task(post()) for _ in range(8)]
        await asyncio.sleep(0)
        gives_up.cancel()
        assert [answer.status_code for answer in await asyncio.gather(*waiting)] == [200] * 8
    assert len(builds) == 1
    assert builds[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_a_failed_load_reaches_the_request_and_the_next_one_tries_again(app, monkeypatch):
    build = mcp_server._build_server

    def broken(get_ctx):
        raise ImportError("no mcp")

    monkeypatch.setattr(mcp_server, "_build_server", broken)
    app.state.ctx.config.MCP_ENABLED = False
    async with http(app, Authorization="Bearer " + KEY) as client:
        app.state.ctx.config.MCP_ENABLED = True
        for _ in range(2):
            with pytest.raises(ImportError, match="no mcp"):
                await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)
        monkeypatch.setattr(mcp_server, "_build_server", build)
        assert (await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)).status_code == 200


@pytest.mark.asyncio
async def test_with_mcp_on_a_broken_library_still_stops_the_start(app, monkeypatch):
    def broken(get_ctx):
        raise ImportError("no mcp")

    monkeypatch.setattr(mcp_server, "_build_server", broken)
    with pytest.raises(ImportError, match="no mcp"):
        async with app.state.mcp.run():
            pass


@pytest.mark.asyncio
async def test_stopping_does_not_wait_for_a_load(app, monkeypatch):
    go_on = threading.Event()
    loading = threading.Event()
    build = mcp_server._build_server

    def held(get_ctx):
        loading.set()
        assert go_on.wait(10)
        return build(get_ctx)

    monkeypatch.setattr(mcp_server, "_build_server", held)
    app.state.ctx.config.MCP_ENABLED = False
    try:
        async with http(app, Authorization="Bearer " + KEY) as client:
            app.state.ctx.config.MCP_ENABLED = True
            request = asyncio.create_task(client.post("/mcp", json=INIT, headers=STREAM_HEADERS))
            assert await asyncio.to_thread(loading.wait, 10)
        assert not go_on.is_set()
        assert (await request).status_code == 503
    finally:
        go_on.set()


@pytest.mark.asyncio
async def test_before_the_app_has_started_mcp_answers_503(app):
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/mcp", json=INIT, headers=STREAM_HEADERS)
    assert response.status_code == 503
    assert response.json() == {"detail": "MCP is starting up"}
