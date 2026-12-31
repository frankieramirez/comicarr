#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""One message for what needs a person, told once and only when it lasts an hour."""

import configparser
import os
import threading
import types

import pytest
from sqlalchemy import insert

from comicarr.app.config import ini
from comicarr.app.core import runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, metadata
from comicarr.app.downloads import journal
from comicarr.app.notifications import service, trouble
from comicarr.app.system import connections

HOUR = 3600


class _Hours:
    def __init__(self):
        self.now = 1.8e9

    def time(self):
        return self.now


@pytest.fixture
def world(tmp_path, monkeypatch):
    """An install with Slack on, a library with files, and a clock that the test moves."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    context = AppContext(data_dir=str(tmp_path), log_level=0)
    monkeypatch.setattr(runtime, "_bootstrap", context)
    monkeypatch.setattr(runtime, "_runtime", None)
    shutdown_engine()
    metadata.create_all(get_engine())
    library = tmp_path / "library"
    (library / "Saga").mkdir(parents=True)
    values = {"%s_ENABLED" % name: name == "SLACK" for name in service.SERVICES}
    context.config = types.SimpleNamespace(
        **values, NOTIFY_NEEDS_YOU=True, SLACK_WEBHOOK_URL="http://hook.invalid", DESTINATION_DIR=str(library)
    )
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID="C1", ComicName="Saga", Have=3, ComicLocation=str(library / "Saga")))

    world = types.SimpleNamespace(
        config=context.config, library=library, context=context, sent=[], down=set(), indexers={}
    )
    clock = _Hours()
    monkeypatch.setattr(trouble, "time", clock)
    monkeypatch.setattr(trouble, "_first_seen", {})
    monkeypatch.setattr(trouble, "_look", None)
    monkeypatch.setattr(service, "send_later", lambda send, *args, keep: send(*args))

    def post(_url, json, **_kwargs):
        world.sent.append(json["text"])
        return types.SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(service.requests, "post", post)

    def check(hours=1):
        """The hourly check, ``hours`` times. Returns what was sent."""
        world.sent.clear()
        for _ in range(hours):
            clock.now += HOUR
            trouble.tell(
                [
                    {
                        "key": key,
                        "label": label,
                        "kind": kind,
                        "ok": key not in world.down,
                        "result": "http://10.0.0.7/x",
                        **(world.indexers if key == "indexers" else {}),
                    }
                    for key, label, kind in (
                        ("sabnzbd", "SABnzbd", "client"),
                        ("indexers", "Indexers", "indexers"),
                        ("mangadex", "MangaDex", "metadata"),
                    )
                ]
            )
        return list(world.sent)

    world.check = check
    yield world
    shutdown_engine()


def _fail(*numbers, series="Saga", stage=journal.FAILED):
    for number in numbers:
        journal.record_transition(
            "%s|%s" % (series, number),
            stage,
            payload={"comicid": series, "comicname": series, "issuenumber": str(number)},
            issueid="%s-%s" % (series, number),
            fail_reason="download_failed_no_other_release" if stage == journal.FAILED else None,
        )


FAILED = "the download failed and no other release has turned up yet"


def test_what_waits_at_the_update_is_quiet_and_a_new_entry_is_told_once(world):
    _fail(*range(60))
    assert world.check(5) == []

    _fail(61)
    assert world.check() == [], "it may heal within the hour"
    assert world.check() == ["Comicarr needs you\nSaga #61: %s" % FAILED]
    assert world.check(48) == []


def test_a_wave_is_one_short_message(world):
    world.check()
    for series in range(50):
        _fail(*range(10), series="Series %02d" % series)
    (text,) = world.check(3)
    lines = text.split("\n")
    assert len(lines) == 7
    assert ", 10 downloads: " in lines[1]
    assert lines[-1] == "and 450 more"


def test_downloads_without_a_series_share_a_line(world):
    world.check()
    for number in range(60):
        journal.record_transition("lost|%s" % number, journal.FAILED, fail_reason="submission_rejected")
    assert world.check(3) == ["Comicarr needs you\n60 downloads: the downloader rejected the submission"]


def test_what_heals_within_the_hour_is_not_told(world):
    world.check()
    _fail(1)
    world.down.add("sabnzbd")
    assert world.check() == []
    journal.stamp_resolution("Saga|1", journal.STATUS_IMPORTED)
    world.down.clear()
    assert world.check(3) == []


def test_an_entry_that_comes_back_is_not_told_again(world):
    world.check()
    _fail(1)
    assert len(world.check(2)) == 1
    journal.stamp_resolution("Saga|1", journal.STATUS_IMPORTED)
    world.check()
    with get_engine().begin() as conn:
        conn.exec_driver_sql("update pipeline_journal set status = null")
    assert world.check(5) == []


def test_an_outage_is_told_once_and_the_next_one_too(world):
    world.check()
    world.down.update(("indexers", "mangadex"))
    told = ["Comicarr needs you\nIndexers: the connection has failed for an hour or more"]
    assert world.check(30) == told
    world.down.clear()
    assert world.check(2) == []
    world.down.add("indexers")
    assert world.check(5) == told


def test_one_indexer_of_several_is_not_told_as_all_and_does_not_hide_that_all_fail_later(world):
    world.check()
    world.down.add("indexers")
    world.indexers.update(count=3, responding=2)
    assert world.check(5) == ["Comicarr needs you\n1 of 3 indexers: the connection has failed for an hour or more"]
    world.indexers.update(responding=0)
    assert world.check(5) == ["Comicarr needs you\nIndexers: the connection has failed for an hour or more"]


def test_a_connection_that_comes_and_goes_is_told_once_a_day(world):
    world.check()
    sent = []
    for _ in range(6):
        world.down.add("sabnzbd")
        sent += world.check(2)
        world.down.clear()
        sent += world.check(2)
    assert len(sent) == 1


def test_a_restart_does_not_tell_it_again(world, monkeypatch):
    world.check()
    _fail(1)
    world.down.add("sabnzbd")
    assert len(world.check(2)) == 1
    monkeypatch.setattr(trouble, "_first_seen", {})
    assert world.check(5) == []


def test_a_library_folder_that_is_gone_is_told_without_its_path(world):
    world.check()
    (world.library / "Saga").rmdir()
    (world.library / ".Trash").mkdir()
    (text,) = world.check(4)
    assert text == "Comicarr needs you\nA library folder is empty or does not answer. Is its disk connected?"


def test_a_library_folder_that_never_answers_holds_the_check_up_only_once(world, monkeypatch):
    answer = threading.Event()
    asked = []

    def look(root):
        asked.append(root)
        answer.wait(10)
        return False

    monkeypatch.setattr(trouble, "_is_empty", look)
    monkeypatch.setattr(trouble, "LOOK_TIMEOUT", 0.05)
    assert len(world.check(4)) == 1
    assert len(asked) == 1
    answer.set()
    trouble._look.join(10)
    assert trouble._library_is_gone() is False


def test_a_new_library_without_files_is_not_gone(world):
    (world.library / "Saga").rmdir()
    with get_engine().begin() as conn:
        conn.exec_driver_sql("update comics set Have = 0")
    assert world.check(4) == []


@pytest.mark.parametrize("off", ["NOTIFY_NEEDS_YOU", "SLACK_ENABLED"])
def test_switched_off_it_is_silent_and_starts_over_when_switched_on(world, off):
    world.check()
    setattr(world.config, off, False)
    _fail(1)
    assert world.check(5) == []
    setattr(world.config, off, True)
    assert world.check(5) == []
    _fail(2)
    assert len(world.check(5)) == 1


def test_a_damaged_file_or_a_full_disk_does_not_send_or_break_the_check(world, monkeypatch):
    world.check()
    path = os.path.join(world.context.data_dir, trouble.TOLD_FILE)
    _fail(1)
    with open(path, "w") as f:
        f.write("[1")
    assert world.check(4) == []
    _fail(2)
    monkeypatch.setattr(trouble.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    assert world.check(4) == []


def test_a_download_known_by_its_path_shows_only_its_name(world):
    assert trouble._name("/mnt/secret place/Saga 001 (2012)") == "Saga 001 (2012)"
    assert trouble._name("C:\\Downloads\\Saga 001") == "Saga 001"
    assert trouble._name("Fate/Zero #1") == "Fate/Zero #1"
    assert len(trouble._name("x" * 500)) == 100


def test_the_text_holds_no_address_and_every_notifier_gets_it(world, monkeypatch):
    got = {}
    for name in service.SERVICES:
        setattr(world.config, "%s_ENABLED" % name, True)
        monkeypatch.setattr(
            service, name, lambda name=name: types.SimpleNamespace(notify=lambda *a, **k: got.update({name: (a, k)}))
        )
    world.check()
    world.down.add("sabnzbd")
    world.check(2)
    assert set(got) == set(service.SERVICES)
    for args, kwargs in got.values():
        text = " ".join(str(value) for value in (*args, *kwargs.values()))
        assert "Comicarr needs you" in text and "SABnzbd: the connection has failed" in text
        assert "10.0.0.7" not in text


def test_a_message_that_was_left_waiting_goes_out_after_a_restart(world):
    assert service._kept_sender("notice") is service.broadcast


def test_the_hourly_check_tells(world, monkeypatch):
    rows = [{"key": "sabnzbd"}]
    told = []
    monkeypatch.setattr(connections, "_check_all", lambda _config: rows)
    monkeypatch.setattr(trouble, "tell", told.append)
    assert connections.run() is rows
    assert told == [rows]


@pytest.mark.parametrize(
    "line, on", [("", True), ("notify_needs_you = False\n", False)], ids=["update", "switched-off"]
)
def test_it_is_on_unless_a_person_switched_it_off(tmp_path, monkeypatch, line, on):
    (tmp_path / "secure").mkdir()
    path = tmp_path / "config.ini"
    path.write_text(
        "[General]\nconfig_version = 19\nsecure_dir = %s\n%s[SLACK]\nslack_enabled = True\n"
        % (tmp_path / "secure", line)
    )
    monkeypatch.setattr(ini, "config", configparser.ConfigParser())
    for name in ("data_dir", "prog_dir"):
        monkeypatch.setattr(runtime.current(), name, str(tmp_path), raising=False)
    monkeypatch.setattr(ini.lifecycle, "queue_schedule", lambda *_a, **_k: None)
    config = ini.Config(str(path))
    monkeypatch.setattr(config, "provider_sequence", lambda *_a, **_k: None)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    config.read()

    assert config.NOTIFY_NEEDS_YOU is on
    assert trouble._wanted(config) is on
