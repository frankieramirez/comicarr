#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Activity > Health: job result summaries and connection checks."""

import datetime
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
import requests
from sqlalchemy import insert

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import (
    acquisition_run_items,
    acquisition_runs,
    activity_events,
    comics,
    importresults,
    metadata,
    weekly,
)
from comicarr.app.system import connections, job_results
from comicarr.app.system import router as system_router
from tests.query_count import count_statements

T0 = datetime.datetime(2026, 11, 12, 6, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture
def health_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()


def _at(minutes):
    return (T0 + datetime.timedelta(minutes=minutes)).isoformat()


def _run(engine, run_id, kind, trigger, minutes, accepted, succeeded, failed=0, waiting=0):
    states = ["succeeded"] * succeeded + ["failed"] * failed + ["accepted"] * waiting
    states += ["no_match"] * (accepted - len(states))
    with engine.begin() as conn:
        conn.execute(
            insert(acquisition_run_items),
            [
                {
                    "run_id": run_id,
                    "command_kind": kind,
                    "entity_type": "issue",
                    "entity_id": "%s-%s" % (run_id, position),
                    "state": state,
                    "created_at": _at(minutes),
                    "updated_at": _at(minutes),
                    "completed_at": None if state == "accepted" else _at(minutes),
                }
                for position, state in enumerate(states)
            ],
        )
        conn.execute(
            insert(acquisition_runs).values(
                run_id=run_id,
                command_kind=kind,
                trigger=trigger,
                dispatch_state="accepted",
                completion_state="succeeded",
                accepted_count=accepted,
                terminal_count=accepted,
                succeeded_count=succeeded,
                failed_count=failed,
                created_at=_at(minutes),
                updated_at=_at(minutes),
            )
        )


def _event(engine, activity, status, minutes):
    with engine.begin() as conn:
        conn.execute(
            insert(activity_events).values(
                created_at=_at(minutes),
                activity=activity,
                status=status,
                subject_type="issue",
                subject_id="iss-%s" % minutes,
                subject_label="Saga #1",
            )
        )


def test_search_counts_only_runs_since_its_last_attempt(health_db):
    _run(health_db, "old", "search", "wanted_scan", -60, 9, 9)
    _run(health_db, "a", "search", "wanted_scan", 1, 1, 1)
    _run(health_db, "b", "search", "wanted_scan", 2, 1, 0)
    _run(health_db, "manual", "search", "manual_wanted_scan", 3, 5, 5)

    assert job_results.summarize("search", T0.timestamp()) == "1 grabbed of 2 searched"


def test_partly_failed_runs_are_marked_partial(health_db):
    """A run that grabbed or imported some but failed others is not a plain success (#1506)."""
    _run(health_db, "a", "search", "wanted_scan", 1, 3, 1, failed=2)
    _event(health_db, "grab", "failed", 2)
    _event(health_db, "import", "failed", 3)

    search = job_results.summarize("search", T0.timestamp())
    assert search == "1 grabbed of 3 searched, 2 failed"
    assert search.partial is True
    rss = job_results.summarize("rss", T0.timestamp())
    assert rss == "1 grab failed"
    assert rss.partial is True
    assert job_results.summarize("monitor", T0.timestamp()).partial is True


def test_clean_runs_are_not_partial(health_db):
    _run(health_db, "a", "search", "wanted_scan", 1, 1, 1)
    assert getattr(job_results.summarize("search", T0.timestamp()), "partial", False) is False


def test_search_counts_issues_still_waiting_from_an_earlier_scan(health_db):
    """A scan that adds nothing because everything still waits did not find "nothing wanted"."""
    _run(health_db, "earlier", "search", "wanted_scan", -60, 5, 1, failed=1, waiting=3)
    assert job_results.summarize("search", T0.timestamp()) == "3 searched, nothing grabbed yet"

    _run(health_db, "new", "search", "wanted_scan", 1, 2, 1, waiting=1)
    assert job_results.summarize("search", T0.timestamp()) == "1 grabbed of 5 searched"


def test_search_says_when_everything_waits_in_searches_someone_asked_for(health_db):
    _run(health_db, "manual", "search", "manual_wanted_scan", -5, 2, 0, waiting=2)
    assert job_results.summarize("search", T0.timestamp()) == "2 searches already waiting"


def test_search_with_nothing_wanted_says_so(health_db):
    assert job_results.summarize("search", T0.timestamp()) == "Nothing wanted to search"


def test_rss_and_monitor_read_the_activity_log(health_db):
    assert job_results.summarize("rss", T0.timestamp()) == "No new matches"
    assert job_results.summarize("monitor", T0.timestamp()) == "Nothing to import"

    _event(health_db, "grab", "succeeded", 5)
    _event(health_db, "import", "succeeded", 6)
    _event(health_db, "import", "succeeded", 7)
    _event(health_db, "import", "failed", 8)
    _event(health_db, "import", "succeeded", -30)

    assert job_results.summarize("rss", T0.timestamp()) == "1 grab"
    assert job_results.summarize("monitor", T0.timestamp()) == "2 imported, 1 failed"


def test_job_event_totals_use_one_read_per_window(health_db):
    _event(health_db, "grab", "failed", -1)
    _event(health_db, "grab", "succeeded", 0)
    _event(health_db, "grab", "failed", 1)
    _event(health_db, "import", "failed", 1)
    _event(health_db, "import", "succeeded", 2)

    with count_statements(health_db) as sql:
        rss = job_results.summarize("rss", T0.timestamp())
        monitor = job_results.summarize("monitor", T0.timestamp() + 120)

    assert rss == "1 grab, 1 failed"
    assert rss.partial is True
    assert monitor == "1 imported"
    assert sql.count == 2


def test_library_refresh_counts_series(health_db):
    assert job_results.summarize("dbupdater", T0.timestamp()) is None
    _run(health_db, "r", "refresh", "scheduled", 1, 202, 202)
    assert job_results.summarize("dbupdater", T0.timestamp()) == "202 series up to date"


def test_weekly_counts_issues_for_followed_series(health_db, monkeypatch):
    monkeypatch.setattr(job_results.common_dates, "current_week", lambda: ("46", "2026"))
    with health_db.begin() as conn:
        conn.execute(insert(comics).values(ComicID="101", ComicName="Saga"))
        conn.execute(
            insert(weekly),
            [
                {"COMIC": "Saga", "ISSUE": "75", "ComicID": "101", "IssueID": "1", "weeknumber": "46", "year": "2026"},
                {"COMIC": "Other", "ISSUE": "1", "ComicID": "999", "IssueID": "2", "weeknumber": "46", "year": "2026"},
            ],
        )
    assert job_results.summarize("weekly", T0.timestamp()) == "1 new issue for your series"


def test_import_inbox_counts_files_waiting(health_db):
    with health_db.begin() as conn:
        conn.execute(
            insert(importresults),
            [
                {"impID": "1", "Status": "Not Imported", "IgnoreFile": 0},
                {"impID": "2", "Status": "Not Imported", "IgnoreFile": 1},
                {"impID": "3", "Status": "Imported", "IgnoreFile": 0},
            ],
        )
    assert job_results.summarize("importinbox", T0.timestamp()) == "1 file waiting for a pick"


def test_unknown_jobs_and_unrun_jobs_have_no_summary(health_db):
    assert job_results.summarize("ledger_retention", T0.timestamp()) is None
    assert job_results.summarize("search", None) is None


# ── connections ─────────────────────────────────────────────────────────────


class FakeResponse:
    history = ()

    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _sab_config(**overrides):
    values = {
        "NZB_DOWNLOADER": 0,
        "SAB_HOST": "http://sab:8080/",
        "SAB_APIKEY": "secret-key",
        "SAB_VERIFY": False,
        "ENABLE_TORRENTS": False,
        "ENABLE_DDL": False,
        "NEWZNAB": False,
        "ENABLE_TORZNAB": False,
        "ENABLE_PROWLARR": False,
        "MANGADEX_ENABLED": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture(autouse=True)
def _forget_connections():
    connections.reset()
    connections._INDEXER_ANSWERS.clear()
    yield
    connections.reset()
    connections._INDEXER_ANSWERS.clear()


def test_sabnzbd_check_reports_version_queue_and_latency(monkeypatch):
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append((url, params))
        if params["mode"] == "version":
            return FakeResponse(payload={"version": "4.3.2"})
        return FakeResponse(payload={"queue": {"noofslots": 3}})

    monkeypatch.setattr(connections.requests, "get", fake_get)
    result = connections.test_connection("sabnzbd", _sab_config())

    assert result["ok"] is True
    assert result["result"] == "Reachable"
    assert result["version"] == "4.3.2"
    assert result["active"] == 3
    assert result["latency_ms"] is not None
    assert calls[0][0] == "http://sab:8080/api"
    assert connections.snapshot(_sab_config())[0]["checked_at"] == result["checked_at"]


def test_sabnzbd_rejected_key_is_a_failure(monkeypatch):
    def fake_get(url, params=None, **kwargs):
        if params["mode"] == "version":
            return FakeResponse(payload={"version": "4.3.2"})
        return FakeResponse(payload={"status": False, "error": "API Key Incorrect"})

    monkeypatch.setattr(connections.requests, "get", fake_get)
    result = connections.test_connection("sabnzbd", _sab_config())
    assert result["ok"] is False
    assert result["result"] == "SABnzbd rejected the API key"


def test_unreachable_client_reads_plainly(monkeypatch):
    def fake_get(*args, **kwargs):
        raise requests.exceptions.ConnectionError("refused http://sab:8080/api?apikey=secret-key")

    monkeypatch.setattr(connections.requests, "get", fake_get)
    result = connections.test_connection("sabnzbd", _sab_config())
    assert result["ok"] is False
    assert result["result"] == "Couldn't reach SABnzbd"
    assert "secret-key" not in str(result)


def test_indexers_report_a_median_and_failures(monkeypatch):
    config = _sab_config(
        NEWZNAB=True,
        EXTRA_NEWZNABS=[
            ("geek", "https://geek.example", "1", "k1", "1#7030", "1", 1),
            ("slug", "https://slug.example/api", "1", "k2", "1#7030", "1", 2),
            ("dead", "https://dead.example", "1", "k3", "1#7030", "1", 3),
        ],
    )
    seen = []

    def fake_get(url, params=None, **kwargs):
        seen.append(url)
        if "dead" in url:
            return FakeResponse(status_code=503)
        return FakeResponse(text="<caps></caps>")

    monkeypatch.setattr(connections.requests, "get", fake_get)
    result = connections.test_connection("indexers", config)

    assert sorted(seen) == ["https://dead.example/api", "https://geek.example/api", "https://slug.example/api"]
    assert result["ok"] is False
    assert result["result"].startswith("1 of 3 not responding")
    assert result["latency_label"] == "median"
    assert result["count"] == 3
    assert result["responding"] == 2


def test_check_indexer_asks_for_caps_and_hides_the_key(monkeypatch):
    seen = []

    def fake_get(url, params=None, **kwargs):
        seen.append((url, params["t"]))
        if "bad" in url:
            raise requests.exceptions.ConnectionError("refused %s?apikey=sekrit" % url)
        return FakeResponse(text="<caps></caps>")

    monkeypatch.setattr(connections.requests, "get", fake_get)
    assert connections.check_indexer("newznab", "https://good.example", "sekrit")["success"] is True
    failed = connections.check_indexer("torznab", "https://bad.example/1/api", "sekrit", name="Bad")
    assert seen == [("https://good.example/api", "caps"), ("https://bad.example/1/api", "caps")]
    assert failed["success"] is False
    assert "sekrit" not in str(failed)


def test_an_indexer_that_moved_to_https_works_as_it_does_in_a_search(monkeypatch):
    """A real answer that sends on. The page behind it may also be the sign-in page of a proxy."""
    asked = []

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            moved = self.path.startswith("/api")
            self.send_response(301 if moved else 200)
            if moved:
                self.send_header("Location", "/new")
            self.end_headers()
            self.wfile.write(b"" if moved else page.encode())

        def log_message(self, *_args):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    server = HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    works = {}
    try:
        for page in ("<caps></caps>", "<html>Sign in</html>", "<error code='100'/>"):
            answer = connections.check_indexer("newznab", "http://127.0.0.1:%d" % server.server_port, "sekrit")
            works[page] = answer["success"]
    finally:
        server.shutdown()
        server.server_close()
    assert list(works.values()) == [True, False, False]
    # The key goes on only when the indexer puts it into the new address, as in a search.
    assert asked == ["/api?t=caps&apikey=sekrit", "/new"] * 3


def test_snapshot_lists_unchecked_connections_without_answers():
    rows = connections.snapshot(_sab_config(ENABLE_DDL=True, DDL_LOCATION="/nope"))
    assert [row["key"] for row in rows] == ["sabnzbd", "ddl"]
    assert all(row["checked_at"] is None and row["ok"] is None for row in rows)


def test_folder_route_checks_the_folder(tmp_path):
    result = connections.test_connection("ddl", _sab_config(ENABLE_DDL=True, DDL_LOCATION=str(tmp_path)))
    assert result["ok"] is True
    assert result["result"] == "Ready"
    assert result["latency_ms"] is None


def test_router_404s_an_unconfigured_connection(monkeypatch):
    import asyncio

    monkeypatch.setattr(runtime.current(), "config", _sab_config(SAB_HOST=None, NZB_DOWNLOADER=3))
    response = asyncio.run(system_router.test_connection("sabnzbd"))
    assert response.status_code == 404


def test_summary_counts_reachable_connections():
    assert connections.summarize([]) == "Nothing to check"
    assert connections.summarize([{"ok": True}, {"ok": True}, {"ok": None}]) == "2 of 2 reachable"
    assert connections.summarize([{"ok": True}, {"ok": False}]) == "1 of 2 not responding"


def test_scheduled_connection_check_runs_and_leaves_a_summary(monkeypatch):
    """The hourly job used to crash after checking, so Health always showed it failing."""

    def fake_get(url, params=None, **kwargs):
        if params["mode"] == "version":
            return FakeResponse(payload={"version": "4.3.2"})
        return FakeResponse(payload={"queue": {"noofslots": 0}})

    monkeypatch.setattr(connections.requests, "get", fake_get)
    monkeypatch.setattr(runtime.current(), "config", _sab_config())

    rows = connections.run()

    assert [row["ok"] for row in rows] == [True]
    assert job_results.summarize(connections.JOB_ID, T0.timestamp()) == "1 of 1 reachable"


def _indexer_config(*hosts, **overrides):
    entries = [("i%d" % n, host, "1", "k%d" % n, "1#7030", "1", n) for n, host in enumerate(hosts, 1)]
    return _sab_config(
        **{"SAB_HOST": None, "NZB_DOWNLOADER": 3, "NEWZNAB": True, "EXTRA_NEWZNABS": entries, **overrides}
    )


def test_indexers_on_different_hosts_are_asked_at_the_same_time(monkeypatch):
    """Each answer waits for the other two requests, so asking in turn would never finish."""
    together = threading.Barrier(3, timeout=10)

    def fake_get(url, **kwargs):
        together.wait()
        return FakeResponse(status_code=503 if "b.example" in url or "c.example" in url else 200, text="<caps/>")

    monkeypatch.setattr(connections.requests, "get", fake_get)
    config = _indexer_config("https://a.example", "https://b.example", "https://c.example")
    result = connections.test_connection("indexers", config)

    assert result["result"] == "2 of 3 not responding: i2 answered with HTTP 503"
    assert result["responding"] == 1


def test_the_first_failure_shown_follows_the_indexer_order(monkeypatch):
    second_failed = threading.Event()

    def fake_get(url, **kwargs):
        if "a.example" in url:
            assert second_failed.wait(10)
            raise requests.exceptions.Timeout()
        second_failed.set()
        return FakeResponse(status_code=503)

    monkeypatch.setattr(connections.requests, "get", fake_get)
    config = _indexer_config("https://a.example", "https://b.example", "https://c.example")
    result = connections.test_connection("indexers", config)
    assert result["result"] == "None responding"
    config = _indexer_config("https://a.example", "https://b.example")
    config.EXTRA_NEWZNABS.append(("ok", "https://a.example/ok", "1", "k", "1#7030", "1", 9))
    second_failed.clear()
    monkeypatch.setattr(
        connections.requests,
        "get",
        lambda url, **kwargs: FakeResponse(text="<caps/>") if "/ok" in url else fake_get(url, **kwargs),
    )
    result = connections.test_connection("indexers", config)
    assert result["result"] == "2 of 3 not responding: i1 didn't answer within 10s"


def test_indexers_behind_one_prowlarr_are_asked_one_after_another(monkeypatch):
    open_now, most_open, seen = [], [], []

    def fake_get(url, **kwargs):
        open_now.append(url)
        most_open.append(len(open_now))
        seen.append(url)
        time.sleep(0.01)
        open_now.remove(url)
        return FakeResponse(text="<caps/>")

    def native(host, api_key, **kwargs):
        fake_get(host)
        return {"success": True}

    monkeypatch.setattr(connections.requests, "get", fake_get)
    monkeypatch.setattr("comicarr.app.search.prowlarr.check_connection", native)
    hosts = ["http://prowlarr:9696/%d/api" % n for n in range(1, 7)]
    config = _indexer_config(
        *hosts, ENABLE_PROWLARR=True, PROWLARR_HOST="http://prowlarr:9696", PROWLARR_APIKEY="key", PROWLARR_VERIFY=True
    )
    result = connections.test_connection("indexers", config)

    assert result["result"] == "All responding"
    assert seen == [*hosts, "http://prowlarr:9696"]
    assert max(most_open) == 1


def test_all_connections_are_checked_at_the_same_time_in_display_order(monkeypatch):
    together = threading.Barrier(2, timeout=10)

    def fake_get(url, params=None, **kwargs):
        if "a.example" in url or (params or {}).get("mode") == "version":
            together.wait()
        return FakeResponse(payload={"version": "4", "queue": {"noofslots": 0}}, text="<caps/>")

    monkeypatch.setattr(connections.requests, "get", fake_get)
    config = _indexer_config("https://a.example", SAB_HOST="http://sab:8080", NZB_DOWNLOADER=0)
    rows = connections.test_all(config)

    assert [(row["key"], row["ok"]) for row in rows] == [("sabnzbd", True), ("indexers", True)]


def test_a_check_after_a_save_asks_only_what_changed(monkeypatch):
    seen = []

    def fake_get(url, **kwargs):
        seen.append(url)
        if "silent" in url:
            raise requests.exceptions.Timeout()
        return FakeResponse(status_code=429 if "limit" in url else 200, text="<caps/>")

    clock = [1000.0]
    monkeypatch.setattr(connections, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(connections.requests, "get", fake_get)
    config = _indexer_config("https://a.example", "https://limit.example", "https://silent.example")
    monkeypatch.setattr(runtime.current(), "config", config)
    first = connections.run()[0]
    assert len(seen) == 3

    # Only the one that gave no answer is asked again, and the result reads the same.
    seen.clear()
    assert connections.run()[0]["result"] == first["result"] == "2 of 3 not responding: i2 answered with HTTP 429"
    assert seen == ["https://silent.example/api"]

    # A new key is a new question.
    seen.clear()
    config.EXTRA_NEWZNABS[0] = ("i1", "https://a.example", "1", "new", "1#7030", "1", 1)
    connections.run()
    assert sorted(seen) == ["https://a.example/api", "https://silent.example/api"]

    # The Test button and the hourly job ask everything.
    for check in (lambda: connections.test_connection("indexers"), connections.test_all):
        seen.clear()
        check()
        assert len(seen) == 3
    seen.clear()
    clock[0] += connections.CHECK_INTERVAL_MINUTES * 60
    connections.run()
    assert len(seen) == 3


def test_a_changed_prowlarr_address_is_asked_at_once(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "comicarr.app.search.prowlarr.check_connection",
        lambda host, api_key, **kwargs: seen.append(host) or {"success": True},
    )
    config = _sab_config(
        SAB_HOST=None, NZB_DOWNLOADER=3, ENABLE_PROWLARR=True, PROWLARR_HOST="http://old:9696", PROWLARR_APIKEY="key"
    )
    monkeypatch.setattr(runtime.current(), "config", config)
    connections.run()
    config.PROWLARR_HOST = "http://new:9696"
    connections.run()
    assert seen == ["http://old:9696", "http://new:9696"]


def test_saves_that_follow_each_other_share_one_check(monkeypatch):
    """A Prowlarr sync saves every indexer on its own; each save used to start a check."""
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.interval import IntervalTrigger

    from comicarr.app.system import service as system_service

    runs = []
    checked = threading.Event()
    monkeypatch.setattr(connections, "SAVES_PAUSE_SECONDS", 0.4, raising=False)
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        lambda: (runs.append(1), checked.set()), IntervalTrigger(minutes=60), id=connections.JOB_ID, max_instances=1
    )
    scheduler.start()
    try:
        for _ in range(20):
            system_service.recheck_connections(SimpleNamespace(scheduler=scheduler))
            time.sleep(0.02)
        assert checked.wait(10)
        time.sleep(0.6)
        assert runs == [1]
    finally:
        scheduler.shutdown()


def _comicvine_config():
    return SimpleNamespace(COMICVINE_API="example", CV_USER_AGENT=None)


def _comicvine_answers(monkeypatch, status):
    asked = []

    def get(url, **_kwargs):
        asked.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {"status_code": status})

    monkeypatch.setattr(connections.requests, "get", get)
    return asked


def test_the_comicvine_check_takes_its_turn_with_the_other_comicvine_requests(monkeypatch):
    asked = _comicvine_answers(monkeypatch, 1)
    before = []
    limiter = SimpleNamespace(acquire=lambda timeout: before.append((list(asked), timeout)))
    monkeypatch.setattr(runtime.current(), "cv_rate_limiter", limiter)

    probe = connections._probe_comicvine(_comicvine_config())

    assert (probe.ok, probe.result) == (True, "Reachable")
    assert before == [([], connections._TIMEOUT)]


def test_the_comicvine_check_does_not_ask_when_its_turn_does_not_come(monkeypatch):
    asked = _comicvine_answers(monkeypatch, 1)

    def busy(timeout):
        raise TimeoutError

    monkeypatch.setattr(runtime.current(), "cv_rate_limiter", SimpleNamespace(acquire=busy))

    probe = connections._probe_comicvine(_comicvine_config())

    assert probe.ok is None
    assert probe.result.startswith("Not checked")
    assert asked == []


@pytest.mark.parametrize(
    "status, result", [(107, "Rate limited by ComicVine"), (100, "ComicVine rejected the API key")]
)
def test_the_comicvine_check_tells_the_limit_from_a_wrong_key(monkeypatch, status, result):
    _comicvine_answers(monkeypatch, status)
    monkeypatch.setattr(runtime.current(), "cv_rate_limiter", None)

    probe = connections._probe_comicvine(_comicvine_config())

    assert (probe.ok, probe.result) == (False, result)
