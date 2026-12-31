#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Download progress for Releases: journal rows mapped to the client's queue."""

import json
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import activity_events, metadata, pipeline_journal
from comicarr.app.downloads import progress


@pytest.fixture
def progress_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(SAB_HOST="http://sab:8080", SAB_APIKEY="k"))
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", False, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    progress.reset_cache()
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()
    progress.reset_cache()


def _journal(conn, key, issue, stage, payload, downloader="nzb"):
    conn.execute(
        insert(pipeline_journal).values(
            release_key=key,
            issueid=issue,
            downloader_type=downloader,
            stage=stage,
            stage_rank=20,
            payload_json=json.dumps(payload),
            updated_date="2026-11-12 10:00:00",
        )
    )


class _Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


def _seen(issue_ids):
    """What a page shows once the client has answered: the first look only asks."""
    progress.progress_by_issue(issue_ids)
    deadline = time.monotonic() + 5
    while any(told.asking for told in progress._told.values()) and time.monotonic() < deadline:
        time.sleep(0.005)
    return progress.progress_by_issue(issue_ids)


def test_sabnzbd_queue_percent_is_mapped_back_to_the_issue(progress_db, monkeypatch):
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "SABnzbd_nzo_1"})
        _journal(conn, "rk-2", "iss-2", "post_processing", {"nzo_id": "SABnzbd_nzo_2"})
        _journal(conn, "rk-3", "iss-3", "snatched", {}, downloader="ddl")
    calls = []

    def fake_get(url, params=None, **kwargs):
        calls.append(params["mode"])
        return _Response({"queue": {"slots": [{"nzo_id": "SABnzbd_nzo_1", "percentage": "64", "timeleft": "0:03:10"}]}})

    monkeypatch.setattr(progress.requests, "get", fake_get)

    found = _seen(["iss-1", "iss-2", "iss-3", "iss-none"])

    assert found["iss-1"] == {"phase": "downloading", "percent": 64, "time_left": "0:03:10"}
    assert found["iss-2"] == {"phase": "importing", "percent": None, "time_left": None}
    # DDL has no cheap queue read: downloading, percent unknown.
    assert found["iss-3"]["percent"] is None
    assert "iss-none" not in found
    # One queue read, then its answer serves every page.
    progress.progress_by_issue(["iss-1", "iss-2", "iss-3", "iss-none"])
    assert calls == ["queue"]


def test_an_unreachable_client_reports_no_percent(progress_db, monkeypatch):
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "SABnzbd_nzo_1"})

    def boom(*args, **kwargs):
        raise progress.requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(progress.requests, "get", boom)
    assert _seen(["iss-1"]) == {"iss-1": {"phase": "downloading", "percent": None, "time_left": None}}


NONE_USED = dict.fromkeys(("use_sabnzbd", "use_nzbget", "use_qbittorrent", "use_transmission", "use_deluge"), False)


def _use(monkeypatch, client):
    for flag, off in NONE_USED.items():
        monkeypatch.setattr(runtime.current(), flag, off, raising=False)
    monkeypatch.setattr(runtime.current(), "use_" + client, True, raising=False)


@pytest.mark.parametrize(
    "client, family, sent, key",
    [
        ("sabnzbd", "nzb", {"nzo_id": "A1"}, "A1"),
        ("nzbget", "nzb", {"NZBID": "A1"}, "A1"),
        ("qbittorrent", "torrent", {"hash": "A1"}, "a1"),
        ("transmission", "torrent", {"hash": "A1"}, "a1"),
        ("deluge", "torrent", {"hash": "A1"}, "a1"),
    ],
)
@pytest.mark.parametrize("rebuilt", [False, True])
def test_a_grab_is_found_by_the_name_the_handoff_saves(progress_db, monkeypatch, client, family, sent, key, rebuilt):
    """``record_acceptance`` saves the client's own name; a row that a restart rebuilt has the family alone."""
    _use(monkeypatch, client)
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", sent, downloader=family if rebuilt else client)
    asked = []

    def read(name, refs, config):
        asked.append((name, refs))
        return {key: {"percent": 63.7}}

    monkeypatch.setattr(progress, "_read", read)

    assert _seen(["iss-1"])["iss-1"]["percent"] == 64
    assert asked == [(client, {key})]


@pytest.mark.parametrize("kind", ["ddl", "blackhole", "watchdir", "rtorrent", "nzbget", "", None])
def test_a_client_that_cannot_say_or_is_no_longer_used_is_not_asked(progress_db, monkeypatch, kind):
    _use(monkeypatch, "sabnzbd")
    monkeypatch.setattr(progress, "_read", lambda *args: pytest.fail("asked"))
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "A1", "hash": "a1"}, downloader=kind)

    assert _seen(["iss-1"])["iss-1"] == {"phase": "downloading", "percent": None, "time_left": None}
    assert not progress._told


def test_a_silent_client_holds_no_page_and_gets_one_question(progress_db, monkeypatch):
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "A1"}, downloader="sabnzbd")
    answers, asked = threading.Event(), []

    def silent(*args):
        asked.append(threading.current_thread())
        answers.wait(10)
        return {"A1": {"percent": 64}}

    monkeypatch.setattr(progress, "_read", silent)
    start = time.monotonic()
    looks = [progress.progress_by_issue(["iss-1"])["iss-1"]["percent"] for _ in range(20)]
    assert time.monotonic() - start < 5
    assert looks == [None] * 20
    answers.set()
    assert _seen(["iss-1"])["iss-1"]["percent"] == 64
    assert len(asked) == 1 and asked[0] is not threading.current_thread()


def test_a_client_is_asked_again_after_a_pause_and_a_failing_one_ever_later(progress_db, monkeypatch):
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "A1"}, downloader="sabnzbd")
    now, asked, works = [1000.0], [], [True]

    def read(*args):
        asked.append(now[0])
        if not works[0]:
            raise ConnectionError("refused")
        return {"A1": {"percent": now[0] / 100}}

    monkeypatch.setattr(progress, "_read", read)

    def look_for(seconds):
        """A page that looks every five seconds."""
        asked.clear()
        for _ in range(0, seconds, 5):
            now[0] += 5
            monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=lambda: now[0]))
            percent = _seen(["iss-1"])["iss-1"]["percent"]
        return percent

    assert look_for(60) == 11
    assert len(asked) == 6
    works[0] = False
    # One failure does not take the number away.
    assert look_for(20) == 11
    assert look_for(1780) is None
    assert len(asked) == 8
    works[0] = True
    assert look_for(300) == round(now[0] / 100)


def test_an_old_answer_is_not_shown(progress_db, monkeypatch):
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "A1"}, downloader="sabnzbd")
    monkeypatch.setattr(progress, "_read", lambda *args: {"A1": {"percent": 10}})
    assert _seen(["iss-1"])["iss-1"]["percent"] == 10
    clock = time.monotonic
    monkeypatch.setattr(progress, "time", SimpleNamespace(monotonic=lambda: clock() + 121))
    assert progress.progress_by_issue(["iss-1"])["iss-1"]["percent"] is None


def test_a_page_during_shutdown_does_without(progress_db, monkeypatch):
    with progress_db.begin() as conn:
        _journal(conn, "rk-1", "iss-1", "snatched", {"nzo_id": "A1"}, downloader="sabnzbd")

    def closed(*args, **kwargs):
        raise RuntimeError("background worker registry is closed for shutdown")

    monkeypatch.setattr(runtime.current(), "background_workers", SimpleNamespace(start=closed))
    assert _seen(["iss-1"])["iss-1"]["percent"] is None
    assert progress._told["sabnzbd"].asking is False


def test_transmission_and_deluge_say_how_far_each_torrent_is(monkeypatch):
    from comicarr.app.downloads.torrent.clients import deluge, transmission

    config = SimpleNamespace(TRANSMISSION_HOST="http://tr:9091", DELUGE_HOST="de:58846", DELUGE_USERNAME="u")
    monkeypatch.setattr(transmission.TorrentClient, "connect", lambda *args: object())
    monkeypatch.setattr(
        transmission.TorrentClient, "list_progress", lambda _self, ids: [SimpleNamespace(hashString=ids[0], progress=5)]
    )
    assert progress._read("transmission", {"a1"}, config) == {"a1": {"percent": 5.0}}

    closed = []
    connection = SimpleNamespace(
        call=lambda method, which, fields: {which["id"][0]: {"progress": 41.5}, "gone": {}},
        disconnect=lambda: closed.append(1),
    )
    monkeypatch.setattr(deluge.TorrentClient, "connect", lambda *args: connection)
    assert progress._read("deluge", {"a1"}, config) == {"a1": {"percent": 41.5}}
    assert closed == [1]


@pytest.mark.parametrize("client", ["transmission", "deluge", "qbittorrent"])
def test_a_torrent_client_without_a_connection_counts_as_failed(client):
    with pytest.raises(ConnectionError):
        progress._read(client, {"a1"}, SimpleNamespace())


def test_upcoming_rows_carry_progress_downloaded_time_and_the_attention_reason(progress_db, monkeypatch):
    from comicarr.app.storyarcs import service

    monkeypatch.setattr(
        service.arc_queries,
        "get_upcoming",
        lambda *a, **k: [
            {"IssueID": "iss-1", "Status": "Snatched"},
            {"IssueID": "iss-9", "Status": "Downloaded"},
        ],
    )
    monkeypatch.setattr(service, "_attention_reasons", lambda: {"iss-1": ("import failed", "postprocess_script")})
    monkeypatch.setattr(
        progress, "progress_by_issue", lambda ids: {"iss-1": {"phase": "downloading", "percent": 10, "time_left": None}}
    )
    with progress_db.begin() as conn:
        conn.execute(
            insert(activity_events).values(
                created_at="2026-11-11T21:40:00+00:00",
                activity="import",
                status="succeeded",
                subject_type="issue",
                subject_id="iss-9",
                subject_label="Dandadan Ch. 213",
            )
        )

    rows = service.get_upcoming(week="45", year="2026")

    assert rows[0]["attention"] == "import failed"
    assert rows[0]["attention_reason"] == "postprocess_script"
    assert rows[0]["download"]["percent"] == 10
    assert rows[1]["downloaded_at"] == "2026-11-11T21:40:00+00:00"
    assert rows[1]["download"] is None
