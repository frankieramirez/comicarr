#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""How far apart the ComicVine limiter spaces its requests."""

import contextvars
import itertools
from types import SimpleNamespace

import pytest

from comicarr.app.metadata import rate_limiter


def test_every_request_waits_its_turn(monkeypatch):
    """#1800: a wait was counted again as earned time, so every second request went straight through."""
    clock = SimpleNamespace(now=100.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(
        rate_limiter, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now, sleep=sleep)
    )
    limiter = rate_limiter.ComicVineRateLimiter(0.5)
    starts = []
    for _ in range(5):
        limiter.acquire()
        starts.append(clock.now - 100.0)

    assert starts == [0, 2, 4, 6, 8]


class _Turns:
    """A limiter on a clock that only moves in its waits. ``ask`` runs at the start of each wait of background work."""

    def __init__(self, monkeypatch, ask=lambda: None):
        self.now, self.waits, self.starts = 100.0, 0, []
        self.stopping = False

        def sleep(seconds):
            self.now += seconds

        def stopped_within(seconds):
            self.waits += 1
            until = self.now + seconds
            ask()
            self.now = max(self.now, until)
            return self.stopping

        monkeypatch.setattr(
            rate_limiter, "time", SimpleNamespace(time=lambda: self.now, monotonic=lambda: self.now, sleep=sleep)
        )
        monkeypatch.setattr(rate_limiter, "pacing", SimpleNamespace(stopped_within=stopped_within))
        self.limiter = rate_limiter.ComicVineRateLimiter(0.5)

    def person(self):
        # A new context, as in the thread of a request.
        contextvars.Context().run(self.limiter.acquire)
        self.starts.append(("person", self.now - 100))

    def background(self):
        with rate_limiter.standing_back():
            self.limiter.acquire()
        self.starts.append(("background", round(self.now - 100, 2)))


def test_a_request_that_comes_later_goes_before_background_work(monkeypatch):
    def ask():
        assert turns.limiter.background_line.locked(), "other background work waits behind this one"
        if turns.waits == 1:
            turns.person()

    turns = _Turns(monkeypatch, ask)
    turns.background()
    turns.background()

    assert turns.starts == [("background", 0), ("person", 2), ("background", 4.05)]


def test_background_work_goes_after_two_others(monkeypatch):
    turns = _Turns(monkeypatch, lambda: turns.person())
    turns.background()
    turns.background()

    assert [who for who, _at in turns.starts] == ["background", "person", "person", "background"]
    assert all(after - before >= 2 for (_, before), (_, after) in itertools.pairwise(turns.starts))


def test_background_work_does_not_stand_back_while_comicarr_stops(monkeypatch):
    turns = _Turns(monkeypatch, lambda: turns.person())
    turns.stopping = True
    turns.background()
    turns.background()

    assert turns.waits == 1
    assert [who for who, _at in turns.starts] == ["background", "person", "background"]


def test_a_clock_set_back_does_not_hold_background_work(monkeypatch):
    waits = []
    turns = _Turns(monkeypatch)
    monkeypatch.setattr(rate_limiter, "pacing", SimpleNamespace(stopped_within=lambda s: waits.append(s) or True))
    monkeypatch.setattr(turns.limiter, "_take_turn", lambda: None)
    turns.now -= 3600
    turns.background()

    assert waits == [2.05]


def test_background_work_with_a_deadline_gives_up_as_before():
    limiter = rate_limiter.ComicVineRateLimiter()
    with limiter.background_line, limiter.lock, rate_limiter.standing_back():
        with pytest.raises(TimeoutError, match="busy"):
            limiter.acquire(timeout=0.001)


def test_other_requests_do_not_stand_back(monkeypatch):
    turns = _Turns(monkeypatch)
    turns.background()
    turns.limiter.acquire()
    assert turns.waits == 0


def test_a_clock_that_was_set_back_does_not_hold_the_next_request(monkeypatch):
    turns = _Turns(monkeypatch)
    turns.person()
    turns.now -= 3600
    turns.person()

    assert turns.starts[-1] == ("person", -3600 + 2)
