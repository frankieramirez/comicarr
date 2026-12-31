#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The folder watch goes by what the download client says, not only by the files.

Each test plays one evening: a grab is sent, a client works on it, and files
come and go in a real folder. The clock is simulated, the clients are the fakes
of the acquisition tests, and the watch runs its own loop. What counts is when
the watch starts the Folder Monitor, and how often it touches the folder.
"""

import datetime
import os
import time
from types import SimpleNamespace

import pytest

from comicarr.app import attention
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import activity_events, metadata
from comicarr.app.downloads import client_state, folder_watch, journal, recovery
from comicarr.app.downloads.torrent.clients import deluge, qbittorrent, transmission
from tests.fakes import pipeline
from tests.fakes.nzbget import OUTCOMES, FakeNzbget
from tests.fakes.sabnzbd import FakeSabnzbd

HASH = "a" * 40
MINUTE = 60


class Evening:
    """The simulated clock. ``at`` puts something on it, waiting for it plays that."""

    def __init__(self, tmp_path):
        self.folder = tmp_path / "complete"
        self.folder.mkdir()
        self.started = time.time()
        self.now = self.started
        self.events = []
        self.runs = []
        self.listings = []

    def at(self, second, act, *args):
        self.events.append((second, len(self.events), act, args))

    # What ``folder_watch`` calls.

    def time(self):
        return self.now

    monotonic = time

    def wait(self, seconds):
        until = self.now + seconds
        for event in sorted(self.events):
            second, _order, act, args = event
            if self.started + second <= until:
                self.now = max(self.now, self.started + second)
                self.events.remove(event)
                act(*args)
        self.now = until
        return until >= self.end

    def modify(self, next_run_time):
        self.runs.append(self.now - self.started)

    # What a client does in its finished folder.

    def write(self, name, data=b"x"):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as file:
            file.write(data)

    def rename(self, old, new):
        (self.folder / old).rename(self.folder / new)

    def play(self, minutes=130):
        """Let the watch run. The number of seconds after which it started the Folder Monitor, each time."""
        self.end = self.started + minutes * MINUTE
        folder_watch.FolderWatch(SimpleNamespace(running=False, rest_until=0.0))._run()
        return self.runs


@pytest.fixture
def evening(tmp_path, monkeypatch):
    evening = Evening(tmp_path)
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    monkeypatch.setattr(ctx, "stopping", evening)
    monkeypatch.setattr(ctx, "nzb_pool", None)
    monkeypatch.setattr(ctx, "sn_pool", None)
    monkeypatch.setattr(ctx, "import_lock", False)
    monkeypatch.setattr(ctx, "acquisition_workers_blocked", False)
    evening.next_run_time = evening.started
    monkeypatch.setattr(ctx, "scheduler", SimpleNamespace(get_job=lambda _id: evening))
    monkeypatch.setattr(folder_watch, "time", evening)

    class Now(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(evening.now, tz)

    clock = SimpleNamespace(datetime=Now, timedelta=datetime.timedelta, timezone=datetime.timezone)
    monkeypatch.setattr(folder_watch, "datetime", clock)
    real = os.scandir

    def scandir(path):
        evening.listings.append(evening.now - evening.started)
        return real(path)

    monkeypatch.setattr(folder_watch.os, "scandir", scandir)
    yield evening
    db.shutdown_engine()


def _grab(route, issue_id="1", **identity):
    db.upsert("nzblog", {"PROVIDER": "indexer"}, {"IssueID": issue_id})
    assert journal.record_transition(
        "%s|%s" % (issue_id, route),
        journal.SNATCHED,
        payload={"route": route, **identity},
        issueid=issue_id,
        downloader_type=route,
        hash=identity.get("hash"),
    )


def _configure(evening, monkeypatch, **values):
    config = pipeline.default_config(CHECK_FOLDER=str(evening.folder), DOWNLOAD_SCAN_INTERVAL=5, **values)
    monkeypatch.setattr(runtime.current(), "config", config)


@pytest.fixture
def sab(evening, monkeypatch):
    fake = FakeSabnzbd().install(monkeypatch)
    _configure(evening, monkeypatch, SAB_HOST=fake.host, SAB_APIKEY=fake.apikey)

    def grab(nzo_id="nzo_1", issue_id="1"):
        fake.jobs[nzo_id] = {"name": "Saga", "category": "comics", "state": "Downloading", "storage": ""}
        _grab("sabnzbd", issue_id, nzo_id=nzo_id)

    fake.grab = grab
    fake.set = lambda state, nzo_id="nzo_1": fake.jobs[nzo_id].update(state=state)
    grab()
    return fake


@pytest.fixture
def nzbget(evening, monkeypatch):
    fake = FakeNzbget().install(monkeypatch)
    _configure(
        evening,
        monkeypatch,
        NZBGET_HOST=fake.host,
        NZBGET_PORT=fake.port,
        NZBGET_USERNAME=fake.username,
        NZBGET_PASSWORD=fake.password,
    )
    fake.jobs[1] = {"name": "Saga", "filename": "Saga.nzb", "category": "comics", "state": "DOWNLOADING"}
    fake.set = lambda state: fake.jobs[1].update(state=state)
    _grab("nzbget", NZBID="1")
    return fake


def test_a_finished_download_is_still_imported_within_seconds(evening, sab):
    evening.at(95, evening.write, "Saga/Saga 001.cbz")
    evening.at(95, sab.set, "Completed")

    first = evening.play(10)[0]

    assert 105 <= first <= 125


@pytest.mark.parametrize("quiet", [45, 280, 1500])
def test_sabnzbds_script_is_left_alone_however_long_it_is_quiet(evening, sab, quiet):
    """SABnzbd renames ``_UNPACK_Saga`` to ``Saga`` first, and then runs the script on it."""
    evening.at(60, sab.set, "Extracting")
    evening.at(60, evening.write, "_UNPACK_Saga/Saga 001.cbr")
    evening.at(80, sab.set, "Running")
    evening.at(80, evening.rename, "_UNPACK_Saga", "Saga")
    evening.at(80 + quiet, evening.rename, "Saga/Saga 001.cbr", "Saga/Saga 001 (2012).cbr")
    evening.at(82 + quiet, sab.set, "Completed")

    first = evening.play(40)[0]

    assert 82 + quiet < first <= 82 + quiet + 45


@pytest.mark.parametrize("state", ["VERIFYING_SOURCES", "REPAIRING", "UNPACKING", "MOVING", "EXECUTING_SCRIPT"])
def test_nzbget_at_work_on_a_file_with_its_final_name_is_left_alone(evening, nzbget, state):
    """Without an InterDir NZBGet downloads a bare .cbz straight into the finished folder."""
    evening.at(30, evening.write, "Saga/Saga 001.cbz")
    evening.at(30, nzbget.set, state)
    evening.at(400, nzbget.set, OUTCOMES["success"])

    first = evening.play(20)[0]

    assert 400 < first <= 445


def test_a_script_on_one_download_holds_back_the_run_for_another(evening, sab):
    sab.grab("nzo_2", "2")
    evening.at(50, evening.write, "Saga 001/Saga 001.cbz")
    evening.at(50, sab.set, "Running")
    evening.at(55, evening.write, "Saga 002/Saga 002.cbz")
    evening.at(55, sab.set, "Completed", "nzo_2")
    evening.at(200, sab.set, "Completed")

    assert 200 < evening.play(20)[0] <= 245


@pytest.mark.parametrize("end", ["Failed", "gone"])
def test_a_download_that_did_not_finish_gets_no_early_run(evening, sab, end):
    evening.at(60, evening.write, "_FAILED_Saga/Saga 001.cbz")
    if end == "Failed":
        evening.at(60, sab.set, "Failed")
    else:
        evening.at(60, sab.jobs.clear)

    assert evening.play() == []
    assert len(evening.listings) == 1


def test_the_folder_is_listed_once_while_the_client_downloads(evening, sab):
    """Two hours of a stalled download: the disk may sleep, and the client is not flooded."""
    assert evening.play() == []

    assert evening.listings == [0]
    assert len(sab.calls) < 300


def test_the_folder_is_let_go_five_minutes_after_the_client_is_done(evening, sab):
    """Nothing importable landed, as with a wrong folder. The interval has come round by then."""
    evening.at(60, sab.set, "Completed")

    assert evening.play() == []
    assert len(evening.listings) <= 32
    assert max(evening.listings) < 60 + 6 * MINUTE


def test_a_client_that_stops_answering_leaves_it_to_the_interval(evening, sab):
    evening.at(60, evening.write, "Saga/Saga 001.cbz")
    evening.at(60, setattr, sab, "reachable", False)
    asked = []
    handle = sab.handle

    def count(*args, **kwargs):
        asked.append(sab.reachable)
        return handle(*args, **kwargs)

    sab.handle = count

    assert evening.play() == []
    assert asked.count(False) == 3
    assert len(evening.listings) == 1


def test_a_client_that_restarts_is_asked_again(evening, sab):
    evening.at(60, setattr, sab, "reachable", False)
    evening.at(90, setattr, sab, "reachable", True)
    evening.at(100, evening.write, "Saga/Saga 001.cbz")
    evening.at(100, sab.set, "Completed")

    assert 100 < evening.play()[0] <= 60 + 6 * MINUTE + 30


# --- a download the client gave up on -----------------------------------------


def _needs_you():
    """What Needs you shows: the reason and the buttons of each download."""
    groups = attention.read().groups
    return [(group.base_reason, member.available_actions) for group in groups for member in group.members]


TOLD = [("download_failed_no_auto_handling", ("retry", "stop_wanting"))]


def _until(evening, condition):
    """Play on, and return after how many seconds ``condition`` was first true."""
    seen = []
    wait = evening.wait

    def watch(seconds):
        ended = wait(seconds)
        if not seen and condition():
            seen.append(evening.now - evening.started)
        return ended

    evening.wait = watch
    evening.play()
    return seen[0] if seen else None


def test_a_download_that_failed_in_sabnzbd_goes_to_needs_you_once(evening, sab):
    evening.at(60, sab.set, "Failed")

    assert 60 < _until(evening, _needs_you) <= 60 + 45

    assert _needs_you() == TOLD
    assert len(db.select_all(activity_events.select().where(activity_events.c.status == "failed"))) == 1
    # Nothing was changed at SABnzbd, so that it can still be retried there.
    assert {call["mode"] for call in sab.calls} == {"history"} and "nzo_1" in sab.jobs
    assert not [call for call in sab.calls if call.get("name")]
    assert len(sab.calls) <= 9


@pytest.mark.parametrize("how", ["health", "unpack", "par", "scan"])
def test_a_download_that_failed_in_nzbget_goes_to_needs_you(evening, nzbget, how):
    evening.at(60, nzbget.set, OUTCOMES[how])

    assert 60 < _until(evening, _needs_you) <= 60 + 45

    assert _needs_you() == TOLD


@pytest.mark.parametrize("folder", [{"CHECK_FOLDER": None}, {"DOWNLOAD_SCAN_INTERVAL": 60}])
def test_a_failure_is_told_without_the_folder_monitor_too(evening, sab, folder):
    vars(runtime.current().config).update(folder)
    evening.at(60, sab.set, "Failed")

    evening.play()

    assert _needs_you() == TOLD
    assert evening.listings == []


def test_an_answer_that_is_wrong_once_is_not_believed(evening, sab):
    evening.at(60, sab.set, "Failed")
    handle, failed = sab.handle, []

    def once(*args, **kwargs):
        answer = handle(*args, **kwargs)
        if sab.jobs["nzo_1"]["state"] == "Failed":
            failed.append(evening.now)
            evening.write("Saga/Saga 001.cbz")
            sab.set("Completed")
        return answer

    sab.handle = once

    assert evening.play(10)
    assert len(failed) == 1
    assert _needs_you() == []


def test_a_job_that_sabnzbd_still_works_on_has_not_failed_yet(evening, sab):
    evening.at(60, sab.jobs["nzo_1"].update, {"state": "Failed", "extra": {"loaded": True}})
    evening.at(600, sab.jobs["nzo_1"].update, {"state": "Completed", "extra": {}})

    evening.play()

    assert _needs_you() == []


def test_a_good_file_whose_script_failed_is_left_to_the_folder_monitor(evening, sab):
    evening.at(60, sab.fail_on_script, "nzo_1", "/config/Downloads/complete/Saga", "tidy.sh")

    evening.play()

    assert _needs_you() == []


def test_a_job_retried_before_it_was_believed_is_not_told(evening, sab):
    """SABnzbd gives it a new id and forgets the old one, as it does when its history is cleared."""
    handle = sab.handle

    def retried(*args, **kwargs):
        answer = handle(*args, **kwargs)
        if sab.jobs.get("nzo_1", {}).get("state") == "Failed":
            sab.jobs.clear()
        return answer

    sab.handle = retried
    evening.at(60, sab.set, "Failed")

    evening.play()

    assert _needs_you() == []


def test_a_client_that_is_down_says_nothing_until_it_is_back(evening, sab):
    evening.at(60, sab.set, "Failed")
    evening.at(50, setattr, sab, "reachable", False)
    evening.at(300, setattr, sab, "reachable", True)

    assert 300 < _until(evening, _needs_you) <= 300 + 6 * MINUTE + 45


def test_failed_download_handling_keeps_the_download(evening, sab):
    """A restart hands it to the handler, which searches again. A closed row would end that."""
    runtime.current().config.FAILED_DOWNLOAD_HANDLING = True
    evening.at(60, sab.set, "Failed")

    evening.play()

    assert _needs_you() == []
    assert journal.read_one("1|sabnzbd")["stage"] == journal.SNATCHED


@pytest.mark.parametrize("meanwhile", ["stopped", "sent again"])
def test_a_late_answer_does_not_touch_what_happened_since(evening, sab, meanwhile):
    """The answer is about the job it was asked about. The row can be another one by now."""
    handle, answers = sab.handle, []

    def slow(*args, **kwargs):
        answer = handle(*args, **kwargs)
        answers.append(sab.jobs["nzo_1"]["state"])
        if answers.count("Failed") == 2:
            journal.record_transition("1|sabnzbd", journal.CANCELLED)
            if meanwhile == "sent again":
                journal.record_transition("1|sabnzbd", journal.RESERVED, issueid="1")
                sab.grab("nzo_2")
        return answer

    sab.handle = slow
    evening.at(60, sab.set, "Failed")

    evening.play()

    stage = journal.CANCELLED if meanwhile == "stopped" else journal.SNATCHED
    assert journal.read_one("1|sabnzbd")["stage"] == stage
    assert _needs_you() == []


def test_nothing_is_recorded_while_maintenance_has_the_downloads(evening, sab, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "acquisition_workers_blocked", True)
    evening.at(60, sab.set, "Failed")
    evening.at(900, setattr, ctx, "acquisition_workers_blocked", False)

    assert 900 < _until(evening, _needs_you) <= 900 + 90


def test_a_database_that_is_busy_does_not_end_the_watch(evening, sab, monkeypatch):
    def locked(*_args):
        raise RuntimeError("locked")

    monkeypatch.setattr(recovery, "terminalize_failed_completion", locked)
    sab.grab("nzo_2", "2")
    evening.at(60, sab.set, "Failed")
    evening.at(300, evening.write, "Saga/Saga 002.cbz")
    evening.at(300, sab.set, "Completed", "nzo_2")

    assert evening.play()


def test_old_failures_are_not_brought_up(evening, sab):
    """Before this, each of these waited for a restart. The first start does those, as every start did."""
    for number in range(2, 302):
        sab.grab("nzo_%d" % number, str(number))
        sab.set("Failed", "nzo_%d" % number)
    old = (datetime.datetime.now() - datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_engine().begin() as conn:
        table = journal.pipeline_journal
        conn.execute(table.update().where(table.c.release_key != "1|sabnzbd").values(updated_date=old))
    evening.at(60, sab.set, "Failed")

    evening.play()

    assert _needs_you() == TOLD
    assert {call["nzo_ids"] for call in sab.calls} == {"nzo_1"}


@pytest.mark.parametrize("remove", [False, True])
def test_the_setting_to_remove_failed_jobs_from_sabnzbd_is_followed(evening, sab, remove):
    runtime.current().config.SAB_REMOVE_FAILED = remove
    evening.at(60, sab.set, "Failed")

    evening.play()

    assert _needs_you() == TOLD
    assert ("nzo_1" in sab.jobs) is not remove


# --- torrent clients ----------------------------------------------------------


class _Qbittorrent:
    """What the watch reads from qBittorrent, in the Web API's own words."""

    script = False
    progress, state = 0.4, "downloading"

    def connect(self, *_login):
        self.client = SimpleNamespace(app_preferences=lambda: {"autorun_enabled": self.script})
        return self

    def list_torrents(self, _hashes):
        return [{"hash": HASH, "progress": self.progress, "state": self.state}]

    def move(self):
        self.progress, self.state = 1, "moving"

    def finish(self):
        self.progress, self.state = 1, "stalledUP"


class _Transmission:
    script = False
    progress = 40.0

    def connect(self, *_login):
        self.conn = SimpleNamespace(get_session=lambda: {"script-torrent-done-enabled": self.script})
        return self.conn

    def list_progress(self, _hashes):
        return [SimpleNamespace(hashString=HASH, progress=self.progress, status="downloading", error=0)]

    def finish(self):
        self.progress = 100.0


class _Deluge:
    script = False
    finished, state = False, "Downloading"

    def connect(self, *_login):
        self.client = self
        return self

    def call(self, method, *_args):
        if method == "core.get_enabled_plugins":
            return ["Label", "Execute"] if self.script else ["Label"]
        return {"state": self.state, "is_finished": self.finished, "progress": 100.0 if self.finished else 40.0}

    def move(self):
        self.finished, self.state = True, "Moving"

    def finish(self):
        self.finished, self.state = True, "Seeding"


_TORRENT_CLIENTS = {
    "qbittorrent": (qbittorrent, _Qbittorrent),
    "transmission": (transmission, _Transmission),
    "deluge": (deluge, _Deluge),
}


@pytest.fixture
def torrent(evening, monkeypatch):
    def start(route):
        module, fake = _TORRENT_CLIENTS[route]
        client = fake()
        monkeypatch.setattr(module, "TorrentClient", lambda: client)
        _configure(evening, monkeypatch)
        _grab(route, hash=HASH)
        return client

    return start


@pytest.mark.parametrize("route", _TORRENT_CLIENTS)
def test_a_finished_torrent_is_still_imported_within_seconds(evening, torrent, route):
    client = torrent(route)
    evening.at(95, evening.write, "Saga 001.cbz")
    evening.at(95, client.finish)

    assert 105 <= evening.play(10)[0] <= 125


@pytest.mark.parametrize("route", _TORRENT_CLIENTS)
def test_a_torrent_client_that_starts_a_script_is_left_to_the_interval(evening, torrent, route):
    """None of them says how long the script takes."""
    client = torrent(route)
    client.script = True
    evening.at(95, evening.write, "Saga 001.cbz")
    evening.at(95, client.finish)

    assert evening.play() == []


@pytest.mark.parametrize("route", ["qbittorrent", "deluge"])
def test_a_torrent_that_is_being_moved_is_left_alone(evening, torrent, route):
    client = torrent(route)
    evening.at(50, client.move)
    evening.at(50, evening.write, "Saga 001.cbz")
    evening.at(500, client.finish)

    assert 500 < evening.play(20)[0] <= 550


@pytest.mark.parametrize("route", ["rtorrent", "utorrent"])
def test_a_client_that_cannot_tell_is_left_to_the_interval(evening, monkeypatch, route):
    _configure(evening, monkeypatch)
    _grab(route, hash=HASH)
    evening.at(50, evening.write, "Saga 001.cbz")

    assert evening.play() == []
    assert len(evening.listings) == 1


def test_a_grab_the_client_has_no_name_for_is_not_asked_about(monkeypatch):
    monkeypatch.setattr(client_state, "requests", None)

    assert client_state.ask("sabnzbd", [""]) == {"": client_state.UNCLEAR}
