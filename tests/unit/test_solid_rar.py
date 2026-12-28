#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A solid rar is unpacked once, and only data its checksums vouch for is used."""

import sys
import zipfile
import zlib
from types import SimpleNamespace

import pytest

from comicarr.app.common import solid_rar
from comicarr.app.downloads.service import check_file_condition
from comicarr.app.metadata import comicinfo

PAGES = {"page01.jpg": b"one" * 50000, "ComicInfo.xml": b"", "sub/page02.jpg": b"two\r\n", "notes.txt": b"n" * 900}
RIGHT = b"".join(PAGES.values())


class _Archive:
    """A rarfile.RarFile stand-in: the test host has no rar tool to build one."""

    solid = True
    password = False
    damaged = ()

    def __init__(self, path=None, mode="r"):
        self.read_alone = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def is_solid(self):
        return self.solid

    def needs_password(self):
        return self.password

    def infolist(self):
        folder = SimpleNamespace(filename="sub/", is_dir=lambda: True, is_file=lambda: False)
        files = [
            SimpleNamespace(
                filename=name,
                file_size=len(data),
                compress_size=len(data),
                CRC=zlib.crc32(data),
                is_dir=lambda: False,
                is_file=lambda: True,
            )
            for name, data in PAGES.items()
        ]
        return [folder, *files]

    def read(self, member):
        self.read_alone.append(member.filename)
        if member.filename in self.damaged:
            raise solid_rar.rarfile.BadRarFile("CRC error")
        return PAGES[member.filename]

    def testrar(self):
        for member in self.infolist():
            if member.is_file():
                self.read(member)


@pytest.fixture
def archive(monkeypatch):
    """The one archive every RarFile() returns, with a switchable state."""
    opened = _Archive()
    monkeypatch.setattr(solid_rar.rarfile, "RarFile", lambda *args, **kwargs: opened)
    return opened


@pytest.fixture
def tool(monkeypatch, tmp_path):
    """The unpacking tool: writes ``tool.output`` and counts its runs."""
    state = SimpleNamespace(output=RIGHT, runs=0)

    def open_cmdline(password, path):
        state.runs += 1
        output = tmp_path / "tool-output"
        output.write_bytes(state.output)
        script = "import shutil, sys; shutil.copyfileobj(open(sys.argv[1], 'rb'), sys.stdout.buffer)"
        return [sys.executable, "-I", "-c", script, str(output)]

    monkeypatch.setattr(solid_rar.rarfile, "tool_setup", lambda: SimpleNamespace(open_cmdline=open_cmdline))
    return state


@pytest.fixture
def cbr(tmp_path):
    path = tmp_path / "library" / "Saga 001.cbr"
    path.parent.mkdir()
    path.write_bytes(b"Rar!\x1a\x07\x00")
    return path


def _contents(path):
    with zipfile.ZipFile(path) as converted:
        return {name: converted.read(name) for name in converted.namelist()}


def test_a_solid_rar_is_converted_from_one_run_of_the_tool(archive, tool, cbr):
    converted = comicinfo.rar_to_cbz(str(cbr))

    assert list(_contents(converted).items()) == list(PAGES.items())
    assert (tool.runs, archive.read_alone) == (1, [])


def test_a_solid_rar_is_checked_with_one_run_of_the_tool(archive, tool, cbr):
    assert check_file_condition(str(cbr))["status"] is True
    assert (tool.runs, archive.read_alone) == (1, [])


@pytest.mark.parametrize(
    "output",
    [
        b"",
        b"warning: odd header\n" + RIGHT,
        RIGHT[:-1],
        RIGHT.replace(b"two\r\n", b"two\n\n"),
    ],
    ids=["nothing", "a-message-first", "cut-short", "changed-bytes"],
)
def test_wrong_output_from_the_tool_is_never_used(archive, tool, cbr, output):
    tool.output = output

    assert check_file_condition(str(cbr))["status"] is True
    assert archive.read_alone == list(PAGES)
    assert _contents(comicinfo.rar_to_cbz(str(cbr))) == PAGES


def test_a_damaged_solid_rar_is_still_reported_and_kept(archive, tool, cbr):
    archive.damaged = ("notes.txt",)
    tool.output = RIGHT[:-900]
    before = cbr.read_bytes()

    assert check_file_condition(str(cbr))["quality"] == "Error processing rar compressed file: CRC error."
    with pytest.raises(comicinfo.CorruptArchive, match="CRC error"):
        comicinfo.rar_to_cbz(str(cbr))
    assert [path.name for path in cbr.parent.iterdir()] == [cbr.name]
    assert cbr.read_bytes() == before


@pytest.mark.parametrize("state", [{"solid": False}, {"password": True}], ids=["not-solid", "password"])
def test_other_rars_are_read_a_page_at_a_time(archive, tool, cbr, state):
    vars(archive).update(state)

    assert check_file_condition(str(cbr))["status"] is True
    assert tool.runs == 0
    assert archive.read_alone == list(PAGES)


def test_a_member_too_large_to_hold_is_left_to_rarfile(archive, tool, cbr, monkeypatch):
    monkeypatch.setattr(solid_rar, "_LARGEST_MEMBER", 1000)

    assert check_file_condition(str(cbr))["status"] is True
    assert archive.read_alone == list(PAGES)


def test_without_a_tool_the_archive_is_read_as_before(archive, cbr, monkeypatch):
    def no_tool():
        raise solid_rar.rarfile.RarCannotExec("Cannot find working tool")

    monkeypatch.setattr(solid_rar.rarfile, "tool_setup", no_tool)

    assert check_file_condition(str(cbr))["status"] is True
    assert archive.read_alone == list(PAGES)
