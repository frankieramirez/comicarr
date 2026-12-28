#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An unreachable provider fails fast, once, in words a person can act on.

Reported from the Review releases dialog: every indexer Prowlarr synced
(all at ``prowlarr:9696``) printed a raw urllib3 traceback, once for every
query variant of a manga chapter search.
"""

import errno
import socket
import threading
import types
from urllib.parse import urlsplit

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.core import runtime
from comicarr.app.downloads import getcomics
from comicarr.app.search import engine as search
from comicarr.app.search import failures, health, interactive, progress
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import EvaluationSession


def refused(url="http://prowlarr:9696/9/api"):
    os_error = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    new_conn = NewConnectionError(None, "Failed to establish a new connection: [Errno 111] Connection refused")
    new_conn.__cause__ = os_error
    return requests.exceptions.ConnectionError(MaxRetryError(None, url, new_conn))


@pytest.fixture(autouse=True)
def _clear_memo():
    failures.clear()
    yield
    failures.clear()


def test_host_label_drops_path_query_and_credentials():
    assert failures.host_label("http://user:pw@prowlarr:9696/9/api?apikey=secret") == "prowlarr:9696"
    assert failures.host_label("https://indexer.example/api") == "indexer.example:443"
    assert failures.host_label("not a url") == ""


def test_refused_connection_reads_as_a_sentence():
    message = failures.describe(refused(), "http://prowlarr:9696/9/api?apikey=secret")
    assert message.startswith("Couldn't connect to prowlarr:9696")
    assert "HTTPConnectionPool" not in message
    assert "secret" not in message


def test_dns_failure_names_the_host():
    exc = requests.exceptions.ConnectionError(socket.gaierror(socket.EAI_NONAME, "Name or service not known"))
    assert failures.describe(exc, "http://prowlarr:9696/api").startswith("Couldn't find a host named prowlarr.")


def test_timeout_and_auth_failures():
    assert failures.describe(requests.exceptions.ReadTimeout("x"), "http://a:1/", timeout=30) == (
        "a:1 didn't answer within 30 seconds."
    )
    response = requests.Response()
    response.status_code = 401
    assert "Check the API key" in failures.describe(requests.exceptions.HTTPError(response=response), "http://a:1/")


def test_unreachable_memo_expires(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(failures.time, "monotonic", lambda: clock[0])
    failures.mark_unreachable("http://prowlarr:9696/9/api", "connection_error", "down")
    assert failures.unreachable("http://prowlarr:9696/2/api") == ("connection_error", "down")
    assert failures.unreachable("http://other:9696/2/api") is None
    clock[0] += failures.UNREACHABLE_TTL_SECONDS
    assert failures.unreachable("http://prowlarr:9696/2/api") is None


def test_collector_keeps_one_failure_per_provider_and_code():
    collected = []
    assert interactive._record_failure(collected, "Nyaa.si (Prowlarr)", "connection_error", "down")
    assert not interactive._record_failure(collected, "nyaa.si (prowlarr)", "connection_error", "down")
    assert interactive._record_failure(collected, "Nyaa.si (Prowlarr)", "timeout", "slow")
    assert [item["code"] for item in collected] == ["connection_error", "timeout"]


@pytest.fixture
def refused_env(monkeypatch):
    calls = []
    monkeypatch.setattr(search, "_indexer_cooldowns", {})
    monkeypatch.setattr(
        runtime.current(),
        "config",
        types.SimpleNamespace(ENABLE_TORRENT_SEARCH=True, USENET_RETENTION=None, SEARCH_DELAY=5),
    )
    monkeypatch.setattr(search, "last_run_check", lambda **kwargs: {})
    monkeypatch.setattr(search_service, "disable_provider", lambda *args, **kwargs: None)
    monkeypatch.setattr(search.time, "sleep", lambda seconds: None)

    def get(url, **kwargs):
        calls.append(url)
        raise refused(url)

    monkeypatch.setattr(search, "get_http_session", lambda **kwargs: types.SimpleNamespace(get=get))
    return calls


def run_indexer(name, host):
    return search.NZB_SEARCH(
        "Magi",
        "1",
        "2009",
        "2009",
        None,
        "2009-01-01",
        "2009-01-01",
        {name: {"type": "torznab", "id": 1, "lastrun": 0, "active": True, "hits": 0}},
        1,
        "no",
        "issue-1",
        "0",
        cmloopit=3,
        RSS="no",
        manual=True,
        torznab_host=(name, host, "0", "key", "7000"),
        evaluator=EvaluationSession(review=True),
    )


def test_second_provider_on_a_refused_host_fails_without_a_request(refused_env):
    reported = []
    with progress.report_progress(on_provider_failure=lambda *failure: reported.append(failure)):
        first = run_indexer("Nyaa.si (Prowlarr)", "http://prowlarr:9696/2/api")
        second = run_indexer("LimeTorrents (Prowlarr)", "http://prowlarr:9696/3/api")

    assert len(refused_env) == 1
    assert first["provider_failed"] is True
    assert second["provider_failed"] is True
    assert [code for _, code, _ in reported] == ["connection_error", "connection_error"]
    assert all(detail.startswith("Couldn't connect to prowlarr:9696") for _, _, detail in reported)
    assert all("apikey" not in detail for _, _, detail in reported)


INDEXERS = {
    "newznab": [("Idx1", "http://idx1.test"), ("Idx2", "http://idx2.test")],
    "torznab": [("Torz1", "http://torz1.test"), ("Torz2", "http://torz2.test")],
}


@pytest.fixture
def blocking_env(monkeypatch):
    """Two Usenet and two torrent indexers; ``answers`` maps a host to what a request to it does."""
    routes_failed = []
    answers = {}
    calls = []
    monkeypatch.setattr(search, "_indexer_cooldowns", {})
    monkeypatch.setattr(runtime.current(), "provider_blocklist", [], raising=False)
    monkeypatch.setattr(runtime.current(), "search_lock", threading.Lock())
    monkeypatch.setattr(
        runtime.current(),
        "config",
        types.SimpleNamespace(
            BLOCKLIST_TIMER=3600,
            ENABLE_DDL=True,
            ENABLE_GETCOMICS=True,
            ENABLE_EXTERNAL_SERVER=False,
            ENABLE_RSS=False,
            ENABLE_TORRENT_SEARCH=True,
            ENABLE_TORZNAB=True,
            EXTRA_NEWZNABS=[(name, host, "0", "key", "1#7030", "1") for name, host in INDEXERS["newznab"]],
            EXTRA_TORZNABS=[(name, host, "0", "key", "8020", "1") for name, host in INDEXERS["torznab"]],
            NEWZNAB=True,
            PROVIDER_ORDER={},
            SEARCH_DELAY=5,
            SNATCHED_HAVETOTAL=False,
            USENET_RETENTION=None,
        ),
    )
    monkeypatch.setattr(search, "last_run_check", lambda **kwargs: {})
    monkeypatch.setattr(search.series_service, "get_issue_title", lambda *args, **kwargs: None)
    monkeypatch.setattr("comicarr.app.series.queries.get_comic_provider_override", lambda _comic_id: None)
    monkeypatch.setattr(health, "record_route_outcome", lambda route, **kwargs: routes_failed.append(route))
    monkeypatch.setattr(search.time, "sleep", lambda seconds: None)

    def get(url, **kwargs):
        host = "http://" + urlsplit(url).hostname
        calls.append(host)
        answer = answers.get(host, b"<rss version='2.0'><channel><title>x</title></channel></rss>")
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code = 200
        response._content = answer
        return response

    monkeypatch.setattr(search, "get_http_session", lambda **kwargs: types.SimpleNamespace(get=get))
    return types.SimpleNamespace(routes_failed=routes_failed, answers=answers, calls=calls)


def _search_issue():
    return search.search_init(
        "Example Series",
        "2",
        "2024",
        "2024",
        None,
        "2024-01-01",
        "2024-01-01",
        "issue-1",
        ComicID="comic-1",
        allow_packs=False,
        booktype=None,
        content_type="manga",
        _ai_expanded=True,
        evaluator=EvaluationSession(),
    )


@pytest.mark.parametrize(
    ("dead", "route"),
    (("Idx1", "nzb"), ("Torz1", "torrent")),
)
def test_a_refused_indexer_is_blocked_under_its_own_name(blocking_env, dead, route):
    host = "http://%s.test" % dead.lower()
    blocking_env.answers[host] = refused(host)

    _search_issue()

    assert [entry["site"] for entry in runtime.current().provider_blocklist] == [dead]
    assert blocking_env.routes_failed == [route]
    plan = interactive.effective_provider_plan(runtime.current().config, is_blocked=search_service.block_provider_check)
    assert [candidate.name for candidate in plan if candidate.blocked] == [dead]

    blocking_env.calls.clear()
    failures.clear()
    _search_issue()

    assert host not in blocking_env.calls
    assert len(set(blocking_env.calls)) == 3


def test_an_indexer_over_its_daily_limit_is_not_asked_again_in_the_same_search(blocking_env):
    blocking_env.answers["http://idx1.test"] = (
        b"<?xml version='1.0'?><rss><channel><error code='910' description='Limit reached'/></channel></rss>"
    )

    _search_issue()

    assert blocking_env.calls.count("http://idx1.test") == 1
    assert blocking_env.calls.count("http://idx2.test") > 1
    assert [entry["site"] for entry in runtime.current().provider_blocklist] == ["Idx1"]


def test_unreachable_getcomics_is_blocked_under_its_own_name(blocking_env, monkeypatch):
    def refuse(*args, **kwargs):
        raise refused("https://getcomics.test")

    monkeypatch.setattr(runtime.current().config, "ENABLE_PROXY", False, raising=False)
    monkeypatch.setattr(runtime.current().config, "PACK_PRIORITY", False, raising=False)
    monkeypatch.setattr(getcomics.GC, "cookie_receipt", lambda self: None)
    monkeypatch.setattr(getcomics.GC, "perform_search_queries", refuse)
    client = getcomics.GC({"comicname": "Example Series", "issue": "2", "year": "2024"}, session_path="unused")

    assert client.search(is_info={"ComicName": "Example Series", "chktpb": 0}) == "no results"
    assert search_service.block_provider_check("DDL(GetComics)") is True
    assert blocking_env.routes_failed == ["ddl"]


def test_a_queued_search_waits_while_every_indexer_is_blocked(blocking_env, monkeypatch):
    """Nobody was asked, so it is no "no match": the search and the saved history must survive the hour."""
    recorded = []
    monkeypatch.setattr("comicarr.app.search.search_history.record", lambda *args: recorded.append(args))
    plan = interactive.effective_provider_plan(runtime.current().config, is_blocked=search_service.block_provider_check)
    for candidate in plan:
        search_service.disable_provider(candidate.name, "Connection Refused.")

    def search_once():
        return search.search_init(
            "Example Series",
            "2",
            "2024",
            "2024",
            None,
            "2024-01-01",
            "2024-01-01",
            "issue-1",
            ComicID="comic-1",
            allow_packs=False,
            booktype=None,
            content_type="manga",
        )[0]

    assert search_service._search_outcome(search_once()) == (None, "every search provider is blocked for now")
    assert blocking_env.calls == []
    assert recorded == []

    runtime.current().provider_blocklist.pop()

    assert search_service._search_outcome(search_once())[0] is ItemOutcome.NO_MATCH
    assert len(set(blocking_env.calls)) == 1
    assert len(recorded) == 1
