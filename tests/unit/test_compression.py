#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""JSON is gzipped, scripts use their built copies, and everything else reaches the client untouched."""

import asyncio
import gzip
import json
import os
import threading

import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient
from sse_starlette.sse import EventSourceResponse
from starlette.middleware.gzip import GZipMiddleware

from comicarr.app.core.middleware import CompressionMiddleware, SecurityHeadersMiddleware
from comicarr.app.main import CachedStaticFiles, create_app

ROWS = [{"ComicID": str(i), "ComicName": "Series %d" % i} for i in range(500)]
SCRIPT = b"console.log('comicarr');" * 200
BR = b"stand-in for brotli bytes"
# A fixed time: the default is the current second, which would differ between uses.
GZ = gzip.compress(SCRIPT, mtime=0)
INDEX = b"<!doctype html>" + b" " * 2000


@pytest.fixture
def app(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_bytes(INDEX)
    (dist / "assets" / "app.js").write_bytes(SCRIPT)
    (dist / "assets" / "app.js.gz").write_bytes(GZ)
    (dist / "assets" / "app.js.br").write_bytes(BR)
    (dist / "assets" / "plain.js").write_bytes(SCRIPT)
    (tmp_path / "notes.txt").write_bytes(SCRIPT)

    app = FastAPI()
    app.add_middleware(CompressionMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/api/rows")
    def rows():
        return ROWS

    @app.get("/api/feed")
    def feed():
        return Response(b"<feed>" + b"<entry/>" * 500, media_type="application/atom+xml; profile=opds-catalog")

    @app.get("/api/keys")
    def keys():
        return JSONResponse(ROWS, headers={"Cache-Control": "no-store"})

    @app.get("/api/export")
    def export():
        return Response(b"title,issue\n" * 500, media_type="text/csv")

    @app.get("/api/small")
    def small():
        return {"status": "ok"}

    @app.get("/api/image")
    def image():
        return Response(b"\xff\xd8" * 2000, media_type="image/jpeg")

    @app.get("/api/archive")
    def archive():
        return Response(b"PK" * 2000, media_type="application/octet-stream")

    @app.get("/api/encoded")
    def encoded():
        body = gzip.compress(json.dumps(ROWS).encode(), mtime=0)
        return Response(body, media_type="application/json", headers={"Content-Encoding": "gzip"})

    @app.get("/api/file")
    def file():
        return FileResponse(tmp_path / "notes.txt")

    @app.get("/api/log")
    def log():
        return StreamingResponse(iter(["line\n" * 1000] * 3), media_type="text/plain")

    app.mount("/", CachedStaticFiles(directory=str(dist), html=True), name="frontend")
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


def raw(client, path, accept=None, method="GET", **headers):
    """Status, headers and undecoded body."""
    headers = {name.replace("_", "-"): value for name, value in headers.items()}
    headers["Accept-Encoding"] = accept or ""
    with client.stream(method, path, headers=headers) as response:
        return response.status_code, response.headers, b"".join(response.iter_raw())


@pytest.mark.parametrize("accept", ["gzip", "gzip, deflate, br, zstd", "br;q=1.0, GZIP;q=0.5"])
def test_json_is_gzipped_with_the_same_content(client, accept):
    _, plain_headers, plain = raw(client, "/api/rows")
    status, headers, body = raw(client, "/api/rows", accept)

    assert status == 200
    assert headers["content-encoding"] == "gzip"
    assert headers["vary"] == "Accept-Encoding"
    assert int(headers["content-length"]) == len(body) < len(plain)
    assert gzip.decompress(body) == plain
    assert headers["content-type"] == plain_headers["content-type"]
    assert "content-security-policy" in headers


@pytest.mark.parametrize("accept", [None, "identity", "br", "gzip;q=0", "gzip; q=0.000, br"])
def test_a_client_that_does_not_accept_gzip_gets_plain_bytes(client, accept):
    _, headers, body = raw(client, "/api/rows", accept)

    assert json.loads(body) == ROWS
    assert "content-encoding" not in headers
    assert headers["vary"] == "Accept-Encoding"
    assert int(headers["content-length"]) == len(body)


@pytest.mark.parametrize(
    "path",
    [
        "/api/feed",
        "/api/keys",
        "/api/export",
        "/api/small",
        "/api/image",
        "/api/archive",
        "/api/encoded",
        "/api/file",
        "/api/log",
        "/api/nope",
    ],
)
def test_other_responses_are_untouched(client, path):
    plain_status, plain_headers, plain = raw(client, path)
    status, headers, body = raw(client, path, "gzip")

    assert (status, body) == (plain_status, plain)
    assert headers == plain_headers


def test_compression_runs_off_the_event_loop(client, monkeypatch):
    threads = []
    compress = gzip.compress

    def recording(*args, **kwargs):
        threads.append(threading.current_thread())
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return compress(*args, **kwargs)

    monkeypatch.setattr("comicarr.app.core.middleware.gzip.compress", recording)
    raw(client, "/api/rows", "gzip")
    assert len(threads) == 1


@pytest.mark.parametrize("media_type", ["text/event-stream", "text/plain"])
def test_a_stream_is_sent_piece_by_piece(media_type):
    """Headers go out before the first event exists, and each event before the next one does."""
    sent = []
    seen = []

    async def pieces():
        for number in range(3):
            seen.append(len(sent))
            yield {"data": number} if media_type == "text/event-stream" else "piece %d" % number

    async def streaming_app(scope, receive, send):
        response = EventSourceResponse if media_type == "text/event-stream" else StreamingResponse
        await response(pieces(), media_type=media_type)(scope, receive, send)

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET",
        "path": "/",
        "headers": [(b"accept-encoding", b"gzip")],
    }
    asyncio.run(CompressionMiddleware(streaming_app)(scope, receive, send))

    assert seen == [1, 2, 3]
    assert not any(name == b"content-encoding" for name, _ in sent[0]["headers"])


def test_a_compressing_proxy_does_not_compress_twice(app):
    _, headers, body = raw(TestClient(GZipMiddleware(app)), "/api/rows", "gzip")
    assert headers["content-encoding"] == "gzip"
    assert json.loads(gzip.decompress(body)) == ROWS


@pytest.mark.parametrize(
    "accept, coding, expected",
    [
        (None, None, SCRIPT),
        ("gzip, deflate", "gzip", GZ),
        ("gzip, deflate, br, zstd", "br", BR),
        ("gzip;q=0, br;q=0", None, SCRIPT),
    ],
    ids=["no-header", "gzip", "br", "refused"],
)
def test_static_file_uses_the_built_copy(client, accept, coding, expected):
    _, plain_headers, _ = raw(client, "/assets/app.js")
    for method in ("GET", "HEAD"):
        status, headers, body = raw(client, "/assets/app.js", accept, method)
        assert status == 200
        assert headers.get("content-encoding") == coding
        assert headers["content-type"] == plain_headers["content-type"]
        assert headers["vary"] == "Accept-Encoding"
        assert headers["cache-control"] == "public, max-age=31536000, immutable"
        assert int(headers["content-length"]) == len(expected)
        if method == "GET" and coding == "gzip":
            assert gzip.decompress(body) == SCRIPT
        else:
            assert body == (expected if method == "GET" else b"")


def test_static_file_without_a_copy_is_served_plain(client):
    status, headers, body = raw(client, "/assets/plain.js", "gzip, br")
    assert (status, body) == (200, SCRIPT)
    assert "content-encoding" not in headers


def test_a_script_changed_after_the_build_is_served_plain(app, client, tmp_path):
    script = tmp_path / "dist" / "assets" / "app.js"
    script.write_bytes(b"patched")
    built = script.with_name("app.js.gz").stat().st_mtime
    os.utime(script, (built + 1, built + 1))

    for accept in ("gzip", "br"):
        _, headers, body = raw(client, "/assets/app.js", accept)
        assert body == b"patched"
        assert "content-encoding" not in headers


@pytest.mark.parametrize("path", ["/", "/index.html", "/series/42"])
def test_the_page_itself_stays_plain_for_a_proxy_that_edits_it(client, path):
    _, headers, body = raw(client, path, "gzip, br")
    assert "content-encoding" not in headers
    assert headers["cache-control"] == "no-cache"
    assert body == INDEX


@pytest.mark.parametrize("accept", [None, "gzip", "br"])
def test_each_static_copy_revalidates_with_its_own_etag(client, accept):
    _, headers, _ = raw(client, "/assets/app.js", accept)
    status, not_modified, body = raw(client, "/assets/app.js", accept, If_None_Match=headers["etag"])

    assert (status, body) == (304, b"")
    assert not_modified["etag"] == headers["etag"]
    assert not_modified["vary"] == "Accept-Encoding"
    assert "content-encoding" not in not_modified

    etags = {raw(client, "/assets/app.js", other)[1]["etag"] for other in (None, "gzip", "br")}
    assert len(etags) == 3


@pytest.mark.parametrize("accept", [None, "gzip", "br"])
def test_an_interrupted_download_resumes_in_the_same_encoding(client, accept):
    _, headers, whole = raw(client, "/assets/app.js", accept)
    for validator in (headers["etag"], headers["last-modified"]):
        status, resumed, rest = raw(client, "/assets/app.js", accept, Range="bytes=10-", If_Range=validator)
        assert status == 206
        assert whole[:10] + rest == whole
        assert resumed["content-range"] == "bytes 10-%d/%d" % (len(whole) - 1, len(whole))
        assert int(resumed["content-length"]) == len(rest)
        assert resumed.get("content-encoding") == headers.get("content-encoding")


def test_a_resume_with_another_copys_etag_starts_over(client):
    _, compressed, _ = raw(client, "/assets/app.js", "gzip")
    status, headers, body = raw(client, "/assets/app.js", Range="bytes=10-", If_Range=compressed["etag"])
    assert (status, body) == (200, SCRIPT)
    assert "content-encoding" not in headers


def test_the_app_compresses_inside_every_other_middleware():
    assert create_app().user_middleware[-1].cls is CompressionMiddleware
