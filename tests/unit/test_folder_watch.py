#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The Folder Monitor runs early when a download it waits for has landed.

What must hold is mostly what does NOT happen: no listing without a grab, no
early run for a file that may still be on its way, no second run for a file
that could not be imported, and nothing that can hold up a grab or the stop.
"""

import datetime
import os
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import metadata, nzblog, pipeline_journal
from comicarr.app.core.workers import BackgroundWorkerRegistry
from comicarr.app.downloads import folder_monitor, folder_watch, handoff, journal, postprocessing

NOW = datetime.datetime(2026, 6, 1, 12, 0, 0)
GRAB = folder_watch.Grab("1|p", "sabnzbd", "SABnzbd_nzo_1", 1.0)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class _Job:
    def __init__(self):
        self.next_run_time = NOW
        self.runs = 0

    def modify(self, next_run_time):
        self.runs += 1


class _Alive:
    @staticmethod
    def is_alive():
        return True


@pytest.fixture
def watch(tmp_path, monkeypatch):
    """A watch on one folder, driven one look at a time."""
    folder = tmp_path / "complete"
    folder.mkdir()
    clock = _Clock()
    monkeypatch.setattr(folder_watch, "time", clock)
    job = _Job()
    monitor = SimpleNamespace(running=False, rest_until=0.0)
    ctx = SimpleNamespace(
        scheduler=SimpleNamespace(get_job=lambda _id: job),
        config=SimpleNamespace(CHECK_FOLDER=str(folder), DOWNLOAD_SCAN_INTERVAL=5),
        import_lock=False,
        acquisition_workers_blocked=False,
        api_lock=threading.Lock(),
    )
    looker = folder_watch.FolderWatch(monitor)
    seen = {}

    def look(times=1, grabbed=-60):
        """Look, ten seconds apart; the number of early runs so far.

        ``grabbed`` is the moment of the grab, in seconds from now.
        """
        for _ in range(times):
            looker.look(ctx, seen, since=time.time() + grabbed)
            clock.now += folder_watch.LOOK_SECONDS
        return job.runs

    return SimpleNamespace(folder=folder, look=look, job=job, ctx=ctx, monitor=monitor, clock=clock, seen=seen)


def _land(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as f:
        f.write(data)
    return path


def test_a_landed_comic_runs_the_monitor_once_it_kept_still(watch):
    watch.look()
    _land(watch.folder / "Job" / "Saga 001.cbz")

    assert watch.look() == 0
    assert watch.look() == 1


def test_a_file_that_was_there_before_the_grab_waits_for_the_interval(watch):
    _land(watch.folder / "Old 001.cbz")
    watch.look(grabbed=60)

    assert watch.look(5) == 0


def test_a_file_that_landed_while_comicarr_was_stopped_is_new(watch):
    """The first look after a restart finds it already there."""
    _land(watch.folder / "Saga 001.cbz")

    assert watch.look() == 0
    assert watch.look() == 1


def test_a_growing_file_is_left_alone(watch):
    watch.look()
    for _ in range(30):
        _land(watch.folder / "Saga 001.cbz")
        assert watch.look() == 0


def test_a_copy_that_pauses_gets_three_early_runs_at_most(watch):
    """Each run finds it half-written and leaves it, as the interval's run does."""
    watch.look()
    for _ in range(10):
        _land(watch.folder / "Saga 001.cbz")
        watch.look(4)

    assert watch.job.runs == 3


def test_a_comic_that_cannot_be_imported_is_not_tried_again(watch):
    watch.look()
    _land(watch.folder / "Nobody Knows This 001.cbz")

    assert watch.look(200) == 1

    _land(watch.folder / "Saga 001.cbz")
    assert watch.look(200) == 2


@pytest.mark.parametrize("name", ["Saga 001.pdf", "Saga 001.CB7"])
def test_a_file_the_scan_cannot_check_waits_for_the_interval(watch, name):
    """Nothing tells half a PDF from a whole one, so no early run may meet one."""
    watch.look()
    _land(watch.folder / name)
    _land(watch.folder / "Saga 002.cbz")

    assert watch.look(29) == 0


@pytest.mark.parametrize("job_folder", ["_UNPACK_Saga 001", "incomplete/Saga 001", "Saga 001/__ADMIN__", "inter/Saga"])
def test_no_early_run_while_a_client_is_at_work_in_the_folder(watch, job_folder):
    watch.look()
    _land(watch.folder / job_folder / "Saga 001.cbz")
    _land(watch.folder / "Saga 002.cbz")

    assert watch.look(50) == 0


def test_another_new_file_that_still_changes_holds_the_run_back(watch):
    watch.look()
    _land(watch.folder / "Saga 001.cbz")
    for _ in range(5):
        _land(watch.folder / "Pack" / "part.bin")
        assert watch.look() == 0

    assert watch.look() == 1


def test_a_torrent_copy_belongs_to_its_own_import(watch):
    watch.look()
    _land(watch.folder / ("a" * 40 + ".copy") / "Saga 001.cbz")

    assert watch.look(5) == 0


@pytest.mark.parametrize("off", ["paused", "gone", "interval 30", "interval 0", "no folder", "import", "blocked"])
def test_a_monitor_that_is_off_or_slowed_down_by_the_user_stays_so(watch, monkeypatch, off):
    if off == "paused":
        watch.job.next_run_time = None
    elif off == "gone":
        watch.ctx.scheduler = SimpleNamespace(get_job=lambda _id: None)
    elif off.startswith("interval"):
        watch.ctx.config.DOWNLOAD_SCAN_INTERVAL = int(off.split()[1])
    elif off == "no folder":
        watch.ctx.config.CHECK_FOLDER = None
    elif off == "import":
        watch.ctx.import_lock = True
    else:
        watch.ctx.acquisition_workers_blocked = True
    monkeypatch.setattr(folder_watch.os, "scandir", lambda *_a: pytest.fail("listed a folder"))

    assert watch.look(5) == 0


@pytest.mark.parametrize("busy", ["scan", "rest", "import"])
def test_an_early_run_waits_for_the_one_before_it(watch, busy):
    watch.look()
    _land(watch.folder / "Saga 001.cbz")
    if busy == "scan":
        watch.monitor.running = True
    elif busy == "rest":
        watch.monitor.rest_until = watch.clock.now + 1000
    else:
        watch.ctx.api_lock.acquire()
    assert watch.look(5) == 0

    watch.monitor.running, watch.monitor.rest_until = False, 0.0
    if busy == "import":
        watch.ctx.api_lock.release()
    assert watch.look() == 1


def test_a_folder_that_cannot_be_read_does_not_make_old_files_new(watch):
    watch.look()
    _land(watch.folder / "Unknown 001.cbz")
    assert watch.look(3) == 1

    away = watch.folder.rename(watch.folder.with_name("away"))
    assert watch.look(3) == 1
    away.rename(watch.folder)
    assert watch.look(3) == 1


class _CountedEntry:
    def __init__(self, entry, calls):
        self._entry, self._calls = entry, calls
        self.name, self.path = entry.name, entry.path

    def is_dir(self, **kw):
        return self._entry.is_dir(**kw)

    def is_file(self, **kw):
        return self._entry.is_file(**kw)

    def stat(self, **kw):
        self._calls.append("stat")
        return self._entry.stat(**kw)


@pytest.fixture
def calls(monkeypatch):
    """Every call the watch makes on the file system."""
    made = []
    real = os.scandir

    class Counted:
        def __init__(self, path):
            made.append("list")
            self._it = real(path)

        def __enter__(self):
            return (_CountedEntry(entry, made) for entry in self._it)

        def __exit__(self, *_exc):
            self._it.close()

    monkeypatch.setattr(folder_watch.os, "scandir", Counted)
    return made


@pytest.mark.parametrize("entries", [1, 500])
def test_a_look_costs_the_same_however_many_files_are_there(watch, calls, entries):
    for n in range(entries):
        _land(watch.folder / ("Old %03d.cbz" % n))
    watch.look(grabbed=60)
    assert (calls.count("list"), calls.count("stat")) == (1, entries)

    calls.clear()
    watch.look()
    assert calls == ["list"]


def test_many_old_folders_are_not_listed_again_and_a_new_one_is(watch, calls):
    for n in range(500):
        (watch.folder / ("Old %03d" % n)).mkdir()
    watch.look()
    _land(watch.folder / "New" / "Saga 001.cbz")
    calls.clear()

    assert watch.look(2) == 1
    assert calls.count("list") == 4


# --- which grabs it waits for -------------------------------------------------


@pytest.fixture
def grabs(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config = SimpleNamespace(CHECK_FOLDER="/downloads/complete", DDL_LOCATION="/downloads/ddl", HIGHCOUNT=0)
    monkeypatch.setattr(runtime.current(), "config", config)
    shutdown_engine()
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    ctx = SimpleNamespace(config=config, nzb_pool=None, sn_pool=None)

    def add(issue_id, route="sabnzbd", stage=journal.SNATCHED, minutes=5, link=True):
        when = (NOW - datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
        with engine.begin() as conn:
            conn.execute(
                insert(pipeline_journal).values(
                    release_key="%s|%s" % (issue_id, route),
                    issueid=issue_id,
                    downloader_type=route,
                    stage=stage,
                    stage_rank=journal.STAGE_RANK[stage],
                    updated_date=when,
                )
            )
            if link:
                conn.execute(insert(nzblog).values(IssueID=issue_id, NZBName="x", PROVIDER="p"))

    yield SimpleNamespace(add=add, ctx=ctx, engine=engine, read=lambda: folder_watch.outstanding(ctx, now=NOW))
    shutdown_engine()


def test_nothing_outstanding(grabs):
    assert grabs.read() == ([], False)


@pytest.mark.parametrize("route", ["sabnzbd", "nzbget", "qbittorrent", "rtorrent"])
def test_a_grab_only_the_monitor_can_pick_up_is_waited_for(grabs, route):
    grabs.add("100", route)
    grabs.add("101", route, minutes=20)

    waiting, hands_off = grabs.read()

    assert [(grab.release_key, grab.route) for grab in waiting] == [("100|" + route, route), ("101|" + route, route)]
    assert datetime.datetime.fromtimestamp(waiting[1].sent) == NOW - datetime.timedelta(minutes=21)
    assert hands_off is False


def test_the_wait_ends_with_the_import_the_failure_and_the_limit(grabs):
    grabs.add("100")
    with grabs.engine.begin() as conn:
        # The Folder Monitor removes the link and leaves the row at "snatched".
        conn.execute(delete(nzblog))
    grabs.add("101", stage=journal.FAILED)
    grabs.add("102", stage=journal.MANUAL_REVIEW)
    grabs.add("103", minutes=121)

    assert grabs.read() == ([], False)


def test_a_grab_whose_link_is_not_written_yet_counts(grabs):
    grabs.add("100", minutes=0, link=False)

    assert grabs.read()[0]


def test_a_story_arc_link_counts(grabs):
    grabs.add("77", link=False)
    with grabs.engine.begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="S77", NZBName="x", PROVIDER="p"))

    assert grabs.read()[0]


@pytest.mark.parametrize("route, pool", [("sabnzbd", "nzb_pool"), ("nzbget", "nzb_pool"), ("deluge", "sn_pool")])
def test_a_download_comicarr_follows_itself_is_not_raced(grabs, route, pool):
    setattr(grabs.ctx, pool, _Alive)
    grabs.add("100", route)
    assert grabs.read() == ([], True)

    grabs.add("101", "nzbget" if pool == "sn_pool" else "qbittorrent")
    waiting, hands_off = grabs.read()
    assert len(waiting) == 1 and hands_off is True


@pytest.mark.parametrize(
    "location, hands_off",
    [
        ("/downloads/ddl", False),
        ("/downloads/complete", True),
        ("/downloads/complete/ddl", True),
        ("/downloads/", True),
        ("/downloads/complete2", False),
        (None, False),
    ],
)
def test_a_direct_download_into_a_monitored_folder_is_not_raced(grabs, location, hands_off):
    grabs.ctx.config.DDL_LOCATION = location
    grabs.add("100")
    grabs.add("200", "ddl", minutes=600)

    assert grabs.read()[1] is hands_off


# --- the thread ---------------------------------------------------------------


@pytest.fixture
def ctx(monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "stopping", threading.Event())
    monkeypatch.setattr(ctx, "background_workers", BackgroundWorkerRegistry())
    return ctx


def test_without_a_grab_no_folder_is_listed_and_the_thread_ends(ctx, monkeypatch):
    monkeypatch.setattr(folder_watch, "outstanding", lambda _ctx: ([], False))
    watch = folder_watch.FolderWatch(None)
    monkeypatch.setattr(watch, "look", lambda *_a: pytest.fail("looked"))

    watch.start()

    for _ in range(200):
        if watch._thread is None:
            break
        time.sleep(0.01)
    assert watch._thread is None


def test_a_share_that_never_answers_holds_up_neither_grabs_nor_the_stop(ctx, monkeypatch):
    stuck, release = threading.Event(), threading.Event()

    def look(*_args):
        stuck.set()
        release.wait(30)

    monkeypatch.setattr(folder_watch, "outstanding", lambda _ctx: ([GRAB], False))
    watch = folder_watch.FolderWatch(None)
    monkeypatch.setattr(watch, "look", look)
    watch.start()
    assert stuck.wait(5)
    thread = watch._thread
    try:
        watch.start()
        watch.start()
        assert watch._thread is thread
        assert thread.daemon
        # Shutdown joins the workers in this list.
        assert ctx.background_workers.snapshot() == ()
    finally:
        ctx.stopping.set()
        release.set()
        thread.join(5)
    assert not thread.is_alive()


def test_the_stop_ends_the_pause_between_two_looks(ctx, monkeypatch):
    looked = threading.Event()
    monkeypatch.setattr(folder_watch, "outstanding", lambda _ctx: ([GRAB], False))
    watch = folder_watch.FolderWatch(None)
    monkeypatch.setattr(watch, "look", lambda *_a: looked.set())
    watch.start()
    assert looked.wait(5)

    ctx.stopping.set()

    watch._thread.join(2)
    assert not watch._thread.is_alive()


def test_no_look_while_another_import_owns_the_folder(ctx, monkeypatch):
    asked = threading.Event()

    def outstanding(_ctx):
        asked.set()
        return [GRAB], True

    monkeypatch.setattr(folder_watch, "outstanding", outstanding)
    watch = folder_watch.FolderWatch(None)
    monkeypatch.setattr(watch, "look", lambda *_a: pytest.fail("looked"))
    watch.start()
    assert asked.wait(5)
    ctx.stopping.set()
    watch._thread.join(5)


# --- the seams ----------------------------------------------------------------


@pytest.mark.parametrize("route, started", [("sabnzbd", 1), ("qbittorrent", 1), ("ddl", 0)])
def test_an_accepted_grab_starts_the_watch(monkeypatch, route, started):
    starts = []
    monkeypatch.setattr(runtime.current(), "folder_watch", SimpleNamespace(start=lambda: starts.append(1)))
    monkeypatch.setattr(journal, "record_transition", lambda *_a, **_kw: True)
    monkeypatch.setattr(handoff, "_record_route_health", lambda *_a: None)

    result = handoff.record_acceptance("1|p", route, {"nzo_id": "a", "hash": "b", "id": "c"})

    assert result.restart_safe
    assert len(starts) == started


def test_a_watch_that_cannot_start_does_not_fail_the_grab(monkeypatch):
    def start():
        raise RuntimeError("background worker registry is closed for shutdown")

    monkeypatch.setattr(runtime.current(), "folder_watch", SimpleNamespace(start=start))

    folder_watch.grab_sent()


def test_the_monitor_says_when_it_runs_and_rests_ten_times_as_long(tmp_path, monkeypatch):
    monitor = folder_monitor.FolderCheck()
    clock = _Clock()
    monkeypatch.setattr(folder_monitor, "time", clock)
    monkeypatch.setattr(runtime.current(), "import_lock", False)
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CHECK_FOLDER=str(tmp_path)))
    monkeypatch.setattr("comicarr.app.core.job_history.job_management", lambda **_kw: None)
    during = []

    def run(_request):
        during.append(monitor.running)
        clock.now += 3
        raise OSError("gone")

    monkeypatch.setattr(postprocessing, "run", run)

    with pytest.raises(OSError):
        monitor.run()

    assert during == [True]
    assert monitor.running is False
    assert monitor.rest_until == clock.now + 30
