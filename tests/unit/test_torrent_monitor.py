#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""One normalised torrent snapshot for all five clients.

The distinction under test is unreachable (the client did not answer) versus
absent (it answered and does not hold this hash). Collapsing them makes recovery
abandon a live download, and every adapter reports a connection failure as a
*truthy* {"status": False} mapping, so the obvious `if not connect(...)` check
does not catch it.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec, patch

import pytest
import transmission_rpc

from comicarr.app.core import runtime
from comicarr.app.downloads.torrent import monitor

ROUTE_FLAGS = ("use_rtorrent", "use_deluge", "use_qbittorrent", "use_transmission", "use_utorrent")


@pytest.fixture(autouse=True)
def _clients_off(monkeypatch):
    for flag in ROUTE_FLAGS:
        monkeypatch.setattr(runtime.current(), flag, False, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            DELUGE_HOST="d",
            DELUGE_USERNAME="u",
            DELUGE_PASSWORD="p",
            QBITTORRENT_HOST="q",
            QBITTORRENT_USERNAME="u",
            QBITTORRENT_PASSWORD="p",
            TRANSMISSION_HOST="t",
            TRANSMISSION_USERNAME="u",
            TRANSMISSION_PASSWORD="p",
            UTORRENT_HOST="ut",
            UTORRENT_USERNAME="u",
            UTORRENT_PASSWORD="p",
        ),
        raising=False,
    )


def _use(monkeypatch, flag):
    monkeypatch.setattr(runtime.current(), flag, True, raising=False)


def _spec_client(module_path):
    real = importlib.import_module(module_path).TorrentClient
    return create_autospec(real, instance=True)


class TestConfiguredRoute:
    @pytest.mark.parametrize(
        ("flag", "route"),
        [
            ("use_rtorrent", "rtorrent"),
            ("use_deluge", "deluge"),
            ("use_qbittorrent", "qbittorrent"),
            ("use_transmission", "transmission"),
            ("use_utorrent", "utorrent"),
        ],
    )
    def test_each_client_is_recognised(self, monkeypatch, flag, route):
        _use(monkeypatch, flag)

        assert monitor.configured_route() == route

    def test_a_watch_folder_has_nothing_to_poll(self):
        assert monitor.configured_route() is None

    def test_probe_without_a_client_is_unreachable_not_absent(self):
        result = monitor.probe("abc")

        assert result["reachable"] is False
        assert result["found"] is False


class TestConnectionFailuresAreUnreachable:
    """Every adapter returns a truthy {"status": False} on failure."""

    @pytest.mark.parametrize(
        ("flag", "module_path"),
        [
            ("use_deluge", "comicarr.app.downloads.torrent.clients.deluge"),
            ("use_qbittorrent", "comicarr.app.downloads.torrent.clients.qbittorrent"),
            ("use_transmission", "comicarr.app.downloads.torrent.clients.transmission"),
            ("use_utorrent", "comicarr.app.downloads.torrent.clients.utorrent"),
        ],
    )
    def test_a_dead_client_is_never_reported_absent(self, monkeypatch, flag, module_path):
        _use(monkeypatch, flag)
        client = MagicMock()
        client.connect.return_value = {"status": False, "error": "connection refused"}

        with patch("%s.TorrentClient" % module_path, return_value=client):
            result = monitor.probe("abc123")

        assert result["reachable"] is False, "a client outage must not read as 'torrent gone'"
        assert result["found"] is False

    def test_an_adapter_that_raises_is_unreachable(self, monkeypatch):
        _use(monkeypatch, "use_deluge")
        client = MagicMock()
        client.connect.side_effect = RuntimeError("boom")

        with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        assert result["reachable"] is False


class TestAbsence:
    def test_a_deluge_rpc_failure_after_connect_is_unreachable_not_absent(self, monkeypatch):
        """deluge.get_torrent() swallows every RPC exception and returns False.

        Taking that as proof of absence lets recovery mark a live download
        failed on nothing worse than a daemon hiccup, so the probe re-checks
        that the daemon is still answering before calling the torrent gone.
        """
        _use(monkeypatch, "use_deluge")
        client = MagicMock()
        client.connect.return_value = object()
        client.get_torrent.return_value = False
        client.conn.call.side_effect = ConnectionResetError("daemon went away")

        with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        assert result["reachable"] is False, "a mid-RPC outage must not read as 'torrent gone'"
        assert result["found"] is False

    def test_a_deluge_daemon_that_still_answers_confirms_absence(self, monkeypatch):
        _use(monkeypatch, "use_deluge")
        client = MagicMock()
        client.connect.return_value = object()
        client.get_torrent.return_value = False
        client.conn.call.return_value = "2.1.1"

        with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        assert result["reachable"] is True
        assert result["found"] is False


class TestNormalisation:
    def test_deluge_fields_are_mapped_and_paths_absolute(self, monkeypatch):
        _use(monkeypatch, "use_deluge")
        client = MagicMock()
        client.connect.return_value = object()
        client.get_torrent.return_value = {
            "name": "Chainsaw Man 165",
            "save_path": "/downloads",
            "is_finished": True,
            "files": [{"path": "Chainsaw Man 165.cbz"}],
            "total_size": 1234,
            "total_uploaded": 10,
            "total_payload_download": 1234,
            "ratio": 0.5,
            "time_added": 111,
        }

        with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        assert result["found"] is True
        assert result["completed"] is True
        assert result["folder"] == "/downloads"
        assert result["files"] == ["/downloads/Chainsaw Man 165.cbz"]
        assert result["total_filesize"] == 1234
        assert result["time_started"] == 111

    def test_qbittorrent_progress_becomes_completed(self, monkeypatch):
        _use(monkeypatch, "use_qbittorrent")
        client = MagicMock()
        client.connect.return_value = object()
        client.list_torrents.return_value = [
            {
                "hash": "abc123",
                "name": "Chainsaw Man 165",
                "save_path": "/downloads",
                "progress": 1,
                "size": 99,
                "uploaded": 1,
                "downloaded": 99,
                "ratio": 0.1,
                "added_on": 222,
                "category": "comics",
            }
        ]
        client.torrent_files.return_value = [{"name": "Chainsaw Man 165.cbz"}]

        with patch("comicarr.app.downloads.torrent.clients.qbittorrent.TorrentClient", return_value=client):
            result = monitor.probe("ABC123")

        assert result["found"] is True
        assert result["completed"] is True
        assert result["files"] == ["/downloads/Chainsaw Man 165.cbz"]
        assert result["label"] == "comics"

    def test_qbittorrent_incomplete_is_not_completed(self, monkeypatch):
        _use(monkeypatch, "use_qbittorrent")
        client = MagicMock()
        client.connect.return_value = object()
        client.list_torrents.return_value = [{"hash": "abc123", "progress": 0.42, "save_path": "/downloads"}]
        client.torrent_files.return_value = []

        with patch("comicarr.app.downloads.torrent.clients.qbittorrent.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        assert result["found"] is True
        assert result["completed"] is False

    @pytest.mark.parametrize(
        ("flag", "module_path"),
        [
            ("use_transmission", "comicarr.app.downloads.torrent.clients.transmission"),
            ("use_utorrent", "comicarr.app.downloads.torrent.clients.utorrent"),
        ],
    )
    def test_two_call_clients_are_resolved_via_find_then_get(self, monkeypatch, flag, module_path):
        """find_torrent returns a vendor handle, not a record; a one-call shim fails."""
        _use(monkeypatch, flag)
        handle = object()
        client = MagicMock()
        client.connect.return_value = object()
        client.find_torrent.return_value = handle
        client.get_torrent.return_value = {
            "name": "Chainsaw Man 165",
            "folder": "/downloads",
            "completed": True,
            "files": ["/downloads/Chainsaw Man 165.cbz"],
        }

        with patch("%s.TorrentClient" % module_path, return_value=client):
            result = monitor.probe("abc123")

        client.get_torrent.assert_called_once_with(handle)
        assert result["found"] is True
        assert result["completed"] is True

    def test_utorrent_missing_fields_are_none_not_absent_keys(self, monkeypatch):
        """uTorrent reports no size, ratio or timing; callers still read them."""
        _use(monkeypatch, "use_utorrent")
        client = MagicMock()
        client.connect.return_value = object()
        client.find_torrent.return_value = object()
        client.get_torrent.return_value = {
            "hash": "abc123",
            "name": "Chainsaw Man 165",
            "folder": "/downloads",
            "completed": False,
            "files": [],
            "label": "",
        }

        with patch("comicarr.app.downloads.torrent.clients.utorrent.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        for field in ("total_filesize", "upload_total", "download_total", "ratio", "time_started"):
            assert result[field] is None


class TestPauseCapability:
    """Pause/resume against *spec'd* adapters.

    A bare MagicMock accepts any argument, so it agrees with the code even when
    the real adapter would not -- which is exactly how the Transmission
    signature mismatch below stayed green. create_autospec pins each adapter's
    real signature, so what these tests assert is what the client receives.
    """

    def test_clients_without_a_pause_api_report_it(self):
        assert "qbittorrent" not in monitor.PAUSABLE_ROUTES
        assert "rtorrent" not in monitor.PAUSABLE_ROUTES

    def test_pause_is_false_when_unsupported(self, monkeypatch):
        _use(monkeypatch, "use_qbittorrent")

        assert monitor.pause("abc123") is False

    @pytest.mark.parametrize(
        ("flag", "module_path"),
        [
            ("use_deluge", "comicarr.app.downloads.torrent.clients.deluge"),
            ("use_utorrent", "comicarr.app.downloads.torrent.clients.utorrent"),
        ],
    )
    def test_hash_taking_clients_are_paused_and_resumed_by_hash(self, monkeypatch, flag, module_path):
        _use(monkeypatch, flag)
        client = _spec_client(module_path)
        client.stop_torrent.return_value = True
        client.start_torrent.return_value = True

        with patch("%s.TorrentClient" % module_path, return_value=client):
            assert monitor.pause("abc123") is True
            assert monitor.resume("abc123") is True

        client.stop_torrent.assert_called_once_with("abc123")
        client.start_torrent.assert_called_once_with("abc123")

    def test_transmission_is_paused_with_the_handle_not_the_hash(self, monkeypatch):
        """transmission's stop_torrent does `torrent.stop()`; a str has no .stop()."""
        _use(monkeypatch, "use_transmission")
        handle = object()
        client = _spec_client("comicarr.app.downloads.torrent.clients.transmission")
        client.find_torrent.return_value = handle
        client.stop_torrent.return_value = True
        client.start_torrent.return_value = True

        with patch("comicarr.app.downloads.torrent.clients.transmission.TorrentClient", return_value=client):
            assert monitor.pause("abc123") is True
            assert monitor.resume("abc123") is True

        client.stop_torrent.assert_called_once_with(handle)
        client.start_torrent.assert_called_once_with(handle)

    def test_transmission_without_the_torrent_does_not_pause(self, monkeypatch):
        _use(monkeypatch, "use_transmission")
        client = _spec_client("comicarr.app.downloads.torrent.clients.transmission")
        client.find_torrent.return_value = False

        with patch("comicarr.app.downloads.torrent.clients.transmission.TorrentClient", return_value=client):
            assert monitor.pause("abc123") is False

        client.stop_torrent.assert_not_called()

    def test_a_client_that_will_not_connect_cannot_pause(self, monkeypatch):
        _use(monkeypatch, "use_deluge")
        client = _spec_client("comicarr.app.downloads.torrent.clients.deluge")
        client.connect.return_value = {"status": False, "error": "connection refused"}

        with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=client):
            assert monitor.pause("abc123") is False
            assert monitor.resume("abc123") is False

        client.stop_torrent.assert_not_called()

    def test_every_pausable_route_has_client_wiring(self):
        """PAUSABLE_ROUTES and _pause_credentials must not drift apart."""
        for route in monitor.PAUSABLE_ROUTES:
            assert monitor._pause_credentials(route) is not None, route


class TestDownloaderRoutes:
    @pytest.mark.parametrize(
        ("downloader", "route"),
        [
            (0, None),
            (1, "utorrent"),
            (2, "rtorrent"),
            (3, "transmission"),
            (4, "deluge"),
            (5, "qbittorrent"),
        ],
    )
    def test_each_downloader_value_maps_to_its_route(self, downloader, route):
        assert monitor.route_for_downloader(downloader) == route
        assert monitor.is_monitorable_downloader(downloader) is (route is not None)

    @pytest.mark.parametrize("value", (None, "", "nonsense", 99, -1))
    def test_unknown_downloader_values_are_not_monitorable(self, value):
        assert monitor.is_monitorable_downloader(value) is False

    def test_every_probe_route_is_reachable_from_a_downloader_value(self):
        """A route with a probe but no downloader mapping could never be selected."""
        mapped = {monitor.route_for_downloader(d) for d in range(1, 6)}
        assert mapped == set(monitor._PROBES)


class TestUtorrentHostNormalisation:
    @pytest.mark.parametrize(
        ("configured", "expected"),
        [
            ("utorrent.local:8080", "http://utorrent.local:8080/gui/"),
            ("http://utorrent.local:8080", "http://utorrent.local:8080/gui/"),
            ("http://utorrent.local:8080/", "http://utorrent.local:8080/gui/"),
            ("http://utorrent.local:8080/gui", "http://utorrent.local:8080/gui/"),
            ("http://utorrent.local:8080/gui/", "http://utorrent.local:8080/gui/"),
        ],
    )
    def test_every_documented_host_form_reaches_the_same_gui_url(self, configured, expected):
        assert monitor.utorrent_base_url(configured) == expected

    def test_the_probe_connects_to_the_normalised_url(self, monkeypatch):
        _use(monkeypatch, "use_utorrent")
        runtime.current().config.UTORRENT_HOST = "utorrent.local:8080"
        client = _spec_client("comicarr.app.downloads.torrent.clients.utorrent")
        client.find_torrent.return_value = False

        with patch("comicarr.app.downloads.torrent.clients.utorrent.TorrentClient", return_value=client):
            monitor.probe("abc123")

        assert client.connect.call_args[0][0] == "http://utorrent.local:8080/gui/"


class TestSnapshotShape:
    def test_the_caller_supplied_hash_wins_over_the_clients_own(self, monkeypatch):
        """Transmission and uTorrent return their own `hash`; the probe's is canonical."""
        _use(monkeypatch, "use_transmission")
        client = _spec_client("comicarr.app.downloads.torrent.clients.transmission")
        client.find_torrent.return_value = object()
        client.get_torrent.return_value = {"hash": "SOMETHING-ELSE", "name": "n", "completed": True}

        with patch("comicarr.app.downloads.torrent.clients.transmission.TorrentClient", return_value=client):
            result = monitor.probe("abc123")

        assert result["hash"] == "abc123"


class TestFinishedWaiting:
    """``probe`` also says which waiting torrents the client showed as finished.

    ``PROBED`` is the torrent being probed; ``DONE`` and ``HALF`` wait.
    """

    PROBED, DONE, HALF = "c" * 40, "a" * 40, "b" * 40
    ROWS = ((PROBED, 0.5), (DONE, 1), (HALF, 0.99))

    def _qbittorrent(self):
        def torrents_info(torrent_hashes):
            self.requests.append(torrent_hashes)
            if "|" in torrent_hashes and self.list_error:
                raise self.list_error
            left_out = self.left_out if "|" in torrent_hashes else ()
            return [
                {"hash": h, "progress": done, "save_path": "/dl", "name": h}
                for h, done in self.ROWS
                if h in torrent_hashes and h not in left_out
            ]

        return SimpleNamespace(
            auth_log_in=lambda **_login: None,
            torrents_info=torrents_info,
            torrents_files=lambda torrent_hash: [{"name": "one.cbz"}],
        )

    def _transmission(self):
        fields = {"downloadDir": "/dl", "files": [], "fileStats": [], "startDate": 1, "sizeWhenDone": 1}
        fields.update({"uploadedEver": 0, "downloadedEver": 0, "uploadRatio": 0, "wanted": [], "priorities": []})
        rows = {
            h: transmission_rpc.Torrent(fields={"id": 1, "hashString": h, "name": h, "percentDone": done, **fields})
            for h, done in self.ROWS
        }

        def get_torrents(ids, arguments):
            self.requests.append(ids)
            if self.list_error:
                raise self.list_error
            return [rows[h] for h in ids if h not in self.left_out]

        def get_torrent(torrent_hash):
            self.requests.append(torrent_hash)
            return rows[torrent_hash]

        return SimpleNamespace(get_torrents=get_torrents, get_torrent=get_torrent)

    @pytest.fixture(params=["qbittorrent", "transmission"])
    def vendor(self, request, monkeypatch):
        """The client library's class, replaced by one that holds three torrents."""
        self.requests, self.list_error, self.left_out = [], None, ()
        _use(monkeypatch, "use_" + request.param)
        module = importlib.import_module("comicarr.app.downloads.torrent.clients." + request.param)
        monkeypatch.setattr(module, "Client", MagicMock(return_value=getattr(self, "_" + request.param)()))

    def test_one_answer_covers_the_waiting_torrents(self, vendor):
        alone = monitor.probe(self.PROBED)
        requests_alone = len(self.requests)

        result = monitor.probe(self.PROBED, [self.DONE, self.HALF])

        assert result.pop("finished_waiting") == {self.DONE}
        assert result == alone
        assert len(self.requests) == 2 * requests_alone

    @pytest.mark.parametrize("error", [ConnectionError("reset"), KeyError("torrents"), ValueError("not json")])
    def test_a_failed_list_leaves_the_probe_as_it_was(self, vendor, error):
        self.list_error = error

        assert monitor.probe(self.PROBED, [self.DONE]) == monitor.probe(self.PROBED)

    def test_a_list_without_the_probed_torrent_does_not_mean_it_is_gone(self, vendor):
        self.left_out = (self.PROBED,)

        result = monitor.probe(self.PROBED, [self.DONE])

        assert result.pop("finished_waiting") == {self.DONE}
        assert result == monitor.probe(self.PROBED)

    def test_rtorrent_and_utorrent_use_the_list_they_already_fetch(self, monkeypatch):
        rows = [[h.upper(), 201, h, 9, int(done * 1000)] + [""] * 21 + ["/dl"] for h, done in self.ROWS]
        client = SimpleNamespace(list=lambda: (200, {"torrents": rows}), getfiles=lambda _h: (200, {"files": ["", []]}))
        module = importlib.import_module("comicarr.app.downloads.torrent.clients.utorrent")
        monkeypatch.setattr(module, "UTorrentClient", lambda *_login: client)
        _use(monkeypatch, "use_utorrent")
        assert monitor.probe(self.PROBED.upper(), [self.DONE, self.HALF])["finished_waiting"] == {self.DONE}

        module = importlib.import_module("comicarr.app.downloads.torrent.clients.rtorrent")
        listed = [[h.upper(), int(done)] for h, done in self.ROWS]
        monkeypatch.setattr(module, "send_or_check", lambda *_args, **_check: {"completed": False, "listed": listed})
        _use(monkeypatch, "use_rtorrent")
        assert monitor.probe(self.PROBED.upper(), [self.DONE, self.HALF])["finished_waiting"] == {self.DONE}

    @pytest.mark.parametrize("row", [None, [], ["a" * 40], [None, 1], [7, 1], {}, "x"])
    def test_a_row_that_cannot_be_read_counts_as_unfinished(self, row):
        rows = [row, [self.DONE, 1]]

        assert monitor._finished_among([self.DONE], rows, lambda row: (row[0], row[1])) == {self.DONE}
