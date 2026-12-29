#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The Deluge adapter reads what a Deluge 2 daemon sends.

The real ``deluge-client`` package runs in every test, and only its socket is
replaced. ``Daemon`` speaks the wire protocol, where text and bytes look the
same, so a reply arrives as the package decodes it.
"""

import os
import struct
import zlib
from types import SimpleNamespace

import pytest
from deluge_client.rencode import dumps, loads

from comicarr.app.common.torrent_hash import info_hash
from comicarr.app.core import runtime
from comicarr.app.downloads.torrent import monitor
from comicarr.app.downloads.torrent.clients import deluge
from comicarr.app.search import service

HASH = "0123456789abcdef0123456789abcdef01234567"
RPC_RESPONSE, RPC_ERROR = 1, 2


class Daemon:
    """The daemon's end of the client's socket."""

    def __init__(self):
        self.torrents = {}
        self.calls = []
        self.framed = False
        self.replies = b""

    def add(self, name="Saga 001.cbz", save_path="/downloads", finished=True):
        self.torrents[HASH] = {
            "hash": HASH,
            "name": name,
            "save_path": save_path,
            "move_completed_path": save_path,
            "files": [{"path": name, "size": 5}],
            "label": "comics",
            "is_finished": finished,
            "paused": False,
            "total_size": 5,
            "active_time": 1,
        }
        return HASH

    def answer(self, method, *args):
        if method == "daemon.login":
            return 10
        if method in ("daemon.info", "core.get_libtorrent_version"):
            return "2.2.0"
        if method == "core.get_torrent_status":
            return self.torrents.get(args[0], {})
        if method in ("core.add_torrent_magnet", "core.add_torrent_file"):
            return self.add()
        if method in ("core.pause_torrent", "core.resume_torrent"):
            return None
        raise AttributeError("RPC call on invalid function: %s" % method)

    def connect(self, address):
        pass

    def send(self, data):
        try:
            body = zlib.decompress(data)
        except zlib.error:
            # A header. The client first tries two older protocols, which
            # Deluge 2 does not answer.
            self.framed = data[0] == 1
            return
        if not self.framed:
            return
        self.framed = False
        ((request_id, method, args, _kwargs),) = loads(body, decode_utf8=True)
        self.calls.append(method)
        try:
            reply = (RPC_RESPONSE, request_id, self.answer(method, *args))
        except AttributeError as e:
            reply = (RPC_ERROR, request_id, "AttributeError", e.args, {}, "traceback")
        packed = zlib.compress(dumps(reply))
        self.replies += struct.pack("!BI", 1, len(packed)) + packed

    def recv(self, size):
        data, self.replies = self.replies[:size], self.replies[size:]
        return data


@pytest.fixture
def daemon(monkeypatch):
    daemon = Daemon()
    monkeypatch.setattr(
        deluge.DelugeRPCClient, "_create_socket", lambda self, **_options: setattr(self, "_socket", daemon)
    )
    for flag in ("use_rtorrent", "use_qbittorrent", "use_transmission", "use_utorrent"):
        monkeypatch.setattr(runtime.current(), flag, False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_deluge", True, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            DELUGE_HOST="deluge:58846",
            DELUGE_USERNAME="user",
            DELUGE_PASSWORD="password",
            DELUGE_DOWNLOAD_DIRECTORY=None,
            DELUGE_DONE_DIRECTORY=None,
            DELUGE_PAUSE=None,
            DELUGE_LABEL="comics",
            LOCAL_TORRENT_PP=True,
        ),
        raising=False,
    )
    return daemon


def _connected():
    client = deluge.TorrentClient()
    assert client.connect("deluge:58846", "user", "password") is client.conn
    return client


@pytest.mark.parametrize("finished", [True, False])
def test_probe_reads_the_state_name_and_files(daemon, finished):
    daemon.add(finished=finished)

    result = monitor.probe(HASH)

    assert result["found"] is True
    assert result["completed"] is finished
    assert result["name"] == "Saga 001.cbz"
    assert result["files"] == ["/downloads/Saga 001.cbz"]
    assert result["label"] == "comics"


def test_a_torrent_that_deluge_does_not_have_is_absent(daemon):
    result = monitor.probe(HASH)

    assert (result["reachable"], result["found"]) == (True, False)


def test_an_added_magnet_is_reported_with_its_hash(daemon):
    result = _connected().load_torrent("magnet:?xt=urn:btih:" + HASH)

    assert result["hash"] == HASH
    assert result["folder"] == "/downloads"
    assert result["name"] == "Saga 001.cbz"
    # The label plugin is off in this daemon. Its error must not undo the add.
    assert "label.set_torrent" in daemon.calls


def test_an_added_torrent_file_is_reported_with_its_hash(daemon, tmp_path):
    path = tmp_path / "saga.torrent"
    path.write_bytes(b"d4:infod6:lengthi5e4:name12:Saga 001.cbz12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"ee")

    result = _connected().load_torrent(str(path))

    assert result["hash"] == HASH
    assert daemon.calls.count("core.add_torrent_file") == 1


def test_a_finished_torrent_with_a_name_that_is_not_utf8_is_copied(daemon, tmp_path):
    """Deluge 1 can send such a name. The torrent must not look deleted."""
    name = b"caf\xe9.cbz"
    source = os.path.join(os.fsencode(tmp_path), name)
    with open(source, "wb") as handle:
        handle.write(b"comic")
    daemon.add(name=name, save_path=str(tmp_path))

    result = service.torrentinfo(torrent_hash=HASH, download=True)

    assert result["snatch_status"] == "MONITOR COMPLETE"
    assert result["copied_filepath"] != result["files"][0]
    assert os.path.exists(result["copied_filepath"])


def test_connection_test_reports_versions_as_text(daemon):
    result = deluge.TorrentClient().connect("deluge:58846", "user", "password", test=True)

    assert result == {"status": True, "daemon_version": "2.2.0", "libtorrent_version": "2.2.0"}


def test_a_torrent_deluge_already_has_is_followed(daemon, tmp_path):
    """#1904"""
    path = tmp_path / "saga.torrent"
    data = b"d4:infod6:lengthi5e4:name12:Saga 001.cbz12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"ee"
    path.write_bytes(data)
    known = info_hash(data).lower()
    daemon.torrents[known] = {**daemon.torrents[daemon.add()], "hash": known}

    result = _connected().load_torrent(str(path))

    assert result["hash"] == known
    assert "core.add_torrent_file" not in daemon.calls
    assert "label.set_torrent" not in daemon.calls
