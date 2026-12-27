#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A folder scan reads an unchanged file once, and never trusts a changed one."""

import os
import time
import zipfile
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import service

PAGE = b"page" * 5000


@pytest.fixture
def clock(monkeypatch):
    """Scans happen two minutes after the test wrote its files."""
    clock = SimpleNamespace(ahead=120)
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: time.time() + clock.ahead))
    return clock


@pytest.fixture
def full_reads(monkeypatch, clock):
    monkeypatch.setattr(runtime.current(), "passed_file_checks", {})
    read = []
    check = service.check_file_condition

    def spy(path):
        read.append(os.path.basename(path))
        return check(path)

    monkeypatch.setattr(service, "check_file_condition", spy)
    return read


def _archive(path):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", PAGE)
    return str(path)


def _damage(path, *, keep_mtime=True):
    """Change page bytes in place: the size stays, and so does mtime if asked."""
    before = os.stat(path)
    with open(path, "r+b") as file:
        file.seek(200)
        file.write(b"damage")
    if keep_mtime:
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert after.st_size == before.st_size
    assert not keep_mtime or after.st_mtime_ns == before.st_mtime_ns


def test_an_unchanged_file_is_read_once(tmp_path, full_reads):
    path = _archive(tmp_path / "a.cbz")

    verdicts = [service.check_scanned_file_condition(path) for _ in range(3)]

    assert verdicts == [{"status": True, "type": "ZIP", "quality": "Good condition."}] * 3
    assert full_reads == ["a.cbz"]


@pytest.mark.parametrize("keep_mtime", [True, False])
def test_a_file_damaged_after_it_passed_is_rejected(tmp_path, full_reads, keep_mtime):
    path = _archive(tmp_path / "a.cbz")
    assert service.check_scanned_file_condition(path)["status"] is True
    time.sleep(0.02)

    _damage(path, keep_mtime=keep_mtime)

    assert service.check_scanned_file_condition(path)["status"] is False


def test_a_file_replaced_by_one_with_the_same_size_and_time_is_rejected(tmp_path, full_reads):
    path = _archive(tmp_path / "a.cbz")
    assert service.check_scanned_file_condition(path)["status"] is True
    before = os.stat(path)
    other = tmp_path / "other"
    other.write_bytes(open(path, "rb").read())
    _damage(other)
    os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))

    os.replace(other, path)

    assert os.stat(path).st_mtime_ns == before.st_mtime_ns
    assert service.check_scanned_file_condition(path)["status"] is False


def test_a_damaged_file_is_read_and_reported_every_time(tmp_path, full_reads):
    path = _archive(tmp_path / "a.cbz")
    _damage(path)

    verdicts = [service.check_scanned_file_condition(path) for _ in range(2)]

    assert [v["quality"] for v in verdicts] == ["CRC error in file page.jpg."] * 2
    assert full_reads == ["a.cbz"] * 2


def test_a_file_that_cannot_be_opened_is_read_once_it_can(tmp_path, full_reads):
    path = str(tmp_path / "a.cbz")
    assert service.check_scanned_file_condition(path)["status"] is False

    _archive(path)

    assert service.check_scanned_file_condition(path)["status"] is True


def test_a_file_written_moments_ago_is_read_again(tmp_path, full_reads, clock):
    clock.ahead = 0
    path = _archive(tmp_path / "a.cbz")
    os.utime(path, (1_000_000_000, 1_000_000_000))

    for _ in range(2):
        assert service.check_scanned_file_condition(path)["status"] is True

    assert full_reads == ["a.cbz"] * 2


def test_a_file_changed_while_it_was_read_is_not_remembered(tmp_path, full_reads, monkeypatch):
    path = _archive(tmp_path / "a.cbz")
    check = service.check_file_condition

    def changed_behind_the_reader(target):
        verdict = check(target)
        time.sleep(0.02)
        _damage(target)
        return verdict

    with monkeypatch.context() as patched:
        patched.setattr(service, "check_file_condition", changed_behind_the_reader)
        assert service.check_scanned_file_condition(path)["status"] is True

    assert service.check_scanned_file_condition(path)["status"] is False


def test_only_the_most_recently_scanned_files_are_remembered(tmp_path, full_reads, monkeypatch):
    monkeypatch.setattr(service, "_MAX_REMEMBERED_FILES", 2)
    first, second, third = (_archive(tmp_path / name) for name in ("1.cbz", "2.cbz", "3.cbz"))

    for path in (first, second, first, third):
        service.check_scanned_file_condition(path)

    assert list(runtime.current().passed_file_checks) == [first, third]
