#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Metron takes 20 requests a minute. The real mokkari runs here, against a Metron that counts them."""

import json
import threading
from collections import OrderedDict
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from comicarr.app.core import pacing, runtime
from comicarr.app.metadata import metron, metron_limit
from comicarr.app.search import exact_lookup, service
from comicarr.app.series import comicsync


class Metron:
    def __init__(self):
        self.now = 1000.0
        self.results = 20
        self.issues = 9
        self.day = 5000
        self.has_headers = True
        self.is_down = False
        self.sent = []  # (path, was it answered)
        self.window = []
        self.lock = threading.Lock()

    def request(self, _method, url, params=None, **_kwargs):
        with self.lock:
            return self.answer(url, params or {})

    def answer(self, url, params):
        if self.is_down:
            raise requests.exceptions.ConnectionError("down")
        parts = urlsplit(url)
        query = {name: values[0] for name, values in parse_qs(parts.query).items()} | params
        self.window = [at for at in self.window if at > self.now - 60]
        is_taken = len(self.window) < 20 and self.day > 0
        self.sent.append((parts.path, is_taken))
        response = requests.Response()
        response.status_code = 200 if is_taken else 429
        if is_taken:
            self.window.append(self.now)
            self.day -= 1
            body = self.body(parts.path.strip("/").split("/")[1:], query, url.split("?")[0])
        else:
            body = {"detail": "Request was throttled."}
            wait = self.window[0] + 60 - self.now if self.day else 5 * 3600
            response.headers["Retry-After"] = str(int(wait))
        if self.has_headers:
            response.headers["X-RateLimit-Burst-Remaining"] = str(20 - len(self.window))
            response.headers["X-RateLimit-Sustained-Remaining"] = str(self.day)
        response._content = json.dumps(body).encode()
        return response

    def body(self, path, query, base):
        if path[0] == "series" and len(path) == 1:
            names = ["%s (%d)" % (query["name"], 1990 + n) for n in range(self.results)]
            rows = [
                dict(
                    id=n,
                    series=name,
                    year_began=1989 + n,
                    issue_count=self.issues,
                    volume=1,
                    modified="2026-01-01T00:00:00Z",
                )
                for n, name in enumerate(names, 1)
            ]
        elif path[0] == "series":
            number = int(path[1])
            return dict(
                id=number, name="Example", sort_name="Example", volume=1, year_began=1990, issue_count=self.issues,
                series_type=dict(id=1, name="Ongoing Series"), status="Ongoing", publisher=dict(id=1, name="P"),
                genres=[], associated=[], cv_id=1000 + number, desc="", modified="2026-01-01T00:00:00Z",
                resource_url="https://metron.cloud/series/example/",
            )  # fmt: skip
        else:
            rows = [
                dict(
                    id=n, issue="Example #%d" % n, number=str(n), cover_date="2020-01-01", cover_hash="",
                    series=dict(name="Example", volume=1, year_began=1990), modified="2026-01-01T00:00:00Z",
                    image="https://static.metron.cloud/%s-%d.jpg" % (query["series_id"], n),
                )
                for n in range(1, self.issues + 1)
                if query.get("number", str(n)) == str(n)
            ]  # fmt: skip
        page = int(query.get("page", 1))
        following = "&".join("%s=%s" % item for item in (query | {"page": page + 1}).items())
        return {
            "next": "%s?%s" % (base, following) if page * 100 < len(rows) else None,
            "results": rows[(page - 1) * 100 : page * 100],
        }

    @property
    def refused(self):
        return sum(not is_taken for _path, is_taken in self.sent)

    def wait(self, seconds):
        self.now += seconds
        return False


@pytest.fixture
def server(monkeypatch):
    from mokkari.session import Session

    server = Metron()
    config = SimpleNamespace(
        USE_METRON_SEARCH=True, METRON_USERNAME="u", METRON_PASSWORD="p", MANGADEX_ENABLED=False, COMICVINE_API="key"
    )
    monkeypatch.setattr(requests, "request", server.request)
    # mokkari's own count is of 30 a minute, over all the tests of a process.
    monkeypatch.setattr(Session, "_limiter", SimpleNamespace(try_acquire=lambda *_args: True))
    monkeypatch.setattr(metron_limit, "_budget", metron_limit._Budget())
    monkeypatch.setattr(metron_limit, "time", SimpleNamespace(monotonic=lambda: server.now))
    monkeypatch.setattr(pacing, "stopped_within", server.wait)
    monkeypatch.setattr(metron, "_IMAGE_CACHE", OrderedDict())
    monkeypatch.setattr(metron, "listLibrary", lambda: {})
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "metron_api", metron.initialize_metron_api())
    monkeypatch.setattr("comicarr.app.series.location.folder_for_new_series", lambda *_args: None)
    monkeypatch.setattr("comicarr.app.series.add_workers.queue_series_adds", lambda _items: None)
    return server


def search(name="Example"):
    return service.find_comic(SimpleNamespace(config=runtime.current().config), name, limit=20, offset=0)


def covers(found):
    return sum(bool(row["comicimage"]) for row in found["results"])


def add(number=1):
    return service.add_comic(SimpleNamespace(config=runtime.current().config), "metron-%d" % number)


@pytest.mark.parametrize("has_headers", [True, False])
@pytest.mark.parametrize("results", [19, 20, 60, 380])
def test_the_add_after_a_search_is_not_refused(server, results, has_headers):
    server.results, server.has_headers = results, has_headers

    found = search()

    assert len(found["results"]) == min(results, 20)
    assert covers(found) >= 10
    assert add()["comicid"] == "1001"
    assert server.refused == 0


def test_a_second_search_in_the_minute_leaves_covers_out_and_not_results(server):
    assert covers(search()) == 14
    metron._IMAGE_CACHE.clear()

    second = search("Other")

    assert (len(second["results"]), covers(second)) == (20, 0)
    assert [add(number)["success"] for number in (1, 2, 3, 4)] == [True] * 4
    assert server.refused == 0


def test_a_refused_add_says_how_long_and_sends_nothing_before(server):
    search()
    for number in range(1, 6):
        assert add(number)["success"]
    server.now += 18

    refused = add(6)
    again = add(6)

    assert refused == {
        "success": False,
        "status": 429,
        "error": "Metron takes no more requests from your account for now. Try again in 42 seconds.",
    }
    assert again == refused
    assert server.refused == 1
    server.now += 42
    assert add(6)["success"]


def test_a_refused_search_is_not_a_search_without_results(server):
    server.window = [server.now] * 20

    assert search() == {"error": "Metron takes no more requests from your account for now. Try again in 60 seconds."}


def test_a_failed_cover_is_asked_for_again(server):
    server.is_down = True
    assert metron.get_series_image("7") is None
    server.is_down = False
    assert metron.get_series_image("7") == "https://static.metron.cloud/7-1.jpg"


def test_the_cover_of_a_long_series_takes_one_request(server):
    server.results, server.issues = 3, 700

    assert covers(search()) == 3
    assert len(server.sent) == 1 + 3


def test_a_lookup_that_failed_is_not_a_missing_mapping(server):
    server.is_down = True

    answers = [add()["error"], service.add_series_from_provider(None, "metron", "1")["error"]]

    assert (
        answers
        == ["Metron could not look up this series. Check the connection and your Metron login, then try again."] * 2
    )
    assert "did not answer" in search()["error"]


def test_the_day_limit_names_a_way_out(server):
    server.day = 0

    assert add()["error"] == (
        "Metron takes no more requests from your account for now. "
        "Try again in 5 hours, or turn off Metron search in Settings to use ComicVine."
    )


def test_a_link_to_a_series_says_that_metron_refused(server):
    server.window = [server.now] * 20

    found = exact_lookup.lookup(SimpleNamespace(config=runtime.current().config), "metron", "7")

    assert "Try again in 60 seconds." in found["error"]


def test_a_refusal_by_mokkari_itself_counts_too(server, monkeypatch):
    from mokkari.exceptions import RateLimitError

    def refuse(_number):
        raise RateLimitError("too many", retry_after=30)

    monkeypatch.setattr(runtime.current().metron_api, "series", refuse)

    assert "Try again in 30 seconds." in add()["error"]


def test_the_newest_request_says_what_is_left(server):
    budget = metron_limit._Budget()
    first, second = budget.sending(), budget.sending()

    budget.answered(second, {"X-RateLimit-Burst-Remaining": "5"}, 200)
    budget.answered(first, {"X-RateLimit-Burst-Remaining": "12"}, 200)

    with budget.spare() as is_free:
        assert not is_free
    server.now += 60
    with budget.spare() as is_free:
        assert is_free


@pytest.fixture
def scan(monkeypatch, tmp_path):
    monkeypatch.setattr(comicsync, "_load_existing_series", lambda: {})
    monkeypatch.setattr(comicsync, "_SEARCHED_BEFORE", {})

    def run(folders):
        for number in range(folders):
            folder = tmp_path / ("Series %d (1995)" % number)
            folder.mkdir()
            (folder / "001.cbz").write_bytes(b"x")
        comicsync.comicScan(str(tmp_path))
        return comicsync.get_scan_progress()["results"]

    return run


def test_a_library_scan_waits_for_the_limit_and_leaves_the_reserve(server, scan):
    rows = scan(50)

    assert sum(row["matched"] for row in rows) == 50
    assert server.refused == 0
    assert len(server.window) <= 20 - metron_limit.RESERVE


def test_a_library_scan_does_not_wait_for_the_next_day(server, scan):
    server.day = 12

    rows = scan(30)

    assert 0 < sum(row["matched"] for row in rows) < 30
    assert all("no more requests" in row["error"] for row in rows if not row["matched"])
    assert server.refused <= 1


def test_a_waiting_scan_ends_when_comicarr_stops(server, scan, monkeypatch):
    def stop(_seconds):
        runtime.current().stopping.set()
        return True

    monkeypatch.setattr(pacing, "stopped_within", stop)
    try:
        scan(30)
    finally:
        runtime.current().stopping.clear()

    assert len(server.sent) < 20
