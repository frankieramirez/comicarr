#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Truthful acquisition health and route-readiness contracts."""

import time
from types import SimpleNamespace

import pytest

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema, refresh_runtime_state
from comicarr.app.acquisition.models import DispatchState, ItemOutcome
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import metadata
from comicarr.app.downloads import getcomics
from comicarr.app.search import engine, health, progress, routes
from comicarr.app.search import service as search_service
from tests.query_count import count_statements


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready is True
    assert refresh_runtime_state(None, engine).blocked is False
    yield
    shutdown_engine()


def _config(tmp_path, **overrides):
    ddl = tmp_path / "ddl"
    ddl.mkdir()
    values = {
        "ENABLE_DDL": True,
        "ENABLE_GETCOMICS": True,
        "ENABLE_EXTERNAL_SERVER": False,
        "DDL_LOCATION": str(ddl),
        "NEWZNAB": True,
        "EXPERIMENTAL": False,
        "EXTRA_NEWZNABS": [["Indexer", "https://user:secret@indexer.test", "1", "key", "", "1"]],
        "NZB_DOWNLOADER": 0,
        "SAB_HOST": "https://user:secret@sab.test",
        "SAB_APIKEY": "top-secret-key",
        "SAB_DIRECTORY": "/downloads",
        "ENABLE_TORRENT_SEARCH": True,
        "ENABLE_TORRENTS": True,
        "ENABLE_32P": False,
        "ENABLE_PUBLIC": False,
        "ENABLE_TORZNAB": True,
        "EXTRA_TORZNABS": [["Torrent", "https://torrent.test", "1", "key", "", "1"]],
        "TORRENT_DOWNLOADER": 5,
        "QBITTORRENT_HOST": None,
        "PROVIDER_ORDER": {"0": "DDL(GetComics)", "1": "Indexer", "2": "Torrent"},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_route_readiness_is_independent_and_never_exposes_credentials(tmp_path):
    provider_stats = [
        {"provider": "DDL(GetComics)", "type": "ddl", "active": False, "lastrun": 100, "hits": 1},
        {"provider": "Indexer", "type": "nzb", "active": True, "lastrun": 200, "hits": 0},
        {"provider": "Torrent", "type": "torznab", "active": False, "lastrun": 300, "hits": 2},
    ]

    routes = health.build_route_readiness(
        _config(tmp_path),
        provider_stats=provider_stats,
        provider_blocklist=[{"site": "Indexer", "resume": int(time.time()) + 60, "reason": "token=secret outage"}],
    )

    assert routes["ddl"]["enabled"] is True
    assert routes["ddl"]["ready"] is True
    assert routes["nzb"]["enabled"] is True
    assert routes["nzb"]["active"] is True
    assert routes["nzb"]["running"] is True
    assert routes["nzb"]["blocked"] is True
    assert routes["torrent"]["enabled"] is True
    assert routes["torrent"]["ready"] is False
    # qBittorrent can be monitored now, so the blocker is the missing host
    # rather than the client being uncorrelatable.
    assert routes["torrent"]["restart_safe"] is True
    assert routes["torrent"]["reason"] == "client_not_ready"
    assert health.has_viable_route(routes) is True
    serialized = str(routes)
    assert "top-secret-key" not in serialized
    assert "user:secret" not in serialized
    assert "token=secret" not in serialized


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"EXTRA_NEWZNABS": []}, "provider_not_configured"),
        ({"EXTRA_NEWZNABS": [["Indexer", "https://indexer.test", "1", "key", "", "0"]]}, "provider_disabled"),
        ({"NZB_DOWNLOADER": 3}, "downloader_disabled"),
    ],
)
def test_nzb_route_reports_the_specific_configuration_gap(tmp_path, overrides, expected):
    routes = health.build_route_readiness(_config(tmp_path, **overrides))

    assert routes["nzb"]["enabled"] is False
    assert routes["nzb"]["reason"] == expected


def test_health_explains_configured_but_unattempted_torznab_without_secrets(tmp_path):
    routes = health.build_route_readiness(
        _config(tmp_path),
        provider_stats=[{"provider": "Torrent", "type": "torznab", "active": False, "lastrun": 0, "hits": 0}],
    )

    torrent = routes["torrent"]
    assert torrent["configured_provider_count"] == 1
    assert torrent["executable_provider_count"] == 1
    assert torrent["attempted_provider_count"] == 0
    assert torrent["providers"] == [
        {"name": "Torrent", "kind": "torznab", "blocked": False, "attempted": False, "last_attempt": None}
    ]
    assert "top-secret-key" not in str(torrent)


def test_health_tolerates_malformed_provider_and_history_timestamps(tmp_path):
    routes = health.build_route_readiness(
        _config(tmp_path),
        provider_stats=[
            {
                "provider": "DDL(GetComics)",
                "type": "ddl",
                "active": False,
                "lastrun": "not-a-timestamp",
                "hits": 0,
            }
        ],
        route_history={
            "ddl": {
                "prev_run_timestamp": "also-not-a-timestamp",
                "last_failure_timestamp": "invalid-failure-time",
                "last_error": "token=secret provider error",
            }
        },
    )

    ddl = routes["ddl"]
    assert ddl["last_attempt"] is None
    assert ddl["last_success"] is None
    assert ddl["last_failure"] is None
    assert "secret" not in str(ddl)


def test_disabled_torrent_handoff_is_not_reported_as_executable(tmp_path):
    routes = health.build_route_readiness(
        _config(tmp_path, ENABLE_TORRENTS=False),
        provider_stats=[{"provider": "Torrent", "type": "torznab", "active": False, "lastrun": 0, "hits": 0}],
    )

    assert routes["torrent"]["configured_provider_count"] == 1
    assert routes["torrent"]["executable_provider_count"] == 0


_PROWLARR_ONLY = {
    "ENABLE_TORZNAB": False,
    "ENABLE_PROWLARR": True,
    "PROWLARR_HOST": "http://prowlarr.test:9696",
    "PROWLARR_APIKEY": "key",
}


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"ENABLE_TORRENT_SEARCH": True}, False),
        # Without a torrent client nobody expects torrents.
        ({"ENABLE_TORRENTS": False}, False),
        ({"ENABLE_TORZNAB": False}, False),
        ({"EXTRA_TORZNABS": [["Torrent", "https://torrent.test", "1", "key", "", "0"]]}, False),
        (_PROWLARR_ONLY, True),
        # Asking Prowlarr for its Usenet side only is a choice.
        ({**_PROWLARR_ONLY, "PROWLARR_USENET": True}, False),
    ],
)
def test_torrent_route_says_when_its_indexers_are_never_asked(tmp_path, overrides, expected):
    routes = health.build_route_readiness(_config(tmp_path, **{"ENABLE_TORRENT_SEARCH": False, **overrides}))

    assert {route: row["search_off"] for route, row in routes.items()} == {
        "ddl": False,
        "nzb": False,
        "torrent": expected,
    }


def test_watchfolder_is_never_reported_viable(tmp_path):
    """A watch folder hands the torrent off with no client-side identity to
    poll, so a restart cannot correlate it with anything."""
    routes = health.build_route_readiness(
        _config(tmp_path, TORRENT_DOWNLOADER=0, LOCAL_WATCHDIR=str(tmp_path)),
    )

    assert routes["torrent"]["enabled"] is True
    assert routes["torrent"]["restart_safe"] is False
    assert routes["torrent"]["ready"] is False
    assert routes["torrent"]["reason"] == "unsupported_restart_correlation"


@pytest.mark.parametrize(
    ("downloader", "host_key", "path_key"),
    [
        (1, "UTORRENT_HOST", None),
        (2, "RTORRENT_HOST", "RTORRENT_DIRECTORY"),
        (3, "TRANSMISSION_HOST", "TRANSMISSION_DIRECTORY"),
        (4, "DELUGE_HOST", "DELUGE_DOWNLOAD_DIRECTORY"),
        (5, "QBITTORRENT_HOST", "QBITTORRENT_FOLDER"),
    ],
)
def test_every_client_with_a_monitor_probe_is_restart_safe(tmp_path, downloader, host_key, path_key):
    """Each of these clients yields a hash at acceptance and can be polled by
    torrent.monitor.probe, so a restart can pick the download back up."""
    overrides = {host_key: "https://client.test"}
    if path_key:
        overrides[path_key] = str(tmp_path)
    routes = health.build_route_readiness(_config(tmp_path, TORRENT_DOWNLOADER=downloader, **overrides))

    assert routes["torrent"]["enabled"] is True
    assert routes["torrent"]["restart_safe"] is True
    assert routes["torrent"]["reason"] != "unsupported_restart_correlation"


def test_restart_safe_client_still_requires_a_mapped_postprocessing_path(tmp_path):
    routes = health.build_route_readiness(
        _config(tmp_path, POST_PROCESSING=True, SAB_DIRECTORY=str(tmp_path / "missing")),
    )

    assert routes["nzb"]["restart_safe"] is True
    assert routes["nzb"]["client_ready"] is True
    assert routes["nzb"]["path_ready"] is False
    assert routes["nzb"]["ready"] is False
    assert routes["nzb"]["reason"] == "path_not_ready"


def _usenet(tmp_path, client, **values):
    names = {"sabnzbd": "SAB", "nzbget": "NZBGET"}
    config = {
        "POST_PROCESSING": True,
        "NZB_DOWNLOADER": list(names).index(client),
        "NZBGET_HOST": "https://nzbget.test",
    }
    config.update({key.replace("CLIENT_", names[client] + "_", 1): value for key, value in values.items()})
    config.setdefault(names[client] + "_DIRECTORY", None)
    return health.build_route_readiness(_config(tmp_path, **config))["nzb"]


@pytest.mark.parametrize("client", ["sabnzbd", "nzbget"])
@pytest.mark.parametrize(
    ("values", "path_ready", "reason"),
    [
        # The folder that Comicarr scans decides, whatever the client calls its own.
        ({"CHECK_FOLDER": "{here}"}, True, "ready"),
        ({"CHECK_FOLDER": "{here}", "CLIENT_DIRECTORY": "/config/Downloads/complete"}, True, "ready"),
        ({"CLIENT_DIRECTORY": "{here}"}, True, "ready"),
        # A share that is away for a while is shown, and does not stop a search.
        ({"CHECK_FOLDER": "{here}/gone"}, False, "ready"),
        # Comicarr asks the client where the file is, so it cannot tell yet.
        ({"CLIENT_CLIENT_POST_PROCESSING": True}, None, "ready"),
        # Nothing would ever import the download, and nothing would say so.
        ({}, False, "path_not_ready"),
        ({"CHECK_FOLDER": "None", "CLIENT_DIRECTORY": "/config/Downloads/complete"}, False, "path_not_ready"),
        ({"CHECK_FOLDER": "{here}", "DOWNLOAD_SCAN_INTERVAL": 0}, False, "path_not_ready"),
    ],
)
def test_a_usenet_route_is_judged_by_the_folder_comicarr_reads(tmp_path, client, values, path_ready, reason):
    values = {key: value.format(here=tmp_path) if isinstance(value, str) else value for key, value in values.items()}

    route = _usenet(tmp_path, client, **values)

    assert (route["path_ready"], route["reason"]) == (path_ready, reason)
    assert route["ready"] is (reason == "ready")


def _qbit(tmp_path, **overrides):
    tmp_path.mkdir(exist_ok=True)
    values = {
        "POST_PROCESSING": True,
        "QBITTORRENT_HOST": "https://qbit.test",
        "QBITTORRENT_FOLDER": "/client-side/downloads/comics",
    }
    values.update(overrides)
    return health.build_route_readiness(_config(tmp_path, **values))["torrent"]


def test_a_client_side_save_path_missing_here_is_unknown_not_a_block(tmp_path):
    """qBittorrent's save path is a path on the client, often absent in Comicarr's container."""
    route = _qbit(tmp_path)

    assert route["path_ready"] is None
    assert route["ready"] is True
    assert route["reason"] == "ready"


def test_torrent_pickup_follows_the_folder_monitor_when_it_is_on(tmp_path):
    watched = tmp_path / "watched"
    watched.mkdir()

    assert _qbit(tmp_path / "a", CHECK_FOLDER=str(watched))["path_ready"] is True

    missing = _qbit(tmp_path / "b", CHECK_FOLDER=str(tmp_path / "gone"))
    assert missing["path_ready"] is False
    assert missing["ready"] is False
    assert missing["reason"] == "path_not_ready"


def test_a_save_path_comicarr_can_see_counts_as_ready(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()

    assert _qbit(tmp_path / "a", QBITTORRENT_FOLDER=str(shared))["path_ready"] is True


def test_maintenance_blocks_handoff_without_hiding_route_configuration(tmp_path):
    routes = health.build_route_readiness(
        _config(tmp_path),
        maintenance={"blocked": True, "reason": "persistent_maintenance"},
    )

    assert all(route["enabled"] for route in routes.values())
    assert all(route["ready"] is False for route in routes.values())
    assert all(route["reason"] == "persistent_maintenance" for route in routes.values())
    assert health.has_viable_route(routes) is False
    assert health.blocking_route_reason(routes) == "persistent_maintenance"


def test_blocking_route_reason_names_the_smallest_remaining_gap(tmp_path):
    routes = health.build_route_readiness(
        _config(tmp_path, ENABLE_DDL=False, ENABLE_GETCOMICS=False, POST_PROCESSING=True, SAB_DIRECTORY=None)
    )

    assert health.has_viable_route(routes) is False
    assert routes["ddl"]["reason"] == "disabled"
    # DDL sorts first but is merely off; the NZB route is one directory away.
    assert health.blocking_route_reason(routes) == "path_not_ready"


def test_blocking_route_reason_prefers_actionable_nzb_setup_over_disabled_routes(tmp_path):
    routes = health.build_route_readiness(
        _config(
            tmp_path,
            ENABLE_DDL=False,
            ENABLE_GETCOMICS=False,
            NEWZNAB=False,
            EXTRA_NEWZNABS=[],
            ENABLE_TORRENT_SEARCH=False,
            ENABLE_TORRENTS=False,
        )
    )

    assert routes["nzb"]["reason"] == "provider_not_configured"
    assert health.blocking_route_reason(routes) == "provider_not_configured"


def test_disabled_nzb_provider_still_counts_as_configured(tmp_path):
    routes = health.build_route_readiness(
        _config(
            tmp_path,
            EXTRA_NEWZNABS=[["Indexer", "https://indexer.test", "1", "key", "5030", "0"]],
        )
    )

    assert routes["nzb"]["reason"] == "provider_disabled"
    assert routes["nzb"]["configured_provider_count"] == 1
    assert routes["nzb"]["executable_provider_count"] == 0


def test_blocking_route_reason_falls_back_when_routes_report_nothing():
    assert health.blocking_route_reason({}) == health.NO_VIABLE_ROUTE
    assert health.blocking_route_reason({"ddl": {"ready": False}}) == health.NO_VIABLE_ROUTE


def test_dispatch_success_and_acquisition_completion_are_separate_projections():
    ledger = RunLedger(get_engine())
    ledger.create_run("scheduled-search", command_kind="search", trigger="scheduler")
    ledger.accept_item("scheduled-search", "issue", "issue-1")
    ledger.record_dispatch("scheduled-search", DispatchState.ACCEPTED)

    running = health.get_acquisition_health(engine=get_engine())

    assert running["search"]["dispatch"]["state"] == "accepted"
    assert running["search"]["completion"]["state"] == "running"
    assert running["search"]["accepted"] == 1
    assert running["search"]["processed"] == 0
    assert running["search"]["oldest_backlog"] is not None

    ledger.record_outcome("scheduled-search", "issue", "issue-1", ItemOutcome.NO_MATCH)
    completed = health.get_acquisition_health(engine=get_engine())

    assert completed["search"]["completion"]["state"] == "completed"
    assert completed["search"]["processed"] == 1
    assert completed["search"]["no_match"] == 1
    assert completed["search"]["oldest_backlog"] is None


def test_worker_heartbeat_is_restart_durable_and_sanitized():
    health.record_worker_heartbeat(
        "search",
        state="failed",
        error="https://user:secret@example.test token=secret",
        timestamp=1000.0,
        engine=get_engine(),
    )

    workers = health.get_worker_health(engine=get_engine(), now=1010.0, stale_after=60)

    assert workers["search"]["state"] == "failed"
    assert workers["search"]["last_heartbeat"] == 1000.0
    assert workers["search"]["alive"] is True
    assert workers["search"]["live"] is True
    assert workers["search"]["healthy"] is False
    assert "secret" not in workers["search"]["last_error"]

    health.record_worker_heartbeat("search", state="blocked", timestamp=1020.0, engine=get_engine())
    blocked = health.get_worker_health(engine=get_engine(), now=1030.0, stale_after=60)
    assert blocked["search"]["state"] == "blocked"
    assert blocked["search"]["alive"] is True
    assert blocked["search"]["live"] is True

    stale = health.get_worker_health(engine=get_engine(), now=1100.0, stale_after=60)
    assert stale["search"]["alive"] is False


def test_route_outcome_round_trips_sanitized_failure_history(tmp_path):
    health.record_route_outcome(
        "nzb",
        success=False,
        error="https://user:secret@example.test?apikey=top-secret failed",
        timestamp=500.0,
        blocked_until=time.time() + 60,
        engine=get_engine(),
    )

    result = health.get_search_health(_config(tmp_path), engine=get_engine())

    assert result["routes"]["nzb"]["last_attempt"] == 500.0
    assert result["routes"]["nzb"]["last_failure"] == 500.0
    assert result["routes"]["nzb"]["blocked"] is True
    assert result["routes"]["nzb"]["reason"] == "providers_temporarily_blocked"
    assert "secret" not in result["routes"]["nzb"]["last_error"]


def _second_indexer(config):
    config.EXTRA_NEWZNABS.append(["Second", "https://second.test", "1", "key", "", "1"])
    return config


def _nzb_after(config, *sites):
    """The Usenet route once a search has blocked ``sites``, as ``disable_provider`` saves it."""
    resume = time.time() + 60
    return health.build_route_readiness(
        config,
        provider_blocklist=[{"site": site, "resume": resume} for site in sites],
        route_history={"nzb": {"next_run_timestamp": resume, "last_error": "Connection Refused."}},
    )["nzb"]


def test_one_dead_indexer_does_not_close_the_route_of_the_others(tmp_path):
    config = _second_indexer(_config(tmp_path))

    one = _nzb_after(config, "Indexer (newznab)")
    both = _nzb_after(config, "Indexer (newznab)", "Second (newznab)")

    assert (one["ready"], one["reason"]) == (True, "ready")
    assert [item["blocked"] for item in one["providers"]] == [True, False]
    assert (both["ready"], both["reason"]) == (False, "providers_temporarily_blocked")


@pytest.mark.parametrize("site", ("Torrents (torznab)", "DDL"))
def test_a_dead_torrent_indexer_or_getcomics_does_not_close_usenet(tmp_path, site):
    """Both are booked on the Usenet route, because their label names no other one."""
    route = _nzb_after(_config(tmp_path), site)

    assert (route["ready"], route["blocked"]) == (True, False)


REFUSED = "GetComics refused the search (HTTP 403)."


def _ask_getcomics(monkeypatch, config, failure):
    """One search of GetComics by the real engine, and the direct download route after it."""
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "provider_blocklist", [])
    monkeypatch.setattr(getcomics.GC, "__init__", lambda self, **kwargs: setattr(self, "failure", failure))
    monkeypatch.setattr(getcomics.GC, "search", lambda self, **kwargs: "no results")
    told = []
    with progress.report_progress(on_provider_failure=lambda *failed: told.append(failed)):
        found = engine.NZB_SEARCH(
            *("Saga", "7", "2024", "2024", None, "2024-01-01", "2024-01-01"),
            *({"DDL(GetComics)": {"type": "ddl", "id": 1, "lastrun": 0, "active": True, "hits": 0}}, 1),
            *("no", "issue-1", "0"),
            cmloopit=1,
            RSS="no",
        )
    return found, told, _direct_downloads(config)


def _direct_downloads(config):
    return health.get_search_health(config, engine=get_engine())["routes"]["ddl"]


def test_a_refusal_of_getcomics_is_told_and_closes_nothing(tmp_path, monkeypatch):
    config = _config(tmp_path, USENET_RETENTION=None)

    found, told, route = _ask_getcomics(monkeypatch, config, ("request_error", REFUSED))

    assert found["provider_failed"] is True
    assert told == [("DDL(GetComics)", "request_error", REFUSED)]
    assert (route["ready"], route["reason"], route["last_error"]) == (True, "ready", REFUSED)

    found, told, route = _ask_getcomics(monkeypatch, config, None)

    assert "provider_failed" not in found
    assert told == []
    assert (route["ready"], route["last_error"]) == (True, None)


def test_a_refusal_is_not_shown_once_getcomics_is_switched_off(tmp_path, monkeypatch):
    config = _config(tmp_path, USENET_RETENTION=None)
    _ask_getcomics(monkeypatch, config, ("request_error", REFUSED))

    config.ENABLE_GETCOMICS = False

    assert _direct_downloads(config)["last_error"] is None


def test_the_only_indexer_still_closes_its_route(tmp_path):
    assert _nzb_after(_config(tmp_path), "Indexer (newznab)")["reason"] == "providers_temporarily_blocked"


def test_after_a_restart_a_saved_block_only_closes_a_route_with_one_indexer(tmp_path):
    config = _config(tmp_path)

    alone = _nzb_after(config)
    shared = _nzb_after(_second_indexer(config))

    assert (alone["ready"], alone["reason"]) == (False, "providers_temporarily_blocked")
    assert (shared["ready"], shared["blocked"]) == (True, False)


def test_route_precheck_skips_summaries_and_rechecks_maintenance(tmp_path, monkeypatch):
    ctx = SimpleNamespace(config=_config(tmp_path), provider_blocklist=[])
    engine = get_engine()
    RunLedger(engine).create_run("recent", command_kind="search", trigger="scheduler")
    health.record_worker_heartbeat("search", state="idle", engine=engine)
    health.record_route_outcome("nzb", success=False, blocked_until=time.time() + 60, engine=engine)

    full = routes.route_health(ctx)
    assert full["success"] is True
    assert full["health"]["acquisition"]["search"]["run_id"] == "recent"
    assert full["health"]["workers"]["search"]["state"] == "idle"
    assert full["routes"]["nzb"]["blocked"] is True
    with count_statements(engine) as reads:
        check = routes.route_health(ctx, routes_only=True)
    assert check["success"] is True
    assert check["routes"] == full["routes"]
    assert reads.count <= 5

    monkeypatch.setattr(runtime.current(), "acquisition_workers_blocked", True)
    monkeypatch.setattr(runtime.current(), "acquisition_block_reason", "persistent_maintenance")
    with count_statements(engine) as reads:
        blocked = search_service.search_issue(ctx, "1001")
    assert blocked["status"] == "blocked"
    assert blocked["error"] == "persistent_maintenance"
    assert reads.count <= 5


def test_provider_service_preserves_list_shape_and_exposes_full_health_separately(monkeypatch):
    contract = {"providers": [{"provider": "Indexer", "active": False}], "routes": {}}
    monkeypatch.setattr(health, "get_search_health", lambda *args, **kwargs: contract)
    ctx = SimpleNamespace(config=SimpleNamespace(), provider_blocklist=[])

    assert search_service.get_provider_stats(ctx) == contract["providers"]
    assert search_service.get_health(ctx) == contract
