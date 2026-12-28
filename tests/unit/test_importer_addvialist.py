#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""
Tests for add_workers.run_mass_add_queue — mass-add queue handling.
"""

import queue
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.core.context import AppContext
from comicarr.app.series import add_workers, comic_add
from comicarr.app.series.add_workers import run_mass_add_queue


def _run_single_item(series_queue, issue_queue, item):
    """Process one queue item then exit the addvialist loop."""
    series_queue.put(item)
    series_queue.put("exit")

    with patch("comicarr.app.series.comic_add.add_comic") as mock_add:
        with patch("comicarr.app.series.add_workers.time.sleep"):
            with patch.object(runtime.current(), "add_list", queue.Queue()):
                run_mass_add_queue(series_queue, issue_queue)

    return mock_add


class TestAddvialistSeriesyear:
    def test_comicid_only_without_seriesyear(self):
        series_queue = queue.Queue()
        issue_queue = queue.Queue()
        item = {"comicid": "12345", "comicname": None}

        mock_add = _run_single_item(series_queue, issue_queue, item)

        mock_add.assert_called_once_with("12345")

    def test_comicname_without_seriesyear_key(self):
        series_queue = queue.Queue()
        issue_queue = queue.Queue()
        item = {"comicid": "12345", "comicname": "Spider-Man"}

        mock_add = _run_single_item(series_queue, issue_queue, item)

        mock_add.assert_called_once_with("12345")

    def test_comicname_with_seriesyear(self):
        """In-flight mass-add narrates nothing per item (#484); seriesyear is passed through."""
        series_queue = queue.Queue()
        issue_queue = queue.Queue()
        item = {"comicid": "12345", "comicname": "Spider-Man", "seriesyear": "2020"}

        mock_add = _run_single_item(series_queue, issue_queue, item)

        mock_add.assert_called_once_with("12345")
        assert item["seriesyear"] == "2020"


class TestAddComicPayloads:
    def test_search_service_includes_seriesyear(self):

        from comicarr.app.search.service import add_comic

        ctx = MagicMock()
        with patch("comicarr.app.series.add_workers.queue_series_adds") as mock_thread:
            result = add_comic(ctx, "4050-99999")

        assert result["success"] is True
        mock_thread.assert_called_once_with([{"comicid": "4050-99999", "comicname": None, "seriesyear": None}])

    def test_series_service_includes_seriesyear(self):

        from comicarr.app.series.service import add_comic

        ctx = MagicMock()
        with patch("comicarr.app.series.add_workers.queue_series_adds") as mock_thread:
            result = add_comic(ctx, "4050-12345")

        assert result["success"] is True
        mock_thread.assert_called_once_with([{"comicid": "12345", "comicname": None, "seriesyear": None}])


def test_importer_thread_projects_mass_add_pool_to_canonical_runtime(monkeypatch):
    """The DB-writing mass-add thread must share the lifecycle-owned pool reference."""
    ctx = AppContext()
    pool = MagicMock(name="mass_add_pool")
    monkeypatch.setattr(runtime, "_runtime", ctx)
    monkeypatch.setattr(add_workers.threading, "Thread", MagicMock(return_value=pool))

    add_workers.queue_series_adds([{"comicid": "12345", "comicname": None}])

    assert ctx.mass_add_pool is pool
    assert ctx.add_list.get_nowait() == {"comicid": "12345", "comicname": None}
    pool.start.assert_called_once()


def test_refresh_worker_projects_pool_to_canonical_runtime(monkeypatch):
    """The on-demand refresh worker must share the lifecycle-owned pool and queue."""
    ctx = AppContext()
    pool = MagicMock(name="mass_refresh_pool")
    thread = MagicMock(return_value=pool)
    monkeypatch.setattr(runtime, "_runtime", ctx)
    monkeypatch.setattr(add_workers.threading, "Thread", thread)

    assert add_workers._start_refresh_worker() is True

    assert ctx.mass_refresh_pool is pool
    thread.assert_called_once_with(
        target=add_workers.watchlist_refresh.run_refresh_queue, args=(ctx.refresh_queue,), name="mass-refresh"
    )
    pool.start.assert_called_once()

    monkeypatch.setattr(add_workers.threading, "current_thread", lambda: pool)
    assert add_workers.refresh_worker_should_retire(ctx.refresh_queue) is True
    assert ctx.mass_refresh_pool is None


def test_add_queued_while_mass_add_worker_retires_still_runs(monkeypatch):
    """#1322: an add that lands as the idle worker retires gets a worker of its own."""
    import threading

    ctx = AppContext()
    monkeypatch.setattr(runtime, "_runtime", ctx)
    monkeypatch.setattr(add_workers.time, "sleep", lambda *_: None)
    added = []
    done = threading.Event()

    def fake_add(comicid, **_kwargs):
        added.append(comicid)
        done.set()

    monkeypatch.setattr(comic_add, "add_comic", fake_add)

    producer = {}
    real_empty = ctx.add_list.empty

    def empty_with_racing_producer():
        # The worker is inside its retirement check, holding the worker lock.
        # A producer queues an add right now; it must wait for the decision.
        if "thread" not in producer:
            producer["thread"] = threading.Thread(
                target=add_workers.queue_series_adds, args=([{"comicid": "777", "comicname": None}],)
            )
            producer["thread"].start()
            producer["thread"].join(timeout=0.2)
            assert producer["thread"].is_alive(), "producer must block on the worker lock"
        return real_empty()

    monkeypatch.setattr(ctx.add_list, "empty", empty_with_racing_producer)

    first = threading.Thread(target=add_workers.run_mass_add_queue, args=(ctx.add_list, ctx.issue_watch_list))
    add_workers._set_mass_add_pool(ctx, first)
    first.start()
    first.join(timeout=5)
    producer["thread"].join(timeout=5)

    assert not first.is_alive()
    assert done.wait(timeout=5), "the add queued during retirement never ran"
    assert added == ["777"]
    second = ctx.mass_add_pool
    if second is not None:
        second.join(timeout=5)


def test_mass_add_worker_does_not_retire_while_work_is_queued(monkeypatch):
    ctx = AppContext()
    monkeypatch.setattr(runtime, "_runtime", ctx)
    sentinel = MagicMock(name="other_worker")
    add_workers._set_mass_add_pool(ctx, sentinel)

    ctx.issue_watch_list.put("i1")
    assert add_workers.mass_add_worker_should_retire(ctx.add_list, ctx.issue_watch_list) is False
    ctx.issue_watch_list.get_nowait()

    # Retiring from a thread that is not the published worker leaves it alone.
    assert add_workers.mass_add_worker_should_retire(ctx.add_list, ctx.issue_watch_list) is True
    assert ctx.mass_add_pool is sentinel


class _Clock:
    """A monotonic clock that only moves when something sleeps or an add takes time."""

    def __init__(self):
        self.now = 1000.0
        self.adds = []

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now

    def add(self, comicid, **_kwargs):
        started = self.now
        self.now += 5
        self.adds.append((comicid, started, self.now))
        return {"status": "complete"}


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(runtime, "_runtime", AppContext())
    monkeypatch.setattr(add_workers.time, "sleep", fake.sleep)
    monkeypatch.setattr(add_workers.time, "monotonic", fake.monotonic)
    monkeypatch.setattr(comic_add, "add_comic", fake.add)
    return fake


def _work(*comicids):
    series_queue = queue.Queue()
    for comicid in comicids:
        series_queue.put({"comicid": comicid, "comicname": None})
    series_queue.put("exit")
    run_mass_add_queue(series_queue, queue.Queue())


def test_the_first_add_starts_at_once_and_the_rest_stay_apart(clock):
    asked = clock.now
    _work(*[str(n) for n in range(30)])

    assert clock.adds[0][1] == asked
    gaps = [after[1] - before[2] for before, after in zip(clock.adds, clock.adds[1:], strict=False)]
    assert gaps == [3] * 29


def test_an_add_right_after_another_waits_although_the_worker_is_a_new_one(clock):
    _work("1")
    ended = clock.adds[0][2]
    clock.now = ended + 1
    _work("2")
    clock.now += 60
    asked = clock.now
    _work("3")

    assert clock.adds[1][1] == ended + 3
    assert clock.adds[2][1] == asked


def test_an_add_that_fails_still_holds_back_the_next(clock, monkeypatch):
    def add(comicid, **_kwargs):
        clock.add(comicid)
        raise RuntimeError("ComicVine is down")

    monkeypatch.setattr(comic_add, "add_comic", add)
    _work("1", "2")

    assert clock.adds[1][1] - clock.adds[0][2] == 3
    assert runtime.current().series_being_added is None


def test_only_an_add_from_search_asks_to_be_announced(clock, monkeypatch):
    from comicarr.app.search import router, service

    queued = []
    monkeypatch.setattr("comicarr.app.series.add.queue_series_adds", queued.extend)
    monkeypatch.setattr("comicarr.app.series.location.folder_for_new_series", lambda *_args: None)
    ctx = MagicMock()

    router.add_comic({"id": "77"}, ctx)
    service.add_comic(ctx, "77")
    assert [item.get("announce") for item in queued] == [True, None]

    asked = []
    monkeypatch.setattr(comic_add, "add_comic", lambda comicid, **kwargs: asked.append(kwargs))
    series_queue = queue.Queue()
    for item in queued:
        series_queue.put(item)
    series_queue.put("exit")
    run_mass_add_queue(series_queue, queue.Queue())
    assert asked == [{"announce": True}, {}]


def test_a_series_is_neither_deleted_nor_refreshed_while_it_is_being_added(clock, monkeypatch):
    from comicarr.app.series import service

    row = {"ComicID": "77", "ComicName": "Harbor", "ComicYear": "2004", "ComicLocation": None}
    monkeypatch.setattr(service.series_queries, "get_comic_for_delete", lambda _id: row)
    monkeypatch.setattr(service.series_queries, "get_comic_for_refresh", lambda _id: row)
    deleted, refreshed, answers = [], [], []
    monkeypatch.setattr(service.series_queries, "delete_comic", deleted.append)
    monkeypatch.setattr("comicarr.app.series.add.refresh_series", refreshed.append)

    def ask():
        return service.delete_comic(MagicMock(), "77"), service.refresh_comic(MagicMock(), "77")

    monkeypatch.setattr(comic_add, "add_comic", lambda *_args, **_kwargs: answers.append(ask()))
    _work("4050-77")

    (delete, refresh), after = answers[0], ask()
    assert (delete["success"], delete["status"]) == (False, 409)
    assert refresh == {"success": True, "message": "Already queued for refresh"}
    assert after[0]["success"] and after[1]["message"] == "Refresh submitted for 77"
    assert deleted == ["77"]
    assert len(refreshed) == 1
