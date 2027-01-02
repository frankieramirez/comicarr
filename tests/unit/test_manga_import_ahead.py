#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A library import reads MangaDex ahead, and stores what single adds store.

The import runs through the real worker, ledger and manga add against the
recorded MangaDex answers. What is counted is the requests.
"""

import copy
import threading
import time
from collections import Counter
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from comicarr.app import main
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.manga import add as manga_add
from comicarr.app.manga import mangadex, mangadex_ahead
from comicarr.app.metadata import service as metadata_service
from comicarr.app.series import add_workers
from comicarr.app.series import service as series_service
from tests.fakes.manga import MANGADEX_ID, FakeMangaDex, _response

IDS = ["be7fd0c5-209a-440c-b20d-%012d" % n for n in range(1, 7)]


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    context = AppContext(data_dir=str(tmp_path))
    context.config = SimpleNamespace(
        CV_ONLY=False,
        MANGADEX_ENABLED=True,
        MANGADEX_LANGUAGES="en",
        MANGADEX_CONTENT_RATING="safe",
        MANGA_DESTINATION_DIR=None,
        MANGA_DIR=None,
        DESTINATION_DIR=None,
        CREATE_FOLDERS=False,
        FOLDER_FORMAT="$Series ($Year)",
        AUTOWANT_ALL=False,
    )
    monkeypatch.setattr(runtime, "_runtime", context)
    monkeypatch.setattr(series_service, "ComicSort", lambda **_kwargs: None)
    monkeypatch.setattr(mangadex, "_rate_limit_interval", 0)
    monkeypatch.setattr(mangadex, "_refusals", mangadex._Refusals())
    monkeypatch.setattr(mangadex, "_PAUSE_SECONDS", {429: 0, 403: 0})
    monkeypatch.setattr(mangadex_ahead, "_REST_SECONDS", 0)
    monkeypatch.setattr(mangadex_ahead, "import_reads", mangadex_ahead.ImportReads())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    mangadex.clear_cache()
    yield context
    context.stopping.set()
    mangadex.clear_cache()
    mangadex.use_answers(None)
    db.shutdown_engine()


@pytest.fixture
def covers(monkeypatch):
    """The covers asked for, and whether each had MangaDex's pace or ComicVine's pause."""
    asked = []

    def cover(comicid, _url, wait=None):
        asked.append((comicid, "comicvine" if wait is None else "mangadex"))
        return {"status": "success"}

    monkeypatch.setattr(metadata_service, "getImage", cover)
    return asked


@pytest.fixture
def api(ctx, covers, monkeypatch):
    fake = FakeMangaDex()
    for number, manga_id in enumerate(IDS):
        manga = copy.deepcopy(fake.manga[MANGADEX_ID])
        manga["id"] = manga_id
        manga["attributes"]["title"] = {"en": "Series %d" % number}
        manga["attributes"]["links"] = {"mal": str(number + 1)}
        # The search defaults leave the last of these out.
        manga["attributes"]["contentRating"] = list(mangadex.CONTENT_RATING_MAP)[number % 4]
        fake.manga[manga_id] = manga
        fake.chapters[manga_id] = copy.deepcopy(fake.chapters[MANGADEX_ID])[: number + 3]
        fake.aggregates[manga_id] = fake.aggregates[MANGADEX_ID]
    return fake.install(monkeypatch)


def _import(ctx, manga_ids):
    add_workers.queue_library_import([{"comicid": "md-" + i, "comicname": i, "seriesyear": "2011"} for i in manga_ids])
    worker = ctx.mass_add_pool
    if worker is not None:
        worker.join(20)
        assert not worker.is_alive()


def _rows():
    changing = ("LastUpdated", "DateAdded")
    return [
        sorted(
            repr(sorted((key, str(value)) for key, value in row.items() if key not in changing))
            for row in db.select_all(select(table))
        )
        for table in (comics, issues)
    ]


def _rows_of_single_adds(manga_ids):
    """What ``manga_ids`` leave behind when each is added alone. Empties the library again."""
    for manga_id in manga_ids:
        manga_add.add_mangadex("md-" + manga_id)
    rows = _rows()
    with db.get_engine().begin() as conn:
        conn.execute(delete(comics))
        conn.execute(delete(issues))
    mangadex.clear_cache()
    return rows


def _asked(api):
    """How often each kind of request was made: details, shared, chapter, aggregate."""
    kinds = Counter()
    for call in api.calls:
        parts = call["path"].split("/")[1:]
        kinds["shared" if parts == ["manga"] else "details" if len(parts) == 2 else parts[-1]] += 1
    return dict(kinds)


@pytest.mark.parametrize("include_unavailable", [False, True])
def test_an_import_asks_for_the_details_of_all_series_once(ctx, api, covers, include_unavailable):
    ctx.config.MANGADEX_INCLUDE_UNAVAILABLE = include_unavailable
    alone = _rows_of_single_adds(IDS)
    api.calls.clear()
    covers.clear()

    _import(ctx, IDS)

    assert _rows() == alone
    assert _asked(api) == {"shared": 1, "chapter": 6, "aggregate": 6}
    assert all(
        ("includeUnavailable" in call["params"]) == include_unavailable
        for call in api.calls
        if call["path"] == "/chapter"
    )
    assert covers == [("md-" + i, "mangadex") for i in IDS]


def test_one_series_alone_is_added_as_before(ctx, api, covers):
    _rows_of_single_adds(IDS[:1])
    before, covers[:] = list(api.calls), []
    api.calls.clear()

    _import(ctx, IDS[:1])

    assert api.calls == before
    assert covers == [("md-" + IDS[0], "comicvine")]


def test_the_usual_pause_stays_before_every_other_cover(ctx, monkeypatch, tmp_path):
    ctx.config.CACHE_DIR, ctx.config.CVAPI_RATE, ctx.config.CV_VERIFY = str(tmp_path), 3, True
    waits = []
    monkeypatch.setattr(metadata_service.time, "sleep", waits.append)
    monkeypatch.setattr(metadata_service.requests, "get", lambda *_a, **_k: SimpleNamespace(status_code=404))

    metadata_service.getImage("1", "https://example.org/1.jpg")
    metadata_service.getImage("1", "https://example.org/1.jpg", wait=lambda: waits.append("mangadex"))

    assert waits == [3, "mangadex"]


def _without_first(rows):
    return rows[1:]


def _of_another_type(rows):
    rows[0]["type"] = "chapter"
    return rows


def _without_title(rows):
    rows[0]["attributes"]["title"] = {}
    return rows


def _without_cover_name(rows):
    for relationship in rows[0]["relationships"]:
        relationship.pop("attributes")
    return rows


def _with_two_authors(rows):
    rows[0]["relationships"].insert(0, {"id": "x", "type": "author", "attributes": {"name": "Somebody"}})
    return rows


@pytest.mark.parametrize(
    "answer", [_without_first, _of_another_type, _without_title, _without_cover_name, _with_two_authors]
)
def test_a_series_whose_shared_details_are_in_doubt_is_asked_for_alone(ctx, api, covers, monkeypatch, answer):
    _doubt(api, monkeypatch, lambda body: body.update(data=(rows := answer(body["data"])), total=len(rows)))
    alone = _rows_of_single_adds(IDS)
    api.calls.clear()
    covers.clear()

    _import(ctx, IDS)

    assert _rows() == alone
    assert _asked(api) == {"shared": 1, "details": 1, "chapter": 6, "aggregate": 6}
    assert [pace for _id, pace in covers] == ["comicvine"] + ["mangadex"] * 5


def _doubt(api, monkeypatch, change):
    real = api._by_id

    def by_id(url, ids, params):
        body = real(url, ids, params).json()
        return _response(url, change(body) or body)

    monkeypatch.setattr(api, "_by_id", by_id)


@pytest.mark.parametrize(
    "change",
    [
        lambda body: body["data"][0].update(id=MANGADEX_ID),
        lambda body: body["data"][0].update(id=IDS[1]),
        lambda body: body.update(total=7),
        lambda body: body.update(data=None),
        lambda body: body.update(data=["x"] * 6),
        lambda body: body.pop("data") and None,
        lambda body: body.update(result="error"),
        lambda body: [body],
    ],
    ids=["another series", "twice", "total", "null", "no objects", "no data", "error", "a list"],
)
def test_a_shared_answer_that_is_wrong_is_not_used_at_all(ctx, api, covers, monkeypatch, change):
    _doubt(api, monkeypatch, change)
    alone = _rows_of_single_adds(IDS)
    api.calls.clear()
    covers.clear()

    _import(ctx, IDS)

    assert _rows() == alone
    assert _asked(api) == {"shared": 1, "details": 6, "chapter": 6, "aggregate": 6}
    assert {pace for _id, pace in covers} == {"comicvine"}


def _refuse(api, monkeypatch, refused, status=429, body=None):
    """Answer with HTTP 429 when ``refused(path, manga ID)``."""
    real = api.handle

    def handle(method, url, params, headers):
        path = url.split("mangadex.org")[1]
        if refused(path, params.get("manga") or path.split("/")[-2]):
            return _response(url, body or {"result": "error"}, status=status)
        return real(method, url, params, headers)

    monkeypatch.setattr(api, "handle", handle)


@pytest.mark.parametrize("kind", ["/chapter", "/aggregate"])
def test_a_request_refused_ahead_is_made_again_by_the_add(ctx, api, monkeypatch, kind):
    alone = _rows_of_single_adds(IDS)
    once = iter([True])
    _refuse(api, monkeypatch, lambda path, manga_id: path.endswith(kind) and manga_id == IDS[2] and next(once, False))

    _import(ctx, IDS)

    assert _rows() == alone


def test_two_failing_series_end_the_reading_ahead(ctx, api, monkeypatch):
    started = []
    real = mangadex_ahead._Series._read
    monkeypatch.setattr(mangadex_ahead._Series, "_read", lambda self: started.append(self._id) or real(self))
    _refuse(api, monkeypatch, lambda path, _id: path == "/chapter")

    _import(ctx, IDS)

    # The first two, and the two that were being read when the second one failed.
    assert sorted(started) == IDS[:4]


def test_a_series_the_add_will_refuse_is_not_read(ctx, api):
    db.upsert("comics", {"ComicName": "Here", "MalID": "2", "Status": "Active"}, {"ComicID": "mal-2"})

    _import(ctx, IDS)

    asked_for = {call["params"].get("manga") or call["path"].split("/")[2] for call in api.calls[1:]}
    assert asked_for == set(IDS) - {IDS[1]}


def test_few_series_and_few_pages_are_held(ctx, api, monkeypatch):
    chapter = api.chapters[MANGADEX_ID][0]
    for manga_id in IDS:
        api.chapters[manga_id] = [
            {**chapter, "attributes": {**chapter["attributes"], "chapter": str(n)}} for n in range(750)
        ]
    held = []
    prepare = mangadex_ahead.ImportReads.prepare

    def watched(self, comicid):
        ready = prepare(self, comicid)
        pages = [sum(key[0] == "/chapter" for key in list(s.answers)) for s in self._batch.values() if s]
        held.append((sum(bool(count) for count in pages), max(pages)))
        return ready

    monkeypatch.setattr(mangadex_ahead.ImportReads, "prepare", watched)
    _import(ctx, IDS)

    assert max(series for series, _pages in held) <= 1 + mangadex_ahead._SERIES_AHEAD
    assert max(pages for _series, pages in held) == mangadex_ahead._MOST_PAGES
    assert _asked(api)["chapter"] == 6 * 8
    assert mangadex_ahead.import_reads._batch == {}


def test_all_threads_share_one_pace(monkeypatch):
    monkeypatch.setattr(mangadex, "_rate_limit_interval", 0.02)
    monkeypatch.setattr(mangadex, "_last_request_time", 0)
    sent, lock = [], threading.Lock()

    def ask():
        for _ in range(4):
            mangadex._rate_limit()
            with lock:
                sent.append(mangadex._last_request_time)

    threads = [threading.Thread(target=ask) for _ in range(4)]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(sent) == 16
    assert time.monotonic() - started >= 15 * 0.02


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    """A clock that only sleeping moves, and what MangaDex answers: (status, headers, body) or an exception."""
    clock = SimpleNamespace(now=1000.0, slept=[], sent=[], answers=[])

    def sleep(seconds):
        clock.slept.append(round(seconds, 3))
        clock.now += seconds

    def get(url, **_kwargs):
        clock.sent.append(round(clock.now, 3))
        answer = clock.answers.pop(0) if clock.answers else 200
        if isinstance(answer, Exception):
            raise answer
        status, headers, body = answer if isinstance(answer, tuple) else (answer, {}, {})
        response = _response(url, body, status=status)
        response.headers.update(headers)
        return response

    stopped = SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep, time=lambda: 5000.0 + clock.now)
    monkeypatch.setattr(mangadex, "time", stopped)
    monkeypatch.setattr(mangadex.requests, "get", get)
    monkeypatch.setattr(mangadex, "_refusals", mangadex._Refusals())
    monkeypatch.setattr(mangadex, "_last_request_time", 0)
    return clock


def _ask(times):
    return [mangadex._make_request("/manga/x") is not None for _ in range(times)]


def test_the_pace_keeps_a_margin_to_the_limit_of_mangadex(clock):
    assert _ask(5) == [True] * 5
    assert clock.sent == [1000, 1000.25, 1000.5, 1000.75, 1001]


def test_a_refusal_pauses_and_slows_down_what_follows_for_a_while(clock):
    clock.answers = [429, 200, 200, 429, 200, 200]

    assert _ask(6) == [False, True, True, False, True, True]
    assert clock.sent == [1000, 1002, 1002.5, 1003, 1005, 1006]

    clock.now += mangadex._SLOW_SECONDS + 1
    clock.sent.clear()
    _ask(2)
    assert clock.sent[1] - clock.sent[0] == 0.25


@pytest.mark.parametrize(
    ("headers", "pause"),
    [
        ({}, 2),
        ({"Retry-After": "4"}, 4),
        ({"X-RateLimit-Retry-After": "6003"}, 3),
        ({"X-RateLimit-Retry-After": "6040"}, 40),
        ({"Retry-After": "900000"}, 600),
        ({"Retry-After": "-5"}, 2),
        ({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, 2),
        ({"Retry-After": "nan"}, 2),
        ({"X-RateLimit-Retry-After": "soon"}, 2),
    ],
)
def test_the_pause_is_the_one_mangadex_asks_for(clock, headers, pause):
    clock.answers = [(429, headers, {})]
    _ask(1)

    assert mangadex.pause_left() == pause


def test_nothing_is_sent_and_nobody_waits_during_a_ban(clock):
    clock.answers = [403]

    assert _ask(3) == [False] * 3
    assert (clock.sent, clock.slept) == ([1000], [])

    clock.now += 60
    assert _ask(1) == [True]


def test_no_answer_is_a_refusal_only_during_a_ban(clock):
    timeout = mangadex.requests.exceptions.Timeout()
    clock.answers = [timeout, 403, timeout]

    _ask(1)
    assert mangadex.pause_left() == 0
    _ask(1)
    assert mangadex.pause_left() == 60
    clock.now += 60
    _ask(1)
    assert mangadex.pause_left() == 120


def test_a_forbidden_series_is_not_a_ban(clock):
    clock.answers = [(403, {}, {"result": "error", "errors": []})]

    assert _ask(2) == [False, True]


def test_requests_refused_together_count_once(clock):
    for _ in range(3):
        mangadex._refused(429, {}, sent=clock.now - 1)
        clock.now += 0.1

    assert (mangadex._refusals.slowdowns, mangadex._refusals.in_a_row) == (1, 1)


@pytest.mark.parametrize("path", ["", "/chapter", "/aggregate"])
def test_an_import_waits_for_the_end_of_a_ban_and_misses_nothing(ctx, api, monkeypatch, path):
    alone = _rows_of_single_adds(IDS)
    monkeypatch.setattr(mangadex, "_PAUSE_SECONDS", {429: 0, 403: 1})
    monkeypatch.setattr(mangadex, "_LONGEST_WAIT", 0)
    banned = []

    def refused(asked_for, _id):
        if asked_for.endswith(path) and not banned or banned and time.monotonic() - banned[0] < 1:
            banned.append(time.monotonic())
        return bool(banned) and time.monotonic() - banned[0] < 1

    _refuse(api, monkeypatch, refused, 403, ["a page for people"])

    _import(ctx, IDS)

    assert _rows() == alone
    assert _states() == []
    assert len(banned) <= 3, "only what was on its way with the first one"


def test_a_ban_without_end_does_not_hold_an_import_forever(ctx, api, monkeypatch):
    monkeypatch.setattr(mangadex, "_PAUSE_SECONDS", {429: 0, 403: 0.1})
    monkeypatch.setattr(mangadex, "_LONGEST_WAIT", 0)
    refused = []
    _refuse(api, monkeypatch, lambda path, _id: refused.append(path) or True, 403, ["a page for people"])

    _import(ctx, IDS)

    assert _states() == [], "every series has its outcome"
    assert len(refused) == mangadex._MOST_REFUSALS + 1, "the last two series fail without a request"


def test_a_stop_does_not_wait_for_the_end_of_a_ban(ctx, api, monkeypatch):
    monkeypatch.setattr(mangadex, "_PAUSE_SECONDS", {429: 0, 403: 60})
    refused = threading.Event()
    _refuse(api, monkeypatch, lambda *_args: refused.set() or True, 403, ["a page for people"])
    add_workers.queue_library_import([{"comicid": "md-" + i, "comicname": i, "seriesyear": ""} for i in IDS])
    assert refused.wait(10)

    ctx.stopping.set()
    ctx.add_list.put("exit")
    ctx.mass_add_pool.join(5)

    assert not ctx.mass_add_pool.is_alive()
    assert _states() == ["accepted"] * 6


def test_a_single_add_goes_before_an_import_that_waits_for_mangadex(ctx, api, monkeypatch):
    monkeypatch.setattr(mangadex, "import_pause", lambda: 0 if added else 0.01)
    added = []
    monkeypatch.setattr(add_workers.comic_add, "add_comic", lambda comicid, **_kwargs: added.append(comicid) or {})
    add_workers.queue_library_import([{"comicid": "md-" + IDS[0], "comicname": "", "seriesyear": ""}])
    time.sleep(0.2)
    assert added == []

    add_workers.queue_series_adds([{"comicid": "5000", "comicname": None}])
    ctx.mass_add_pool.join(20)

    assert added == ["5000", "md-" + IDS[0]]


# ---------------------------------------------------------------------------
# Stopping
# ---------------------------------------------------------------------------


@pytest.fixture
def hanging(api, monkeypatch):
    """MangaDex takes requests that match ``hanging.path`` and does not answer."""
    state = SimpleNamespace(path=None, asked=threading.Event(), release=threading.Event())
    real = api.handle

    def handle(method, url, params, headers):
        if state.path and url.endswith(state.path):
            state.asked.set()
            state.release.wait(30)
        return real(method, url, params, headers)

    monkeypatch.setattr(api, "handle", handle)
    yield state
    state.release.set()


def _states():
    return [item["state"] for item in RunLedger().list_recoverable_items("add")]


@pytest.mark.parametrize("path", ["/manga", "/chapter", "/aggregate"])
def test_a_stop_does_not_wait_for_what_is_read_ahead(ctx, api, hanging, path):
    hanging.path = path
    add_workers.queue_library_import([{"comicid": "md-" + i, "comicname": i, "seriesyear": ""} for i in IDS])
    assert hanging.asked.wait(10)

    ctx.stopping.set()
    ctx.add_list.put("exit")
    ctx.mass_add_pool.join(10)

    assert not ctx.mass_add_pool.is_alive()
    # No add had begun, so nothing has to be repaired at the next start.
    assert _states() == ["accepted"] * 6
    assert _rows() == [[], []]

    hanging.release.set()
    ctx.stopping.clear()
    ctx.add_list.get_nowait() if ctx.add_list.qsize() else None
    ctx.mass_add_pool = None
    assert add_workers.resume_library_imports() == 6
    ctx.mass_add_pool.join(20)
    assert _states() == []


def test_a_stop_leaves_an_import_add_that_hangs_and_the_next_start_repeats_it(ctx, api, hanging, monkeypatch):
    alone = _rows_of_single_adds(IDS[:1])
    monkeypatch.setattr(main, "_RESUMING_ADD_PATIENCE", 0)
    hanging.path = "/aggregate"
    add_workers.queue_library_import([{"comicid": "md-" + IDS[0], "comicname": "", "seriesyear": ""}])
    assert hanging.asked.wait(10)

    assert main._drain_worker_pools(20, ctx).live_owners == ("mass_add_pool",)
    assert _states() == ["running"]
    left = ctx.mass_add_pool
    hanging.release.set()
    left.join(10)
    assert _rows() == alone


def test_a_stop_still_waits_for_a_single_add(ctx, api, hanging, monkeypatch):
    monkeypatch.setattr(main, "_RESUMING_ADD_PATIENCE", 0)
    hanging.path = "/aggregate"
    add_workers.queue_series_adds([{"comicid": "md-" + IDS[0], "comicname": None}])
    assert hanging.asked.wait(10)
    threading.Timer(0.3, hanging.release.set).start()

    ctx.add_list.put("exit")

    assert main._drain_worker_pools(20, ctx).all_stopped
    assert len(_rows()[0]) == 1
