#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Unit tests for torrentinfo() snatch_status contract.

torrentinfo is the probe used by the auto-snatch worker and restart recovery.
Every return path that callers index must be a dict with snatch_status set.
"""

import errno
import os
from base64 import b32encode
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.search import service

HASH40 = "a" * 40


@pytest.fixture(autouse=True)
def _torrent_flags(monkeypatch):
    """Default to no torrent client; tests opt in to Deluge/rTorrent."""
    monkeypatch.setattr(runtime.current(), "use_rtorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_deluge", False, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        type(
            "C",
            (),
            {
                "DELUGE_HOST": "localhost",
                "DELUGE_USERNAME": "u",
                "DELUGE_PASSWORD": "p",
                "AUTO_SNATCH": False,
                "AUTO_SNATCH_SCRIPT": "",
                "LOCAL_TORRENT_PP": False,
                "FILE_OPTS": "move",
                "PP_SSHHOST": "",
                "PP_SSHPORT": "",
                "PP_SSHUSER": "",
                "PP_SSHLOCALCD": "/tmp",
                "PP_SSHKEYFILE": None,
                "PP_SSHPASSWD": None,
            },
        )(),
        raising=False,
    )


def _deluge_torrent(finished=False, save_path="/downloads"):
    return {
        "is_finished": finished,
        "save_path": save_path,
        "total_size": 1000,
        "total_uploaded": 0,
        "total_payload_download": 500,
        "time_added": 1,
        "files": [{"path": "Saga.cbz"}],
        "name": "Saga.cbz",
    }


def test_missing_issue_returns_monitor_error_dict(monkeypatch):
    """Missing issue row must return a dict, not crash indexing None."""
    monkeypatch.setattr(service.db, "select_one", lambda stmt: None)

    result = service.torrentinfo(issueid="999")

    assert isinstance(result, dict)
    assert result["snatch_status"] == "MONITOR ERROR"


def test_rtorrent_import_path_no_importerror_and_status(monkeypatch):
    """rTorrent path must import from comicarr (not relative under app.search)."""
    monkeypatch.setattr(runtime.current(), "use_rtorrent", True)

    def send_or_check(torrent_hash=None, check=False):
        return {"completed": False, "files": ["a.cbz"], "folder": "/dl"}

    with patch("comicarr.app.downloads.torrent.clients.rtorrent.send_or_check", side_effect=send_or_check):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "IN PROGRESS"


def test_deluge_unfinished_download_true_is_in_progress(monkeypatch):
    monkeypatch.setattr(runtime.current(), "use_deluge", True)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=False)

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "IN PROGRESS"


def test_neither_client_returns_monitor_error_dict():
    result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "MONITOR ERROR"
    assert result.get("client_unreachable") is True


def test_not_found_path_still_works(monkeypatch):
    monkeypatch.setattr(runtime.current(), "use_deluge", True)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = False

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "NOT FOUND"
    assert result["hash"] == HASH40


def test_download_false_present_incomplete_is_in_progress(monkeypatch):
    """Recovery probes with download=False; present incomplete must not be absent."""
    monkeypatch.setattr(runtime.current(), "use_deluge", True)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=False)

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=False, monitor=False)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "IN PROGRESS"


def _downloaded(tmp_path):
    """A one-file torrent's file on disk; returns (file, the folder its copy goes in)."""
    source = tmp_path / "Saga.cbz"
    source.write_bytes(b"comic")
    return source, tmp_path / (HASH40 + ".copy")


def _assert_copied(result, source, copy_dir):
    assert result["copied_filepath"] == str(copy_dir)
    assert (copy_dir / "Saga.cbz").read_bytes() == b"comic"
    assert source.read_bytes() == b"comic"


def test_deluge_monitor_copies_the_resolved_incomplete_file(monkeypatch, tmp_path):
    """Monitoring an incomplete Deluge item copies its real file path."""
    monkeypatch.setattr(runtime.current(), "use_deluge", True)
    source, copy_dir = _downloaded(tmp_path)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=False, save_path=str(tmp_path))

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=False, monitor=True)

    assert result["snatch_status"] == "IN PROGRESS"
    _assert_copied(result, source, copy_dir)
    fake_client.stop_torrent.assert_called_once_with(HASH40)
    fake_client.start_torrent.assert_called_once_with(HASH40)


def test_a_failed_copy_still_resumes_the_paused_torrent(monkeypatch, tmp_path):
    """The pause must be undone on every exit path.

    Resuming only in the try's else arm left a failed copy's torrent paused in
    the client with nothing to restart it, so the download stalled forever.
    """
    monkeypatch.setattr(runtime.current(), "use_deluge", True)
    source, copy_dir = _downloaded(tmp_path)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=False, save_path=str(tmp_path))

    with (
        patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client),
        patch("shutil.copy", side_effect=OSError("disk full")),
    ):
        result = service.torrentinfo(torrent_hash=HASH40, download=False, monitor=True)

    assert result["snatch_status"] == "COPY FAILED"
    assert result["copied_filepath"] is None
    assert source.read_bytes() == b"comic"
    assert not copy_dir.exists()
    fake_client.stop_torrent.assert_called_once_with(HASH40)
    fake_client.start_torrent.assert_called_once_with(HASH40)


@pytest.mark.parametrize("operation", ["copy", "hardlink", "softlink"])
def test_single_file_falls_back_when_staging_cannot_write(monkeypatch, tmp_path, operation):
    ctx = runtime.current()
    monkeypatch.setattr(ctx.config, "FILE_OPTS", operation)
    source, copy_dir = _downloaded(tmp_path)

    with patch("os.mkdir", side_effect=PermissionError(errno.EACCES, "read-only download folder")):
        result = _completed_deluge_download(monkeypatch, tmp_path)

    assert result["snatch_status"] == "MONITOR COMPLETE"
    assert result["copied_filepath"] == str(source)
    assert source.read_bytes() == b"comic"
    assert not copy_dir.exists()


def test_a_non_pausable_client_is_monitored_without_being_paused(monkeypatch):
    """qBittorrent has no pause API; that must not block monitoring."""
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", True, raising=False)
    runtime.current().config.QBITTORRENT_HOST = "qb"
    runtime.current().config.QBITTORRENT_USERNAME = "u"
    runtime.current().config.QBITTORRENT_PASSWORD = "p"

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.list_torrents.return_value = [{"hash": HASH40, "progress": 0.5, "save_path": "/downloads"}]
    fake_client.torrent_files.return_value = [{"name": "Saga.cbz"}]

    with (
        patch("comicarr.app.downloads.torrent.clients.qbittorrent.TorrentClient", return_value=fake_client),
        patch("shutil.copy") as copy,
    ):
        result = service.torrentinfo(torrent_hash=HASH40, download=False, monitor=True)

    assert result["snatch_status"] == "IN PROGRESS", "an unpausable client must not read as MONITOR FAIL"
    copy.assert_not_called()
    fake_client.stop_torrent.assert_not_called()


def test_deluge_connect_failure_dict_is_monitor_error_not_not_found(monkeypatch):
    """Deluge connect returns truthy {status: False}; must not fall through to NOT FOUND."""
    monkeypatch.setattr(runtime.current(), "use_deluge", True)

    fake_client = MagicMock()
    fake_client.connect.return_value = {"status": False, "error": "connection refused"}
    fake_client.get_torrent.return_value = False

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "MONITOR ERROR"
    assert result.get("client_unreachable") is True
    fake_client.get_torrent.assert_not_called()


def test_deluge_connect_false_is_monitor_error(monkeypatch):
    monkeypatch.setattr(runtime.current(), "use_deluge", True)

    fake_client = MagicMock()
    fake_client.connect.return_value = False

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "MONITOR ERROR"
    assert result.get("client_unreachable") is True
    fake_client.get_torrent.assert_not_called()


def test_invalid_hash_is_not_a_client_outage():
    result = service.torrentinfo(torrent_hash="not-a-hash", download=True)

    assert result["snatch_status"] == "INVALID HASH"
    assert result.get("client_unreachable") is not True


def test_autosnatch_script_oserror_is_not_a_client_outage(monkeypatch, tmp_path):
    script = tmp_path / "autosnatch.sh"
    script.write_text("#!/bin/bash\n")
    runtime.current().config.AUTO_SNATCH = True
    runtime.current().config.AUTO_SNATCH_SCRIPT = str(script)

    with (
        patch("comicarr.app.search.service.torrent_monitor.probe") as probe,
        patch("subprocess.Popen", side_effect=OSError("No such file")),
    ):
        probe.return_value = {
            "reachable": True,
            "found": True,
            "completed": True,
            "files": ["/downloads/Saga.cbz"],
            "folder": "/downloads",
            "name": "Saga.cbz",
        }
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert result["snatch_status"] == "SCRIPT ERROR"
    assert result.get("client_unreachable") is not True
    assert "No such file" in str(result.get("error"))


def test_rtorrent_none_missing_hash_is_not_found_dict(monkeypatch):
    """rTorrent check-miss bare-returns None; must not TypeError on len(None)."""
    monkeypatch.setattr(runtime.current(), "use_rtorrent", True)

    def send_or_check(torrent_hash=None, check=False):
        return None

    with patch("comicarr.app.downloads.torrent.clients.rtorrent.send_or_check", side_effect=send_or_check):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert isinstance(result, dict)
    assert result["snatch_status"] == "NOT FOUND"
    assert result["hash"] == HASH40


def test_completed_download_without_auto_snatch_does_not_open_script(monkeypatch):
    monkeypatch.setattr(runtime.current(), "use_deluge", True)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=True)

    with (
        patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client),
        patch("builtins.open", side_effect=AssertionError("auto-snatch script must not open")),
    ):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert result["snatch_status"] == "IN PROGRESS"


def _completed_deluge_download(monkeypatch, tmp_path, torrent_hash=HASH40):
    monkeypatch.setattr(runtime.current(), "use_deluge", True)
    runtime.current().config.LOCAL_TORRENT_PP = True
    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=True, save_path=str(tmp_path))
    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        return service.torrentinfo(torrent_hash=torrent_hash, download=True)


def test_local_torrent_pp_copies_a_completed_download(monkeypatch, tmp_path):
    source, copy_dir = _downloaded(tmp_path)

    result = _completed_deluge_download(monkeypatch, tmp_path)

    assert result["snatch_status"] == "MONITOR COMPLETE"
    _assert_copied(result, source, copy_dir)


def test_local_torrent_pp_leaves_a_copy_under_the_old_name_alone(monkeypatch, tmp_path):
    """Earlier versions wrote the copy as a file named ``<file>.copy``, and do so again after a downgrade."""
    source, copy_dir = _downloaded(tmp_path)
    old_copy = tmp_path / "Saga.cbz.copy"
    old_copy.write_bytes(b"old copy")

    result = _completed_deluge_download(monkeypatch, tmp_path)

    _assert_copied(result, source, copy_dir)
    assert old_copy.read_bytes() == b"old copy"


def test_local_torrent_pp_keeps_the_copies_of_two_torrents_with_the_same_file_apart(monkeypatch, tmp_path):
    """The first copy may still wait for its import when the second torrent finishes."""
    source, copy_dir = _downloaded(tmp_path)
    _completed_deluge_download(monkeypatch, tmp_path)

    source.write_bytes(b"another comic")
    second = _completed_deluge_download(monkeypatch, tmp_path, torrent_hash="b" * 40)

    assert (copy_dir / "Saga.cbz").read_bytes() == b"comic"
    with open(os.path.join(second["copied_filepath"], "Saga.cbz"), "rb") as copy:
        assert copy.read() == b"another comic"


@pytest.mark.parametrize("torrent_hash", ["A" * 40, b32encode(b"\xaa" * 20).decode()])
def test_local_torrent_pp_uses_one_folder_for_every_form_of_the_hash(monkeypatch, tmp_path, torrent_hash):
    source, copy_dir = _downloaded(tmp_path)

    result = _completed_deluge_download(monkeypatch, tmp_path, torrent_hash=torrent_hash)

    _assert_copied(result, source, copy_dir)


def test_local_torrent_pp_copies_again_on_a_second_pass(monkeypatch, tmp_path):
    source, copy_dir = _downloaded(tmp_path)

    _completed_deluge_download(monkeypatch, tmp_path)
    result = _completed_deluge_download(monkeypatch, tmp_path)

    _assert_copied(result, source, copy_dir)


def test_local_torrent_pp_refuses_to_import_an_uncopied_folder(monkeypatch, tmp_path):
    """A Move import must never receive the original folder."""
    folder = tmp_path / "Saga.cbz"
    folder.mkdir()

    result = _completed_deluge_download(monkeypatch, tmp_path)

    assert result["snatch_status"] == "COPY FAILED"
    assert result["copied_filepath"] is None
    assert list(tmp_path.iterdir()) == [folder]


def _disk_full_copy(source, target):
    """What ``shutil.copy`` leaves when the disk fills: the start of the file."""
    if os.path.isdir(target):
        target = os.path.join(target, os.path.basename(source))
    with open(target, "wb") as partial:
        partial.write(b"com")
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def test_local_torrent_pp_second_pass_leaves_a_hardlinked_library_file_alone(monkeypatch, tmp_path):
    """After a hardlink import the kept copy and the library file are one file."""
    source, copy_dir = _downloaded(tmp_path)
    _completed_deluge_download(monkeypatch, tmp_path)
    library_file = tmp_path / "library.cbz"
    os.link(copy_dir / "Saga.cbz", library_file)

    with patch("shutil.copy", side_effect=_disk_full_copy):
        result = _completed_deluge_download(monkeypatch, tmp_path)

    assert library_file.read_bytes() == b"comic"
    assert result["snatch_status"] == "COPY FAILED"
    assert result["copied_filepath"] is None
    assert source.read_bytes() == b"comic"
    assert sorted(path.name for path in copy_dir.iterdir()) == ["Saga.cbz"]

    _completed_deluge_download(monkeypatch, tmp_path)
    assert not os.path.samefile(copy_dir / "Saga.cbz", library_file)
    assert library_file.read_bytes() == b"comic"


def test_local_torrent_pp_failed_copy_removes_nothing_that_is_not_its_own(monkeypatch, tmp_path):
    source, copy_dir = _downloaded(tmp_path)
    source.unlink()
    other = tmp_path / "Saga.cbz.copy" / "Saga.cbz.part"
    other.parent.mkdir()
    other.write_bytes(b"other")

    result = _completed_deluge_download(monkeypatch, tmp_path)

    assert result["snatch_status"] == "COPY FAILED"
    assert result["copied_filepath"] is None
    assert other.read_bytes() == b"other"
    assert not copy_dir.exists()


def test_local_torrent_pp_copies_a_file_with_the_longest_possible_name(monkeypatch, tmp_path):
    source = tmp_path / ("x" * 251 + ".cbz")
    source.write_bytes(b"comic")
    torrent = _deluge_torrent(finished=True, save_path=str(tmp_path))
    torrent["files"] = [{"path": source.name}]

    with patch(f"{__name__}._deluge_torrent", return_value=torrent):
        result = _completed_deluge_download(monkeypatch, tmp_path)

    with open(os.path.join(result["copied_filepath"], source.name), "rb") as copy:
        assert copy.read() == b"comic"


def test_local_torrent_pp_creates_nothing_under_a_missing_folder(monkeypatch, tmp_path):
    """A save path that is not there, such as a mount that is down."""
    missing = tmp_path / "not-mounted"
    monkeypatch.setattr(runtime.current(), "use_deluge", True)
    runtime.current().config.LOCAL_TORRENT_PP = True
    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.get_torrent.return_value = _deluge_torrent(finished=True, save_path=str(missing))

    with patch("comicarr.app.downloads.torrent.clients.deluge.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert result["snatch_status"] == "COPY FAILED"
    assert result["copied_filepath"] is None
    assert not missing.exists()


def test_local_torrent_pp_copies_a_completed_qbittorrent_download(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", True, raising=False)
    runtime.current().config.LOCAL_TORRENT_PP = True
    runtime.current().config.QBITTORRENT_HOST = "qb"
    runtime.current().config.QBITTORRENT_USERNAME = "u"
    runtime.current().config.QBITTORRENT_PASSWORD = "p"

    source, copy_dir = _downloaded(tmp_path)

    fake_client = MagicMock()
    fake_client.connect.return_value = True
    fake_client.list_torrents.return_value = [
        {"hash": HASH40, "progress": 1.0, "save_path": str(tmp_path), "name": "Saga.cbz"}
    ]
    fake_client.torrent_files.return_value = [{"name": "Saga.cbz"}]

    with patch("comicarr.app.downloads.torrent.clients.qbittorrent.TorrentClient", return_value=fake_client):
        result = service.torrentinfo(torrent_hash=HASH40, download=True)

    assert result["snatch_status"] == "MONITOR COMPLETE"
    _assert_copied(result, source, copy_dir)
    fake_client.stop_torrent.assert_not_called()


def _pack(tmp_path, *names):
    """A torrent of several files beside another torrent's file, as a client reports it."""
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    (tmp_path / "Other torrent.cbz").write_bytes(b"other")
    torrent = _deluge_torrent(finished=True, save_path=str(tmp_path))
    torrent["files"] = [{"path": name} for name in names]
    return patch(f"{__name__}._deluge_torrent", return_value=torrent)


def test_local_torrent_pp_copies_only_the_comics_of_a_pack(monkeypatch, tmp_path):
    names = ("Pack/Saga 001.cbz", "Pack/Saga 002.cbz", "Pack/info.nfo")
    with _pack(tmp_path, *names):
        result = _completed_deluge_download(monkeypatch, tmp_path)

    copies = result["copied_filepath"]
    assert result["snatch_status"] == "MONITOR COMPLETE"
    assert sorted(os.listdir(copies)) == ["Saga 001.cbz", "Saga 002.cbz"]
    assert all((tmp_path / name).exists() for name in names)
    assert not os.path.samefile(copies, tmp_path)


def test_local_torrent_pp_keeps_files_with_the_same_name_apart(monkeypatch, tmp_path):
    with _pack(tmp_path, "Pack/A/001.cbz", "Pack/B/001.cbz"):
        result = _completed_deluge_download(monkeypatch, tmp_path)

    assert sorted(os.listdir(result["copied_filepath"])) == ["001.cbz", "B - 001.cbz"]


def test_local_torrent_pp_never_imports_the_originals_of_a_pack(monkeypatch, tmp_path):
    """A Move import would take the files the torrent client still seeds."""
    with _pack(tmp_path, "Pack/Saga 001.cbz", "Pack/Saga 002.cbz"), patch("shutil.copy", side_effect=_disk_full_copy):
        result = _completed_deluge_download(monkeypatch, tmp_path)

    assert result["snatch_status"] == "COPY FAILED"
    assert result["copied_filepath"] is None
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Other torrent.cbz", "Pack"]
