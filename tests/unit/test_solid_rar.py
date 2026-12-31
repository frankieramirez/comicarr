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
from comicarr.app.core import runtime
from comicarr.app.downloads.service import check_file_condition
from comicarr.app.library import getimage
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

    def strerror(self):
        return None

    def is_solid(self):
        return self.solid

    def needs_password(self):
        return self.password

    def infolist(self):
        folder = SimpleNamespace(filename="sub/", is_dir=lambda: True, isdir=lambda: True, is_file=lambda: False)
        files = [
            SimpleNamespace(
                filename=name,
                file_size=len(data),
                compress_size=len(data),
                CRC=zlib.crc32(data),
                is_dir=lambda: False,
                isdir=lambda: False,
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
    monkeypatch.setattr(solid_rar.rarfile, "UNAR_TOOL", str(tmp_path / "not-installed"))
    return state


@pytest.fixture
def unar(monkeypatch, tool, tmp_path):
    """An installed ``unar``: writes ``unar.output`` and notes its arguments."""
    state = SimpleNamespace()
    output, calls, program = tmp_path / "unar-output", tmp_path / "unar-calls", tmp_path / "unar"
    program.write_text('#!/bin/sh\necho "$@" >> "%s"\ncat "%s"\n' % (calls, output))
    program.chmod(0o755)
    monkeypatch.setattr(solid_rar.rarfile, "UNAR_TOOL", str(program))

    def write(data):
        output.write_bytes(data)

    state.write = write
    state.calls = lambda: calls.read_text().splitlines() if calls.exists() else []
    write(RIGHT)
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


@pytest.mark.parametrize("output", [b"", RIGHT[:-900], b"x" + RIGHT], ids=["nothing", "stops-later", "garbage"])
def test_a_good_rar_the_first_tool_cannot_read_is_read_with_unar(archive, tool, unar, cbr, output):
    archive.damaged = tuple(PAGES)
    tool.output = output

    assert check_file_condition(str(cbr))["status"] is True
    assert unar.calls() == ["-q -nr -o - %s" % cbr]
    assert list(_contents(comicinfo.rar_to_cbz(str(cbr))).items()) == list(PAGES.items())
    assert archive.read_alone == []


def test_unar_does_not_run_after_a_tool_that_read_everything(archive, tool, unar, cbr):
    assert check_file_condition(str(cbr))["status"] is True
    assert unar.calls() == []


def test_unar_runs_once_where_it_is_the_first_choice(archive, tool, unar, cbr, monkeypatch):
    archive.damaged = tuple(PAGES)
    unar.write(b"")
    first = [solid_rar.rarfile.UNAR_TOOL, "first"]
    monkeypatch.setattr(solid_rar.rarfile, "tool_setup", lambda: SimpleNamespace(open_cmdline=lambda *args: first))

    assert check_file_condition(str(cbr))["status"] is False
    assert unar.calls() == ["first"]


def test_a_rar_neither_tool_can_read_is_reported(archive, tool, unar, cbr):
    archive.damaged = ("notes.txt",)
    tool.output = b""
    unar.write(RIGHT[:-900])

    assert check_file_condition(str(cbr))["quality"] == "Error processing rar compressed file: CRC error."
    with pytest.raises(comicinfo.CorruptArchive, match="CRC error"):
        comicinfo.rar_to_cbz(str(cbr))
    assert cbr.exists()


def test_the_cover_of_a_rar_the_first_tool_cannot_read(archive, tool, unar, cbr, monkeypatch):
    archive.damaged = tuple(PAGES)
    tool.output = b""
    archive.getinfo = lambda name: next(m for m in archive.infolist() if m.filename == name)
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CACHE_DIR=str(cbr.parent)))

    page = getimage.extract_image(str(cbr), single=True, resize=False)["page"]

    assert page == PAGES["page01.jpg"]


def test_a_damaged_cover_is_still_an_error(archive, tool, unar, cbr):
    archive.damaged = tuple(PAGES)
    tool.output = b""
    unar.write(b"")
    with pytest.raises(solid_rar.rarfile.BadRarFile):
        solid_rar.read_member(archive, str(cbr), archive.infolist()[1])


# Not solid


@pytest.fixture
def not_solid(archive, tool):
    archive.solid = False
    return archive


@pytest.mark.parametrize("damaged", [tuple(PAGES), ("sub/page02.jpg",)], ids=["every-page", "one-page"])
def test_a_good_rar_that_is_not_solid_is_read_with_unar_too(not_solid, tool, unar, cbr, damaged):
    """#1893"""
    not_solid.damaged = damaged

    assert check_file_condition(str(cbr))["status"] is True
    assert list(_contents(comicinfo.rar_to_cbz(str(cbr))).items()) == list(PAGES.items())
    assert unar.calls() == ["-q -nr -o - %s" % cbr] * 2
    assert solid_rar.read_member(not_solid, str(cbr), not_solid.infolist()[3]) == b"two\r\n"


def test_unar_does_not_run_for_a_good_rar_that_is_not_solid(not_solid, tool, unar, cbr):
    assert check_file_condition(str(cbr))["status"] is True
    assert _contents(comicinfo.rar_to_cbz(str(cbr))) == PAGES
    assert (tool.runs, unar.calls()) == (0, [])


@pytest.mark.parametrize("output", [b"", RIGHT[:-900], b"x" + RIGHT], ids=["nothing", "stops-later", "garbage"])
def test_a_rar_that_is_not_solid_and_neither_tool_can_read_is_reported(not_solid, tool, unar, cbr, output):
    not_solid.damaged = ("notes.txt",)
    unar.write(output)

    assert check_file_condition(str(cbr))["quality"] == "Error processing rar compressed file: CRC error."
    with pytest.raises(comicinfo.CorruptArchive, match="CRC error"):
        comicinfo.rar_to_cbz(str(cbr))
    assert [path.name for path in cbr.parent.iterdir()] == [cbr.name]


@pytest.mark.parametrize("why", ["unar-is-first", "no-tool", "password"])
def test_unar_is_not_tried_where_it_cannot_help(not_solid, tool, unar, cbr, monkeypatch, why):
    def open_cmdline(*_args):
        if why == "no-tool":
            raise solid_rar.rarfile.RarCannotExec("Cannot find working tool")
        return [solid_rar.rarfile.UNAR_TOOL]

    not_solid.damaged = tuple(PAGES)
    if why == "password":
        not_solid.password = True
    else:
        monkeypatch.setattr(solid_rar.rarfile, "tool_setup", lambda: SimpleNamespace(open_cmdline=open_cmdline))

    assert check_file_condition(str(cbr))["status"] is False
    assert unar.calls() == []
