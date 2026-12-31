#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Health says when a download waits for a completed downloads folder that nobody set, and only then."""

import datetime

import pytest
from sqlalchemy import update

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import issues, pipeline_journal
from comicarr.app.downloads import journal, left_behind
from comicarr.app.search import health
from tests.fakes import pipeline
from tests.integration.test_left_behind import SECOND, _setup

NOTHING_IMPORTS = {"enabled": True, "imports_finished": False}
OFF = {"enabled": False, "imports_finished": False}


@pytest.fixture
def grab(tmp_path, monkeypatch):
    """Send the issue to a client, ``minutes`` ago, on an install without a folder."""
    setup = _setup(None, tmp_path, monkeypatch)
    runtime.current().config.CHECK_FOLDER = None

    def send(route, minutes=10, issueid=pipeline.ISSUE_ID, ends=None):
        setup.want(issueid)
        answer = {"status": True, "hash": issueid.rjust(40, "a"), "nzo_id": issueid, "NZBID": issueid}
        pipeline._hand_off(route, lambda: answer, "Release %s" % issueid, issueid=issueid)
        sent = (datetime.datetime.now() - datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        with db.get_engine().begin() as conn:
            row = pipeline_journal.c
            conn.execute(update(pipeline_journal).where(row.issueid == issueid).values(updated_date=sent))
            if ends:
                conn.execute(update(issues).where(issues.c.IssueID == issueid).values(Status=ends))

    yield send
    db.shutdown_engine()


def waits(nzb=OFF, torrent=OFF):
    return left_behind.waits_for_a_folder(runtime.current().config, {"nzb": nzb, "torrent": torrent})


@pytest.mark.parametrize("client", ["qbittorrent", "transmission", "deluge", "rtorrent", "utorrent"])
def test_the_health_answer_says_that_a_torrent_waits_for_a_folder(grab, monkeypatch, client):
    monkeypatch.setattr(health, "_route_enabled", lambda _config, route: route == "torrent")
    config = runtime.current().config
    assert health.get_search_health(config)["waits_for_folder"] is False
    grab(client)
    assert health.get_search_health(config)["waits_for_folder"] is True
    config.CHECK_FOLDER = "/downloads"
    assert health.get_search_health(config)["waits_for_folder"] is False


@pytest.mark.parametrize("client", ["sabnzbd", "nzbget"])
def test_a_usenet_download_waits_for_a_folder(grab, client):
    assert not waits(nzb=NOTHING_IMPORTS)
    grab(client)
    assert waits(nzb=NOTHING_IMPORTS)


def test_nothing_is_said_when_comicarr_asks_the_client_or_does_not_know(grab):
    grab("sabnzbd")
    assert not waits(nzb={"enabled": True, "imports_finished": True})
    assert not waits(nzb={"enabled": True, "imports_finished": None})
    # A torrent client without a folder says nothing about the Usenet download.
    assert not waits(torrent=NOTHING_IMPORTS)


@pytest.mark.parametrize("route", ["ddl", "watchdir", "blackhole"])
def test_a_direct_download_or_a_watch_folder_waits_for_no_folder(grab, route):
    grab(route)
    assert not waits(nzb=NOTHING_IMPORTS, torrent=NOTHING_IMPORTS)


def test_a_download_that_was_just_sent_is_given_time(grab):
    grab("sabnzbd", minutes=1)
    assert not waits(nzb=NOTHING_IMPORTS)


@pytest.mark.parametrize("status", ["Downloaded", "Archived"])
def test_whoever_gets_downloads_in_another_way_is_never_told(grab, status):
    grab("sabnzbd", minutes=600, ends=status)
    grab("sabnzbd", issueid=SECOND)
    assert not waits(nzb=NOTHING_IMPORTS)


def test_an_issue_that_came_as_a_direct_download_proves_nothing(grab):
    grab("ddl", minutes=600, ends="Downloaded")
    grab("sabnzbd", issueid=SECOND)
    assert waits(nzb=NOTHING_IMPORTS)


def test_an_issue_nobody_wants_any_more_does_not_wait(grab):
    grab("sabnzbd", ends="Skipped")
    assert not waits(nzb=NOTHING_IMPORTS)


def test_a_download_under_needs_you_is_not_told_twice(grab):
    grab("sabnzbd")
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(stage=journal.FAILED))
    assert not waits(nzb=NOTHING_IMPORTS)


def test_health_answers_when_the_question_fails(grab, monkeypatch):
    monkeypatch.setattr(left_behind, "waits_for_a_folder", lambda *_: 1 / 0)
    answer = health.get_search_health(runtime.current().config)
    assert answer["waits_for_folder"] is False and answer["routes"]
