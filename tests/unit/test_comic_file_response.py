#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A comic is read from disk only while a client is there to take it."""

import os
import re
from types import SimpleNamespace

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask
from starlette.responses import FileResponse

from comicarr.app.common import library_roots
from comicarr.app.core import runtime
from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.file_response import ComicFileResponse
from comicarr.app.core.middleware import SecurityHeadersMiddleware, SetupGateMiddleware
from comicarr.app.core.security import require_opds_auth, require_session
from comicarr.app.downloads import router as downloads_router
from comicarr.app.opds import router as opds_router

CHUNK = ComicFileResponse.chunk_size
CHUNKS = 12


@pytest.fixture
def comic(tmp_path):
    path = tmp_path / "Saga 001.cbz"
    path.write_bytes(os.urandom(CHUNK * CHUNKS - 100))
    return str(path)


def _request(app, path="/", headers=None, leave_after=None, broken_receive=False):
    """The messages ``app`` sends. The client leaves after ``leave_after`` of them."""
    sent = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }

    async def main():
        left = anyio.Event()
        asked = False

        async def receive():
            nonlocal asked
            if broken_receive:
                raise RuntimeError("Unexpected message received")
            if not asked:
                asked = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            # Like uvicorn: what follows a disconnect is dropped without an error.
            sent.append(message)
            complete = message["type"] == "http.response.body" and not message.get("more_body")
            if complete or (leave_after is not None and len(sent) >= leave_after):
                left.set()
            await anyio.sleep(0)

        if leave_after == 0:
            left.set()
        with anyio.fail_after(20):
            await app(scope, receive, send)

    anyio.run(main)
    return sent


def _body(sent):
    return b"".join(message.get("body", b"") for message in sent)


@pytest.fixture
def routes(comic, monkeypatch):
    """The routes that serve a comic file, behind the middleware of the real app."""
    folder, name = os.path.split(comic)
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(GRABBAG_DIR=folder), raising=False)
    monkeypatch.setattr(library_roots, "is_servable_library_file", lambda *args: True)
    monkeypatch.setattr(opds_router, "is_servable_library_file", lambda *args: True)
    monkeypatch.setattr(opds_router, "mark_issue_read", lambda *args: None)
    monkeypatch.setattr(opds_router, "_resolve_issue_file", lambda issue_id: (comic, name, issue_id))
    monkeypatch.setattr(opds_router.db, "select_one", lambda stmt: {"ComicLocation": folder, "Location": name})
    monkeypatch.setattr(downloads_router.dl_service, "get_issue_file_path", lambda issue_id: (comic, name))

    app = FastAPI()
    app.include_router(opds_router.router)
    app.include_router(downloads_router.router)
    app.dependency_overrides[get_context] = lambda: AppContext()
    for auth in (require_opds_auth, require_session):
        app.dependency_overrides[auth] = lambda: "reader"
    app.add_middleware(SetupGateMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.state.ctx = AppContext()
    return app


@pytest.mark.parametrize(
    "path",
    ["/opds/issues/i1", "/opds/volumes/v1", "/opds/oneoffs/Saga 001.cbz", "/api/downloads/file/i1"],
)
def test_a_cancelled_download_stops_reading_the_comic(routes, comic, path):
    with open(comic, "rb") as f:
        assert _body(_request(routes, path)) == f.read()

    assert len(_body(_request(routes, path, leave_after=3))) < 10 * CHUNK


def test_a_client_that_left_before_the_response_started_is_no_error(routes):
    assert len(_body(_request(routes, "/opds/issues/i1", leave_after=0))) < 10 * CHUNK


@pytest.mark.parametrize("ranges", ["bytes=100-", "bytes=0-1000000,1500000-"])
def test_a_cancelled_range_stops_reading_the_comic(comic, ranges):
    sent = _request(ComicFileResponse(comic), headers={"Range": ranges}, leave_after=3)

    assert sent[0]["status"] == 206
    assert len(_body(sent)) < 5 * CHUNK


def test_when_the_connection_cannot_be_watched_the_whole_comic_is_sent(comic):
    assert len(_body(_request(ComicFileResponse(comic), broken_receive=True))) == os.path.getsize(comic)


@pytest.mark.parametrize("leave_after", [None, 3], ids=["complete", "cancelled"])
def test_the_background_task_runs_once(comic, leave_after):
    runs = []

    async def task():
        await anyio.sleep(0.01)
        runs.append(1)

    _request(ComicFileResponse(comic, background=BackgroundTask(task)), leave_after=leave_after)

    assert runs == [1]


def test_a_missing_file_raises_the_same_error(tmp_path):
    for response in (FileResponse, ComicFileResponse):
        with pytest.raises(RuntimeError, match="does not exist"):
            _request(response(str(tmp_path / "gone.cbz")))


def test_responses_are_those_of_file_response(comic):
    size = os.path.getsize(comic)
    plain = TestClient(FileResponse(comic, filename="Saga é 001.cbz", media_type="application/x-cbz"))
    ours = TestClient(ComicFileResponse(comic, filename="Saga é 001.cbz", media_type="application/x-cbz"))
    known = plain.head("/").headers

    requests = [
        {},
        {"Range": "bytes=0-0"},
        {"Range": "bytes=5-99"},
        {"Range": "bytes=%d-" % (size - 7)},
        {"Range": "bytes=-10"},
        {"Range": "bytes=%d-%d" % (CHUNK, 3 * CHUNK - 1)},
        {"Range": "bytes=0-9,20-29,25-%d" % (2 * CHUNK)},
        {"Range": "bytes=%d-" % size},
        {"Range": "bytes=9-5"},
        {"Range": "pages=1-2"},
        {"Range": "junk"},
        {"Range": "bytes=5-99", "If-Range": known["etag"]},
        {"Range": "bytes=5-99", "If-Range": known["last-modified"]},
        {"Range": "bytes=5-99", "If-Range": '"another"'},
        {"If-None-Match": known["etag"]},
    ]
    for method in ("GET", "HEAD"):
        for headers in requests:
            answers = []
            for client in (plain, ours):
                r = client.request(method, "/", headers=headers)
                boundary = re.search(r"boundary=(\w+)", r.headers.get("content-type", ""))
                boundary = boundary[1] if boundary else "none"
                kept = [(k, v.replace(boundary, "B")) for k, v in r.headers.items()]
                answers.append((r.status_code, kept, r.content.replace(boundary.encode(), b"B")))
            assert answers[0] == answers[1], (method, headers)


def test_a_comic_is_sent_in_large_pieces(routes, comic):
    """Every piece costs processor time, which limits the speed on a small server."""
    pieces = [message for message in _request(routes, "/opds/issues/i1") if message.get("body")]

    assert len(pieces) == CHUNKS
    assert CHUNK >= 1024 * 1024
