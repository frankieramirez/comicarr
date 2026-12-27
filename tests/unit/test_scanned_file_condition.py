#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Which files a folder scan has to read again."""

import os
import time
import zipfile

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import service

PAGE = b"page" * 5000


@pytest.fixture(autouse=True)
def nothing_remembered(monkeypatch):
    monkeypatch.setattr(runtime.current(), "passed_file_checks", {})


def _archive(path):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", PAGE)
    return str(path)


def _damage(path, *, keep_mtime=True):
    """Change page bytes in place: the size stays, and so does mtime if asked."""
    before = os.stat(path)
    time.sleep(0.02)
    with open(path, "r+b") as file:
        file.seek(200)
        file.write(b"damage")
    if keep_mtime:
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(path)
    assert after.st_size == before.st_size
    assert not keep_mtime or after.st_mtime_ns == before.st_mtime_ns


def test_a_file_that_passed_counts_as_unchanged(tmp_path):
    path = _archive(tmp_path / "a.cbz")
    assert not service.unchanged_since_it_passed(path)

    assert service.check_and_remember(path) == {"status": True, "type": "ZIP", "quality": "Good condition."}

    assert service.unchanged_since_it_passed(path)
    assert service.unchanged_since_it_passed(path)


@pytest.mark.parametrize("keep_mtime", [True, False])
def test_a_file_written_after_it_passed_does_not(tmp_path, keep_mtime):
    path = _archive(tmp_path / "a.cbz")
    service.check_and_remember(path)

    _damage(path, keep_mtime=keep_mtime)

    assert not service.unchanged_since_it_passed(path)
    assert service.check_and_remember(path)["status"] is False


def test_a_file_replaced_by_one_with_the_same_size_and_time_does_not(tmp_path):
    path = _archive(tmp_path / "a.cbz")
    service.check_and_remember(path)
    before = os.stat(path)
    other = tmp_path / "other"
    other.write_bytes(open(path, "rb").read())
    os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))

    os.replace(other, path)

    assert os.stat(path).st_mtime_ns == before.st_mtime_ns
    assert not service.unchanged_since_it_passed(path)


def test_a_file_written_while_it_was_read_does_not(tmp_path, monkeypatch):
    path = _archive(tmp_path / "a.cbz")
    check = service.check_file_condition

    def written_behind_the_reader(target):
        verdict = check(target)
        _damage(target)
        return verdict

    monkeypatch.setattr(service, "check_file_condition", written_behind_the_reader)
    assert service.check_and_remember(path)["status"] is True

    assert not service.unchanged_since_it_passed(path)


def test_a_failure_is_not_remembered(tmp_path, monkeypatch):
    path = _archive(tmp_path / "a.cbz")
    service.check_and_remember(path)
    monkeypatch.setattr(service, "_file_identity", lambda target: "same")
    _damage(path)

    assert service.check_and_remember(path)["quality"] == "CRC error in file page.jpg."

    assert not service.unchanged_since_it_passed(path)


def test_a_file_that_is_gone_does_not(tmp_path):
    path = _archive(tmp_path / "a.cbz")
    service.check_and_remember(path)
    os.remove(path)

    assert not service.unchanged_since_it_passed(path)
    assert service.check_and_remember(path)["status"] is False
    assert not service.unchanged_since_it_passed(path)


def test_only_the_most_recently_scanned_files_are_remembered(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_MAX_REMEMBERED_FILES", 2)
    first, second, third = (_archive(tmp_path / name) for name in ("1.cbz", "2.cbz", "3.cbz"))

    service.check_and_remember(first)
    service.check_and_remember(second)
    assert service.unchanged_since_it_passed(first)
    service.check_and_remember(third)

    assert list(runtime.current().passed_file_checks) == [first, third]
