#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A queued search that no indexer answered because of a rate limit is not a "no match".

These run the real queue worker, issue search and run ledger; only the HTTP
session and the clock are fakes.
"""

import queue
import threading
import types
from urllib.parse import urlparse

import pytest
import requests
from sqlalchemy import insert

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.search import engine as search
from comicarr.app.search import failures, fast_start, search_history, service
from comicarr.app.search.commands import SearchCommand, enqueue_search_commands

RETRY_AFTER = 3600
EMPTY = b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'
DAILY_LIMIT = b'<?xml version="1.0"?><error code="910" description="API limit"/>'


def _error(code, description=None):
    text = "" if description is None else ' description="%s"' % description
    return (200, ('<?xml version="1.0"?><error code="%s"%s/>' % (code, text)).encode())


class Config:
    """Real values for what these paths branch on; False for everything else."""

    def __init__(self, hosts):
        self.NEWZNAB = True
        self.EXTRA_NEWZNABS = [
            (host, "https://%s" % host, "0", "key", "1#7030", "1", n) for n, host in enumerate(hosts, 1)
        ]
        self.EXTRA_TORZNABS = []
        self.PROVIDER_ORDER = {str(n): host for n, host in enumerate(hosts)}
        self.IGNORE_SEARCH_WORDS = []
        self.ENABLE_RSS = True
        self.USENET_RETENTION = None
        self.SEARCH_DELAY = None
        self.SAB_PRIORITY = None
        self.PREFERRED_QUALITY = 0
        self.BLOCKLIST_TIMER = 3600

    def __getattr__(self, name):
        return False


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Indexers whose answers a test sets by host, three Wanted issues, and a worker to run."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    ledger = RunLedger(get_engine())
    state = types.SimpleNamespace(ledger=ledger, answers={}, calls=[], sleeps=[], clock=1000.0)

    for name, value in {
        "search_lock": threading.Lock(),
        "use_sabnzbd": True,
        "use_blackhole": False,
        "provider_blocklist": [],
        "pack_issueids_dont_queue": {},
        "ddl_queued": [],
    }.items():
        monkeypatch.setattr(runtime.current(), name, value, raising=False)
    monkeypatch.setattr(search, "_indexer_cooldowns", {})
    monkeypatch.setattr(failures, "_unreachable", {})
    monkeypatch.setattr(fast_start, "_paces", {})
    monkeypatch.setattr(
        service, "filers", types.SimpleNamespace(FileHandlers=lambda **_: types.SimpleNamespace(walk_the_walk=_no_file))
    )
    monkeypatch.setattr(search.time, "monotonic", lambda: state.clock)
    monkeypatch.setattr(search.time, "sleep", state.sleeps.append)

    def get(url, **_kwargs):
        host = urlparse(url).hostname
        state.calls.append(host)
        answer = state.answers[host]
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, response._content = answer
        if response.status_code == 429:
            response.headers["Retry-After"] = str(RETRY_AFTER)
        return response

    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=get))

    with get_engine().begin() as conn:
        conn.execute(
            insert(comics).values(
                ComicID="900",
                ComicName="Example",
                ComicName_Filesafe="Example",
                ComicYear="2003",
                ComicPublisher="Publisher",
                ComicVersion="v1",
                Type="Print",
                UseFuzzy="0",
                Status="Active",
            )
        )
        for number in ("1", "2", "3"):
            conn.execute(
                insert(issues).values(
                    IssueID="i%s" % number,
                    ComicID="900",
                    ComicName="Example",
                    Issue_Number=number,
                    Int_IssueNumber=int(number) * 1000,
                    IssueDate="2004-10-31",
                    ReleaseDate="2004-10-06",
                    DigitalDate="0000-00-00",
                    DateAdded="2010-01-01",
                    Status="Wanted",
                )
            )

    def use(**answers):
        state.answers = {"%s.example" % name: answer for name, answer in answers.items()}
        monkeypatch.setattr(runtime.current(), "config", Config(list(state.answers)), raising=False)

    def run(run_id):
        state.calls.clear()
        state.sleeps.clear()
        work = queue.Queue()
        enqueue_search_commands(
            [SearchCommand(comicid="900", issueid="i%s" % n) for n in (1, 2, 3)],
            run_id=run_id,
            trigger="test",
            scope_type="library",
            scope_id="wanted",
            work_queue=work,
            ledger=ledger,
        )
        while not work.empty():
            work.put("exit")
            service.search_queue(work, ledger=ledger)
        return [ledger.get_item(run_id, "issue", "i%s" % n) for n in (1, 2, 3)]

    state.use, state.run = use, run
    yield state
    shutdown_engine()


def _no_file():
    return {"status": False}


def _states(items):
    return [item["state"] for item in items]


LIMITED = (429, b"")
NOTHING = (200, EMPTY)


def test_rate_limited_searches_are_blocked_not_no_match(world):
    world.use(one=LIMITED)

    items = world.run("limited")

    assert _states(items) == ["blocked"] * 3
    assert {item["reason"] for item in items} == {search.RATE_LIMITED_REASON}
    assert world.ledger.get_run("limited")["no_match_count"] == 0


def test_a_cooldown_gets_one_request_and_each_item_one_attempt(world):
    world.use(one=LIMITED)

    items = world.run("limited")

    assert world.calls == ["one.example"]
    assert [item["attempt_count"] for item in items] == [1, 1, 1]
    assert world.sleeps == [5, 5, 5]

    world.clock += RETRY_AFTER - 1
    assert _states(world.run("still-limited")) == ["blocked"] * 3
    assert world.calls == []


def test_the_next_run_after_the_cooldown_searches_again(world):
    world.use(one=LIMITED)
    world.run("limited")
    world.clock += RETRY_AFTER
    world.use(one=NOTHING)

    assert _states(world.run("later")) == ["no_match"] * 3
    assert world.calls


def test_one_answering_indexer_keeps_the_no_match(world):
    world.use(one=LIMITED, two=NOTHING)

    assert _states(world.run("mixed")) == ["no_match"] * 3
    assert world.calls.count("one.example") == 1


def test_an_unreachable_indexer_did_not_answer_either(world):
    world.use(one=LIMITED, two=requests.exceptions.ReadTimeout("slow"))

    assert _states(world.run("nobody")) == ["blocked"] * 3


def test_failures_without_a_rate_limit_keep_todays_result(world):
    world.use(one=requests.exceptions.ReadTimeout("slow"))

    assert _states(world.run("down")) == ["no_match"] * 3


def test_a_daily_limit_answer_is_a_rate_limit(world):
    world.use(one=(200, DAILY_LIMIT))

    assert _states(world.run("daily")) == ["blocked"] * 3


@pytest.mark.parametrize(
    "answer",
    [
        _error(500, "Request limit reached"),
        _error(500, "Request limit reached (101/100)"),
        _error(500, "You have reached the daily API limit"),
        _error(500),
        _error(429, "Too Many Requests"),
    ],
)
def test_a_request_limit_in_the_body_is_a_rate_limit(world, answer):
    world.use(one=answer)

    items = world.run("limit")

    assert _states(items) == ["blocked"] * 3
    assert {item["reason"] for item in items} == {search.RATE_LIMITED_REASON}


def test_a_request_limit_without_retry_after_does_not_use_up_the_queue(world):
    """The searches after the one that was refused still ask, so they find the limit lifted."""
    world.use(one=_error(500, "Request limit reached"))
    assert _states(world.run("limited")) == ["blocked"] * 3

    asked = len(world.calls) // 3
    world.use(one=[_error(500, "Request limit reached")] * asked + [NOTHING])

    assert _states(world.run("lifted")) == ["blocked", "no_match", "no_match"]


@pytest.mark.parametrize(
    "answer",
    [
        _error(501, "Download limit reached"),
        _error(500, "Download limit reached"),
        _error(500, "Daily API grab limit reached"),
        _error(500, "Internal server error"),
        _error(500, "Time limit exceeded"),
        _error(100, "Incorrect user credentials"),
        _error(201, "Incorrect parameter: request limit"),
        _error(900, "Unknown error"),
    ],
)
def test_other_errors_in_the_body_do_not_stop_searches(world, answer):
    world.use(one=answer)

    assert _states(world.run("error")) == ["no_match"] * 3
    assert world.calls.count("one.example") >= 3


@pytest.fixture
def paced(world, monkeypatch):
    """The default search delay, and a clock that every sleep moves on."""

    def sleep(seconds):
        world.sleeps.append(seconds)
        world.clock += seconds

    monkeypatch.setattr(search.time, "sleep", sleep)
    monkeypatch.setattr(search.time, "time", lambda: 1_700_000_000 + world.clock)
    start = world.use

    def use(**answers):
        start(**answers)
        runtime.current().config.SEARCH_DELAY = 60

    world.use = use
    return world


def _allows(world, host, count, per, refusal):
    """An indexer that answers *count* searches in *per* seconds and refuses the rest."""
    answered = []
    refused = []
    get = search.get_http_session().get

    def limited(url, **kwargs):
        response = get(url, **kwargs)
        if urlparse(url).hostname != host:
            return response
        if len([at for at in answered if at > world.clock - per]) < count:
            answered.append(world.clock)
        else:
            refused.append(world.clock)
            response.status_code, response._content = refusal
        return response

    return types.SimpleNamespace(get=limited), answered, refused


@pytest.mark.parametrize("refusal", [LIMITED, _error(500, "Request limit reached")])
@pytest.mark.parametrize("others", [{}, {"two": NOTHING}])
def test_a_limit_that_the_fast_start_met_costs_no_search(paced, monkeypatch, refusal, others):
    paced.use(one=NOTHING, **others)
    session, answered, refused = _allows(paced, "one.example", 4, 250, refusal)
    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: session)

    items = paced.run("fast")

    # The same searches as with an indexer that has no limit, and none faster after the refusal.
    assert _states(items) == ["no_match"] * 3
    assert refused
    after = [at for at in answered + refused if at >= refused[0]]
    assert all(later - earlier >= 60 for earlier, later in zip(sorted(after), sorted(after)[1:]))
    # A refusal costs the search it hit one more turn; the others wait and do not ask anybody.
    assert sum(item["attempt_count"] for item in items) == 3 + len(refused)


def test_a_search_that_outlasts_the_wait_is_searched_again_too(paced, monkeypatch):
    """Another provider can keep one search busy for longer than the limit lasts."""
    paced.use(one=[NOTHING, NOTHING, LIMITED, NOTHING], two=NOTHING)
    get = search.get_http_session().get

    def slow_second(url, **kwargs):
        if urlparse(url).hostname == "two.example":
            paced.clock += 200
        response = get(url, **kwargs)
        response.headers.pop("Retry-After", None)
        return response

    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=slow_second))

    items = paced.run("slow")

    assert _states(items) == ["no_match"] * 3
    assert sum(item["attempt_count"] for item in items) == 4


def test_a_backlog_starts_fast_and_asks_the_same_as_before(paced):
    paced.use(one=NOTHING, two=NOTHING)
    paced.run("fast")
    fast, fast_calls = paced.clock, list(paced.calls)

    fast_start._paces.clear()
    paced.use(one=NOTHING, two=NOTHING)
    began = paced.clock
    runtime.current().config.SEARCH_DELAY = 61
    paced.run("steady")

    assert paced.calls == fast_calls
    assert (fast - 1000) * 5 < paced.clock - began


def test_a_daily_limit_does_not_hold_the_queue(paced):
    """Its Retry-After is hours away, and at the search delay it would be too."""
    paced.use(one=(429, b""), two=NOTHING)

    assert _states(paced.run("daily")) == ["no_match"] * 3
    assert paced.calls.count("one.example") == 1
    assert paced.ledger.get_item("daily", "issue", "i1")["attempt_count"] == 1


@pytest.mark.parametrize("answer", [(503, b""), _error(910, "API limit"), _error(900, "Unknown error")])
def test_an_indexer_that_errors_gets_the_search_delay_back(paced, answer):
    paced.use(one=[NOTHING, NOTHING, answer, NOTHING])
    paced.run("errors")

    assert next(iter(fast_start._paces.values())).steady_until > paced.clock + 80000


def test_the_issue_page_keeps_the_last_search_that_reached_an_indexer(world):
    world.use(one=LIMITED)

    world.run("limited")

    assert search_history.read("i2") is None


REFUSED = requests.exceptions.ConnectionError("Connection refused")


def test_a_search_that_no_indexer_may_answer_is_blocked_once_not_no_match(world):
    """The RSS check blocks an indexer under its own name, and the queue then skips it."""
    world.use(one=NOTHING, two=NOTHING)
    service.disable_provider("one.example", "down")

    assert _states(world.run("one-left")) == ["no_match"] * 3
    assert set(world.calls) == {"two.example"}
    saved = search_history.read("i2")

    service.disable_provider("two.example", "down")
    items = world.run("none-left")

    assert _states(items) == ["blocked"] * 3
    assert {item["reason"] for item in items} == {search.PROVIDERS_BLOCKED_REASON}
    assert [item["attempt_count"] for item in items] == [1, 1, 1]
    assert world.calls == []
    assert search_history.read("i2") == saved


def test_queued_searches_ask_a_dead_indexer_again_as_before(world):
    world.use(one=REFUSED, two=NOTHING)
    world.run("refused")
    assert [entry["site"] for entry in runtime.current().provider_blocklist] == ["one.example (newznab)"]
    failures.clear()

    assert _states(world.run("later")) == ["no_match"] * 3
    assert world.calls.count("one.example") == 1
