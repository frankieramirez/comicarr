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
from collections import Counter
from types import SimpleNamespace

import pytest

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import metadata
from comicarr.app.downloads import journal, service
from comicarr.app.downloads.torrent.clients import qbittorrent


def _hash(number):
    return "%040x" % number


class FakeQbittorrent:
    def __init__(self):
        self.progress = {}
        self.probes = []
        self.lists = 0
        self.after = {}
        self.down = False
        self.list_error = None

    def auth_log_in(self, username, password):
        if self.down:
            raise ConnectionError("connection refused")

    def torrents_info(self, torrent_hashes):
        hashes = [int(torrent_hash, 16) for torrent_hash in torrent_hashes.split("|")]
        if len(hashes) > 1:
            self.lists += 1
            if self.list_error:
                raise self.list_error
        rows = [
            {"hash": _hash(number), "progress": self.progress[number], "save_path": "/downloads", "name": str(number)}
            for number in hashes
            if number in self.progress
        ]
        if len(hashes) == 1:
            self.probes.append(hashes[0])
            self.after.pop(len(self.probes), lambda: None)()
        return rows

    def torrents_files(self, torrent_hash):
        return [{"name": "%s.cbz" % torrent_hash}]


class Monitor:
    def __init__(self, client):
        self.client = client
        self.queue = queue.Queue()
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
        self.client.progress.update(dict.fromkeys(numbers, 1))

    def after_probe(self, count, action):
        self.client.after[count] = action

    def run(self, probes):
        """Run the worker until it has made ``probes`` probes."""
        self.after_probe(probes, lambda: self.queue.put("exit"))
        service.worker_main(self.queue)
        return self.client.probes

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
    client = FakeQbittorrent()
    monkeypatch.setattr(qbittorrent, "Client", lambda _host: client)
    monkeypatch.setattr(service, "IN_PROGRESS_POLL_SECONDS", 0)
    monkeypatch.setattr(service, "_monitor_outage_delay", lambda _attempt: 0)
    running = Monitor(client)
    handed = SimpleNamespace(put=lambda item: running.handed_over.append(item["issueid"]))
    monkeypatch.setattr(ctx, "pp_queue", handed, raising=False)
    yield running
    db.shutdown_engine()


def test_a_finished_torrent_is_not_behind_200_unfinished_ones(monitor):
    monitor.add_torrents(200)
    monitor.after_probe(3, lambda: monitor.finish(150))

    assert monitor.run(probes=10) == [1, 2, 3, 150, 4, 5, 6, 7, 8, 9]

    assert monitor.handed_over == ["i150"]
    assert monitor.left() == [number for number in range(1, 201) if number != 150]
    # One list for each unfinished torrent that was probed.
    assert monitor.client.lists == 9


def test_torrents_finishing_together_are_each_handed_over_once(monitor):
    monitor.add_torrents(20)
    monitor.after_probe(2, lambda: monitor.finish(7, 13))

    assert monitor.run(probes=30)[:5] == [1, 2, 7, 13, 3]

    assert monitor.handed_over == ["i7", "i13"]
    for number in (7, 13):
        assert journal.read_one("i%d|indexer|%d" % (number, number))["stage"] == journal.DOWNLOADED


def test_a_torrent_that_finishes_right_after_its_probe_is_next(monitor):
    """The client lists it as finished, but the probe just before said it was not."""
    monitor.add_torrents(20)
    monitor.after_probe(1, lambda: monitor.finish(1))

    assert monitor.run(probes=5) == [1, 2, 1, 3, 4]
    assert monitor.handed_over == ["i1"]


def test_finished_torrents_that_are_sent_round_again_take_turns(monitor):
    """With local post-processing off, a finished torrent stays in the queue."""
    runtime.current().config.LOCAL_TORRENT_PP = False
    monitor.add_torrents(5)
    monitor.finish(3)

    assert monitor.run(probes=11) == [1, 3, 2, 4, 5, 1, 3, 2, 4, 5, 1]
    assert monitor.handed_over == []


def test_the_pause_stays_when_a_finished_torrent_is_sent_round_again(monitor):
    """Otherwise a whole queue of them would be probed in one burst."""
    monitor.add_torrents(3)
    monitor.finish(1, 2, 3)
    first = monitor.queue.get()

    assert service._bring_forward_finished(monitor.queue, first, {"completed": True}) is False


@pytest.mark.parametrize("error", [ConnectionError("reset"), KeyError("torrents"), ValueError("not json")])
def test_the_order_is_unchanged_when_the_client_cannot_list(monitor, error):
    monitor.add_torrents(6)
    monitor.finish(5)
    monitor.client.list_error = error

    assert monitor.run(probes=8)[:8] == [1, 2, 3, 4, 5, 6, 1, 2]
    assert monitor.handed_over == ["i5"]
    assert monitor.left() == [1, 2, 3, 4, 6]


def test_no_torrent_is_lost_while_the_client_is_down(monitor):
    monitor.add_torrents(6)
    monitor.after_probe(2, lambda: setattr(monitor.client, "down", True))
    attempts = Counter()
    log_in = monitor.client.auth_log_in

    def flaky(username, password):
        attempts["logins"] += 1
        if attempts["logins"] == 12:
            monitor.client.down = False
            monitor.finish(6)
        log_in(username, password)

    monitor.client.auth_log_in = flaky

    monitor.run(probes=12)

    assert monitor.handed_over == ["i6"]
    assert monitor.left() == [1, 2, 3, 4, 5]


def test_a_torrent_deleted_in_the_client_fails_as_before(monitor):
    monitor.add_torrents(4)
    del monitor.client.progress[3]

    assert monitor.run(probes=7)[:7] == [1, 2, 3, 4, 1, 2, 4]

    assert journal.read_one("i3|indexer|3")["fail_reason"].startswith("torrent_hash_not_in_client")
    assert monitor.left() == [1, 2, 4]


def test_a_single_torrent_adds_no_list_call(monitor):
    monitor.add_torrents(1)
    monitor.after_probe(4, lambda: monitor.finish(1))

    assert monitor.run(probes=5) == [1] * 5
    assert monitor.handed_over == ["i1"]
    assert monitor.client.lists == 0


def test_shutdown_does_not_wait_behind_unfinished_torrents(monitor):
    monitor.add_torrents(50)

    assert monitor.run(probes=3) == [1, 2, 3]
    assert monitor.left() == list(range(1, 51))
