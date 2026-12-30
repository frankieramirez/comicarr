#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Files on their way into the import inbox are left alone, and picked up soon after they landed."""

import io
import os
import struct
import threading
import time
import zipfile
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.core.workers import BackgroundWorkerRegistry
from comicarr.app.downloads import folder_watch
from comicarr.app.imports import arriving, importinbox, inbox_watch
from comicarr.app.imports.inbox_watch import watch as watch_inbox
from comicarr.app.series import service as series_service
from tests.fakes.rar import rar_archive

PAGES = {"%02d.jpg" % number: os.urandom(4000) for number in range(5)}


def _zip():
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        for name, page in PAGES.items():
            archive.writestr(name, page)
    return content.getvalue()


ZIP = _zip()
SEVEN_ZIP = (
    b"7z\xbc\xaf\x27\x1c\x00\x04"
    + bytes(4)
    + struct.pack("<QQ", 9000, 100)
    + bytes(4)
    + os.urandom(9000)
    + b"\x17"
    + bytes(99)
)
WHOLE = {
    "zip.cbz": ZIP,
    "rar.cbr": rar_archive(PAGES),
    "7z.cb7": SEVEN_ZIP,
    "pdf.pdf": b"%PDF-1.7\n" + os.urandom(9000) + b"\nstartxref\n1\n%%EOF\n",
    # The extension is often wrong.
    "rar.cbz": rar_archive(PAGES),
}


class _Clock:
    """Time that moves by hand from now on, so that it fits the times of real files."""

    def __init__(self):
        self.ahead = 0.0

    def time(self):
        return time.time() + self.ahead

    monotonic = time


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    for module in (arriving, inbox_watch, folder_watch):
        monkeypatch.setattr(module, "time", clock)
    return clock


@pytest.mark.parametrize("name", WHOLE)
def test_a_whole_comic_waits_only_until_it_is_still(tmp_path, clock, name):
    path = tmp_path / name
    path.write_bytes(WHOLE[name])

    assert arriving.is_arriving(path)
    clock.ahead = 11
    assert not arriving.is_arriving(path)


@pytest.mark.parametrize("name", WHOLE)
def test_a_copy_that_pauses_is_still_arriving(tmp_path, clock, name):
    whole = WHOLE[name]
    path = tmp_path / name
    for part in (whole[:0], whole[: len(whole) // 3], whole[:-30], whole[: len(whole) // 3].ljust(len(whole), b"\0")):
        path.write_bytes(part)
        clock.ahead = 60
        assert arriving.is_arriving(path)
        # By now the copy is dead or the comic was damaged before. As before, the scan decides.
        clock.ahead = 31 * 60
        assert not arriving.is_arriving(path)


def test_a_comic_whose_last_part_came_first_is_still_arriving(tmp_path, clock):
    path = tmp_path / "a.cbz"
    path.write_bytes(ZIP[:5000] + bytes(8000) + ZIP[13000:])
    clock.ahead = 60

    assert arriving.is_arriving(path)


def test_old_times_that_a_copy_keeps_do_not_hide_that_it_just_came(tmp_path, clock):
    path = tmp_path / "a.cbz"
    path.write_bytes(ZIP)
    os.utime(path, (1, 1))

    assert arriving.is_arriving(path)


def test_a_time_in_the_future_does_not_keep_a_comic_out(tmp_path, clock):
    path = tmp_path / "a.cbz"
    path.write_bytes(ZIP)
    os.utime(path, (2**32, 2**32))
    clock.ahead = 60

    assert not arriving.is_arriving(path)


def test_a_file_another_computer_keeps_locked_is_still_arriving(tmp_path, clock, monkeypatch):
    path = tmp_path / "a.cbz"
    path.write_bytes(ZIP)
    clock.ahead = 60

    def locked(*_args, **_kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(arriving, "open", locked, raising=False)
    assert arriving.is_arriving(path)


@pytest.fixture
def behind(tmp_path, clock, monkeypatch):
    """An inbox on a share whose clock is 31 minutes behind. Scans it; returns what was filed."""
    clock.ahead = 31 * 60
    folder = tmp_path / "inbox"
    folder.mkdir()
    config = SimpleNamespace(IMPORT_DIR=str(folder), AUTO_IMPORT_ENABLED=True, AUTO_IMPORT_CONFIDENCE=80)
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(arriving, "_unfinished", {})
    monkeypatch.setattr(importinbox, "_load_library_series", lambda: [{"ComicID": "1", "ComicName": "Saga"}])
    monkeypatch.setattr(importinbox, "_files_pending_import", lambda files: files)
    monkeypatch.setattr(importinbox, "_pending_auto_import_record", lambda *_args: None)
    monkeypatch.setattr("comicarr.app.imports.folder_memory.recall", lambda _key: None)
    monkeypatch.setattr("comicarr.app.imports.queries.get_issue_id", lambda *_args: "i1")
    filed = []

    def file(paths, *_args):
        filed.extend(os.path.basename(path) for path in paths)
        return True

    monkeypatch.setattr(importinbox, "_finalize_auto_import_group", file)

    def scan(minutes=0):
        clock.ahead += minutes * 60
        filed.clear()
        assert importinbox.inboxScan()["status"] == "completed"
        return filed

    return SimpleNamespace(folder=folder, scan=scan)


@pytest.mark.parametrize("name", WHOLE)
def test_a_copy_to_a_share_whose_clock_is_behind_is_not_filed(behind, name):
    whole = WHOLE[name]
    path = behind.folder / ("Saga 001" + os.path.splitext(name)[1])
    (behind.folder / "Saga 002.cbz").write_bytes(ZIP)
    path.write_bytes(whole[: len(whole) // 4])
    assert behind.scan() == ["Saga 002.cbz"]
    (behind.folder / "Saga 002.cbz").unlink()

    # Every part that comes starts the wait again, however long the copy takes.
    for part in (2, 3):
        path.write_bytes(whole[: len(whole) * part // 4])
        assert behind.scan(25) == []
    path.write_bytes(whole)
    assert behind.scan(1) == [path.name]
    assert arriving._unfinished == {}


@pytest.mark.parametrize("minutes_behind", [0, 31])
def test_a_damaged_comic_waits_for_the_next_scan_only(behind, clock, minutes_behind):
    clock.ahead = minutes_behind * 60 + 11
    path = behind.folder / "Saga 001.cbz"
    path.write_bytes(ZIP[:-30])

    assert behind.scan() == []
    assert behind.scan(20) == []
    assert behind.scan(10) == [path.name]


class _Job:
    def __init__(self):
        self.next_run_time = "in half an hour"
        self.runs = 0

    def modify(self, next_run_time):
        self.runs += 1

    def resume(self):
        self.next_run_time = "in half an hour"


@pytest.fixture
def inbox(tmp_path, clock):
    """The watch on one folder, driven one look at a time."""
    folder = tmp_path / "inbox"
    folder.mkdir()
    job = _Job()
    ctx = SimpleNamespace(
        scheduler=SimpleNamespace(get_job=lambda _id: job),
        config=SimpleNamespace(IMPORT_DIR=str(folder), IMPORT_SCAN_INTERVAL=30),
        acquisition_workers_blocked=False,
    )
    watched = inbox_watch._Inbox()

    def look(seconds=10):
        clock.ahead += seconds
        before = job.runs
        look.soon = watched.look(ctx)
        return job.runs - before

    def add(name, content=ZIP):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (clock.time(), clock.time()))
        return path

    return SimpleNamespace(folder=folder, look=look, add=add, job=job, ctx=ctx, watched=watched)


@pytest.fixture
def quiet_inbox(inbox, clock):
    inbox.add("old.cbz")
    clock.ahead += 3600
    for _ in range(3):
        assert inbox.look(60) == 0
    return inbox


def _lists(monkeypatch):
    lists = []
    scandir = os.scandir
    monkeypatch.setattr(folder_watch.os, "scandir", lambda path: lists.append(path) or scandir(path))
    return lists


def test_a_new_comic_starts_one_scan_once_it_is_still(quiet_inbox):
    quiet_inbox.add("new.cbz")

    assert quiet_inbox.look() == 0
    assert quiet_inbox.look.soon
    assert quiet_inbox.look() == 1
    # It needs a person, or was copied rather than moved: it stays, and starts nothing again.
    assert sum(quiet_inbox.look(30) for _ in range(200)) == 0


def test_a_comic_on_its_way_during_the_first_look_is_new(inbox):
    for part in range(1, 4):
        inbox.add("new.cbz", ZIP[: 1000 * part])
        assert inbox.look() == 0
    inbox.add("new.cbz")
    assert [inbox.look(), inbox.look()] == [0, 1]


def test_a_growing_comic_starts_nothing(quiet_inbox):
    for part in range(1, 20):
        quiet_inbox.add("new.cbz", ZIP[: 1000 * part])
        assert quiet_inbox.look() == 0
    quiet_inbox.add("new.cbz")
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 1]


def test_a_batch_is_one_scan(quiet_inbox):
    for number in range(10):
        quiet_inbox.add("Saga/%s.cbz" % number)
        assert quiet_inbox.look() == 0
    assert [quiet_inbox.look(), quiet_inbox.look(), quiet_inbox.look()] == [1, 0, 0]


def test_a_long_batch_does_not_keep_the_first_comics_waiting(quiet_inbox):
    runs = 0
    quiet_inbox.add("0.cbz")
    for number in range(1, 65):
        quiet_inbox.add("%s.cbz.part" % number, b"x")
        runs += quiet_inbox.look()
    assert runs == 1


def test_a_temporary_name_counts_from_its_final_name_on(quiet_inbox):
    part = quiet_inbox.add("new.cbz.part")
    assert sum(quiet_inbox.look() for _ in range(5)) == 0

    part.rename(quiet_inbox.folder / "new.cbz")
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 1]


def test_a_copy_that_goes_on_after_a_scan_gets_another(quiet_inbox):
    quiet_inbox.add("new.cbz", ZIP[:5000])
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 1]
    quiet_inbox.add("new.cbz")
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 1]


def test_a_comic_that_changes_for_ever_gets_three_scans(quiet_inbox):
    runs = 0
    for _ in range(20):
        quiet_inbox.add("new.cbz")
        runs += quiet_inbox.look() + quiet_inbox.look()
    assert runs == 3


def test_a_quiet_inbox_is_not_listed(quiet_inbox, monkeypatch):
    lists = _lists(monkeypatch)

    for _ in range(20):
        quiet_inbox.look(30)

    assert len(lists) == 2


def test_waiting_comics_are_asked_for_their_size_for_half_an_hour_only(quiet_inbox, monkeypatch):
    for number in range(50):
        quiet_inbox.add("%s.cbz" % number)
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 1]
    quiet_inbox.look(31 * 60)
    assert not quiet_inbox.watched._folder.fresh

    lists = _lists(monkeypatch)
    quiet_inbox.look(30)
    assert not lists


def test_a_system_that_hides_when_a_folder_changed_is_listed_every_few_minutes(quiet_inbox, monkeypatch):
    monkeypatch.setattr(inbox_watch, "_changed", lambda _folder: 1)
    quiet_inbox.look()
    quiet_inbox.add("new.cbz")

    assert sum(quiet_inbox.look(30) for _ in range(12)) == 1


def test_a_share_that_comes_back_starts_nothing(quiet_inbox):
    away = quiet_inbox.folder.with_name("away")
    quiet_inbox.folder.rename(away)
    assert sum(quiet_inbox.look(30) for _ in range(5)) == 0
    away.rename(quiet_inbox.folder)

    assert sum(quiet_inbox.look(30) for _ in range(5)) == 0
    quiet_inbox.add("new.cbz")
    assert sum(quiet_inbox.look() for _ in range(3)) == 1


def test_a_running_scan_is_waited_for(quiet_inbox):
    quiet_inbox.add("new.cbz")
    quiet_inbox.look()
    with importinbox._SCAN_LOCK:
        assert quiet_inbox.look() == 0
    assert quiet_inbox.look() == 1


def test_a_comic_that_came_while_comicarr_was_stopped_is_picked_up(inbox, clock):
    inbox.add("new.cbz")

    inbox.watched = inbox_watch._Inbox(clock.time() - 3600)
    clock.ahead += 60
    inbox.watched.look(inbox.ctx)
    clock.ahead += 30
    inbox.watched.look(inbox.ctx)
    assert inbox.job.runs == 1


def test_a_restart_scans_nothing_that_the_last_scan_saw(inbox, clock):
    inbox.add("old.cbz")
    clock.ahead += 3600

    inbox.watched = inbox_watch._Inbox(clock.time())
    for _ in range(3):
        clock.ahead += 30
        inbox.watched.look(inbox.ctx)
    assert inbox.job.runs == 0


@pytest.mark.parametrize("setting", [{"IMPORT_DIR": None}, {"IMPORT_DIR": ""}, {"IMPORT_SCAN_INTERVAL": 0}])
def test_nothing_is_listed_while_the_inbox_is_off(quiet_inbox, monkeypatch, setting):
    lists = _lists(monkeypatch)
    vars(quiet_inbox.ctx.config).update(setting)
    quiet_inbox.add("new.cbz")

    assert sum(quiet_inbox.look() for _ in range(3)) == 0
    assert not lists


def test_a_folder_set_while_comicarr_runs_is_watched(quiet_inbox, tmp_path):
    """The job is paused at a start without a folder, and nothing else brings it back before the next start."""
    folder = quiet_inbox.ctx.config.IMPORT_DIR
    quiet_inbox.ctx.config.IMPORT_DIR = None
    quiet_inbox.job.next_run_time = None
    quiet_inbox.look()
    assert quiet_inbox.job.next_run_time is None

    quiet_inbox.ctx.config.IMPORT_DIR = folder
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 0]
    assert quiet_inbox.job.next_run_time
    quiet_inbox.add("new.cbz")
    assert [quiet_inbox.look(), quiet_inbox.look()] == [0, 1]


def test_a_share_that_does_not_answer_holds_up_no_stop(monkeypatch):
    ctx = runtime.current()
    asked, answer, stopping = threading.Event(), threading.Event(), threading.Event()
    workers = BackgroundWorkerRegistry()
    monkeypatch.setattr(ctx, "stopping", stopping)
    monkeypatch.setattr(inbox_watch, "_last_run", lambda: None)
    monkeypatch.setattr(inbox_watch, "LOOK_SECONDS", 0)
    monkeypatch.setattr(inbox_watch._Inbox, "look", lambda *_a: asked.set() or answer.wait(30))
    thread = workers.start(watch_inbox, name="INBOX-WATCH", daemon=True, drain=False)
    try:
        assert asked.wait(5)
        assert thread.daemon and not workers.snapshot()
    finally:
        stopping.set()
        answer.set()
        thread.join(5)
    assert not thread.is_alive()


@pytest.fixture
def scan_now(monkeypatch, tmp_path):
    ctx = SimpleNamespace(background_workers=BackgroundWorkerRegistry())
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(IMPORT_DIR=str(tmp_path)))
    yield lambda: series_service.refresh_import(ctx)
    for worker in ctx.background_workers.snapshot():
        worker.join(5)


def test_scan_now_says_how_many_files_are_still_arriving(scan_now, monkeypatch):
    done = threading.Event()

    def scan(tell_arriving):
        tell_arriving(2)
        done.wait(5)

    monkeypatch.setattr(importinbox, "inboxScan", scan)
    assert scan_now()["arriving"] == 2
    done.set()


def test_scan_now_does_not_wait_for_a_slow_folder(scan_now, monkeypatch):
    done = threading.Event()
    monkeypatch.setattr(series_service, "_INBOX_LISTING_SECONDS", 0.05)
    monkeypatch.setattr(importinbox, "inboxScan", lambda tell_arriving: done.wait(5))

    answer = scan_now()
    assert not done.is_set() and answer["success"] and answer["arriving"] == 0
    done.set()


def test_scan_now_answers_when_another_scan_is_running(scan_now, monkeypatch):
    monkeypatch.setattr(series_service, "_INBOX_LISTING_SECONDS", 5)
    monkeypatch.setattr(importinbox, "inboxScan", lambda tell_arriving: {"status": "already_running"})

    started = time.monotonic()
    assert scan_now()["arriving"] == 0
    assert time.monotonic() - started < 4
