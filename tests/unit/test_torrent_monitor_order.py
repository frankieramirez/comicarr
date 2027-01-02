#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The torrent monitor finds a finished torrent behind unfinished ones.

Each test runs the real ``worker_main`` loop, probe and qBittorrent adapter
against ``FakeQbittorrent``. Pauses take no time, so the order of the probes
is what counts: on a real server each unfinished one costs five seconds.
"""

import queue
from types import SimpleNamespace

import pytest

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import metadata
from comicarr.app.downloads import journal, service
from comicarr.app.downloads.torrent import monitor as torrent_monitor
from comicarr.app.downloads.torrent.clients import qbittorrent


def _hash(number):
    return "%040x" % number


class FakeQbittorrent:
    def __init__(self, save_path):
        self.save_path = save_path
        self.progress = {}
        self.wrongly_finished = ()
        self.requests = 0
        self.down = False
        self.list_error = None

    def auth_log_in(self, username, password):
        self.requests += 1
        if self.down:
            raise ConnectionError("connection refused")

    def torrents_info(self, torrent_hashes):
        self.requests += 1
        probed, *waiting = [int(torrent_hash, 16) for torrent_hash in torrent_hashes.split("|")]
        if waiting and self.list_error:
            raise self.list_error
        progress = {**self.progress, **{number: 1 for number in self.wrongly_finished if number != probed}}
        return [
            {
                "hash": _hash(number),
                "progress": progress[number],
                "save_path": str(self.save_path),
                "name": str(number),
            }
            for number in (probed, *waiting)
            if number in progress
        ]

    def torrents_files(self, torrent_hash):
        self.requests += 1
        return [{"name": "%s.cbz" % torrent_hash}]


class Monitor:
    def __init__(self, client):
        self.client = client
        self.queue = queue.Queue()
        self.probes = []
        self.after = {}
        self.pauses = 0
        self.handed_over = []

    def add_torrents(self, count):
        for number in range(1, count + 1):
            self.client.progress[number] = 0.5
            self.queue.put(
                {
                    "hash": _hash(number).upper(),
                    "issueid": "i%d" % number,
                    "comicid": "c1",
                    "provider": "indexer",
                    "nzbname": "Example Comic %03d" % number,
                    "journal_release_key": "i%d|indexer|%d" % (number, number),
                }
            )

    def finish(self, *numbers):
        for number in numbers:
            (self.client.save_path / f"{_hash(number)}.cbz").write_bytes(b"synthetic comic")
            self.client.progress[number] = 1

    def after_probe(self, count, action):
        self.after[count] = action

    def run(self, probes):
        """Run the worker until it has made ``probes`` probes. Returns what it probed, in order."""
        self.after_probe(probes, self.stop)
        service.worker_main(self.queue)
        return self.probes

    def stop(self):
        with self.queue.mutex:
            self.queue.queue.appendleft("exit")

    def pause(self, _seconds):
        self.pauses += 1

    def left(self):
        return sorted(int(item["hash"], 16) for item in list(self.queue.queue))


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    monkeypatch.setattr(
        ctx,
        "config",
        SimpleNamespace(
            LOCAL_TORRENT_PP=True,
            QBITTORRENT_HOST="http://qbittorrent.test",
            QBITTORRENT_USERNAME="user",
            QBITTORRENT_PASSWORD="password",
        ),
        raising=False,
    )
    for flag in ("use_rtorrent", "use_deluge", "use_transmission", "use_utorrent"):
        monkeypatch.setattr(ctx, flag, False, raising=False)
    monkeypatch.setattr(ctx, "use_qbittorrent", True, raising=False)
    save_path = tmp_path / "downloads"
    save_path.mkdir()
    client = FakeQbittorrent(save_path)
    running = Monitor(client)
    probe = torrent_monitor.probe

    def counted_probe(torrent_hash, waiting=()):
        result = probe(torrent_hash, waiting)
        running.probes.append(int(torrent_hash, 16))
        running.after.pop(len(running.probes), lambda: None)()
        return result

    monkeypatch.setattr(torrent_monitor, "probe", counted_probe)
    monkeypatch.setattr(service.pacing, "stopped_within", running.pause)
    monkeypatch.setattr(qbittorrent, "Client", lambda _host: client)
    handed = SimpleNamespace(put=lambda item: running.handed_over.append(item["issueid"]))
    monkeypatch.setattr(ctx, "pp_queue", handed, raising=False)
    yield running
    db.shutdown_engine()


def test_a_finished_torrent_is_not_behind_200_unfinished_ones(monitor):
    monitor.add_torrents(200)
    monitor.after_probe(3, lambda: monitor.finish(150))

    assert monitor.run(probes=10) == [1, 2, 3, 4, 150, 5, 6, 7, 8, 9]

    assert monitor.handed_over == ["i150"]
    assert monitor.left() == [number for number in range(1, 201) if number != 150]


def test_the_client_gets_the_same_requests_at_the_same_pace(monitor):
    """A login, a status and a file list for each probe; a pause after each unfinished torrent."""
    monitor.add_torrents(20)
    monitor.after_probe(2, lambda: monitor.finish(7, 13))

    monitor.run(probes=30)

    assert monitor.client.requests == 3 * 30
    assert monitor.pauses == 28


def test_torrents_finishing_together_are_each_handed_over_once(monitor):
    monitor.add_torrents(20)
    monitor.after_probe(2, lambda: monitor.finish(7, 13))

    assert monitor.run(probes=30)[:6] == [1, 2, 3, 7, 13, 4]

    assert monitor.handed_over == ["i7", "i13"]
    for number in (7, 13):
        assert journal.read_one("i%d|indexer|%d" % (number, number))["stage"] == journal.DOWNLOADED


def test_a_client_that_is_wrong_about_a_torrent_does_not_hold_up_the_others(monitor):
    monitor.add_torrents(6)
    monitor.client.wrongly_finished = (4, 5)

    assert monitor.run(probes=20) == [1, 4, 5, 2, 3, 6] + [1, 4, 5, 2, 3, 6] * 2 + [1, 4]
    assert monitor.handed_over == []


def test_a_finished_torrent_that_is_sent_round_again_takes_turns(monitor):
    """With local post-processing off, a finished torrent stays in the queue."""
    runtime.current().config.LOCAL_TORRENT_PP = False
    monitor.add_torrents(5)
    monitor.finish(3)

    assert monitor.run(probes=11) == [1, 3, 2, 4, 5, 1, 3, 2, 4, 5, 1]
    assert monitor.handed_over == []


@pytest.mark.parametrize("error", [ConnectionError("reset"), KeyError("torrents"), ValueError("not json")])
def test_the_order_is_unchanged_when_the_client_cannot_list(monitor, error):
    monitor.add_torrents(6)
    monitor.finish(5)
    monitor.client.list_error = error

    assert monitor.run(probes=8) == [1, 2, 3, 4, 5, 6, 1, 2]
    assert monitor.handed_over == ["i5"]
    assert monitor.left() == [1, 2, 3, 4, 6]


def test_no_torrent_is_lost_while_the_client_is_down(monitor):
    monitor.add_torrents(6)
    monitor.after_probe(2, lambda: setattr(monitor.client, "down", True))

    def back():
        monitor.client.down = False
        monitor.finish(6)

    monitor.after_probe(9, back)

    assert monitor.run(probes=12) == [1, 2, 3, 4, 5, 6, 1, 2, 3, 4, 6, 5]
    assert monitor.handed_over == ["i6"]
    assert monitor.left() == [1, 2, 3, 4, 5]


def test_a_torrent_deleted_in_the_client_fails_as_before(monitor):
    monitor.add_torrents(4)
    del monitor.client.progress[3]

    assert monitor.run(probes=7) == [1, 2, 3, 4, 1, 2, 4]

    assert journal.read_one("i3|indexer|3")["fail_reason"].startswith("torrent_hash_not_in_client")
    assert monitor.left() == [1, 2, 4]


def test_the_order_is_unchanged_once_a_shutdown_is_waiting(monitor):
    monitor.add_torrents(4)
    monitor.finish(4)
    monitor.queue.put("exit")

    service.worker_main(monitor.queue)

    assert monitor.probes == [1, 2, 3, 4]
    assert monitor.left() == [1, 2, 3]
