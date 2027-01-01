#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A torrent ends in the library or under Needs you, in each client that Settings offers.

The clients are faked at their libraries, so what Comicarr asks them and how it
reads the answers is real. So are the folders and the database.
"""

import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select, update

from comicarr.app import attention
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, pipeline_journal
from comicarr.app.downloads import folder_monitor, inflight_sweep, journal, recovery
from comicarr.app.downloads.torrent.clients import rtorrent, utorrent
from comicarr.app.search import health
from tests.fakes import pipeline
from tests.fakes.torrents import (
    DOWNLOADING,
    ERROR,
    FINISHED,
    PAUSED,
    QUEUED,
    ROUTES,
    STALLED,
    FakeTorrentClient,
)
from tests.integration.test_acquisition_pipeline import _ready_search_route
from tests.integration.test_left_behind import MINUTE, RANDOM, SECOND, _setup
from tests.integration.test_next_release import _search_takes

HASH = "a" * 40
READABLE = pipeline.FILENAME


def _hours_ago(hours):
    return (datetime.datetime.now() - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


class Torrents:
    """The setup of the Usenet tests, with one grab in a torrent client."""

    def __init__(self, setup, client):
        self.setup = setup
        self.client = client
        self.finished = setup.finished
        for name in ("scan", "sweep", "status", "placed", "told", "want"):
            setattr(self, name, getattr(setup, name))

    def grab(self, *files, folder=None, sent=0, torrent_hash=HASH, issueid=pipeline.ISSUE_ID, name=pipeline.RELEASE):
        """Send a torrent, ``sent`` hours before now by the wall clock."""
        self.want(issueid)

        def send():
            self.client.add(torrent_hash, name, folder or self.finished, files or [READABLE])
            return {"status": True, "hash": torrent_hash}

        pipeline._hand_off(self.client.route, send, name, issueid=issueid)
        with db.get_engine().begin() as conn:
            row = pipeline_journal.c
            conn.execute(update(pipeline_journal).where(row.hash == torrent_hash).values(updated_date=_hours_ago(sent)))
        return self.client.torrents[torrent_hash]

    def one_more_with_an_error(self):
        """Grab a second issue whose torrent has an error, so that a test sees that somebody would be told."""
        torrent = self.grab(
            "b" + RANDOM, torrent_hash="b" * 40, issueid=SECOND, name="Absolute.Batman.002.2024.Digital"
        )
        torrent["state"] = ERROR

    def finish(self, torrent, folder=None):
        """The client completes the torrent. ``folder`` is where Comicarr finds what the client calls by another path."""
        torrent.update(state=FINISHED, progress=1.0)
        return [
            pipeline.write_download((folder or self.finished.__class__(torrent["folder"])) / file)
            for file in torrent["files"]
        ]

    def hours(self, hours):
        """Fewer scans than in life, where the monitor runs every five minutes."""
        self.scan(round(hours * 2), every=30 * MINUTE)

    def restart(self):
        self.setup.monitor = folder_monitor.FolderCheck()
        recovery.replay_pipeline()

    def shown(self):
        return [
            (group.base_reason, member.available_actions)
            for group in attention.read().groups
            for member in group.members
        ]


@pytest.fixture(params=ROUTES)
def torrents(request, tmp_path, monkeypatch):
    yield from torrents_in(request.param, tmp_path, monkeypatch)


def torrents_in(route, tmp_path, monkeypatch):
    client = FakeTorrentClient(route).install(monkeypatch)
    prefix = client.route.upper()
    login = {"%s_HOST" % prefix: "client:1", "%s_USERNAME" % prefix: "u", "%s_PASSWORD" % prefix: "p"}
    setup = _setup(None, tmp_path, monkeypatch, **login)
    for route in ("rtorrent", "utorrent", *ROUTES):
        monkeypatch.setattr(runtime.current(), "use_%s" % route, route == client.route)
    yield Torrents(setup, client)
    db.shutdown_engine()


# --- finished, and not imported -------------------------------------------------


@pytest.mark.parametrize(
    "files", [[RANDOM], ["Job/" + RANDOM], ["Job/001.cbz", "Job/release.nfo"], ["Job/in/" + RANDOM]]
)
def test_a_comic_whose_name_says_nothing_is_imported_as_what_was_asked_for(torrents, files):
    torrents.finish(torrents.grab(*files))
    torrents.scan(3)
    assert torrents.status() == "Downloaded"
    assert len(torrents.placed()) == 1
    assert torrents.told() == []
    assert journal.read_one(pipeline.release_key())["stage"] == journal.POST_PROCESSED


def test_a_comic_next_to_other_downloads_is_the_only_one_taken(torrents):
    other = pipeline.write_download(torrents.finished / RANDOM.replace("6", "7"))
    torrents.finish(torrents.grab(RANDOM))
    torrents.scan(3)
    assert torrents.placed() == [RANDOM]
    assert other.exists()


def test_a_comic_that_says_it_is_something_else_goes_to_a_person(torrents):
    [path] = torrents.finish(torrents.grab("Job/Example Hero 001 (2024).cbz"))
    torrents.scan(3)
    torrents.sweep()
    assert torrents.told() == ["no_matching_issue"]
    assert path.exists()


@pytest.mark.parametrize("files", [["setup.exe"], ["Job/001.jpg", "Job/002.jpg"], ["Job/a.cbz", "Job/b.cbz"]])
def test_a_finished_torrent_without_one_comic_is_told_after_hours(torrents, files):
    torrents.finish(torrents.grab(*files))
    torrents.hours(5)
    assert torrents.told() == []
    torrents.hours(2)
    assert torrents.told() == ["done_signal_without_library_placement"]
    assert torrents.placed() == []


def test_import_under_needs_you_never_looks_at_everybodys_files(torrents):
    """Without a folder of its own, a torrent has nothing to import again."""
    torrents.finish(torrents.grab("setup.exe"))
    torrents.hours(7)
    assert torrents.told() == ["done_signal_without_library_placement"]
    payload = journal.load_payload(journal.read_one(pipeline.release_key())["payload_json"])
    assert "nzb_folder" not in payload


def test_a_finished_torrent_outside_the_monitored_folders_is_told_and_settled_when_it_comes(torrents, tmp_path):
    [path] = torrents.finish(torrents.grab(RANDOM, folder=tmp_path / "elsewhere"))
    torrents.hours(7)
    assert path.exists()
    assert torrents.told() == ["done_signal_without_library_placement"]
    pipeline.write_download(torrents.finished / READABLE)
    torrents.scan()
    assert torrents.status() == "Downloaded"
    assert torrents.told() == []


def test_a_client_that_calls_the_folder_by_another_path_is_understood(torrents):
    torrents.finish(torrents.grab("Job/" + RANDOM, folder="/downloads/done"), folder=torrents.finished)
    torrents.scan(3)
    assert torrents.status() == "Downloaded"


def test_a_bare_file_under_another_path_is_not_guessed(torrents):
    """A file called 001.cbz in the monitored folder could be anybody's."""
    [path] = torrents.finish(torrents.grab("001.cbz", folder="/downloads/done"), folder=torrents.finished)
    torrents.hours(7)
    assert path.exists()
    assert torrents.told() == ["done_signal_without_library_placement"]


def test_a_client_that_starts_a_script_gets_hours_for_it(torrents):
    torrents.client.script = True
    torrents.finish(torrents.grab(RANDOM))
    torrents.hours(5)
    assert torrents.placed() == []
    torrents.hours(2)
    assert torrents.placed() == [RANDOM]


# --- a torrent that does not go on ----------------------------------------------


def test_a_torrent_that_stopped_moving_is_told_and_nothing_else_happens(torrents):
    torrents.grab(sent=20).update(state=STALLED, progress=0.4)
    torrents.hours(11.5)
    assert torrents.told() == []
    torrents.hours(1)
    assert torrents.shown() == [("torrent_no_progress", ("retry", "stop_wanting"))]
    # No other release is searched for, and the torrent stays in the client.
    assert torrents.status() == "Snatched"
    assert runtime.current().search_queue.empty()
    assert HASH in torrents.client.torrents


def test_a_torrent_that_never_started_is_told_after_a_day(torrents):
    torrents.grab(sent=0).update(state=STALLED)
    torrents.hours(23)
    assert torrents.told() == []
    torrents.hours(2)
    assert torrents.told() == ["torrent_no_progress"]


def test_a_start_every_night_does_not_keep_it_quiet(torrents):
    torrents.grab(sent=0).update(state=STALLED)
    for _night in range(2):
        torrents.hours(20)
        torrents.restart()
    assert torrents.told() == ["torrent_no_progress"]


def test_a_slow_torrent_is_left_alone(torrents):
    torrent = torrents.grab(sent=0)
    torrents.one_more_with_an_error()
    for step in range(12):
        torrent["progress"] = step / 100
        torrents.hours(10)
    assert torrents.told() == ["torrent_error"]


@pytest.mark.parametrize("state", [QUEUED, PAUSED])
def test_a_torrent_that_waits_for_its_turn_or_a_person_is_left_alone(torrents, state):
    torrents.grab(sent=0).update(state=state)
    torrents.one_more_with_an_error()
    torrents.hours(48)
    assert torrents.told() == ["torrent_error"]


def test_a_torrent_with_an_error_is_told_after_an_hour(torrents):
    torrents.grab().update(state=ERROR, progress=0.4)
    torrents.scan(12)
    assert torrents.told() == []
    torrents.scan(2)
    assert torrents.shown() == [("torrent_error", ("retry", "stop_wanting"))]


def test_an_error_that_was_cleared_is_not_told(torrents):
    torrent = torrents.grab()
    torrents.one_more_with_an_error()
    for _time in range(3):
        torrent["state"] = ERROR
        torrents.scan(8)
        torrent["state"] = DOWNLOADING
        torrents.scan(1)
    assert torrents.told() == ["torrent_error"]


def test_a_removed_torrent_is_told(torrents):
    torrents.grab()
    torrents.scan(3)
    torrents.client.torrents.clear()
    torrents.hours(5)
    assert torrents.told() == []
    torrents.hours(2)
    assert torrents.shown() == [("torrent_removed", ("retry", "stop_wanting"))]


@pytest.mark.parametrize("route", ["rtorrent", "utorrent"])
def test_a_torrent_removed_from_the_other_clients_is_told_as_well(tmp_path, monkeypatch, route):
    setup = _setup(None, tmp_path, monkeypatch, UTORRENT_HOST="client:1", UTORRENT_USERNAME="", UTORRENT_PASSWORD="")
    for name in ("rtorrent", "utorrent", *ROUTES):
        monkeypatch.setattr(runtime.current(), "use_%s" % name, name == route)
    gone = SimpleNamespace(find_torrent=lambda _hash: None, connect=lambda *_login: True)
    monkeypatch.setattr(rtorrent, "connect_from_config", lambda: gone)
    monkeypatch.setattr(utorrent, "TorrentClient", lambda: gone)
    setup.want(pipeline.ISSUE_ID)
    pipeline._hand_off(route, lambda: {"status": True, "hash": HASH}, pipeline.RELEASE)
    setup.scan(14, every=30 * MINUTE)
    assert setup.told() == ["torrent_removed"]
    db.shutdown_engine()


@pytest.mark.parametrize("trouble", ["stalled", "error"])
def test_retry_takes_another_release_than_the_one_that_is_stuck(torrents, trouble, monkeypatch):
    torrents.grab(sent=24)["state"] = trouble
    torrents.hours(13)
    [member] = attention.read().groups[0].members
    _ready_search_route(monkeypatch)
    monkeypatch.setattr("comicarr.app.search.engine.search_providers_available", lambda _config: True)
    request = attention.ResolutionRequest("retry", (member.release_key,), "operator")
    assert attention.resolve(SimpleNamespace(config=runtime.current().config), request).success
    assert torrents.status() == "Wanted"

    taken = {
        name: _search_takes(name, indexer=pipeline.INDEXER, kind="torznab")
        for name in (pipeline.RELEASE, "Absolute.Batman.001.Other")
    }
    assert taken == {pipeline.RELEASE: False, "Absolute.Batman.001.Other": True}
    # A person may still pick it, and there may be nothing else.
    assert _search_takes(pipeline.RELEASE, manual=True, indexer=pipeline.INDEXER, kind="torznab")
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(8 * 24)))
    assert _search_takes(pipeline.RELEASE, indexer=pipeline.INDEXER, kind="torznab")


def test_retry_may_add_a_removed_torrent_again(torrents):
    torrents.grab()
    torrents.client.torrents.clear()
    torrents.hours(7)
    assert torrents.told() == ["torrent_removed"]
    assert _search_takes(pipeline.RELEASE, indexer=pipeline.INDEXER, kind="torznab")


@pytest.mark.parametrize("trouble", ["stalled", "error", "removed"])
def test_the_comic_that_comes_after_all_settles_it(torrents, trouble):
    torrent = torrents.grab(sent=24)
    if trouble == "removed":
        torrents.client.torrents.clear()
    else:
        torrent["state"] = trouble
    torrents.hours(13)
    assert len(torrents.told()) == 1
    torrents.finish(torrent)
    torrents.scan()
    assert torrents.status() == "Downloaded"
    assert torrents.told() == []


def test_a_client_that_is_away_says_nothing_about_its_torrents(torrents):
    torrents.grab(sent=0).update(state=STALLED)
    torrents.one_more_with_an_error()
    torrents.client.reachable = False
    torrents.hours(48)
    assert torrents.told() == []
    # What it says when it is back counts from then.
    torrents.client.reachable = True
    torrents.hours(3)
    assert torrents.told() == ["torrent_error"]


def test_an_issue_that_arrived_another_way_is_not_told(torrents):
    """The files were moved out of the client's folder by hand, and are in the library."""
    torrent = torrents.grab()
    torrents.one_more_with_an_error()
    pipeline.write_download(torrents.setup.library / READABLE)
    with db.get_engine().begin() as conn:
        conn.execute(
            update(issues).where(issues.c.IssueID == pipeline.ISSUE_ID).values(Status="Downloaded", Location=READABLE)
        )
    torrent["state"] = ERROR
    torrents.hours(3)
    torrents.client.torrents.clear()
    torrents.hours(7)
    assert torrents.told() == ["torrent_error"]


def test_a_torrent_that_was_stopped_meanwhile_is_left_alone(torrents):
    torrents.grab().update(state=ERROR)
    torrents.one_more_with_an_error()
    torrents.scan(10)
    assert journal.record_transition(pipeline.release_key(), journal.CANCELLED)
    torrents.hours(3)
    assert torrents.told() == ["torrent_error"]


def test_one_stuck_torrent_does_not_hold_up_another(torrents):
    torrents.grab(sent=20).update(state=STALLED)
    torrents.hours(11.5)
    second = torrents.grab("b" + RANDOM, torrent_hash="b" * 40, issueid=SECOND, name="Absolute.Batman.002.2024.Digital")
    torrents.finish(second)
    torrents.hours(1.5)
    assert torrents.status(SECOND) == "Downloaded"
    assert torrents.told() == ["torrent_no_progress"]


def test_after_a_change_of_client_nothing_is_said_about_the_old_one(torrents, monkeypatch):
    torrents.finish(torrents.grab(RANDOM))
    for route in ROUTES:
        monkeypatch.setattr(runtime.current(), "use_%s" % route, False)
    monkeypatch.setattr(runtime.current(), "use_rtorrent", True)
    torrents.hours(7)
    assert (torrents.told(), torrents.status()) == ([], "Snatched")
    # Changed back, it is asked again.
    monkeypatch.setattr(runtime.current(), "use_rtorrent", False)
    monkeypatch.setattr(runtime.current(), "use_%s" % torrents.client.route, True)
    torrents.hours(1)
    assert torrents.status() == "Downloaded"


# --- a watch folder, and no folder at all ---------------------------------------


@pytest.mark.parametrize("route", ["watchdir", "blackhole"])
def test_a_grab_in_a_watch_folder_is_shown_only_when_it_did_not_come_back(tmp_path, monkeypatch, route):
    setup = _setup(None, tmp_path, monkeypatch)
    setup.want(pipeline.ISSUE_ID)
    pipeline._hand_off(route, lambda: {"status": True, "hash": HASH}, pipeline.RELEASE)
    assert setup.told() == ["route_not_restart_safe:%s" % route]
    assert attention.read().member_total == 0

    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(25)))
    assert attention.read().member_total == 1

    pipeline.write_download(setup.finished / READABLE)
    setup.scan()
    assert setup.status() == "Downloaded"
    assert attention.read().member_total == 0
    db.shutdown_engine()


def test_a_grab_in_a_watch_folder_leaves_needs_you_when_a_rescan_finds_its_comic(tmp_path, monkeypatch):
    """Without a completed downloads folder the person's own tool files the comic, and no scan runs."""
    setup = _setup(None, tmp_path, monkeypatch)
    setup.want(pipeline.ISSUE_ID)
    pipeline._hand_off("blackhole", lambda: {"status": True, "hash": None}, pipeline.RELEASE)
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(25)))
    inflight_sweep.sweep()
    assert attention.read().member_total == 1

    folder = db.select_one(select(comics.c.ComicLocation))["ComicLocation"]
    pipeline.write_download(Path(folder) / READABLE)
    with db.get_engine().begin() as conn:
        found = update(issues).where(issues.c.IssueID == pipeline.ISSUE_ID)
        conn.execute(found.values(Status="Downloaded", Location=READABLE))
    inflight_sweep.sweep()
    assert attention.read().member_total == 0
    db.shutdown_engine()


def test_an_annual_in_a_watch_folder_leaves_needs_you_when_it_is_imported(tmp_path, monkeypatch):
    setup = _setup(None, tmp_path, monkeypatch)
    runtime.current().config.ANNUALS_ON = True
    series = db.select_one(select(comics))
    with db.get_engine().begin() as conn:
        conn.execute(
            insert(annuals).values(
                ComicID=series["ComicID"],
                ComicName=series["ComicName"],
                ReleaseComicID="999",
                ReleaseComicName=series["ComicName"] + " Annual",
                IssueID="A77",
                Issue_Number="1",
                Int_IssueNumber=1000,
                IssueDate="2024-12-01",
                ReleaseDate="2024-12-01",
                Status="Snatched",
                Deleted=0,
            )
        )
    name = "Absolute.Batman.Annual.001.2024.Digital"
    pipeline._hand_off("blackhole", lambda: {"status": True, "hash": None}, name, issueid="A77")
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(25)))
    assert attention.read().member_total == 1

    pipeline.write_download(setup.finished / "Absolute Batman Annual 001 (2024).cbz")
    setup.scan(3)
    assert db.select_one(select(annuals.c.Status))["Status"] == "Downloaded"
    assert attention.read().member_total == 0
    db.shutdown_engine()


@pytest.mark.parametrize(
    "values, imported",
    [
        ({}, False),
        ({"CHECK_FOLDER": "None"}, False),
        ({"CHECK_FOLDER": "/downloads"}, True),
        ({"LOCAL_TORRENT_PP": True}, True),
        ({"AUTO_SNATCH": True}, True),
        ({"POST_PROCESSING": False}, True),
    ],
)
def test_the_health_answer_says_when_nothing_imports_a_finished_torrent(values, imported):
    routes = health.build_route_readiness(pipeline.default_config(**values))
    assert routes["torrent"]["imports_finished"] is imported
    assert routes["ddl"]["imports_finished"] is None


@pytest.mark.parametrize(
    "values, imported",
    [
        ({}, False),
        ({"CHECK_FOLDER": "/downloads"}, True),
        ({"SAB_CLIENT_POST_PROCESSING": True}, True),
        ({"NZBGET_CLIENT_POST_PROCESSING": True}, False),
        ({"NZB_DOWNLOADER": 1, "NZBGET_CLIENT_POST_PROCESSING": True}, True),
        ({"NZB_DOWNLOADER": 2, "SAB_CLIENT_POST_PROCESSING": True}, False),
        ({"POST_PROCESSING": False}, True),
    ],
)
def test_the_health_answer_says_when_nothing_imports_a_finished_usenet_download(values, imported):
    config = pipeline.default_config(**{"NZB_DOWNLOADER": 0, **values})
    assert health.build_route_readiness(config)["nzb"]["imports_finished"] is imported
