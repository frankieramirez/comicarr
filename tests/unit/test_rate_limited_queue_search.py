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

import threading
import time
import types
from urllib.parse import urlparse

import pytest
import requests
from sqlalchemy import insert, select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, issues, metadata, provider_searches
from comicarr.app.search import backlog, failures, fast_start, search_history, service
from comicarr.app.search import engine as search
from comicarr.app.search.commands import SearchCommand, enqueue_search_commands
from comicarr.app.search.queue import LATER, FairSearchQueue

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
    monkeypatch.setattr(fast_start, "_steady_until", 0)
    monkeypatch.setattr(fast_start, "_backlog_resumed", False)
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

    def run(run_id, work=None, queue_priority="routine"):
        state.calls.clear()
        state.sleeps.clear()
        work = work or _UntilEmpty()
        enqueue_search_commands(
            [SearchCommand(comicid="900", issueid="i%s" % n, queue_priority=queue_priority) for n in (1, 2, 3)],
            run_id=run_id,
            trigger="test",
            scope_type="library",
            scope_id="wanted",
            work_queue=work,
            ledger=ledger,
        )
        service.search_queue(work, ledger=ledger)
        return [ledger.get_item(run_id, "issue", "i%s" % n) for n in (1, 2, 3)]

    state.use, state.run = use, run
    yield state
    shutdown_engine()


class _UntilEmpty(FairSearchQueue):
    """Stops the worker when no search is left."""

    def get(self, block=True, timeout=None):
        return "exit" if self.empty() else super().get(block, timeout)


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

    items = world.run("down")

    assert _states(items) == ["no_match"] * 3
    assert {item["reason"] for item in items} == {search.NO_ANSWER_REASON}


def test_only_a_search_that_got_an_answer_says_that_nothing_matched(world):
    world.use(one=requests.exceptions.ReadTimeout("slow"), two=NOTHING)

    assert {item["reason"] for item in world.run("one down")} == {"provider returned no match"}


@pytest.mark.parametrize(
    ("answer", "timer", "seconds"),
    [
        (requests.exceptions.ConnectionError("connection refused"), 3600, failures.UNREACHABLE_TTL_SECONDS),
        (requests.exceptions.ConnectionError("connection refused"), 60, 60),
        (requests.exceptions.ConnectionError("connection refused"), 0, failures.UNREACHABLE_TTL_SECONDS),
        ((200, DAILY_LIMIT), 3600, 3600),
    ],
)
def test_an_indexer_that_is_back_can_be_reviewed_again_soon(world, monkeypatch, answer, timer, seconds):
    """With one indexer, its block refuses Review. After a daily limit that hour is wanted."""
    world.use(one=answer)
    config = runtime.current().config
    config.BLOCKLIST_TIMER, config.SAB_HOST, config.SAB_APIKEY = timer, "http://sab.example", "key"
    monkeypatch.setattr("comicarr.app.search.health.get_maintenance_health", lambda _engine: {})
    now = int(service.time.time())
    monkeypatch.setattr(service.time, "time", lambda: now)

    world.run("down")

    ready = []
    for after in (seconds - 1, seconds):
        monkeypatch.setattr(service.time, "time", lambda after=after: now + after)
        ready.append(service.route_health(runtime.current())["success"])
    assert ready == [False, True]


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


@pytest.fixture
def days(monkeypatch):
    """A clock for the limits that a test can move on."""
    clock = types.SimpleNamespace(passed=0)
    monkeypatch.setattr(backlog, "_now_iso", lambda: str(int(time.time() + clock.passed * 86400)))
    return clock


@pytest.mark.parametrize(
    "answer, limited",
    [
        (LIMITED, True),
        ((200, DAILY_LIMIT), True),
        (_error(500, "Request limit reached"), True),
        (_error(429, "Too Many Requests"), True),
        (NOTHING, False),
        ((503, b""), False),
        (_error(100, "Incorrect user credentials"), False),
        (requests.exceptions.ReadTimeout("slow"), False),
    ],
)
def test_older_issues_leave_what_a_limited_indexer_still_answers_to_the_new_ones(world, days, answer, limited):
    """The first of three older issues meets the limit. The search goes on at the other indexer."""
    world.use(one=answer, two=NOTHING)

    assert _states(world.run("older", queue_priority=LATER)) == ["no_match"] * 3
    assert (world.calls.count("one.example") == 1) is limited
    assert world.calls.count("two.example") >= 3


def test_older_issues_wait_a_day_when_the_only_indexer_is_limited(world, days):
    world.use(one=_error(500, "Request limit reached"))
    items = world.run("older", queue_priority=LATER)
    assert _states(items) == ["blocked"] * 3
    assert {item["reason"] for item in items} == {search.RATE_LIMITED_REASON}
    assert world.calls == ["one.example"]

    # Also after a restart, which forgets everything that is only in memory.
    world.use(one=NOTHING)
    search._indexer_cooldowns.clear()
    fast_start._paces.clear()
    days.passed = 0.9
    assert _states(world.run("same-day", queue_priority=LATER)) == ["blocked"] * 3
    assert world.calls == []
    assert _states(world.run("new")) == ["no_match"] * 3

    days.passed = 1.1
    assert _states(world.run("next-day", queue_priority=LATER)) == ["no_match"] * 3


@pytest.mark.parametrize("retry_after, waits", [(None, True), ("7200", True), ("3600", False), ("60", False)])
def test_older_issues_wait_no_longer_than_an_hourly_limit(world, days, retry_after, waits):
    indexer = ("newznab", "https://one.example")

    search._cool_down_indexer(indexer, "one.example", retry_after)

    assert search._indexer_cooling_down(indexer, "one.example")
    assert backlog.left_to_new_issues(indexer) is waits


def test_two_indexers_behind_one_prowlarr_have_a_limit_each(world, days):
    backlog.indexer_limit_reached(("newznab", "http://prowlarr.example:9696/1"))

    assert backlog.left_to_new_issues(("newznab", "http://prowlarr.example:9696/1"))
    assert not backlog.left_to_new_issues(("newznab", "http://prowlarr.example:9696/2"))


def test_a_clock_that_was_set_back_does_not_keep_older_issues_waiting(world, days):
    days.passed = 400
    backlog.indexer_limit_reached(("newznab", "https://one.example"))
    days.passed = 0

    assert not backlog.left_to_new_issues(("newznab", "https://one.example"))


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
    fast_start._steady_until = 0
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


REFUSED = requests.exceptions.ConnectionError("Connection refused")
FOUND_ONE = (
    200,
    b'<rss version="2.0"><channel><item><title>Other 001 (1999)</title><link>http://one.example/1</link>'
    b"<pubDate>Wed, 06 Oct 2004 00:00:00 +0000</pubDate></item></channel></rss>",
)


@pytest.mark.parametrize(
    "answer",
    [REFUSED, (503, b""), (200, b"<html>Are you a robot?</html>"), (200, b""), _error(910, "API limit"), _error(900)],
)
def test_an_error_that_the_fast_start_met_costs_no_search(paced, answer):
    """The queue waits instead of asking the other indexer for the rest of the backlog on its own."""
    paced.use(one=[NOTHING, NOTHING, NOTHING, answer, NOTHING], two=NOTHING)

    items = paced.run("errors")

    assert _states(items) == ["no_match"] * 3
    # One search met the error and ran again, so the first indexer still answered every search.
    assert sum(item["attempt_count"] for item in items) == 4
    assert fast_start._steady_until > paced.clock + 80000


@pytest.mark.parametrize("ban", [0, 3000])
def test_a_ban_with_empty_answers_is_noticed_with_a_search_that_had_releases(paced, monkeypatch, ban):
    paced.use(one=NOTHING, two=NOTHING)
    sent = []

    def get(url, **_kwargs):
        host = urlparse(url).hostname
        banned = host == "one.example" and paced.clock < 1000 + ban
        if host == "one.example":
            sent.append((paced.clock, "known" in url, banned))
        response = requests.Response()
        response.status_code, response._content = FOUND_ONE if "known" in url and not banned else NOTHING
        return response

    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=get))
    key = ("newznab", "https://one.example")
    for _ in range(60):
        fast_start.next_pause(key, 60, 0)
        fast_start.answered(key, "one", 1, "https://one.example/api?t=search&q=known")

    items = paced.run("silent")

    assert _states(items) == ["no_match"] * 3
    checks = [banned for _at, known, banned in sent if known]
    times = [at for at, _known, _banned in sent]
    assert all(later - earlier >= 5 for earlier, later in zip(times, times[1:]))
    if ban:
        # The search that noticed it runs again after the ban.
        assert checks[0] is True
        assert sum(banned for _at, _known, banned in sent) <= 4
        assert sum(item["attempt_count"] for item in items) == 4
    else:
        assert checks and not any(checks)
        assert sum(item["attempt_count"] for item in items) == 3
        assert paced.clock < 1000 + 600


def test_an_indexer_that_is_always_down_is_given_up(paced):
    paced.use(one=REFUSED, two=NOTHING)

    items = paced.run("down")

    assert _states(items) == ["no_match"] * 3
    assert sum(item["attempt_count"] for item in items) <= 8


@pytest.mark.parametrize("answer", [REFUSED, LIMITED])
def test_after_a_restart_a_new_search_does_not_wait_for_hours(paced, answer):
    """The old backlog is done, so there is no lead over the search delay to wait off."""
    paced.use(one=NOTHING, two=NOTHING)
    paced.run("before")
    fast_start._paces.clear()
    paced.clock += 60
    began = paced.clock
    paced.use(one=answer, two=NOTHING)

    assert _states(paced.run("after")) == ["no_match"] * 3
    assert paced.clock - began < 3600


class _WhileHolding(_UntilEmpty):
    """Adds a search that a person asks for as soon as the queue waits for a limit."""

    asked = None

    def get_during_hold(self):
        if self.asked is None:
            self.asked = service.search_issue(None, "i3", trigger="issue_retry")["run_id"]
        return super().get_during_hold()


@pytest.fixture
def person(paced, monkeypatch):
    """Runs a backlog that meets a limit, and "Search now" for issue 3 during the wait."""
    work = _WhileHolding()
    monkeypatch.setattr(service, "route_health", lambda *_args, **_kwargs: {"success": True})
    monkeypatch.setattr(runtime.current(), "search_queue", work)
    process = service._process_search_command
    seen = []

    def note(command):
        result = process(command)
        seen.append((command.run_id, command.issueid, fast_start.holding(), sorted(set(paced.calls))))
        paced.calls.clear()
        return result

    monkeypatch.setattr(service, "_process_search_command", note)
    paced.search = lambda: (paced.run("backlog", work), work.asked, seen)
    return paced


def test_a_search_that_a_person_starts_does_not_wait_for_the_limit(person):
    # The third search of the backlog meets the limit; the queue then waits for it.
    person.use(one=[NOTHING] * 6 + [LIMITED, NOTHING], two=NOTHING)

    items, run_id, seen = person.search()

    held = [search for search in seen if search[0] == run_id]
    assert held == [(run_id, "i3", True, ["two.example"])]
    assert person.ledger.get_item(run_id, "issue", "i3")["state"] == "no_match"
    assert _states(items) == ["no_match"] * 3


def test_a_search_that_a_person_starts_runs_after_the_limit_when_nobody_could_answer(person):
    person.use(one=[NOTHING] * 6 + [_error(500, "Request limit reached"), NOTHING])

    _items, run_id, seen = person.search()

    held = [search[2:] for search in seen if search[0] == run_id]
    assert held == [(True, []), (False, ["one.example"])]
    assert person.ledger.get_item(run_id, "issue", "i3")["state"] == "no_match"


def test_the_issue_page_keeps_the_last_search_that_reached_an_indexer(world):
    world.use(one=LIMITED)

    world.run("limited")

    assert search_history.read("i2") is None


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


@pytest.mark.parametrize("stored", [None, (2, "newznab")])
def test_both_kinds_behind_one_prowlarr_are_searched_every_time(world, stored):
    """Settings turns both on in one save and stores no row for them.

    They got one id, so the second one's type replaced the first one's, and each
    later search stopped with an error. Such a row can be left from before.
    """
    world.use(prowlarr=(200, b"[]"))
    config = runtime.current().config
    config.NEWZNAB, config.PROVIDER_ORDER = False, {}
    config.ENABLE_PROWLARR = config.PROWLARR_USENET = config.ENABLE_TORRENT_SEARCH = True
    config.PROWLARR_HOST, config.PROWLARR_APIKEY = "https://prowlarr.example", "key"
    if stored:
        with get_engine().begin() as conn:
            row = {"id": stored[0], "provider": "Prowlarr", "type": stored[1], "lastrun": 1, "hits": 3}
            conn.execute(insert(provider_searches).values(**row))

    items = world.run("both")

    assert _states(items) == ["no_match"] * 3
    with get_engine().connect() as conn:
        rows = conn.execute(select(provider_searches.c.provider, provider_searches.c.id, provider_searches.c.type))
        assert sorted(tuple(row) for row in rows) == [
            ("Prowlarr", stored[0] if stored else 202, "torznab"),
            ("Prowlarr (Usenet)", 203, "newznab"),
        ]
