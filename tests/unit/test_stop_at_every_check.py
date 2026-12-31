#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Stop the app at each check for the stop, start it again, and end up where an undisturbed run ends.

``_Stop`` stands in for the stop signal and comes at the n-th look at it. Each
test plays its work once undisturbed, and then once for every look there is:
stopped there, with everything in memory lost, and continued by what the app
runs at its next start. The database, the files and what was asked of other
services then have to be the same.
"""

import collections
import queue
import threading
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

import comicarr.app.search.engine as engine_module
from comicarr.app.acquisition.maintenance import MaintenanceController, ensure_acquisition_schema
from comicarr.app.core import db, job_history, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import (
    acquisition_run_items,
    comics,
    ddl_info,
    failed,
    issues,
    jobhistory,
    metadata,
    nzblog,
    pipeline_journal,
    snatched,
)
from comicarr.app.downloads import folder_monitor, journal, recovery
from comicarr.app.downloads import service as downloads
from comicarr.app.downloads.torrent import monitor as torrent_monitor
from comicarr.app.manga import mangadex, mangasync
from comicarr.app.manga import sync as manga_sync
from comicarr.app.metadata import service as metadata_service
from comicarr.app.search import rss_feeds
from comicarr.app.series import add_workers, comicsync, watchlist_refresh
from comicarr.app.weekly import mangaupdates
from tests.fakes import pipeline
from tests.fakes.nzbget import FakeNzbget
from tests.fakes.sabnzbd import FakeSabnzbd

NUMBERS = ("1", "2", "3")


class _Stop(threading.Event):
    """A stop signal that comes at look number ``at``, and that no wait has to wait for."""

    def __init__(self, at=None, finished=lambda: False):
        super().__init__()
        self.at, self.finished = at, finished
        self.looks = 0
        self.came = False

    def is_set(self):
        self.looks += 1
        assert self.looks < 400, "the work does not come to an end: %s" % db.select_all(select(pipeline_journal))
        if self.looks == self.at:
            self.came = True
            self.set()
        elif self.finished():
            self.set()
        return super().is_set()

    def wait(self, timeout=None):
        return self.is_set()


@pytest.fixture
def app(tmp_path, monkeypatch):
    """``app.start()`` is a new process on the same data, ``app.empty()`` the same on none."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _seconds: None),
    )
    app = SimpleNamespace(config={}, enabled={}, count=0)

    def start(stop_at=None, finished=lambda: False):
        app.ctx = AppContext(data_dir=str(app.root), log_level=0, search_queue=queue.Queue())
        app.ctx.config = pipeline.default_config(
            SECURE_DIR=str(app.root),
            CACHE_DIR=str(app.root / "cache"),
            CHECK_FOLDER=str(app.root / "complete"),
            MANUAL_PP_FOLDER=str(app.root / "complete"),
            DDL_LOCATION=str(app.root / "complete"),
            DESTINATION_DIR=str(app.root / "library"),
            ENABLE_META=False,
            POST_PROCESSING=True,
            DUPECONSTRAINT="filesize",
            **{
                "FILE_OPTS": "move",
                **{name: value(app) if callable(value) else value for name, value in app.config.items()},
            },
        )
        app.ctx.acquisition_workers_blocked = False
        app.ctx.scheduler = SimpleNamespace(get_jobs=lambda: [], get_job=lambda _id: None)
        for name, value in app.enabled.items():
            setattr(app.ctx, name, value)
        app.stop = app.ctx.stopping = _Stop(stop_at, finished)
        monkeypatch.setattr(runtime, "_bootstrap", app.ctx)
        monkeypatch.setattr(runtime, "_runtime", None)

    def empty():
        app.count += 1
        app.root = tmp_path / str(app.count)
        for name in ("complete", "library/Absolute Batman (2024)", "cache"):
            (app.root / name).mkdir(parents=True)
        start()
        db.shutdown_engine()
        metadata.create_all(db.get_engine())
        assert ensure_acquisition_schema(db.get_engine()).ready
        app.outside = collections.Counter()

    app.start, app.empty = start, empty
    yield app
    db.shutdown_engine()


def _rows(table, *columns):
    return sorted(
        tuple(str(value) for value in row.values()) for row in db.select_all(select(*columns).select_from(table))
    )


def _database():
    """What a user can see of the work, without times and run numbers."""
    grabs, run_items = pipeline_journal.c, acquisition_run_items.c
    return {
        "comics": _rows(comics, comics.c.ComicID, comics.c.Status, comics.c.Have, comics.c.Total),
        "issues": _rows(issues, issues.c.IssueID, issues.c.Status, issues.c.Location),
        "journal": _rows(pipeline_journal, grabs.issueid, grabs.stage, grabs.fail_reason, grabs.status),
        "waiting": _rows(nzblog, nzblog.c.IssueID),
        "history": _rows(snatched, snatched.c.IssueID, snatched.c.Status, snatched.c.Provider),
        "failed": _rows(failed, failed.c.IssueID),
        "ddl": _rows(ddl_info, ddl_info.c.ID, ddl_info.c.status),
        "queued work": _rows(acquisition_run_items, run_items.entity_id, run_items.state),
        "jobs": _rows(jobhistory, jobhistory.c.JobName, jobhistory.c.status, jobhistory.c.last_error),
        "leases": MaintenanceController().status().active_leases,
    }


def _files(app):
    return sorted(str(path.relative_to(app.root)) for path in app.root.rglob("*.cb?"))


def _stop_everywhere(
    app, prepare, work, finished=lambda: False, continued=None, result=lambda: None, later=lambda: None
):
    """Returns the outcome, and at how many looks the work was stopped.

    ``later`` is what the app does by itself some time after, with a stop before it or not.
    """

    def outcome():
        return _database(), _files(app), app.outside, result()

    app.empty()
    prepare()
    app.start(finished=finished)
    work()
    later()
    undisturbed = outcome()
    look = 1
    while True:
        app.empty()
        prepare()
        app.start(stop_at=look, finished=finished)
        work()
        if not app.stop.came:
            return undisturbed, look - 1
        app.start(finished=finished)
        (continued or work)()
        later()
        assert outcome() == undisturbed, "stopped at look %s" % look
        look += 1


# --- series and files ---------------------------------------------------------


def _absolute_batman(app, status="Wanted"):
    """One comic series with three issues."""
    row = pipeline.comic_series_row(app.root / "library" / "Absolute Batman (2024)")
    issue = pipeline.comic_issue_row()
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**{**row, "Total": 3}))
        for number in NUMBERS:
            conn.execute(
                issues.insert().values(
                    **{
                        **issue,
                        "IssueID": _issue_id(number),
                        "Issue_Number": number,
                        "Int_IssueNumber": int(number) * 1000,
                        "Status": status,
                    }
                )
            )


def _issue_id(number):
    return str(int(pipeline.ISSUE_ID) + int(number))


def _file_name(number):
    return "Absolute Batman 00%s (2024).cbz" % number


# --- downloads that a client works on -----------------------------------------


def _drain_post_processing(app):
    """The post-processing worker gets the full time at a stop."""
    while app.ctx.pp_queue.qsize():
        downloads.postprocessing.run(app.ctx.pp_queue.get_nowait())


def _nothing_open():
    return not db.select_all(
        select(pipeline_journal.c.stage).where(pipeline_journal.c.stage.in_(("reserved", "snatched")))
    )


def _grab_all(app, send):
    items = []
    for number in NUMBERS:
        name = "Absolute.Batman.00%s.2024" % number
        _response, item = send(pipeline.cached_nzb(app.root, name), name, number)
        items.append(item)
    return items


@pytest.mark.parametrize("paused", [False, True])
def test_sabnzbd_downloads(app, monkeypatch, paused):
    app.config = {
        "SAB_HOST": "http://sab.test:8080",
        "SAB_APIKEY": "fake-sab-key",
        "SAB_CATEGORY": "comics",
        "SAB_VERSION": "5.1.3",
        "SAB_CLIENT_POST_PROCESSING": True,
        "SAB_DIRECTORY": lambda app: str(app.root / "complete"),
        "NZB_DOWNLOADER": 0,
    }
    app.enabled = {"use_sabnzbd": True}

    def prepare():
        app.sab = FakeSabnzbd(complete_dir=str(app.root / "complete")).install(monkeypatch)
        _absolute_batman(app)
        app.items = _grab_all(app, lambda nzb, name, n: pipeline.send_to_sab(nzb, name, issueid=_issue_id(n)))
        for job in app.sab.jobs.values():
            job["state"] = "Downloading"
        real, asked = app.sab.handle, []

        def handle(*args, **kwargs):
            """SABnzbd gets on with its jobs while Comicarr asks about them, and the second one fails.

            Paused, it still finishes what it has already fetched.
            """
            asked.append(1)
            app.sab.paused = paused and len(asked) < 9
            for place, (nzo_id, job) in enumerate(list(app.sab.jobs.items())):
                if job["state"] == "Downloading" and len(asked) > (2 if paused else 4) * (place + 1):
                    if place == 1:
                        app.sab.fail(nzo_id)
                        continue
                    path = app.root / "complete" / "comics" / job["name"] / _file_name(str(place + 1))
                    app.sab.complete(nzo_id, str(pipeline.write_download(path)))
            return real(*args, **kwargs)

        app.sab.handle = handle

    def work():
        for item in app.items:
            app.ctx.nzb_queue.put(item)
        downloads.nzb_monitor(app.ctx.nzb_queue)
        _drain_post_processing(app)

    def continued():
        app.items = []
        recovery.replay_pipeline()
        work()

    (rows, files, *_), stops = _stop_everywhere(app, prepare, work, _nothing_open, continued)

    assert [row[1] for row in rows["issues"]].count("Downloaded") == 2
    assert [name for name in files if name.startswith("library")] == [
        "library/Absolute Batman (2024)/" + _file_name(number) for number in ("1", "3")
    ]
    assert stops >= 8


def test_nzbget_downloads(app, monkeypatch):
    fake = FakeNzbget()
    app.config = {
        "NZBGET_HOST": fake.host,
        "NZBGET_PORT": fake.port,
        "NZBGET_USERNAME": fake.username,
        "NZBGET_PASSWORD": fake.password,
        "NZBGET_CATEGORY": fake.category,
        "NZBGET_CLIENT_POST_PROCESSING": True,
        "NZBGET_DIRECTORY": lambda app: str(app.root / "complete"),
        "NZB_DOWNLOADER": 1,
    }
    app.enabled = {"use_nzbget": True}

    def prepare():
        app.nzbget = FakeNzbget().install(monkeypatch)
        _absolute_batman(app)

        def send(nzb, name, number):
            sender = pipeline.nzbget.NZBGet()
            return pipeline._hand_off("nzbget", lambda: sender.sender(str(nzb)), name, issueid=_issue_id(number))

        app.items = _grab_all(app, send)
        for nzbid, job in app.nzbget.jobs.items():
            app.nzbget.start(nzbid, then="health" if nzbid == 2 else "success", polls=2 * nzbid)
            pipeline.write_download(app.root / "complete" / "comics" / job["name"] / _file_name(nzbid))

    def work():
        for item in app.items:
            app.ctx.nzb_queue.put(item)
        downloads.nzb_monitor(app.ctx.nzb_queue)
        _drain_post_processing(app)

    def continued():
        app.items = []
        recovery.replay_pipeline()
        work()

    (rows, *_), stops = _stop_everywhere(app, prepare, work, _nothing_open, continued)

    assert [row[1] for row in rows["issues"]].count("Downloaded") == 2
    assert stops >= 5


def test_torrents(app, monkeypatch):
    app.config = {"LOCAL_TORRENT_PP": True, "QBITTORRENT_FOLDER": lambda app: str(app.root / "seeding")}
    app.enabled = {"use_qbittorrent": True}
    hashes = {str(int(number)) * 40: number for number in NUMBERS}

    def probe(torrent_hash, _waiting):
        number = hashes[torrent_hash]
        app.asked[number] += 1
        done = app.asked[number] > 1 + int(number)
        path = app.root / "seeding" / _file_name(number)
        if done and not path.exists():
            pipeline.write_download(path)
        if app.asked[number] == 2:
            return torrent_monitor.unreachable("restarting")
        return torrent_monitor._found(
            torrent_hash, name=path.name, folder=str(path.parent), completed=done, files=[str(path)]
        )

    monkeypatch.setitem(torrent_monitor._PROBES, "qbittorrent", probe)

    def prepare():
        app.asked = collections.Counter()
        _absolute_batman(app)
        app.items = []
        for torrent_hash, number in hashes.items():
            name = "Absolute.Batman.00%s.2024" % number
            _response, item = pipeline._hand_off(
                "qbittorrent",
                lambda torrent_hash=torrent_hash: {"status": True, "hash": torrent_hash},
                name,
                issueid=_issue_id(number),
            )
            app.items.append({**item, "hash": torrent_hash, "provider": pipeline.INDEXER, "nzbname": name})

    def work():
        for item in app.items:
            app.ctx.snatched_queue.put(item)
        downloads.worker_main(app.ctx.snatched_queue)
        _drain_post_processing(app)

    def continued():
        app.items = []
        recovery.replay_pipeline()
        # The in-flight sweep, for what the client did not answer about at the start.
        for row in journal.read_open():
            if (journal.load_payload(row["payload_json"]) or {}).get(recovery.RECHECK_FLAG):
                recovery.recheck(row)
        work()

    (rows, *_), stops = _stop_everywhere(app, prepare, work, _nothing_open, continued)

    assert [row[1] for row in rows["issues"]] == ["Downloaded"] * 3
    assert stops >= 8


def test_direct_downloads(app, monkeypatch):
    command = {
        "link": "https://mirror.test/a",
        "site": "DDL(GetComics)",
        "series": "Absolute Batman",
        "year": "2024",
        "size": "50 MB",
        "comicid": pipeline.COMIC_ID,
        "oneoff": False,
        "link_type": "GC-Main",
        "mainlink": "https://getcomics.test/batman",
        "comicinfo": [{"pack": False, "booktype": None}],
        "packinfo": None,
        "remote_filesize": 0,
        "resume": None,
        "pack": False,
    }

    app.config = {"ENABLE_DDL": True}

    def download(item):
        number = item["id"]
        app.outside["download %s" % number] += 1
        if number == "2":
            return {"success": False, "filename": None, "path": None}
        if number == "4":
            raise ValueError("poison")
        path = pipeline.write_download(app.root / "complete" / _file_name(number))
        return {"success": True, "filename": path.name, "path": str(path)}

    monkeypatch.setattr(downloads, "_download_ddl_link", download)
    monkeypatch.setattr(downloads, "_next_getcomics_mirror", lambda *_args, **_kwargs: None)

    def prepare():
        _absolute_batman(app)
        for number in (*NUMBERS, "4"):
            values = {"id": number, "issueid": _issue_id(number), "issues": number, "filename": "Batman %s" % number}
            assert downloads.queue_ddl_download({**command, **values})["success"]

    def work():
        recovery.replay_pipeline()
        downloads.recover_queued_ddl_commands()
        downloads.ddl_downloader(app.ctx.ddl_queue)
        _drain_post_processing(app)

    def finished():
        return not db.select_all(select(ddl_info.c.ID).where(ddl_info.c.status == "Queued"))

    (rows, _files, outside, _), stops = _stop_everywhere(app, prepare, work, finished)

    assert set(outside.values()) == {1}
    assert len(outside) == 4
    assert [row[1] for row in rows["ddl"]].count("Completed") == 2
    assert stops >= 4


# --- the folder scan ----------------------------------------------------------


@pytest.mark.parametrize("file_opts", ["move", "copy"])
@pytest.mark.parametrize("folders", [False, True])
def test_the_folder_scan(app, file_opts, folders):
    """With a second file for issue 1, and a file that belongs to no series.

    One scan imports one file for an issue. The other one follows with the next
    scan five minutes later, or with the first one after a stop.
    """
    app.config = {"FILE_OPTS": file_opts}

    def prepare():
        _absolute_batman(app)
        for number in NUMBERS:
            pipeline.write_download(_put(number) / _file_name(number))
        second = pipeline.write_download(_put("4") / "Absolute Batman 001 (2024) (Digital).cbz")
        with zipfile.ZipFile(second, "a") as archive:
            archive.writestr("002.jpg", b"page" * 500)
        pipeline.write_download(app.root / "complete" / "Nobody Knows This 001 (2024).cbz")

    def _put(number):
        return app.root / "complete" / ("Job %s" % number if folders else "")

    def scan():
        folder_monitor.FolderCheck().run()

    (rows, files, *_), stops = _stop_everywhere(app, prepare, scan, later=scan)

    assert [row[1] for row in rows["issues"]] == ["Downloaded"] * 3
    assert "complete/Nobody Knows This 001 (2024).cbz" in files
    # Whether the other file for issue 1 is imported too depends on the order the disk lists them in.
    assert len([name for name in files if name.startswith("library")]) in (3, 4)
    assert stops == 3


# --- queued refreshes ---------------------------------------------------------


def test_queued_refreshes(app, monkeypatch):
    def refresh(comic_ids, calledfrom=None):
        app.outside["refresh %s" % comic_ids[0]] += 1
        if comic_ids == ["2"]:
            raise RuntimeError("ComicVine refused")

    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", refresh)
    monkeypatch.setattr(
        watchlist_refresh.add,
        "update_issue_data",
        lambda comicid, *_args, **values: app.outside.update({"update %s %s" % (comicid, sorted(values.items())): 1}),
    )

    def prepare():
        series = [{"comicid": i, "comicname": "Saga", "seriesyear": "2012"} for i in ("1", "2", "3")]
        weekly = {"r_mode": "updateissuedata", "calledfrom": "weekly", "serieslast_updated": "2026-01-01"}
        add_workers.queue_refreshes([*series, {**series[0], "comicid": "4", **weekly}], start_worker=False)

    def work():
        add_workers.replay_refresh_obligations(start_worker=False)
        app.ctx.refresh_queue.put("exit")
        watchlist_refresh.run_refresh_queue(app.ctx.refresh_queue)

    (rows, _files, outside, _), stops = _stop_everywhere(app, prepare, work)

    assert set(outside.values()) == {1} and len(outside) == 4
    assert [state for _id, state in rows["queued work"]] == ["succeeded", "failed", "succeeded", "succeeded"]
    assert stops == 4


# --- the manga sync job -------------------------------------------------------


def test_the_manga_sync_job(app, monkeypatch):
    def add_manga(comic_id):
        app.outside["add %s" % comic_id] += 1
        db.upsert(
            "issues",
            {"ComicID": comic_id, "ChapterNumber": "1", "Issue_Number": "1", "Status": "Wanted"},
            {"IssueID": comic_id + "-ch1"},
        )

    def search(*args, **_kwargs):
        issue_id = args[7]
        if issue_id.endswith("ch2"):
            app.outside["grab %s" % issue_id] += 1
            db.upsert("issues", {"Status": "Snatched"}, {"IssueID": issue_id})

    monkeypatch.setattr("comicarr.app.series.add.add_manga", add_manga)
    monkeypatch.setattr(
        mangadex,
        "get_all_chapters",
        lambda _id: [{"chapter": str(n), "publish_at": "2020-01-01T00:00:00"} for n in range(1, 4)],
    )
    monkeypatch.setattr(rss_feeds, "series_has_rss_match", lambda *_args: True)
    monkeypatch.setattr(engine_module, "search_init", search)

    def prepare():
        for comic_id in ("md-1", "md-2", "md-3"):
            row = {"ComicName": comic_id, "ComicYear": "2020", "Status": "Active", "ContentType": "manga"}
            db.upsert("comics", row, {"ComicID": comic_id})
        add_manga("md-2")
        app.outside.clear()

    def work():
        """The scheduler, at a start and once: it runs the job when it is due and notes how it ended."""
        last = db.select_one(select(jobhistory.c.prev_run_timestamp).where(jobhistory.c.JobName == "Manga ledger sync"))
        now = time.time()
        due = manga_sync.next_interval_run(last and last["prev_run_timestamp"], 1440, now).timestamp()
        if last is None or due <= now + time.timezone:
            job_history.persist_scheduler_event(
                SimpleNamespace(
                    job_id="manga_sync",
                    code=job_history.EVENT_JOB_EXECUTED,
                    retval=manga_sync.run_manga_sync(),
                    scheduled_run_time=None,
                )
            )

    (rows, _files, outside, _), stops = _stop_everywhere(app, prepare, work)

    assert set(outside.values()) == {1}
    assert sorted(outside) == ["add md-1", "add md-3", "grab md-1-ch2", "grab md-2-ch2", "grab md-3-ch2"]
    assert len(rows["issues"]) == 9
    assert stops >= 12


# --- work that the user starts again ------------------------------------------


@pytest.mark.parametrize("kind", ["comic", "manga"])
def test_library_scans(app, monkeypatch, kind):
    module, scan = (comicsync, comicsync.comicScan) if kind == "comic" else (mangasync, mangasync.mangaScan)
    app.config = {"COMICVINE_API": "key", "FOLDER_FORMAT": "$Series ($Year)"}
    monkeypatch.setattr("comicarr.app.metadata.cv.getComic", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("comicarr.app.search.mb.findComic", lambda *_args, **_kwargs: {"results": []})
    monkeypatch.setattr(mangadex, "search_manga", lambda *_args, **_kwargs: {"results": []})

    def prepare():
        monkeypatch.setattr(module, "_SCAN_LOCK", threading.Lock())
        library = app.root / "library"
        (library / "Absolute Batman (2024)").rmdir()
        if kind == "comic":
            _absolute_batman(app)
        else:
            row = {"ComicName": "Saga", "ComicYear": "2012", "Status": "Active", "ContentType": "manga"}
            db.upsert("comics", {**row, "ComicLocation": str(library / "Saga")}, {"ComicID": "md-1"})
            chapter = {"ComicID": "md-1", "ChapterNumber": "1", "Issue_Number": "1", "Status": "Wanted"}
            db.upsert("issues", chapter, {"IssueID": "md-1-ch1"})
            pipeline.write_download(library / "Saga" / "Saga c001.cbz")
        for name in ("Akira (1988)", "Batman (2016)", "Absolute Batman (2024)", "Lazarus (2013)"):
            path = pipeline.write_download(library / name / ("%s 001.cbz" % name))
            with zipfile.ZipFile(path, "a") as archive:
                notes = "Tagged with ComicTagger using info from Comic Vine. [Issue ID 7]"
                archive.writestr(
                    "ComicInfo.xml",
                    "<ComicInfo><Series>%s</Series><Notes>%s</Notes></ComicInfo>" % (name.split(" (")[0], notes),
                )

    def scanned():
        # Half a scan is not offered as a whole one; a new process starts with none.
        progress = module.get_scan_progress()
        return progress["status"], sorted(str(entry) for entry in progress["results"])

    (rows, *_, results), stops = _stop_everywhere(app, prepare, lambda: scan(str(app.root / "library")), result=scanned)

    assert results[0] == "completed"
    assert "Downloaded" in [row[1] for row in rows["issues"]]
    assert stops >= 10


@pytest.mark.parametrize("run", ["_thread_bulk_meta", "_thread_group_meta"])
def test_tagging(app, monkeypatch, run):
    """The user tags the series again. A file is tagged whole or not at all, and the rescan always runs."""
    monkeypatch.setattr(
        metadata_service, "_do_manual_metatag", lambda issue_id, group=False: app.tagged.add(issue_id) or True
    )
    monkeypatch.setattr(
        metadata_service.series_rescan, "rescan_series", lambda _id: app.rescans.append(sorted(app.tagged))
    )

    def prepare():
        app.tagged, app.rescans = set(), []

    def work():
        series = {"ComicID": "c", "ComicName": "Saga", "ComicYear": "2012"}
        getattr(metadata_service, run)(series, [{"IssueID": number} for number in NUMBERS])
        assert app.rescans[-1] == sorted(app.tagged)

    (*_, tagged), stops = _stop_everywhere(app, prepare, work, result=lambda: sorted(app.tagged))

    assert tagged == list(NUMBERS)
    assert stops == 3


def test_mangaupdates(app, monkeypatch):
    app.config = {"MANGADEX_ENABLED": True}
    pages = 3

    def answer(method, url, params=None, json=None, **_kwargs):
        if url.endswith("/releases/days"):
            page = params["page"]
            record = {"id": page, "release_date": time.strftime("%Y-%m-%d"), "title": "T", "chapter": str(page)}
            body = {"total_hits": pages, "results": [{"record": record, "metadata": {"series": {"series_id": page}}}]}
        elif url.endswith("/series/search"):
            body = {"results": [{"record": {"series_id": 1, "title": "T", "type": "Manga"}}]}
        else:
            body = {"title": "T", "type": "Manga"}
        return SimpleNamespace(status_code=200, json=lambda: body)

    monkeypatch.setattr(mangaupdates.requests, "request", MagicMock(side_effect=answer))

    def prepare():
        fresh = {"thread": None, "last_attempt": 0.0, "last_error": None}
        monkeypatch.setattr(mangaupdates, "_state", fresh)
        monkeypatch.setattr(mangaupdates, "_cache", {"path": None, "mtime": None, "data": None})
        monkeypatch.setattr(mangaupdates, "_last_request", [0.0])

    def work():
        mangaupdates._run_refresh()

    def cached():
        data = mangaupdates.load()
        series = {key: {**entry, "fetched_at": None} for key, entry in data["series"].items()}
        return data["fetched_at"] is not None, data["releases"], series, mangaupdates._state["last_error"]

    (*_, (complete, releases, series, error)), stops = _stop_everywhere(app, prepare, work, result=cached)

    assert complete and len(releases) == len(series) == pages and error is None
    assert stops >= 6
