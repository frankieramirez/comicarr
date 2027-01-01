#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A dropped download goes on where it stopped, and never with bytes of another file.

Real downloaders and real HTTP: only the file host is scripted, one answer per request.
"""

import json
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from comicarr.app.common import remote_artifacts
from comicarr.app.core import runtime
from comicarr.app.downloads import getcomics
from comicarr.app.downloads.ddl import mediafire, pixeldrain

BODY = random.Random(7).randbytes(300_000)
OTHER = random.Random(8).randbytes(300_000)
SIZE = len(BODY)
CUT = 200_000


class _Host:
    """Answers the n-th request for the file with ``script[n]``, and the rest with the last one."""

    def __init__(self):
        self.script = [{}]
        self.ranges = []
        self.if_ranges = []
        self.sent = 0
        self.stalled = threading.Event()
        host = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                host.answer(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d/Example.cbz" % self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.stalled.set()
        self.server.shutdown()
        self.server.server_close()

    def answer(self, request):
        """Keys of an answer: status, headers, body, cut (bytes sent before the drop), stall, refuse, chunked."""
        asked = request.headers.get("Range")
        answer = self.script[min(len(self.ranges), len(self.script) - 1)]
        self.ranges.append(asked)
        self.if_ranges.append(request.headers.get("If-Range"))
        request.close_connection = True
        if answer.get("refuse"):
            return
        start = int(asked[len("bytes=") : -1]) if asked else 0
        body = answer.get("body", BODY[start:])
        if callable(body):
            body = body(start)
        headers = {"ETag": '"one"', "Content-Length": len(body)}
        if asked:
            headers["Content-Range"] = "bytes %d-%d/%d" % (start, SIZE - 1, SIZE)
        if answer.get("chunked"):
            headers.update({"Content-Length": None, "Transfer-Encoding": "chunked"})
            body = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
        headers.update(answer.get("headers", {}))
        request.send_response(answer.get("status", 206 if asked else 200))
        for name, value in headers.items():
            if value is not None:
                request.send_header(name, value)
        request.end_headers()
        part = body[: answer.get("cut", len(body))]
        self.sent += len(part)
        request.wfile.write(part)
        if answer.get("stall"):
            self.stalled.wait(30)


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setattr(remote_artifacts, "RESUME_WAITS", (0, 0, 0))
    scripted = _Host()
    yield scripted
    scripted.close()


def _fetch(host, timeout=10, **options):
    with requests.Session() as session:
        response = session.get(host.url, stream=True, timeout=timeout)
        return b"".join(remote_artifacts.resumable_chunks(session, response, 1024, timeout=timeout, **options))


def test_received_bytes_are_noted_while_the_file_is_still_coming(host, monkeypatch):
    monkeypatch.setitem(remote_artifacts._received, "at", None)
    assert remote_artifacts.minutes_without_bytes() is None
    with requests.Session() as session:
        response = session.get(host.url, stream=True, timeout=10)
        next(remote_artifacts.resumable_chunks(session, response, 1024, timeout=10))
        assert remote_artifacts.minutes_without_bytes() < 1


def test_a_healthy_host_gets_the_one_request_it_always_got(host):
    assert _fetch(host) == BODY
    assert host.ranges == [None]
    assert host.sent == SIZE


def test_a_dropped_download_asks_only_for_the_rest(host):
    host.script = [{"cut": CUT}, {"cut": 50_000}, {}]

    assert _fetch(host) == BODY

    starts = [int(asked[len("bytes=") : -1]) for asked in host.ranges[1:]]
    assert host.ranges[0] is None and len(starts) == 2
    # The last read of 1024 bytes, to compare, and what was not handed over yet are asked for again.
    assert CUT - 2 * 1024 <= starts[0] <= CUT - 1024
    assert SIZE <= host.sent <= SIZE + 4 * 1024
    assert host.if_ranges == [None, '"one"', '"one"']


def test_the_number_of_requests_for_one_file_is_limited(host):
    host.script = [{"cut": 10_000}]

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        _fetch(host)

    assert len(host.ranges) == 1 + len(remote_artifacts.RESUME_WAITS)


def test_a_host_that_refuses_for_a_moment_is_asked_again(host):
    host.script = [{"cut": CUT}, {"refuse": True}, {}]

    assert _fetch(host) == BODY
    assert len(host.ranges) == 3


@pytest.mark.parametrize(
    "answer",
    [
        {"status": 200, "body": BODY},
        {"status": 200, "body": OTHER, "headers": {"ETag": '"two"', "Content-Range": None}},
        {"status": 416, "body": b""},
        {"status": 503, "body": b""},
        {"headers": {"Content-Range": "bytes 0-%d/%d" % (SIZE - 1, SIZE)}, "body": BODY},
        {"headers": {"Content-Range": None}},
        {"headers": {"Content-Range": "bytes %d-%d/%d" % (CUT, SIZE, SIZE + 1)}},
        {"headers": {"ETag": '"two"'}},
        {"headers": {"ETag": None}},
        {"body": lambda start: BODY[: SIZE - start]},
        {"body": lambda start: OTHER[start:]},
        {"headers": {"Content-Encoding": "gzip"}},
        {"chunked": True, "body": BODY[-1000:]},
        {"chunked": True, "body": BODY},
    ],
    ids=[
        "whole-file",
        "changed-file",
        "range-refused",
        "busy",
        "wrong-start",
        "no-range",
        "other-size",
        "other-etag",
        "etag-gone",
        "bytes-from-the-start",
        "bytes-of-another-file",
        "encoded",
        "too-few-bytes",
        "too-many-bytes",
    ],
)
def test_an_answer_that_is_not_the_rest_ends_the_download(host, answer):
    host.script = [{"cut": CUT}, answer]

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        _fetch(host)

    assert len(host.ranges) == 2


@pytest.mark.parametrize(
    "first",
    [
        {"chunked": True, "cut": CUT},
        {"headers": {"Content-Encoding": "br"}, "cut": CUT},
        {"status": 404, "cut": CUT},
    ],
    ids=["unknown-size", "encoded", "error-page"],
)
def test_an_answer_whose_bytes_cannot_be_counted_is_not_resumed(host, first):
    host.script = [first]

    with pytest.raises(requests.exceptions.RequestException):
        _fetch(host)

    assert host.ranges == [None]


OLD = "Sun, 01 Feb 2026 00:00:00 GMT"
NOW = "Sun, 01 Mar 2026 00:00:00 GMT"


@pytest.mark.parametrize(
    "headers, validator",
    [
        ({"ETag": '"one"', "Last-Modified": OLD}, '"one"'),
        ({"ETag": 'W/"one"', "Last-Modified": OLD}, OLD),
        ({"ETag": None, "Last-Modified": OLD}, OLD),
        ({"ETag": 'W/"one"'}, None),
        ({"ETag": "one"}, None),
        ({"ETag": None}, None),
        ({"ETag": None, "Last-Modified": NOW}, None),
        ({"ETag": None, "Last-Modified": "yesterday"}, None),
    ],
    ids=["etag", "weak-etag-and-date", "date", "weak-etag", "bad-etag", "nothing", "just-changed", "bad-date"],
)
def test_only_a_host_that_can_say_the_file_is_unchanged_is_asked_to_go_on(host, monkeypatch, headers, validator):
    monkeypatch.setattr(BaseHTTPRequestHandler, "date_time_string", lambda _self: NOW)
    host.script = [{"cut": CUT, "headers": headers}, {"headers": headers}]

    if validator is None:
        with pytest.raises(requests.exceptions.ChunkedEncodingError):
            _fetch(host)
        assert host.if_ranges == [None]
    else:
        assert _fetch(host) == BODY
        assert host.if_ranges == [None, validator]


def test_an_answer_that_never_ends_is_cut_off(host):
    endless = {"chunked": True, "body": lambda start: BODY[start:] + bytes(20_000_000)}
    host.script = [{"cut": CUT}, endless]
    received = 0

    with requests.Session() as session, pytest.raises(requests.exceptions.ChunkedEncodingError):
        response = session.get(host.url, stream=True, timeout=10)
        for chunk in remote_artifacts.resumable_chunks(session, response, 1024, timeout=10):
            received += len(chunk)

    assert received <= SIZE


def test_a_drop_before_the_first_bytes_leaves_nothing_to_compare_and_is_not_resumed(host):
    host.script = [{"cut": 0}, {}]

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        _fetch(host)

    assert host.ranges == [None]


def test_a_new_date_ends_the_download(host):
    host.script = [
        {"cut": CUT, "headers": {"ETag": None, "Last-Modified": OLD}},
        {"headers": {"ETag": None, "Last-Modified": NOW}},
    ]

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        _fetch(host)


def test_a_caller_that_checks_the_file_itself_needs_no_validator(host):
    host.script = [{"cut": CUT, "headers": {"ETag": None}}, {"headers": {"ETag": None}}]

    assert _fetch(host, verified=True) == BODY
    assert host.if_ranges == [None, None]


def test_a_host_that_goes_silent_is_not_asked_again(host):
    host.script = [{"cut": CUT, "stall": True}]

    with pytest.raises(requests.exceptions.ConnectionError):
        _fetch(host, timeout=0.3)

    assert host.ranges == [None]


def test_a_host_that_does_not_answer_the_request_for_the_rest_is_not_asked_again(host):
    host.script = [{"cut": CUT}]
    real_answer = host.answer

    def silent_second(request):
        if len(host.ranges) == 1:
            host.ranges.append(request.headers.get("Range"))
            host.stalled.wait(30)
            return
        real_answer(request)

    host.answer = silent_second

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        _fetch(host, timeout=0.3)

    assert len(host.ranges) == 2


@pytest.fixture
def downloads(tmp_path, monkeypatch, host):
    folder = tmp_path / "downloads"
    folder.mkdir()
    config = SimpleNamespace(DDL_LOCATION=str(folder), SECURE_DIR=str(tmp_path), CACHE_DIR=str(tmp_path))
    config.ENABLE_PROXY = config.ENABLE_FLARESOLVERR = False
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr("comicarr.app.core.db.upsert", lambda *args, **kwargs: None)
    real_get = requests.Session.get

    def get(session, url, **kwargs):
        if url.endswith("/info"):
            info = {"availability": "", "name": "Example.cbz", "size": SIZE, "can_download": True}
            answer = requests.Response()
            answer.status_code, answer._content = 200, json.dumps(info).encode()
            return answer
        if url == "https://pixeldrain.example/u/x":
            return SimpleNamespace(url=url)
        if url == "https://mediafire.example/x" and "asked" not in host.__dict__:
            host.asked = True
            return SimpleNamespace(headers={"Content-Disposition": "attachment; filename=Example.cbz"})
        return real_get(session, host.url, **kwargs)

    monkeypatch.setattr(requests.Session, "get", get)
    return folder


def _download(kind, host):
    if kind == "mediafire":
        return mediafire.MediaFire().ddl_download("https://mediafire.example/x", "post", "issue-1")
    if kind == "pixeldrain":
        return pixeldrain.PixelDrain().ddl_download("https://pixeldrain.example/u/x", "post", "issue-1")
    return getcomics.GC().downloadit(id="post", link=host.url, mainlink=None, issueid="issue-1", link_type="GC-Main")


@pytest.mark.parametrize("kind", ["main", "mediafire", "pixeldrain"])
def test_each_host_reads_a_file_in_few_large_pieces(host, downloads, monkeypatch, kind):
    pieces = []
    real_iter = requests.Response.iter_content

    def counted(response, *args, **kwargs):
        for piece in real_iter(response, *args, **kwargs):
            pieces.append(len(piece))
            yield piece

    monkeypatch.setattr(requests.Response, "iter_content", counted)

    assert _download(kind, host)["success"] is True
    assert sum(pieces) == SIZE
    assert len(pieces) <= SIZE // (64 * 1024) + 1


@pytest.mark.parametrize("cuts", [(CUT,), (65_536,), (65_537,), (131_071, 65_537)])
@pytest.mark.parametrize("kind", ["main", "mediafire", "pixeldrain"])
def test_each_host_publishes_the_whole_file_after_a_drop(host, downloads, kind, cuts):
    host.script = [*({"cut": cut} for cut in cuts), {}]

    result = _download(kind, host)

    assert result["success"] is True
    [published] = downloads.iterdir()
    assert published.name == "Example[__issue-1__].cbz"
    assert published.read_bytes() == BODY
    assert len(host.ranges) == len(cuts) + 1


@pytest.mark.parametrize("kind", ["main", "mediafire"])
def test_a_download_that_cannot_go_on_publishes_nothing(host, downloads, kind):
    host.script = [{"cut": CUT}, {"status": 200, "body": OTHER}]

    assert _download(kind, host)["success"] is False
    assert list(downloads.iterdir()) == []
