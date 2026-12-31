#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An indexer that refuses an NZB because its download limit is reached rests; the search does not.

The queue worker, the search and the run ledger are real; the HTTP session and
the clock are fakes.
"""

import types
from email.utils import format_datetime
from urllib.parse import urlparse

import pytest
import requests
from sqlalchemy import select

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine
from comicarr.app.core.tables import activity_events
from comicarr.app.search import download_limits, service
from comicarr.app.search import engine as search
from tests.unit.test_rate_limited_queue_search import NOTHING, Config, _states, world  # noqa: F401

PROWLARR = "http://prowlarr.example/%s/download?apikey=key&link=%s&file=x"
ONE, TWO = PROWLARR % (1, "a"), PROWLARR % (2, "b")


@pytest.fixture
def clock(monkeypatch):
    """A clock that moves with each wait; ``clock.waits`` lists them."""
    state = types.SimpleNamespace(now=1000.0, waits=[])

    def wait(seconds):
        state.waits.append(seconds)
        state.now += seconds

    fake = types.SimpleNamespace(monotonic=lambda: state.now)
    monkeypatch.setattr(download_limits, "time", fake)
    monkeypatch.setattr(download_limits, "pacing", types.SimpleNamespace(wait=wait))
    monkeypatch.setattr(download_limits, "_rests", {})
    monkeypatch.setattr(download_limits, "_told", {})
    return state


def _answer(status, retry_after=None):
    response = requests.Response()
    response.status_code, response._content = status, b""
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
    return response


@pytest.fixture
def indexer(world, clock, monkeypatch):  # noqa: F811
    """``take(link)`` hands one release to the real searcher; ``indexer.answers`` holds what the links answer."""
    state = types.SimpleNamespace(answers={}, asked=[], clock=clock)

    def get(url, **_kwargs):
        state.asked.append(url)
        answers = state.answers[url]
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=get))
    monkeypatch.setattr(runtime.current(), "config", Config([]), raising=False)
    monkeypatch.setattr(runtime.current(), "use_blackhole", False, raising=False)

    def take(link, by_hand=False):
        release = {
            "ComicName": "Example",
            "IssueNumber": "1",
            "comyear": "2004",
            "IssueDate": "2004-10-31",
            "pack": False,
            "pack_numbers": None,
            "pack_issuelist": None,
            "size": "1 MB",
            "nzbid": link,
            "nzbtitle": "Example 001",
            "oneoff": False,
            "booktype": None,
            "manual_grab": by_hand,
        }
        newznab = ("Prowlarr (Usenet)", "http://prowlarr.example/api/v1/search", "0", "key", "#7030")
        name = "Prowlarr (Usenet)"
        return search.searcher(
            name, "Example.001", [release], link, "i1", "900", name, newznab=newznab, provider_stat={"type": "newznab"}
        )

    state.take = take
    return state


def test_a_long_limit_is_not_waited_for_and_only_that_indexer_rests(indexer):
    indexer.answers = {ONE: [_answer(429, 3600)], TWO: [_answer(404)]}

    assert indexer.take(ONE) == "limit-fail"
    # The same indexer, with a link that Prowlarr made anew, and another one behind the same Prowlarr.
    assert indexer.take(PROWLARR % (1, "c")) == "limit-fail"
    assert indexer.take(TWO) == "link-fail"
    assert indexer.asked == [ONE, TWO]
    assert indexer.clock.waits == []

    indexer.clock.now += 3601
    indexer.take(ONE)
    assert indexer.asked == [ONE, TWO, ONE]


HYDRA = "http://hydra.example/getnzb/user/%s"


def _sent_on(host, status, retry_after=None):
    """What requests returns when the address in the link answered with a redirect to ``host``."""
    response = _answer(status, retry_after)
    response.url, response.history = "https://%s/getnzb?apikey=key" % host, [_answer(302)]
    return response


def test_behind_an_address_that_sends_on_only_the_indexer_with_the_limit_rests(indexer):
    """NZBHydra2 has one address for all its indexers and sends each link on to the one that has the NZB."""
    first, second, third, fourth = (HYDRA % n for n in range(4))
    indexer.answers = {
        first: [_sent_on("full.example", 429)],
        second: [_sent_on("good.example", 404)],
        third: [_sent_on("full.example", 429)],
        fourth: [_sent_on("good.example", 404)],
    }

    results = [indexer.take(link) for link in (first, second, third, fourth)]
    assert results == ["limit-fail", "link-fail", "limit-fail", "link-fail"]
    # The waits are for the first refusal alone. The third link is asked once.
    assert indexer.clock.waits == [2, 2]
    assert indexer.asked == [first, first, first, second, third, fourth]

    # It can also fetch the NZB itself. Then nobody can tell which indexer refused, and all of them rest,
    # until one download that a person asks for works.
    indexer.answers[first] = [_answer(429, 3600)]
    assert [indexer.take(first), indexer.take(second)] == ["limit-fail", "limit-fail"]
    assert indexer.asked[6:] == [first]
    indexer.take(second, by_hand=True)
    assert download_limits.resting(first) == 0


@pytest.mark.parametrize("sent_on_to", ["www.indexer.example", "indexer.example"])
def test_an_indexer_that_sends_on_to_its_own_other_name_rests_as_a_whole(indexer, sent_on_to):
    """Someone wrote the address without the www. That is no reason to ask for each release at the limit."""
    host = {"www.indexer.example": "indexer.example", "indexer.example": "www.indexer.example"}[sent_on_to]
    first, second = ("https://%s/getnzb/%s" % (host, n) for n in range(2))
    indexer.answers = {first: [_sent_on(sent_on_to, 429, 3600)], second: [_sent_on(sent_on_to, 429, 3600)]}

    assert [indexer.take(first), indexer.take(second)] == ["limit-fail", "limit-fail"]
    assert indexer.asked == [first]


def test_a_few_seconds_are_waited_out(indexer):
    indexer.answers = {ONE: [_answer(429, 5), _answer(404)]}

    assert indexer.take(ONE) == "link-fail"
    assert indexer.clock.waits == [5]


@pytest.mark.parametrize(
    ("retry_after", "waits", "rest"),
    [(None, [2, 2], 900), ("soon", [2, 2], 900), (4, [4, 4], 4), (6, [6], 6), (10**9, [], 86400)],
)
def test_the_waits_end_and_the_rest_is_as_long_as_asked(indexer, retry_after, waits, rest):
    indexer.answers = {ONE: [_answer(429, retry_after)]}

    assert indexer.take(ONE) == "limit-fail"
    assert indexer.clock.waits == waits
    assert download_limits.resting(ONE) == rest


def test_a_person_may_ask_during_the_rest_and_success_ends_it(indexer):
    indexer.answers = {ONE: [_answer(429, 3600), _answer(429, 3600), _answer(404)]}
    indexer.take(ONE)

    assert indexer.take(ONE, by_hand=True) == "limit-fail"
    indexer.take(ONE, by_hand=True)

    assert len(indexer.asked) == 3
    assert download_limits.resting(ONE) == 0


FEED = """<?xml version="1.0"?><rss version="2.0"><channel><item><title>Example 00%s (2004) (Digital)</title>
<guid>https://one.example/details/%s</guid><link>https://one.example/get/%s</link><pubDate>%s</pubDate>
<enclosure url="https://one.example/get/%s" length="50000000" type="application/x-nzb"/></item></channel></rss>"""


def test_the_other_issues_are_searched_and_the_refused_ones_are_told(world, clock, monkeypatch):  # noqa: F811
    world.use(one=NOTHING, two=NOTHING)
    posted = format_datetime(search.datetime.datetime(2004, 10, 8, tzinfo=search.datetime.timezone.utc))
    downloads = []

    def get(url, **_kwargs):
        if "/get/" in url:
            downloads.append(url)
            return _answer(429, 3600)
        number = next((n for n in "123" if "00%s" % n in url), None)
        response = _answer(200)
        found = number and urlparse(url).hostname == "one.example"
        response._content = (FEED % ((number,) * 3 + (posted, number))).encode() if found else NOTHING[1]
        return response

    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=get))

    items = world.run("limit")

    assert downloads == ["https://one.example/get/1"]
    assert _states(items) == ["blocked"] * 3
    assert {item["reason"] for item in items} == {download_limits.REASON}
    with get_engine().connect() as conn:
        events = [dict(row._mapping) for row in conn.execute(select(activity_events))]
    [told] = [event for event in events if event["activity"] == "grab"]
    assert (told["status"], told["subject_id"], told["reason_code"]) == ("failed", "i1", download_limits.REASON)


def test_a_search_that_also_found_a_release_is_no_failure():
    assert service._search_outcome({"status": True, "download_limited": True})[0] == service.ItemOutcome.SUCCEEDED
