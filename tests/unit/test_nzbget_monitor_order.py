#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The NZB monitor finds a finished NZBGet job behind unfinished ones.

Each test runs the real ``nzb_monitor`` loop against ``FakeNzbget``. Only
``sleep`` is replaced: it moves a counter that decides what NZBGet reports.
"""

import queue
import socket
import types
from collections import Counter
from pathlib import Path

import pytest

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import metadata
from comicarr.app.downloads import journal, nzbget, service
from tests.fakes import pipeline
from tests.fakes.nzbget import FakeNzbget


class Monitor:
    def __init__(self, fake):
        self.fake = fake
        self.now = 0.0
        self.events = []
        self.handed_over = []

    def add_jobs(self, count):
        for nzbid in range(1, count + 1):
            name = "Example Comic %03d" % nzbid
            self.fake.jobs[nzbid] = {
                "name": name,
                "filename": name + ".nzb",
                "category": "comics",
                "state": "QUEUED",
            }
            pipeline.write_download(Path(self.fake.remote_dest(nzbid)) / (name + ".cbz"))
            runtime.current().nzb_queue.put(
                {
                    "NZBID": nzbid,
                    "issueid": "i%d" % nzbid,
                    "comicid": "c1",
                    "download_info": {"provider": "indexer", "id": "n%d" % nzbid},
                    "journal_release_key": "i%d|indexer|%s" % (nzbid, name),
                    "clientmode": "nzbget",
                }
            )

    def at(self, when, action):
        self.events.append((when, action))

    def sleep(self, seconds):
        self.now += seconds
        for event in sorted((e for e in self.events if e[0] <= self.now), key=lambda e: e[0]):
            self.events.remove(event)
            event[1]()

    def run_until(self, when):
        self.at(when, lambda: runtime.current().nzb_queue.put("exit"))
        service.nzb_monitor(runtime.current().nzb_queue)

    def noticed(self):
        return {item["issueid"]: when for item, when in self.handed_over}

    def requests(self):
        return Counter(call["method"] for call in self.fake.calls)


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    fake = FakeNzbget(main_dir=str(tmp_path / "nzbget")).install(monkeypatch)
    monkeypatch.setattr(
        ctx,
        "config",
        pipeline.default_config(
            NZBGET_HOST=fake.host,
            NZBGET_PORT=fake.port,
            NZBGET_USERNAME=fake.username,
            NZBGET_PASSWORD=fake.password,
            NZBGET_CLIENT_POST_PROCESSING=True,
        ),
        raising=False,
    )
    monkeypatch.setattr(ctx, "use_nzbget", True, raising=False)
    monkeypatch.setattr(ctx, "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(ctx, "nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(ctx, "return_nzb_queue", queue.Queue(), raising=False)
    running = Monitor(fake)
    handed = types.SimpleNamespace(put=lambda item: running.handed_over.append((item, running.now)))
    monkeypatch.setattr(ctx, "pp_queue", handed, raising=False)
    # The monitor's own clock only: a thread another test left behind would move it too.
    own = types.SimpleNamespace(**{**vars(service.pacing), "stopped_within": running.sleep})
    monkeypatch.setattr(service, "pacing", own)
    yield running
    db.shutdown_engine()


def test_a_finished_job_is_not_behind_200_unfinished_ones(monitor):
    monitor.add_jobs(200)
    monitor.at(100, lambda: monitor.fake.complete(150))

    monitor.run_until(200)

    assert monitor.noticed() == {"i150": 100}
    assert runtime.current().nzb_queue.qsize() == 199
    # One look every ten seconds, as for a single job. The finished job adds its
    # own, and one more because the monitor then goes on without a wait.
    assert monitor.requests() == {"listgroups": 21 + 2, "history": 1}


def test_two_jobs_finishing_together_are_each_handed_over_once(monitor):
    monitor.add_jobs(20)

    def finish():
        monitor.fake.complete(7)
        monitor.fake.fail(13, "par")

    monitor.at(50, finish)

    monitor.run_until(150)

    assert [(item["issueid"], item["failed"], when) for item, when in monitor.handed_over] == [
        ("i7", False, 50),
        ("i13", True, 50),
    ]
    for item, _when in monitor.handed_over:
        assert journal.read_one(item["journal_release_key"])["stage"] == journal.DOWNLOADED


def test_jobs_deleted_in_nzbget_do_not_add_requests_or_hold_up_others(monitor):
    monitor.add_jobs(20)
    for nzbid in (3, 4):
        monitor.fake.forget(nzbid)
    monitor.at(600, lambda: monitor.fake.complete(18))

    monitor.run_until(1220)

    assert monitor.noticed()["i18"] <= 620
    # A round is ten seconds for each unfinished job and five for each deleted
    # one, which NZBGet is asked about twice.
    rounds = 1220 / (17 * 10 + 2 * 5)
    assert monitor.requests()["history"] <= rounds * 2 + 3
    left = {item["NZBID"] for item in list(runtime.current().nzb_queue.queue)}
    assert {3, 4} <= left and len(left) == 19


def test_every_job_is_kept_and_finished_ones_are_found_after_an_outage(monitor, monkeypatch):
    monitor.add_jobs(30)
    answer = monitor.fake._rpc_listgroups

    def refuse(*_args):
        raise ConnectionRefusedError("nzbget is down")

    monitor.at(30, lambda: setattr(monitor.fake, "_rpc_listgroups", refuse))
    monitor.at(400, lambda: monitor.fake.complete(25))
    monitor.at(500, lambda: setattr(monitor.fake, "_rpc_listgroups", answer))

    monitor.run_until(600)

    assert set(monitor.noticed()) == {"i25"}
    assert monitor.noticed()["i25"] <= 515
    assert runtime.current().nzb_queue.qsize() == 29


def test_shutdown_does_not_wait_behind_unfinished_jobs(monitor):
    monitor.add_jobs(50)

    monitor.run_until(30)

    assert monitor.now == 30
    assert runtime.current().nzb_queue.qsize() == 50


def test_one_unfinished_job_is_checked_as_often_as_before(monitor):
    monitor.add_jobs(1)
    monitor.at(65, lambda: monitor.fake.complete(1))

    monitor.run_until(100)

    assert monitor.noticed() == {"i1": 70}
    assert monitor.requests() == {"listgroups": 8, "history": 1}


@pytest.fixture
def silent_server(monkeypatch):
    """A port that accepts connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setattr(
            runtime.current(),
            "config",
            pipeline.default_config(
                NZBGET_HOST="http://127.0.0.1",
                NZBGET_PORT=str(server.getsockname()[1]),
                NZBGET_USERNAME="nzbget",
                NZBGET_PASSWORD="fake-nzbget-pass",
            ),
            raising=False,
        )
        yield server


def test_a_silent_nzbget_does_not_hold_the_monitor_forever(silent_server):
    client = nzbget.NZBGet(timeout=0.1)

    assert client.processor({"NZBID": 1}) == {"status": False, "unreachable": True}
    with pytest.raises(TimeoutError) as raised:
        client.historycheck({"NZBID": 1})
    assert service._is_transient_monitor_error(raised.value)


@pytest.mark.parametrize("host", ["http://nzbget.test", "https://nzbget.test"])
def test_only_status_calls_have_a_timeout(silent_server, host):
    runtime.current().config.NZBGET_HOST = host

    timed = nzbget.NZBGet(timeout=nzbget.STATUS_TIMEOUT).server("transport")
    default = nzbget.NZBGet().server("transport")

    assert timed.make_connection("nzbget.test").timeout == nzbget.STATUS_TIMEOUT
    assert type(timed.make_connection("nzbget.test")) is type(default.make_connection("nzbget.test"))
    assert default.make_connection("nzbget.test").timeout is not nzbget.STATUS_TIMEOUT
