#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Interactive search asks different addresses at once and shows results as they arrive.

The rules it must not bend: one request at a time per address, a few at a time for
the indexers of one Prowlarr or Jackett, no request more than a one-after-another
search sends, and the same final list.
"""

import random
import threading
import time

import pytest
import requests

from comicarr.app.core import runtime
from comicarr.app.core.tables import interactive_search_sessions
from comicarr.app.search import engine as search
from comicarr.app.search import interactive, progress, search_history
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import EvaluationSession, ReleaseCandidateEvaluation
from comicarr.app.search.interactive_sessions import InteractiveSearchAuthorizationError
from comicarr.app.search.providers import ProviderCandidate, provider_address, provider_host
from tests.fakes.indexers import FakeIndexers

OWNER = {"actor": "alice", "browser_session": "browser-cookie"}
WAIT = 10


@pytest.fixture
def build(monkeypatch, tmp_path):
    """Return a function that installs indexers and runs collectors in real threads."""
    fakes, threads = [], []

    def start_thread(target, *, kwargs, **_options):
        thread = threading.Thread(target=target, kwargs=kwargs, daemon=True)
        threads.append(thread)
        thread.start()

    monkeypatch.setattr(interactive, "start_background_thread", start_thread)
    monkeypatch.setattr(interactive, "_ADDRESS_LOCKS", {})
    monkeypatch.setattr(interactive, "_HOST_SLOTS", {})

    def make(hosts):
        fake = FakeIndexers(monkeypatch, tmp_path, hosts)
        fake.finish = lambda: [thread.join(WAIT) for thread in threads]
        fakes.append(fake)
        return fake

    yield make
    for fake in fakes:
        fake.finish()
        fake.engine.dispose()


def _start(fake, entity_type="issue", entity_id="i1", owner=OWNER):
    return interactive.start_search(fake.ctx, entity_type=entity_type, entity_id=entity_id, **owner)["session_id"]


def _read(session_id):
    return interactive.get_search(session_id=session_id, **OWNER)


def _until(condition):
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.01)
    pytest.fail("condition was not reached")


def _providers(found):
    return [item["candidate"]["provider"] for item in found["candidates"]]


def _in_turn(entity_ids):
    """What one engine search over all providers lists for each item."""
    listed = []
    for entity_id in entity_ids:
        evaluator = EvaluationSession(review=True)
        search.searchforissue(entity_id, manual=True, entity_type="issue", evaluator=evaluator)
        listed.append([evaluation.as_dict() for evaluation in evaluator.evaluations])
    return listed


def _public(found):
    return [{key: item[key] for key in ("candidate", "verdict")} for item in found["candidates"]]


def test_results_show_while_a_slow_provider_is_still_searching(build):
    fake = build({"Slow": "slow.test", "Beta": "beta.test", "Gamma": "gamma.test"})
    release = threading.Event()
    fake.before_answer = lambda host, _query: host != "slow.test" or release.wait(WAIT)

    session_id = _start(fake)
    partial = _until(lambda: (found := _read(session_id))["candidate_count"] == 2 and found)

    assert partial["state"] == "running"
    assert _providers(partial) == ["Beta", "Gamma"]
    assert partial["progress"]["provider_completed"] == 2
    ids = {item["candidate"]["provider"]: item["candidate_id"] for item in partial["candidates"]}

    release.set()
    fake.finish()
    final = _read(session_id)
    assert final["state"] == "complete"
    assert _providers(final) == ["Slow", "Beta", "Gamma"]
    assert {item["candidate"]["provider"]: item["candidate_id"] for item in final["candidates"][1:]} == ids
    assert fake.asked() == {"slow.test": 1, "beta.test": 1, "gamma.test": 1}


def test_the_final_list_and_requests_match_a_search_that_asks_in_turn(build):
    fake = build({name: "%s.test" % name.lower() for name in ("Delta", "Alpha", "Echo", "Beta")})
    fake.titles = lambda host, query: [
        "%s (2024) (Digital) (%s)" % (query, host),
        "%s (2024) (Digital) (%s)" % (query, host),
        "Other Series 001 (2024) (%s)" % host,
        "%s (1998) (%s)" % (query, host),
    ]
    in_turn = _in_turn(["i1"])[0]
    history = search_history.read("i1")
    sent = sorted(fake.requests)
    fake.requests.clear()

    # The first provider answers last, so arrival order is not provider order.
    others = threading.Barrier(4)
    fake.before_answer = lambda host, _query: others.wait(WAIT) and host == "delta.test" and time.sleep(0.05)
    session_id = _start(fake)
    fake.finish()

    assert _public(_read(session_id)) == in_turn
    assert sorted(fake.requests) == sent
    saved = search_history.read("i1")
    assert {**saved, "searched_at": None} == {**history, "searched_at": None}


def _answer(status, **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    return response


@pytest.mark.parametrize("prowlarr", [False, True])
@pytest.mark.parametrize("seed", range(8))
def test_odd_providers_give_the_same_answer_as_asking_in_turn(build, seed, prowlarr):
    """Slow, refusing, rate limited, broken and empty providers, in any order and on any address."""
    rng = random.Random(seed)
    names = ["P%d" % number for number in range(rng.randint(2, 12))]
    path = "h%d.test/%s" if not prowlarr else "h%d.test:9696/%s/api"
    hosts = {name: path % (rng.randrange(len(names)), name.lstrip("P") if prowlarr else name) for name in names}
    fake = build(hosts)
    kinds = {
        host.split("/")[0]: rng.choice(["good", "good", "slow", "empty", "error", "limited", "refused"])
        for host in hosts.values()
    }
    if prowlarr:
        # Indexers of a host that is down are asked at the same time, so that is one request more each.
        kinds = {host: "good" if kind == "refused" else kind for host, kind in kinds.items()}
    counts = {host: rng.randint(1, 70) for host in kinds}

    def before_answer(host, _query):
        if kinds[host] == "slow":
            time.sleep(0.03)
        elif kinds[host] == "error":
            return _answer(500)
        elif kinds[host] == "limited":
            return _answer(429, **{"Retry-After": "600"})
        elif kinds[host] == "refused":
            raise requests.exceptions.ConnectionError("connection refused")

    fake.before_answer = before_answer
    fake.titles = lambda host, query: (
        [] if kinds[host] == "empty" else ["%s (2024) (%s %d)" % (query, host, n // 2) for n in range(counts[host])]
    )

    def state_after():
        blocks = sorted(entry["site"] for entry in runtime.current().provider_blocklist)
        return sorted(fake.requests), blocks, sorted(search._indexer_cooldowns), search_history.read("i1")["reasons"]

    failures = []
    with progress.report_progress(on_provider_failure=lambda *failure: interactive._record_failure(failures, *failure)):
        in_turn = _in_turn(["i1"])[0]
    expected = state_after()
    fake.forget()

    session_id = _start(fake)
    fake.finish()

    found = _read(session_id)
    assert found["state"] == "complete"
    assert _public(found) == in_turn[:200]
    listed = [item for item in found["provider_failures"] if item["code"] != "results_truncated"]
    without_seconds = [[(item["provider"], item["code"]) for item in items] for items in (listed, failures)]
    assert without_seconds[0] == without_seconds[1]
    assert state_after() == expected
    assert set(fake.busiest_path.values()) <= {1}
    assert max(fake.busiest.values()) <= (interactive.MAX_PARALLEL_PER_HOST if prowlarr else 1)


def test_a_series_search_still_asks_one_provider_at_a_time(build):
    """In parallel, each provider would get the searches for up to eight items back to back."""
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test"})
    in_turn = [item for listed in _in_turn(["i1", "i5", "i2"]) for item in listed]
    sent = list(fake.requests)
    fake.requests.clear()

    session_id = _start(fake, "series", "s1")
    fake.finish()

    found = _read(session_id)
    assert _public(found) == in_turn
    assert fake.requests == sent
    assert found["progress"]["provider_completed"] == found["progress"]["provider_total"] == 6


def test_a_series_search_shows_what_it_found_before_it_is_done(build):
    """After each answer, with the choice of a release, its id and the counts intact."""
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test"})
    seen, sessions = [], []

    def look(_host, _query):
        found = _read(sessions[0]) if sessions else {"candidates": [], "progress": {}, "state": "running"}
        seen.append(([item["candidate_id"] for item in found["candidates"]], found["progress"], found["state"]))

    first_may_answer = threading.Event()
    fake.before_answer = lambda host, query: (first_may_answer.wait(WAIT), look(host, query))[0] and None
    sessions.append(_start(fake, "series", "s1"))
    first_may_answer.set()
    fake.finish()

    final = [item["candidate_id"] for item in _read(sessions[0])["candidates"]]
    assert [ids for ids, _progress, _state in seen] == [final[:count] for count in range(6)]
    assert [progress["provider_completed"] for _ids, progress, _state in seen] == list(range(6))
    assert [progress["current_provider"] for _ids, progress, _state in seen] == ["newznab: Alpha", "newznab: Beta"] * 3
    assert {state for _ids, _progress, state in seen} == {"running"}
    assert all(search_history.read(issue_id)["total"] == 2 for issue_id in ("i1", "i2", "i5"))


def _pack(name, covers, reason=None):
    evaluation = ReleaseCandidateEvaluation(
        candidate={"title": name, "provider": "Alpha", "source_kind": "usenet", "pack": True},
        verdict={
            "status": "rejected" if reason else "accepted",
            "accepted": not reason,
            "overrideable": bool(reason),
            "reason_code": reason or "accepted.pack",
            "reasons": [],
            "match_kind": "none" if reason else "pack",
        },
        reconstruction_hint={
            "provider_config_id": 1,
            "provider_type": "newznab",
            "provider_item_id": name,
            "pack": True,
        },
    )
    if not reason:
        evaluation.satisfies = [
            {"entity_type": "issue", "entity_id": item, "issue_number": item[1:]} for item in covers
        ]
    return evaluation


@pytest.mark.parametrize(
    ("answers", "same_id"),
    [
        ((_pack("Pack", ["i1"]), _pack("Pack", ["i1", "i5"])), True),
        ((_pack("Pack", [], "rejected.pack_issue_absent"), _pack("Pack", ["i5"])), False),
        ((_pack("Pack", [], "rejected.pack_issue_absent"), _pack("Pack", [], "rejected.year_mismatch")), False),
    ],
)
def test_a_row_is_written_again_when_a_later_issue_changes_it(build, monkeypatch, answers, same_id):
    """A person agrees to the verdict and the issue that were shown, so another verdict makes it another row."""
    fake = build({"Alpha": "alpha.test"})
    told = iter(answers)
    seen, sessions = [], []

    def ask(**kwargs):
        seen.append(_until(lambda: sessions and _read(sessions[0]))["candidates"])
        kwargs["evaluator"].evaluations.extend(evaluation for evaluation in (next(told, None),) if evaluation)
        return []

    monkeypatch.setattr(search, "searchforissue", ask)
    sessions.append(_start(fake, "series", "s1"))
    fake.finish()

    (early,), (late,) = seen[1], _read(sessions[0])["candidates"]
    assert late["verdict"] == answers[1].verdict
    assert late.get("satisfies") == answers[1].satisfies
    assert (early["candidate_id"] == late["candidate_id"]) is same_id


def test_a_release_can_be_grabbed_while_its_series_search_runs(build, monkeypatch):
    """Only its own provider is waited for, and later answers leave the grabbed row alone."""
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test"})
    release = threading.Event()
    hung = threading.Event()

    def before_answer(host, _query):
        if host == "beta.test":
            hung.set()
            release.wait(WAIT)

    fake.before_answer = before_answer
    monkeypatch.setattr(
        search,
        "verification",
        lambda matches, info: {**info, "foundc": {"status": bool(matches), "info": {}}} if info.get("smode") else info,
    )
    session_id = _start(fake, "series", "s1")
    assert hung.wait(WAIT)
    chosen = _until(lambda: _read(session_id)["candidates"])[0]

    outcome = interactive.grab_candidate(fake.ctx, session_id=session_id, candidate_id=chosen["candidate_id"], **OWNER)

    assert outcome["status"] == "submitted"
    assert not release.is_set()
    release.set()
    fake.finish()
    states = {item["candidate_id"]: item["state"] for item in _read(session_id)["candidates"]}
    assert len(states) == 6
    assert states.pop(chosen["candidate_id"]) == "submitted"
    assert set(states.values()) == {"available"}


def test_an_override_never_files_the_release_under_an_issue_that_was_not_shown(build, monkeypatch):
    """The first issue refuses the release of the last one. The person looks at that row when the last one takes it."""
    fake = build({"Alpha": "alpha.test"})
    fake.titles = lambda _host, _query: ["Example Series 005 (2024) (Digital)"]
    go_on = threading.Event()
    fake.before_answer = lambda _host, _query: len(fake.requests) == 1 or go_on.wait(WAIT)
    handed_off = []
    monkeypatch.setattr(
        search, "verification", lambda matches, info: handed_off.extend(matches) if "smode" in info else info
    )
    session_id = _start(fake, "series", "s1")
    shown = _until(lambda: _read(session_id)["candidates"])[0]
    assert (shown["verdict"]["reason_code"], shown["satisfies"][0]["entity_id"]) == ("rejected.issue_mismatch", "i1")
    go_on.set()
    fake.finish()
    (changed,) = _read(session_id)["candidates"]
    assert (changed["verdict"]["reason_code"], changed["satisfies"][0]["entity_id"]) == ("accepted.issue", "i5")
    handed_off.clear()

    with pytest.raises(InteractiveSearchAuthorizationError):
        interactive.grab_candidate(
            fake.ctx, session_id=session_id, candidate_id=shown["candidate_id"], override=True, **OWNER
        )

    assert handed_off == []


@pytest.mark.parametrize("how", ["closed", "expired", "started again"])
def test_a_series_search_nobody_waits_for_asks_no_further_provider(build, how):
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test"})
    release, asked = threading.Event(), threading.Event()
    fake.before_answer = lambda _host, _query: (asked.set(), release.wait(WAIT)) and None
    session_id = _start(fake, "series", "s1")
    assert asked.wait(WAIT)

    if how == "closed":
        interactive.stop_search(session_id=session_id, **OWNER)
    elif how == "expired":
        with fake.engine.begin() as conn:
            conn.execute(interactive_search_sessions.update().values(expires_at="2020-01-01T00:00:00+00:00"))
    else:
        _start(fake, "series", "s1")
    release.set()
    fake.finish()

    # The one in flight ends by itself.
    assert len(fake.requests) == 1 + (6 if how == "started again" else 0)


def test_closing_a_finished_review_keeps_it(build):
    fake = build({"Alpha": "alpha.test"})
    session_id = _start(fake, "series", "s1")
    fake.finish()
    interactive.stop_search(session_id=session_id, **OWNER)
    assert _read(session_id)["state"] == "complete"


def test_only_its_own_browser_can_stop_a_review(build):
    fake = build({"Alpha": "alpha.test"})
    session_id = _start(fake, "series", "s1")
    with pytest.raises(InteractiveSearchAuthorizationError):
        interactive.stop_search(session_id=session_id, actor="alice", browser_session="another")
    fake.finish()
    assert _read(session_id)["state"] == "complete"


def test_two_series_searches_take_turns_for_each_issue(build):
    """Between two issues of one search, each provider gets at most one issue of the other."""
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test"})
    fake.before_answer = lambda _host, _query: time.sleep(0.01)
    first = _start(fake, "series", "s1")
    second = _start(fake, "series", "s1", owner={"actor": "bob", "browser_session": "other"})
    fake.finish()

    assert first != second
    # Never Alpha, Alpha: a whole issue is asked before the other search has its turn.
    assert [host for host, _query in fake.requests] == ["alpha.test", "beta.test"] * 6
    assert set(fake.busiest.values()) == {1}


def test_a_provider_that_fails_does_not_hide_the_others_of_a_series_search(build):
    fake = build({"Limited": "limited.test", "Refusing": "refusing.test", "Good": "good.test"})

    def before_answer(host, _query):
        if host == "limited.test":
            return _answer(429, **{"Retry-After": "600"})
        if host == "refusing.test":
            raise requests.exceptions.ConnectionError("connection refused")

    fake.before_answer = before_answer
    session_id = _start(fake, "series", "s1")
    fake.finish()

    found = _read(session_id)
    assert found["state"] == "complete"
    assert _providers(found) == ["Good"] * 3
    assert {(item["provider"], item["code"]) for item in found["provider_failures"]} == {
        ("Limited (newznab)", "rate_limited"),
        ("Refusing", "connection_error"),
    }
    assert fake.asked() == {"limited.test": 1, "refusing.test": 1, "good.test": 3}


def test_two_providers_with_one_name_are_asked_in_turn(build):
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test", "Gamma": "gamma.test"})
    fake.config.EXTRA_NEWZNABS[2] = ("Alpha", *fake.config.EXTRA_NEWZNABS[2][1:])
    in_turn = _in_turn(["i1"])[0]
    sent = list(fake.requests)
    fake.requests.clear()

    session_id = _start(fake)
    fake.finish()

    assert _public(_read(session_id)) == in_turn
    assert fake.requests == sent
    assert search_history.read("i1")["total"] == len(in_turn) > 0


def test_an_address_is_never_asked_twice_at_once(build):
    """Two entries on one address, two searches and a grab, all at the same time."""
    fake = build({"Usenet": "nas.test:9696/a", "Torrents": "nas.test:9696/b", "Other": "other.test"})
    fake.before_answer = lambda _host, _query: time.sleep(0.02)
    first = _start(fake)
    second = _start(fake, entity_id="i2")
    started = _until(lambda: (found := _read(first))["candidates"] and found)
    interactive.grab_candidate(
        fake.ctx, session_id=first, candidate_id=started["candidates"][0]["candidate_id"], **OWNER
    )
    fake.finish()

    assert _read(first)["state"] == _read(second)["state"] == "complete"
    assert fake.busiest == {"nas.test:9696": 1, "other.test": 1}


def _prowlarr(count, **others):
    return {**{"Ix%d" % number: "prowlarr.test:9696/%d/api" % number for number in range(1, count + 1)}, **others}


def test_the_indexers_of_one_prowlarr_are_asked_a_few_at_a_time(build):
    """Two searches, a series search and a grab together never ask one indexer twice at once."""
    fake = build(_prowlarr(7))
    # Ends only when as many are asked at once as may be.
    full = threading.Barrier(interactive.MAX_PARALLEL_PER_HOST)
    first_calls = threading.Semaphore(interactive.MAX_PARALLEL_PER_HOST)

    def before_answer(_host, _query):
        if first_calls.acquire(blocking=False):
            full.wait(WAIT)
        time.sleep(0.01)

    fake.before_answer = before_answer
    first = _start(fake)
    second = _start(fake, entity_id="i2")
    series = _start(fake, "series", "s1")
    started = _until(lambda: (found := _read(first))["candidates"] and found)
    interactive.grab_candidate(
        fake.ctx, session_id=first, candidate_id=started["candidates"][0]["candidate_id"], **OWNER
    )
    fake.finish()

    assert not full.broken
    assert _providers(_read(first)) == _providers(_read(second)) == ["Ix%d" % number for number in range(1, 8)]
    assert _read(series)["state"] == "complete"
    assert len(fake.requests) == 7 * (1 + 1 + 3) + 1
    assert fake.busiest == {"prowlarr.test:9696": interactive.MAX_PARALLEL_PER_HOST}
    assert set(fake.busiest_path.values()) == {1}


def test_a_prowlarr_that_hangs_leaves_room_for_every_other_address(build):
    """Seven other addresses and a Prowlarr that is searched first share eight threads."""
    fake = build(_prowlarr(8, **{"Own%d" % number: "own%d.test" % number for number in range(7)}))
    release = threading.Event()
    others = threading.Barrier(7)

    def before_answer(host, _query):
        release.wait(WAIT) if host == "prowlarr.test:9696" else others.wait(WAIT)

    fake.before_answer = before_answer
    session_id = _start(fake)
    partial = _until(lambda: (found := _read(session_id))["candidate_count"] == 7 and found)

    assert not others.broken
    assert partial["state"] == "running"
    release.set()
    fake.finish()
    assert _read(session_id)["candidate_count"] == 15


def test_a_prowlarr_that_is_down_blocks_one_indexer_and_not_all(build):
    """All that were asked together fail. Blocking each would refuse the next search for an hour."""
    fake = build(_prowlarr(6))
    together = threading.Barrier(interactive.MAX_PARALLEL_PER_HOST)

    def refuse(_host, _query):
        together.wait(WAIT)
        raise requests.exceptions.ConnectionError("connection refused")

    fake.before_answer = refuse
    session_id = _start(fake)
    fake.finish()

    failures = _read(session_id)["provider_failures"]
    assert sorted(failure["provider"] for failure in failures) == ["Ix%d" % number for number in range(1, 7)]
    assert {failure["code"] for failure in failures} == {"connection_error"}
    # The two that had to wait know the answer by then.
    assert len(fake.requests) == interactive.MAX_PARALLEL_PER_HOST
    assert len(runtime.current().provider_blocklist) == 1
    assert interactive.start_search(fake.ctx, entity_type="issue", entity_id="i1", **OWNER)["success"]


def test_a_broken_indexer_of_a_prowlarr_does_not_hold_up_the_others(build, monkeypatch):
    """One hangs and one is rate limited. The others answer, can be grabbed and searched again."""
    fake = build(_prowlarr(6))
    release = threading.Event()

    def before_answer(_host, _query):
        if search._ONLY_PROVIDER.get() == "Ix1":
            release.wait(WAIT)
        elif search._ONLY_PROVIDER.get() == "Ix2":
            return _answer(429, **{"Retry-After": "600"})

    fake.before_answer = before_answer
    monkeypatch.setattr(search, "verification", lambda _matches, info: {**info, "foundc": {"status": True, "info": {}}})
    session_id = _start(fake)
    partial = _until(lambda: (found := _read(session_id))["candidate_count"] == 4 and found)

    assert _providers(partial) == ["Ix3", "Ix4", "Ix5", "Ix6"]
    assert [failure["provider"] for failure in partial["provider_failures"]] == ["Ix2 (newznab)"]
    chosen = partial["candidates"][0]["candidate_id"]
    outcome = interactive.grab_candidate(fake.ctx, session_id=session_id, candidate_id=chosen, **OWNER)
    assert outcome["status"] == "submitted"
    second = _start(fake, entity_id="i2")
    _until(lambda: _read(second)["candidate_count"] == 4)

    assert not release.is_set()
    release.set()
    fake.finish()
    assert _providers(_read(session_id)) == ["Ix1", "Ix3", "Ix4", "Ix5", "Ix6"]
    assert [key for key in search._indexer_cooldowns] == [("newznab", "http://prowlarr.test:9696/2/api")]


def test_providers_on_one_address_are_asked_in_order_and_share_a_failure(build):
    fake = build({"First": "nas.test:9696/a", "Between": "other.test", "Second": "nas.test:9696/b"})

    def refuse(host, _query):
        if host == "nas.test:9696":
            raise requests.exceptions.ConnectionError("connection refused")

    fake.before_answer = refuse
    session_id = _start(fake)
    fake.finish()

    found = _read(session_id)
    assert fake.asked() == {"nas.test:9696": 1, "other.test": 1}
    assert [failure["provider"] for failure in found["provider_failures"]] == ["First", "Second"]
    assert _providers(found) == ["Between"]


def test_a_provider_that_raises_does_not_take_the_others_down(build, monkeypatch):
    fake = build({"Alpha": "alpha.test", "Beta": "beta.test"})
    ask = search.searchforissue

    def ask_or_raise(**kwargs):
        if search._ONLY_PROVIDER.get() == "Alpha":
            raise RuntimeError("https://host/api?apikey=secret")
        return ask(**kwargs)

    monkeypatch.setattr(search, "searchforissue", ask_or_raise)
    session_id = _start(fake)
    fake.finish()

    found = _read(session_id)
    assert found["state"] == "complete"
    assert _providers(found) == ["Beta"]
    assert [(item["provider"], item["code"]) for item in found["provider_failures"]] == [("Alpha", "collection_failed")]
    assert "secret" not in str(found)


def test_a_grab_does_not_wait_for_a_provider_that_hangs(build, monkeypatch):
    fake = build({"Hung": "hung.test", "Beta": "beta.test", "Gamma": "gamma.test"})
    release = threading.Event()
    fake.before_answer = lambda host, _query: host != "hung.test" or release.wait(WAIT)
    session_id = _start(fake)
    partial = _until(lambda: (found := _read(session_id))["candidate_count"] == 2 and found)
    chosen = partial["candidates"][0]

    def verification(matches, info):
        if matches and isinstance(matches[0], dict):
            info["foundc"] = {"status": True, "info": {"journal_release_key": "release-1", "journal_managed": True}}
        return info

    monkeypatch.setattr(search, "verification", verification)
    outcome = interactive.grab_candidate(fake.ctx, session_id=session_id, candidate_id=chosen["candidate_id"], **OWNER)
    assert outcome["status"] == "submitted"
    assert _read(session_id)["state"] == "running"
    second = _start(fake, entity_id="i2")
    _until(lambda: _read(second)["candidate_count"] == 2)

    release.set()
    fake.finish()
    final = _read(session_id)
    assert final["state"] == "complete"
    assert [(item["candidate"]["provider"], item["state"]) for item in final["candidates"]] == [
        ("Hung", "available"),
        ("Beta", "submitted"),
        ("Gamma", "available"),
    ]
    assert final["candidates"][1]["candidate_id"] == chosen["candidate_id"]
    assert fake.asked() == {"hung.test": 2, "beta.test": 3, "gamma.test": 2}


def test_a_search_that_could_not_run_keeps_the_saved_history(build, monkeypatch):
    fake = build({"Alpha": "alpha.test"})
    _in_turn(["i1"])
    saved = search_history.read("i1")
    monkeypatch.setattr(search, "search_providers_available", lambda _config: False)

    session_id = _start(fake)
    fake.finish()

    assert _read(session_id)["state"] == "complete"
    assert search_history.read("i1") == saved


def test_a_search_that_was_started_again_leaves_the_new_one_alone(build):
    fake = build({"Slow": "slow.test", "Beta": "beta.test"})
    release = threading.Event()
    fake.before_answer = lambda host, _query: host != "slow.test" or release.wait(WAIT)
    first = _start(fake)
    _until(lambda: _read(first)["candidates"])
    second = _start(fake)

    with pytest.raises(InteractiveSearchAuthorizationError):
        _read(first)
    release.set()
    fake.finish()

    found = _read(second)
    assert found["state"] == "complete"
    assert _providers(found) == ["Slow", "Beta"]


@pytest.mark.parametrize("publishing_takes", [0, 0.3])
def test_a_search_that_was_started_again_asks_no_further_provider(build, monkeypatch, publishing_takes):
    """Its answers have nowhere to go, and the new search waits for the same address."""
    publish = interactive.complete_search_session

    def publish_slowly(*args, **kwargs):
        time.sleep(publishing_takes)
        return publish(*args, **kwargs)

    monkeypatch.setattr(interactive, "complete_search_session", publish_slowly)
    fake = build({name: "prowlarr.test:9696/%s" % name for name in ("One", "Two", "Three", "Four")})
    answers = threading.Semaphore(0)
    fake.before_answer = lambda _host, _query: answers.acquire(timeout=WAIT)
    first = _start(fake)
    _until(lambda: fake.requests)
    second = _start(fake)

    for _ in range(8):
        answers.release()
    fake.finish()

    assert first != second
    assert _providers(_read(second)) == ["One", "Two", "Three", "Four"]
    # The first one was asking its first provider, and asks no other once that answered.
    assert len(fake.requests) == 4 + 1
    assert search_history.read("i1")["total"] == 4


def test_searches_that_hang_do_not_stop_the_next_one(build, monkeypatch):
    monkeypatch.setattr(interactive, "MAX_SEARCH_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(interactive, "_SEARCH_SLOTS", threading.BoundedSemaphore(interactive.MAX_PARALLEL_SEARCHES))
    fake = build({"Hung": "hung.test", "Beta": "beta.test", "Gamma": "gamma.test"})
    release = threading.Event()
    fake.before_answer = lambda host, _query: host != "hung.test" or release.wait(3 * WAIT)
    for number in range(interactive.MAX_PARALLEL_SEARCHES):
        _start(fake, owner={"actor": "bob", "browser_session": "tab-%d" % number})

    session_id = _start(fake)
    partial = _until(lambda: (found := _read(session_id))["candidate_count"] == 2 and found)

    assert partial["state"] == "running"
    assert _providers(partial) == ["Beta", "Gamma"]
    release.set()
    fake.finish()
    assert _providers(_read(session_id)) == ["Hung", "Beta", "Gamma"]


def test_an_address_that_hangs_holds_up_a_grab_only_for_a_while(build, monkeypatch):
    monkeypatch.setattr(interactive, "MAX_ADDRESS_WAIT_SECONDS", 0.05)
    fake = build({"Fast": "nas.test:9696/a", "Hung": "nas.test:9696/b"})
    release = threading.Event()
    hang = []

    def before_answer(_host, _query):
        if len(fake.requests) == 2:
            hang.append(True)
            release.wait(3 * WAIT)

    fake.before_answer = before_answer
    monkeypatch.setattr(search, "verification", lambda _matches, info: {**info, "foundc": {"status": True, "info": {}}})
    session_id = _start(fake)
    chosen = _until(lambda: hang and _read(session_id)["candidates"])[0]

    outcome = interactive.grab_candidate(fake.ctx, session_id=session_id, candidate_id=chosen["candidate_id"], **OWNER)

    assert not release.is_set()
    assert outcome["status"] == "submitted"
    assert fake.asked() == {"nas.test:9696": 3}
    release.set()
    fake.finish()
    assert _providers(_read(session_id)) == ["Fast", "Hung"]
    assert not any(turn.locked() for turn in interactive._ADDRESS_LOCKS.values())


def test_the_number_of_provider_threads_is_bounded(build):
    hosts = {"P%02d" % number: "p%02d.test" % number for number in range(interactive.MAX_PARALLEL_HOSTS + 4)}
    fake = build(hosts)
    busy = []
    lock = threading.Lock()

    def before_answer(_host, _query):
        with lock:
            busy.append(sum(1 for thread in threading.enumerate() if thread.name.startswith("InteractiveProvider")))
        time.sleep(0.02)

    fake.before_answer = before_answer
    session_id = _start(fake)
    fake.finish()

    assert _providers(_read(session_id)) == list(hosts)
    assert 1 < max(busy) <= interactive.MAX_PARALLEL_HOSTS


@pytest.mark.parametrize(
    ("first", "second", "shared"),
    [
        ("http://prowlarr:9696/1/api", "http://PROWLARR:9696/2/api", True),
        ("https://api.example.test/", "http://api.example.test/api", True),
        ("http://nas:9696/", "http://nas:9117/", False),
        ("https://one.example.test/", "https://two.example.test/", False),
    ],
)
def test_which_providers_share_an_address(first, second, shared):
    one, two = (
        provider_host(ProviderCandidate(name, "newznab", "newznab: %s" % name, (name, url)))
        for name, url in (("One", first), ("Two", second))
    )
    assert (one == two) is shared


@pytest.mark.parametrize(
    ("first", "second", "shared"),
    [
        ("http://prowlarr:9696/1/api", "http://PROWLARR:9696/1/", True),
        ("http://prowlarr:9696/1/api", "http://prowlarr:9696/2/api", False),
        ("http://prowlarr:9696/1/api", "http://prowlarr:9696/11/api", False),
        ("https://nas/prowlarr/1/api", "https://nas/prowlarr/2/api", False),
        (
            "http://nas:9117/api/v2.0/indexers/a/results/torznab/",
            "http://nas:9117/api/v2.0/indexers/b/results/torznab/",
            False,
        ),
        (
            "http://nas:9117/api/v2.0/indexers/a/results/torznab/",
            "http://nas:9117/api/v2.0/indexers/A/results/torznab/api",
            True,
        ),
        # Its own search asks every indexer in one request.
        ("http://prowlarr:9696/api/v1/search", "http://prowlarr:9696/", True),
        ("http://hydra:5076/api", "http://hydra:5076/torznab/api", True),
        ("https://api.example.test/v1/api", "https://api.example.test/v2/api", True),
    ],
)
def test_which_indexers_have_a_turn_of_their_own(first, second, shared):
    one, two = (ProviderCandidate("P", "newznab", "newznab: P", ("P", url)) for url in (first, second))
    assert (provider_address(one) == provider_address(two)) is shared
    assert provider_host(one) == provider_host(two)


def test_two_searches_can_both_find_a_provider_block_that_has_run_out(monkeypatch):
    """Each one looks the entry up and then removes it."""
    both_looking = threading.Barrier(2)

    class RunOut(dict):
        def __getitem__(self, key):
            if key == "resume":
                try:
                    both_looking.wait(0.2)
                except threading.BrokenBarrierError:
                    pass
            return super().__getitem__(key)

    monkeypatch.setattr(runtime.current(), "provider_blocklist", [RunOut(site="Alpha", resume=0, reason="")])
    answers = []

    def check():
        try:
            answers.append(search_service.block_provider_check("Alpha"))
        except ValueError as e:
            answers.append(e)

    threads = [threading.Thread(target=check) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
    assert answers == [False, False]
