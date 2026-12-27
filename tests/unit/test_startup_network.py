#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""No outside service may hold up the web server at start-up."""

import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from comicarr.app.core import lifecycle, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import metadata
from comicarr.app.core.workers import BackgroundWorkerRegistry
from comicarr.app.downloads import sabnzbd
from comicarr.app.metadata import cv
from comicarr.app.system import versioncheck
from tests.fakes import pipeline
from tests.fakes import sabnzbd as sab_fake
from tests.fakes.sabnzbd import FakeSabnzbd

SAVED = {"publishers": [{"Saved": []}]}
REMOTE = {"publishers": [{"Remote": []}, {"Other": []}]}


@pytest.fixture
def ctx(monkeypatch, tmp_path):
    ctx = runtime.current()
    config = types.SimpleNamespace(
        CACHE_DIR=str(tmp_path),
        SAB_HOST="http://sab.invalid",
        SAB_APIKEY="k",
        SAB_VERIFY=True,
        SAB_VERSION=None,
        CHECK_GITHUB=True,
        GIT_TOKEN=None,
        GIT_PATH=None,
        GIT_BRANCH="main",
        GIT_USER=None,
    )
    for field, value in {
        "config": config,
        "publisher_imprints": None,
        "imprint_refresh": None,
        "use_sabnzbd": True,
        "background_workers": BackgroundWorkerRegistry(),
        "prog_dir": str(tmp_path),
        "install_type": "git",
        "current_version": None,
        "current_version_name": None,
        "current_release_name": None,
        "current_branch": None,
        "user_agent": None,
    }.items():
        monkeypatch.setattr(ctx, field, value)
    return ctx


class Network:
    """Counts requests and answers them from ``reply``."""

    def __init__(self, monkeypatch, reply):
        self.calls = []
        self.reply = reply
        for module in (lifecycle, sabnzbd, versioncheck):
            monkeypatch.setattr(module.requests, "get", self.get)

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs.get("timeout")))
        body = self.reply(url)
        return types.SimpleNamespace(status_code=200, json=lambda: body, text="")


def _save_imprints(tmp_path, body=SAVED, age_hours=0):
    path = tmp_path / "imprints.json"
    path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return path


def _age(monkeypatch, hours):
    real = lifecycle.time.time
    monkeypatch.setattr(lifecycle.time, "time", lambda: real() + hours * 3600)


def test_remote_checks_do_not_block_and_do_not_hold_up_a_stop(ctx, monkeypatch):
    release = threading.Event()
    asked = {"imprints": threading.Event(), "sab": threading.Event()}

    def hang(url):
        asked["sab" if "sab.invalid" in url else "imprints"].set()
        release.wait(30)
        return REMOTE if "imprints" in url else {"version": "4.5.0"}

    Network(monkeypatch, hang)
    before = set(threading.enumerate())
    lifecycle.start_remote_checks()
    try:
        assert asked["imprints"].wait(10) and asked["sab"].wait(10)
        # Still waiting for both answers, and the shutdown drain has nothing to join.
        assert ctx.config.SAB_VERSION is None
        assert ctx.background_workers.close() == ()
    finally:
        release.set()
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
    assert ctx.config.SAB_VERSION == "4.5.0"
    assert ctx.publisher_imprints == REMOTE


@pytest.mark.parametrize("hours", [0, 48])
def test_saved_imprints_load_without_a_request_whatever_their_age(ctx, monkeypatch, tmp_path, hours):
    net = Network(monkeypatch, lambda url: REMOTE)
    _save_imprints(tmp_path)
    _age(monkeypatch, hours)

    lifecycle._load_local_imprints()

    assert ctx.publisher_imprints == SAVED
    assert net.calls == []


@pytest.mark.parametrize("body", [None, "{cut off", "[]"])
def test_missing_or_unreadable_imprints_load_as_none(ctx, tmp_path, body):
    if body is not None:
        _save_imprints(tmp_path, body)
    lifecycle._load_local_imprints()
    assert ctx.publisher_imprints is None


@pytest.mark.parametrize("hours, requests", [(1, 0), (25, 1)])
def test_imprints_are_downloaded_once_a_day_with_a_timeout(ctx, monkeypatch, tmp_path, hours, requests):
    net = Network(monkeypatch, lambda url: REMOTE)
    path = _save_imprints(tmp_path)
    lifecycle._load_local_imprints()
    _age(monkeypatch, hours)

    lifecycle._refresh_imprints()

    assert len(net.calls) == requests
    assert all(timeout is not None for _url, timeout in net.calls)
    expected = REMOTE if requests else SAVED
    assert ctx.publisher_imprints == expected
    assert json.loads(path.read_text(encoding="utf-8")) == expected
    assert os.listdir(tmp_path) == ["imprints.json"]


def _offline(url):
    raise lifecycle.requests.ConnectionError("offline")


@pytest.mark.parametrize("reply", [_offline, lambda url: {"message": "Not Found"}])
def test_a_failed_refresh_keeps_the_saved_imprints(ctx, monkeypatch, tmp_path, reply):
    Network(monkeypatch, reply)
    path = _save_imprints(tmp_path)
    lifecycle._load_local_imprints()
    _age(monkeypatch, 48)

    lifecycle._refresh_imprints()

    assert ctx.publisher_imprints == SAVED
    assert json.loads(path.read_text(encoding="utf-8")) == SAVED


def _imprint(publisher):
    result = cv.get_imprint_volume_and_booktype(True, "2005", publisher, "4000-1", "", "", issue_count=3)
    return result["ComicPublisher"], result["PublisherImprint"]


def test_a_series_added_before_the_first_download_ends_still_gets_its_imprint(ctx, monkeypatch):
    asked, release = threading.Event(), threading.Event()

    def slow(url):
        asked.set()
        release.wait(30)
        return {"publishers": [{"Big Press": [{"name": "Small Label", "publication_run": "1990.1 - "}]}]}

    ctx.config.IMPRINT_MAPPING_TYPE = "CV"
    ctx.use_sabnzbd = False
    Network(monkeypatch, slow)
    lifecycle.start_remote_checks()
    assert asked.wait(10)
    threading.Timer(0.3, release.set).start()

    assert _imprint("Small Label") == ("Big Press", "Small Label")


def test_only_the_first_series_waits_for_an_imprint_list_that_never_comes(ctx, monkeypatch):
    release = threading.Event()
    refresh = threading.Thread(target=release.wait, args=(30,), daemon=True)
    refresh.start()
    monkeypatch.setattr(ctx, "imprint_refresh", refresh)
    monkeypatch.setattr(cv, "IMPRINT_WAIT_SECONDS", 0.05)
    try:
        assert _imprint("Small Label") == ("Small Label", None)
        assert ctx.imprint_refresh is None and refresh.is_alive()
    finally:
        release.set()


def test_series_can_be_added_when_the_imprint_list_never_loaded(tmp_path):
    """The library sort order used to be built only after a successful download."""
    code = """
import sys
from comicarr.app.core import lifecycle, runtime
from comicarr.app.series.service import ComicSort

ctx = runtime.current()
ctx.data_dir, ctx.config_file, ctx.db_file = sys.argv[1:]
lifecycle.initialize(ctx.config_file)
assert ctx.publisher_imprints is None
ComicSort(comicorder=ctx.comic_sort, imported="1")
assert ctx.comic_sort["LastOrderID"] == "1"
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    env.pop("DATABASE_URL", None)
    paths = [str(tmp_path), str(tmp_path / "config.ini"), str(tmp_path / "comicarr.db")]
    done = subprocess.run([sys.executable, "-c", code, *paths], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]


@pytest.mark.parametrize("field, value", [("use_sabnzbd", False), ("SAB_HOST", None)])
def test_sab_version_is_not_asked_for_without_sabnzbd(ctx, monkeypatch, field, value):
    net = Network(monkeypatch, lambda url: {"version": "4.5.0"})
    monkeypatch.setattr(ctx if hasattr(ctx, field) else ctx.config, field, value)
    lifecycle._check_sab_version()
    assert net.calls == []


def test_history_lookup_works_before_the_sab_version_check_has_finished(monkeypatch, tmp_path):
    fake = FakeSabnzbd().install(monkeypatch)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            SAB_HOST=fake.host, SAB_APIKEY=fake.apikey, SAB_CATEGORY=fake.category, SAB_VERSION=None, SAB_MOVING_DELAY=0
        ),
    )
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True)
    params = {"apikey": fake.apikey, "mode": "addfile", "nzbname": pipeline.RELEASE, "output": "json"}
    nzo_id = sabnzbd.SABnzbd(params).sender(str(pipeline.cached_nzb(tmp_path)))["nzo_id"]
    archive = pipeline.write_download(tmp_path / "complete" / pipeline.RELEASE / pipeline.FILENAME)
    fake.complete(nzo_id, str(archive))

    found = sabnzbd.SABnzbd({}).historycheck(
        {"nzo_id": nzo_id, "issueid": "1", "comicid": "2", "download_info": {}}, ignore_category=True
    )

    assert found["status"] is True and found["location"] == str(archive.parent)
    assert runtime.current().config.SAB_VERSION == sab_fake.VERSION


@pytest.fixture
def database(ctx, monkeypatch, tmp_path):
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    yield
    shutdown_engine()


def test_a_git_checkout_on_a_release_tag_reads_its_version_without_a_request(ctx, database, monkeypatch, tmp_path):
    def git(*args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
        return subprocess.run(
            ("git", *identity, *args), cwd=tmp_path, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "release")
    git("tag", "v1.2.3")
    net = Network(monkeypatch, lambda url: {"name": "The title"})

    versioncheck.versionload()

    assert net.calls == []
    assert (ctx.current_version, ctx.current_version_name) == (git("rev-parse", "HEAD"), "v1.2.3")
    assert (ctx.current_branch, ctx.current_release_name) == ("main", None)

    versioncheck.load_release_title()

    assert ctx.current_release_name == "The title"
    assert [url.rsplit("/", 1)[1] for url, _timeout in net.calls] == ["v1.2.3"]
