#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A solid comic is unpacked once while it is read, and every doubt ends in the archive itself."""

import io
import os
import sys
import threading
import time
import zipfile
import zlib
from types import SimpleNamespace

import pytest
import rarfile
from PIL import Image

from comicarr.app.common import solid_rar
from comicarr.app.core import runtime
from comicarr.app.core.workers import BackgroundWorkerRegistry
from comicarr.app.opds import router as opds_router
from comicarr.app.opds import solid_pages


def _jpeg(n):
    out = io.BytesIO()
    Image.effect_noise((60, 90), 20 + n).convert("RGB").save(out, "JPEG")
    return out.getvalue()


# As a reader sees them, the pages are in another order than in the archive.
FILES = {"b/../../2.jpg": _jpeg(2), "ComicInfo.xml": b"<ComicInfo/>", "/a/1.jpg": _jpeg(1), "c/3.jpg": _jpeg(3)}
PAGES = [FILES["/a/1.jpg"], FILES["b/../../2.jpg"], FILES["c/3.jpg"]]


class _Archive(rarfile.RarFile):
    """A solid rar stand-in: the test host has no rar tool to build one."""

    def __init__(self, solid=True, method=rarfile.RAR_M3):
        self.solid = solid
        self.opened = []
        self.files = [
            SimpleNamespace(
                filename=name, file_size=len(data), CRC=zlib.crc32(data), compress_type=method, is_file=lambda: True
            )
            for name, data in FILES.items()
        ]

    def is_solid(self):
        return self.solid

    def needs_password(self):
        return False

    def infolist(self):
        return [SimpleNamespace(filename="c", is_file=lambda: False), *self.files]

    def namelist(self):
        return [member.filename for member in self.infolist()]

    def getinfo(self, name):
        return next(member for member in self.files if member.filename == name)

    def open(self, name):
        self.opened.append(name)
        return io.BytesIO(FILES[name])


@pytest.fixture
def tool(monkeypatch, tmp_path):
    """The unpacking tool: writes ``output`` and counts its runs."""
    state = SimpleNamespace(output=b"".join(FILES.values()), runs=0, then="")

    def open_cmdline(password, path):
        state.runs += 1
        output = tmp_path / "tool-output"
        output.write_bytes(state.output)
        script = "import sys, time; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read()); sys.stdout.flush();"
        return [sys.executable, "-I", "-c", script + state.then, str(output)]

    monkeypatch.setattr(solid_rar.rarfile, "tool_setup", lambda: SimpleNamespace(open_cmdline=open_cmdline))
    return state


@pytest.fixture
def cache(monkeypatch, tmp_path):
    folder = tmp_path / "cache"
    folder.mkdir()
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CACHE_DIR=str(folder)), raising=False)
    comics = {}
    monkeypatch.setattr(runtime.current(), "opds_solid_comics", comics, raising=False)
    monkeypatch.setattr(runtime.current(), "background_workers", BackgroundWorkerRegistry(), raising=False)
    monkeypatch.setattr(solid_pages.shutil, "disk_usage", lambda path: SimpleNamespace(free=1 << 40))
    yield folder
    # A thread left waiting would outlive the test for 15 minutes.
    with solid_pages._lock:
        kept = list(comics.values())
        comics.clear()
    for comic in kept:
        comic.drop()
        comic.evicted.set()


@pytest.fixture
def comic(cache, tool, monkeypatch, tmp_path):
    """One comic of the library, read a page at a time through the OPDS route."""
    state = SimpleNamespace(archive=_Archive(), path=tmp_path / "Saga 001.cbr")
    state.path.write_bytes(b"Rar!")
    monkeypatch.setattr(opds_router, "is_servable_library_file", lambda *args: True)
    monkeypatch.setattr(opds_router, "_resolve_issue_file", lambda issue_id: (str(state.path), issue_id, issue_id))
    monkeypatch.setattr(opds_router, "open_archive", lambda path: (state.archive, "isdir"))
    state.page = lambda number, width=None: opds_router.opds_stream("i1", page=number, width=width).body
    return state


def test_a_solid_comic_is_unpacked_once_for_all_its_pages(comic, tool):
    assert [comic.page(n) for n in (2, 0, 1, 0)] == [PAGES[n] for n in (2, 0, 1, 0)]
    assert (tool.runs, comic.archive.opened) == (1, [])


def test_a_page_in_another_width_is_the_same_from_the_kept_pages(comic, tool):
    kept = [comic.page(0, width) for width in (30, 60, 200)]
    comic.archive = _Archive(solid=False)

    assert kept == [comic.page(0, width) for width in (30, 60, 200)]
    assert (tool.runs, len(comic.archive.opened)) == (1, 3)


def test_pages_asked_for_at_once_share_one_run_of_the_tool(comic, tool):
    tool.then = "time.sleep(0.2)"
    pages = {}
    threads = [threading.Thread(target=lambda n=n: pages.update({n: comic.page(n % 3)})) for n in range(9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert pages == {n: PAGES[n % 3] for n in range(9)}
    assert (tool.runs, comic.archive.opened) == (1, [])


def test_a_changed_comic_is_unpacked_again(comic, tool):
    comic.page(0)
    os.utime(comic.path, ns=(1, 1))
    comic.page(0)
    comic.path.write_bytes(b"Rar! and more")
    os.utime(comic.path, ns=(1, 1))
    comic.page(0)

    assert tool.runs == 3


def test_other_archives_are_read_as_before(comic, tool, tmp_path):
    comic.archive = _Archive(solid=False)
    assert comic.page(1) == PAGES[1]
    comic.archive = _Archive(method=rarfile.RAR_M0)
    assert comic.page(1) == PAGES[1]
    assert len(comic.archive.opened) == 1
    with zipfile.ZipFile(tmp_path / "a.cbz", "w") as archive:
        archive.writestr("1.jpg", PAGES[0])
        assert solid_pages.read_page(archive, str(comic.path), "1.jpg") is None

    assert (tool.runs, runtime.current().opds_solid_comics) == (0, {})


@pytest.mark.parametrize("output", [b"", b"warning\n" + b"".join(FILES.values())], ids=["nothing", "other"])
def test_a_comic_the_tool_cannot_unpack_is_tried_once(comic, tool, output):
    tool.output = output

    assert [comic.page(n) for n in (0, 1, 2)] == PAGES
    assert (tool.runs, len(comic.archive.opened)) == (1, 3)


def test_pages_before_the_damage_are_kept_and_the_others_come_from_the_archive(comic, tool):
    tool.output = tool.output[:-1]

    assert [comic.page(n) for n in (0, 1, 2)] == PAGES
    assert (tool.runs, comic.archive.opened) == (1, ["c/3.jpg"])


class _FullDisk(io.BytesIO):
    def write(self, data):
        return super().write(data[:100])


@pytest.mark.parametrize("problem", ["little-room", "no-folder", "too-large", "full", "stopping"])
def test_without_room_the_comic_is_read_as_before(comic, tool, cache, monkeypatch, problem):
    if problem == "little-room":
        monkeypatch.setattr(solid_pages.shutil, "disk_usage", lambda path: SimpleNamespace(free=2 * 1024**3 - 1))
    elif problem == "no-folder":
        cache.rmdir()
    elif problem == "too-large":
        monkeypatch.setattr(solid_pages, "_MOST_BYTES", sum(map(len, FILES.values())) - 1)
    elif problem == "full":
        monkeypatch.setattr(solid_pages.tempfile, "TemporaryFile", lambda **kwargs: _FullDisk())
    else:
        runtime.current().background_workers.close()  # As during shutdown.

    assert [comic.page(n) for n in (0, 1, 2)] == PAGES
    assert len(comic.archive.opened) == 3
    assert tool.runs == (1 if problem == "full" else 0)
    assert sum(kept.size for kept in runtime.current().opds_solid_comics.values()) == 0


def test_a_tool_that_hangs_is_waited_for_once(comic, tool, monkeypatch):
    monkeypatch.setattr(solid_pages, "_STALLED_SECONDS", 2)
    tool.output, tool.then = FILES["b/../../2.jpg"], "time.sleep(10)"

    assert comic.page(1) == PAGES[1]
    assert comic.page(0) == PAGES[0]
    (kept,) = runtime.current().opds_solid_comics.values()
    assert kept._done  # The next page does not wait again.
    assert comic.page(2) == PAGES[2]
    assert (tool.runs, comic.archive.opened) == (1, ["/a/1.jpg", "c/3.jpg"])


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="counts open files")
def test_nothing_is_left_in_the_folder(comic, cache):
    comic.page(2)

    assert _open_files(cache) == 1
    assert os.listdir(cache) == []


def _open_files(cache):
    return sum(os.path.realpath("/proc/self/fd/" + fd).startswith(str(cache)) for fd in os.listdir("/proc/self/fd"))


def test_a_new_comic_takes_the_room_of_one_nobody_reads(comic, tool, cache, monkeypatch):
    first = comic.path
    monkeypatch.setattr(solid_pages, "_MOST_BYTES", 2 * sum(map(len, FILES.values())) - 1)
    comic.page(2)
    comic.path = first.with_name("Saga 002.cbr")
    comic.path.write_bytes(b"Rar!")

    # The first is being read: the second is read as before.
    assert comic.page(2) == PAGES[2]
    assert (tool.runs, len(comic.archive.opened)) == (1, 1)

    monkeypatch.setattr(solid_pages, "_IN_USE_SECONDS", 0)
    assert comic.page(2) == PAGES[2]
    assert (tool.runs, len(comic.archive.opened)) == (2, 1)
    assert [key[0] for key in runtime.current().opds_solid_comics] == [str(comic.path)]


def test_the_thread_of_a_comic_dropped_for_room_ends(comic, monkeypatch):
    monkeypatch.setattr(solid_pages, "_MOST_BYTES", 2 * sum(map(len, FILES.values())) - 1)
    monkeypatch.setattr(solid_pages, "_IN_USE_SECONDS", 0)
    before = set(threading.enumerate())
    comic.page(2)
    (first,) = set(threading.enumerate()) - before
    comic.path = comic.path.with_name("Saga 002.cbr")
    comic.path.write_bytes(b"Rar!")

    comic.page(2)

    first.join(10)
    assert not first.is_alive()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="counts open files")
def test_the_space_is_given_back_when_nobody_reads_on(comic, tool, cache, monkeypatch):
    monkeypatch.setattr(solid_pages, "_KEPT_SECONDS", 1)
    comic.page(2)

    deadline = time.monotonic() + 20
    while _open_files(cache) and time.monotonic() < deadline:
        time.sleep(0.05)

    assert (_open_files(cache), runtime.current().opds_solid_comics) == (0, {})
    assert comic.page(2) == PAGES[2]
    assert tool.runs == 2
