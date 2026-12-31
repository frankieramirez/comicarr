#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A refresh that somebody asked for goes before the ones of the daily update."""

import contextlib
import queue
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.metadata import rate_limiter
from comicarr.app.series import add_workers, service, watchlist_refresh

BATCH = ["b%d" % number for number in range(30)]


@pytest.fixture
def waiting(monkeypatch):
    """The refresh queue with the daily update in it. Nothing takes from it."""
    refresh_queue = queue.Queue()

    def put(series):
        for item in series:
            refresh_queue.put({**item, "run_id": "run"})

    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    monkeypatch.setattr(add_workers, "queue_refreshes", put)
    monkeypatch.setattr(
        service.series_queries, "get_comic_for_refresh", lambda _id: {"ComicName": "Series", "ComicYear": "2024"}
    )
    put({"comicid": comicid, "comicname": "Series", "seriesyear": "2024"} for comicid in BATCH)
    return refresh_queue


def _refresh(comicid):
    result = service.refresh_comic(None, comicid)
    assert result["success"] is True
    return result["message"]


def _order(refresh_queue):
    return [item["comicid"] for item in refresh_queue.queue]


def test_a_series_that_is_asked_for_goes_next(waiting):
    assert _refresh("asked") == "Refresh submitted for asked"
    assert _order(waiting) == ["asked", *BATCH]


def test_a_series_that_waits_already_moves_and_is_not_queued_twice(waiting):
    unfinished = waiting.unfinished_tasks

    assert _refresh("b29") == "Already queued for refresh"

    assert _order(waiting) == ["b29", *BATCH[:29]]
    assert waiting.queue[0]["run_id"] == "run"
    assert waiting.unfinished_tasks == unfinished


def test_series_that_are_asked_for_keep_their_order(waiting):
    for comicid in ("first", "b7", "third", "first"):
        _refresh(comicid)
    assert _order(waiting)[:4] == ["first", "b7", "third", "b0"]


def test_only_so_many_go_before_the_daily_update(waiting):
    asked = ["a%d" % number for number in range(300)]
    for comicid in asked:
        _refresh(comicid)
    ahead = add_workers.MAX_REFRESHES_AHEAD
    assert _order(waiting) == asked[:ahead] + BATCH + asked[ahead:]


def test_many_series_in_one_request_do_not_hold_up_a_single_one(waiting):
    many = ["a%d" % number for number in range(add_workers.MAX_REFRESHES_AHEAD + 1)]
    _refresh(",".join(many))
    _refresh("asked")
    assert _order(waiting) == ["asked", *BATCH, *many]


def test_the_work_of_one_series_keeps_its_order(waiting):
    waiting.put({"comicid": "b3", "r_mode": "updateissuedata"})
    waiting.put("exit")
    _refresh("b3")
    assert [item.get("r_mode") for item in list(waiting.queue)[:2]] == [None, "updateissuedata"]
    assert waiting.queue[-1] == "exit"
    assert waiting.qsize() == len(BATCH) + 2


def test_a_queue_without_a_lock_is_left_as_it_is(monkeypatch):
    items = [{"comicid": "1"}, {"comicid": "2"}]
    monkeypatch.setattr(runtime.current(), "refresh_queue", SimpleNamespace(queue=items))
    add_workers.refresh_sooner(["2"])
    assert items == [{"comicid": "1"}, {"comicid": "2"}]


def test_a_refresh_stands_back(monkeypatch):
    refreshes = queue.Queue()
    refreshes.put({"comicid": "1"})
    refreshes.put("exit")
    stood_back = []
    monkeypatch.setattr(runtime.current(), "import_lock", False)
    monkeypatch.setattr(watchlist_refresh.pacing, "stopped_within", lambda _seconds: False)
    monkeypatch.setattr(
        watchlist_refresh,
        "refresh_series_list",
        lambda _ids, calledfrom: stood_back.append(rate_limiter._STANDS_BACK.get()),
    )

    watchlist_refresh.run_refresh_queue(refreshes, maintenance=_Open())

    assert stood_back == [True]
    assert rate_limiter._STANDS_BACK.get() is False


def test_a_library_import_stands_back_and_a_single_add_does_not(monkeypatch):
    stood_back = {}

    def next_import():
        stood_back["import"] = rate_limiter._STANDS_BACK.get()

    monkeypatch.setattr(add_workers, "_next_library_import", next_import)
    monkeypatch.setattr(runtime.current(), "last_series_add_ended", None)
    monkeypatch.setattr(
        add_workers.comic_add, "add_comic", lambda _id: stood_back.update(add=rate_limiter._STANDS_BACK.get())
    )
    monkeypatch.setattr(add_workers, "mass_add_worker_should_retire", lambda *_queues: True)
    adds = queue.Queue()
    adds.put({"comicid": "1", "comicname": "Series"})

    add_workers.run_mass_add_queue(adds, queue.Queue())

    assert stood_back == {"add": False, "import": True}


class _Open:
    """A maintenance controller that lets everything run."""

    def lease(self, *_args, **_kwargs):
        return contextlib.nullcontext()

    def assert_lease_current(self, _lease):
        return True
