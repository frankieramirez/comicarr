#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The fast start of a backlog: how often an indexer is asked, and that a limit costs no search."""

import types

import pytest

from comicarr.app.search import fast_start

KEY = ("newznab", "https://one.example")
OTHER = ("torznab", "https://two.example")
DAY = 86400
FULL = fast_start.ALLOWANCE * 60


@pytest.fixture
def clock(monkeypatch):
    """A machine that started 100 seconds ago; `now` is monotonic and `wall` the time of day."""
    state = types.SimpleNamespace(now=100.0, wall=1_000_000.0)
    fake = types.SimpleNamespace(monotonic=lambda: state.now, time=lambda: state.wall)
    monkeypatch.setattr(fast_start, "time", fake)
    monkeypatch.setattr(fast_start, "_paces", {})
    monkeypatch.setattr(fast_start, "_steady_until", 0)
    monkeypatch.setattr(fast_start, "_backlog_resumed", False)
    return state


def _search(clock, count, last_search=0):
    """Search back to back and return when each request was sent."""
    sent = []
    for _ in range(count):
        clock.now += fast_start.next_pause(KEY, 60, last_search)
        sent.append(clock.now)
    return sent


def _pauses(clock, count, last_search=0):
    sent = [clock.now, *_search(clock, count, last_search)]
    return [after - before for before, after in zip(sent, sent[1:])]


def test_the_allowance_is_spent_and_then_the_search_delay_holds(clock):
    pauses = _pauses(clock, 1000)

    assert pauses[: fast_start.ALLOWANCE] == [5] * fast_start.ALLOWANCE
    assert pauses[500:].count(60) >= 450


def test_no_day_holds_more_than_the_allowance_above_the_search_delay(clock):
    sent = _search(clock, 6000)

    most = max(sum(1 for other in sent if start <= other < start + DAY) for start in sent[::50])

    assert most <= DAY / 60 + fast_start.ALLOWANCE + 1


def test_an_idle_indexer_gets_its_allowance_back(clock):
    _search(clock, 1000)
    clock.now += FULL

    assert _pauses(clock, fast_start.ALLOWANCE) == [5] * fast_start.ALLOWANCE


@pytest.mark.parametrize("delay", [5, 10, 30, 59, 61, 600])
def test_any_other_search_delay_is_kept(clock, delay):
    assert {fast_start.next_pause(KEY, delay, 0) for _ in range(10)} == {delay}
    fast_start.limited(KEY, "one", 60)
    assert not fast_start.holding()


def test_a_restart_does_not_give_a_new_allowance(clock, monkeypatch):
    """A crash loop asks no faster than the search delay."""
    for _ in range(50):
        monkeypatch.setattr(fast_start, "_paces", {})
        assert fast_start.next_pause(KEY, 60, clock.wall - 10) == 60
        clock.now += 60
        clock.wall += 60


def test_a_limit_met_again_after_a_restart_is_still_waited_for(clock):
    fast_start.backlog_resumed()
    fast_start.next_pause(KEY, 60, clock.wall - 600)
    fast_start.limited(KEY, "one", 3000)

    clock.now += 2999
    assert fast_start.holding()


@pytest.mark.parametrize("last_search", [0, 10, 600, FULL])
@pytest.mark.parametrize("asked", [1, 40, fast_start.ALLOWANCE])
def test_after_a_restart_only_the_searches_since_then_make_the_queue_wait(clock, last_search, asked):
    """With nothing left from before, the steady pace would not be busy with it either."""
    start = clock.now
    _search(clock, asked, clock.wall - last_search)
    while True:
        fast_start.failed(KEY, "one")
        if not fast_start.holding():
            break
        while fast_start.holding():
            clock.now += 5

    assert clock.now <= start + asked * 60 + fast_start.HOLD_MARGIN_SECONDS + 5


def test_a_restart_keeps_what_was_refilled_since_the_last_search(clock):
    pauses = _pauses(clock, 60, clock.wall - 1800)

    assert pauses[:30] == [5] * 30
    assert pauses[40:].count(60) >= 18


def test_the_allowance_is_back_when_the_last_search_before_a_restart_is_long_ago(clock):
    assert fast_start.next_pause(KEY, 60, clock.wall - FULL) == 5


@pytest.mark.parametrize("jump", [-10 * 365 * DAY, -3600, 3600, 10 * 365 * DAY])
def test_a_jump_of_the_time_of_day_changes_nothing_in_a_running_app(clock, monkeypatch, jump):
    clock_without_jump = _pauses(clock, 500)
    monkeypatch.setattr(fast_start, "_paces", {})
    first = _pauses(clock, 10)
    clock.wall += jump

    assert first + _pauses(clock, 490) == clock_without_jump


def test_a_last_search_in_the_future_keeps_the_search_delay(clock):
    """The time of day is wrong until a machine without a clock battery is online."""
    assert fast_start.next_pause(KEY, 60, clock.wall + 10 * 365 * DAY) == 60
    clock.now += FULL
    assert fast_start.next_pause(KEY, 60, clock.wall + 10 * 365 * DAY) == 5


def test_an_indexer_that_stays_down_slows_the_others_only_for_a_day(clock):
    """It may be starting up together with this app. A day later it is just broken."""
    fast_start.next_pause(KEY, 60, 0)
    fast_start.failed(KEY, "one")
    assert fast_start.holding()
    assert fast_start.next_pause(OTHER, 60, 0) == 60

    clock.now += DAY
    fast_start.next_pause(KEY, 60, 0)
    fast_start.failed(KEY, "one")

    assert not fast_start.holding()
    assert fast_start.next_pause(OTHER, 60, 0) == 5
    assert set(_pauses(clock, 1300)) == {60}


def test_an_indexer_that_stops_answering_is_waited_for_like_a_limit(clock):
    """A reset connection or an error page can be how it objects to the pace."""
    start = clock.now
    _search(clock, 100)
    failures = 0
    while True:
        fast_start.failed(KEY, "one")
        failures += 1
        if not fast_start.holding():
            break
        while fast_start.holding():
            clock.now += 5

    assert 3 < failures <= 12
    assert start + 100 * 60 <= clock.now <= start + 100 * 60 + fast_start.HOLD_MARGIN_SECONDS + 5
    assert fast_start.next_pause(OTHER, 60, 0) == 60


def _answers(releases):
    for count in releases:
        fast_start.answered(KEY, "one", count)


def test_an_indexer_that_suddenly_finds_nothing_restores_the_search_delay(clock):
    """Some do not say that they refuse; they answer with no results."""
    _search(clock, 1)
    fast_start.next_pause(OTHER, 60, 0)
    _answers([2, 0, 1] * 20)
    assert fast_start.next_pause(KEY, 60, 0) == 5

    _answers([0] * 20)

    assert fast_start.next_pause(KEY, 60, 0) == 60
    assert fast_start.next_pause(OTHER, 60, 0) == 60
    assert not fast_start.holding()


@pytest.mark.parametrize("answers", [[0] * 1000, [1] + [0] * 80, ([1] + [0] * 19) * 5 + [0] * 100])
def test_a_backlog_that_finds_little_stays_fast(clock, answers):
    _search(clock, 1)
    _answers(answers)

    assert fast_start.next_pause(KEY, 60, 0) == 5


def _asked_until_empty(clock, asked):
    """An indexer that had releases for half of its first *asked* searches, and then a run of empty answers."""
    for number in range(asked):
        _search(clock, 1)
        fast_start.answered(KEY, "one", number % 2, "search %d" % number)
    empty = 0
    while not fast_start.search_to_repeat(KEY):
        _search(clock, 1)
        fast_start.answered(KEY, "one", 0, "empty")
        empty += 1
        assert empty < 50
    return empty


def test_a_suspicious_run_of_empty_answers_asks_for_a_known_search(clock):
    _search(clock, 1)
    fast_start.answered(KEY, "one", 0, "empty")
    assert fast_start.search_to_repeat(KEY) is None

    assert _asked_until_empty(clock, 60) == 5
    # The known search still has releases: ask again only after another such run.
    assert fast_start.search_to_repeat(KEY) is None
    for _ in range(4):
        fast_start.answered(KEY, "one", 0, "empty")
    assert fast_start.search_to_repeat(KEY) is None
    fast_start.answered(KEY, "one", 0, "empty")
    assert fast_start.search_to_repeat(KEY) == "search 59"


def test_no_known_search_is_repeated_at_the_search_delay(clock):
    _search(clock, 1000)
    for releases in [1] * 50 + [0] * 5:
        _search(clock, 1)
        fast_start.answered(KEY, "one", releases, "known")

    assert fast_start.search_to_repeat(KEY) is None


@pytest.mark.parametrize("asked", [30, 60, 200])
def test_a_ban_with_empty_answers_is_waited_for_once(clock, asked):
    start = clock.now
    asked += _asked_until_empty(clock, asked)
    began = clock.now

    fast_start.banned(KEY, "one")

    assert fast_start.held_since(began)
    while fast_start.holding():
        clock.now += 5
    # An hour, but never longer than the search delay would have needed to get this far.
    assert began + 1800 < clock.now <= began + 3605
    assert clock.now <= start + asked * 60 + fast_start.HOLD_MARGIN_SECONDS + 5
    # Still banned? The very next empty answer is checked.
    fast_start.answered(KEY, "one", 0, "empty")
    assert fast_start.search_to_repeat(KEY)


def test_a_limit_is_waited_for_until_the_search_delay_would_have_got_this_far(clock):
    start = clock.now
    _search(clock, 100)
    fast_start.limited(KEY, "one", 3000)
    assert fast_start.holding()
    clock.now += 2999
    assert fast_start.holding()
    clock.now += 1
    assert not fast_start.holding()
    assert set(_pauses(clock, 1300)) == {60}
    assert start + 100 * 60 > 500 + 3000


@pytest.mark.parametrize("retry_after", [6200, 80000, 1e300])
def test_a_longer_limit_is_only_waited_for_until_the_search_delay_has_caught_up(clock, retry_after):
    """Without the wait, the other indexers would search more of the backlog without this one than before."""
    start = clock.now
    _search(clock, 100)
    fast_start.limited(KEY, "one", retry_after)

    clock.now = start + 100 * 60 - 1
    assert fast_start.holding()
    clock.now += 1
    assert not fast_start.holding()
    # It cannot answer after the wait, so the search that met the limit is not run again.
    assert not fast_start.held_since(start)
    assert fast_start.next_pause(KEY, 60, 0) == 60


@pytest.mark.parametrize("retry_after", [0, 1, 60])
def test_an_indexer_that_keeps_refusing_is_asked_less_and_less_and_then_given_up(clock, retry_after):
    start = clock.now
    _search(clock, fast_start.ALLOWANCE)
    refusals = 0
    while True:
        fast_start.limited(KEY, "one", retry_after)
        refusals += 1
        if not fast_start.holding():
            break
        while fast_start.holding():
            clock.now += 5

    assert refusals <= 12
    assert clock.now <= start + FULL + fast_start.HOLD_MARGIN_SECONDS + 5
    # Later answers in the same day hold nothing either.
    fast_start.limited(KEY, "one", 60)
    assert not fast_start.holding()
    assert not fast_start.can_hold(KEY)


def test_indexers_have_separate_allowances(clock):
    _search(clock, 400)

    assert fast_start.next_pause(OTHER, 60, 0) == 5


def test_a_limit_slows_the_other_indexers_down_too(clock):
    """Otherwise the backlog is over before the limited indexer may answer again."""
    fast_start.next_pause(OTHER, 60, 0)
    fast_start.next_pause(KEY, 60, 0)
    fast_start.limited(KEY, "one", 80000)

    assert fast_start.next_pause(OTHER, 60, 0) == 60
    assert fast_start.next_pause(("newznab", "https://not-asked-before.example"), 60, 0) == 60
    clock.now += DAY
    assert fast_start.next_pause(OTHER, 60, 0) == 5
