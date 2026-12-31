#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A direct download that a stop cut off goes on after the restart.

Real worker, real recovery and a real database. Only the fetch of the file is
scripted: it returns a file, or ends the process as a kill does.
"""

import json
import queue as queue_module
import types
import zipfile

import pytest
from sqlalchemy import select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.activity import service as activity_service
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import activity_events, comics, ddl_info, issues, metadata, nzblog, snatched
from comicarr.app.downloads import journal, recovery, service


class Killed(BaseException):
    """Ends the worker where it stands, past every handler, like kill -9."""


class App:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.fetched = []
        self.kills = 0
        self.boot()

    def boot(self):
        """A new process: nothing in memory, the database as it was."""
        ctx = runtime.current()
        self.monkeypatch.setattr(ctx, "ddl_queued", set())
        self.monkeypatch.setattr(ctx, "ddl_queue", queue_module.Queue())
        self.monkeypatch.setattr(ctx, "pp_queue", queue_module.Queue())
        service.recover_queued_ddl_commands()

    def restart(self):
        self.boot()
        return recovery.replay_pipeline()["actions"]

    def fetch(self, item):
        self.fetched.append(item["id"])
        if self.kills:
            self.kills -= 1
            # The host's name replaces the release name as soon as the file begins.
            with get_engine().begin() as conn:
                conn.execute(update(ddl_info).where(ddl_info.c.ID == item["id"]).values(filename="host-name.cbz"))
            raise Killed
        path = self.tmp_path / ("%s.cbz" % item["id"])
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("1.jpg", b"page")
        return {"success": True, "filename": path.name, "path": str(path), "link_type": item["link_type"]}

    def work(self):
        """Let the worker empty its queue. True when it was killed."""
        runtime.current().ddl_queue.put("exit")
        try:
            service.ddl_downloader(runtime.current().ddl_queue)
        except Killed:
            return True
        return False


@pytest.fixture
def app(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    config = types.SimpleNamespace(
        HIGHCOUNT=0, ENABLE_DDL=True, POST_PROCESSING=True, CACHE_DIR=str(tmp_path), DDL_LOCATION=str(tmp_path)
    )
    monkeypatch.setattr(ctx, "config", config, raising=False)
    monkeypatch.setattr(ctx, "ddl_stuck_notified", set())
    monkeypatch.setattr(ctx, "acquisition_workers_blocked", False)
    monkeypatch.setattr(ctx, "acquisition_block_reason", None)
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    running = App(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "_download_ddl_link", running.fetch)
    yield running
    shutdown_engine()


def _grab(number, name="Example %s (2026)"):
    issueid = "70%s" % number
    with get_engine().begin() as conn:
        if number == 1:
            conn.execute(comics.insert().values(ComicID="1", ComicName="Example"))
        conn.execute(issues.insert().values(IssueID=issueid, ComicID="1", Status="Snatched"))
        conn.execute(
            snatched.insert().values(IssueID=issueid, ComicID="1", Status="Snatched", Provider="DDL(GetComics)")
        )
        conn.execute(nzblog.insert().values(IssueID=issueid, PROVIDER="DDL(GetComics)", NZBName=name % number))
        conn.execute(
            ddl_info.insert().values(
                ID="d%s" % number,
                issueid=issueid,
                comicid="1",
                series="Example",
                year="2026",
                filename=name % number,
                link="https://files.invalid/%s" % number,
                mainlink="https://getcomics.invalid/%s" % number,
                site="DDL(GetComics)",
                link_type="GC-Main",
                comicinfo=json.dumps([{"ComicName": "Example", "IssueID": issueid}]),
                status="Queued",
            )
        )
    return "%s|ddl|ddl:d%s" % (issueid, number)


def _ddl(number=1):
    with get_engine().connect() as conn:
        return conn.execute(select(ddl_info).where(ddl_info.c.ID == "d%s" % number)).mappings().one()


def _issue(number=1):
    with get_engine().connect() as conn:
        return conn.execute(select(issues.c.Status).where(issues.c.IssueID == "70%s" % number)).scalar_one()


def _failed_events():
    with get_engine().connect() as conn:
        return conn.execute(select(activity_events.c.status).where(activity_events.c.status == "failed")).all()


def _cut_off(app, times=1):
    app.kills = times
    app.boot()
    assert app.work()


def test_a_download_that_a_kill_cut_off_goes_on(app):
    keys = [_grab(1), _grab(2)]
    _cut_off(app)

    assert app.restart() == {"ddl-queued-again": 1}
    # The release keeps its own name, which the blocklist knows it by.
    assert _ddl()["filename"] == "Example 1 (2026)"
    assert not app.work()

    assert sorted(app.fetched) == ["d1", "d1", "d2"]
    assert [journal.read_one(key)["stage"] for key in keys] == [journal.DOWNLOADED] * 2
    assert _ddl()["status"] == "Completed"
    assert _failed_events() == []


def test_a_kill_after_the_file_was_accepted_fetches_it_again(app):
    key = _grab(1)
    _cut_off(app)
    journal.record_transition(key, journal.SNATCHED, issueid="701", provider="DDL", downloader_type="ddl")

    assert app.restart() == {"ddl-queued-again": 1}
    app.work()

    assert journal.read_one(key)["stage"] == journal.DOWNLOADED


def test_the_download_that_the_new_worker_has_just_begun_is_left_alone(app):
    key = _grab(1)
    app.boot()
    seen = []

    def fetch(item):
        seen.append(recovery.replay_pipeline())
        return app.fetch(item)

    app.monkeypatch.setattr(service, "_download_ddl_link", fetch)
    app.work()

    assert seen[0]["actions"] == {"ddl-with-worker": 1}
    assert seen[0]["reconstructed"] == 0
    assert journal.read_one(key)["stage"] == journal.DOWNLOADED
    assert app.fetched == ["d1"]


def test_a_row_that_the_new_worker_has_not_journaled_yet_is_not_sent_to_review(app):
    _grab(1)
    app.boot()
    with get_engine().begin() as conn:
        conn.execute(update(ddl_info).values(status="Downloading"))

    recovery.replay_pipeline()

    assert _ddl()["status"] == "Downloading"


def test_a_second_restart_while_it_waits_costs_no_try(app):
    key = _grab(1)
    _cut_off(app)
    app.restart()

    assert app.restart() == {"ddl-with-worker": 1}
    app.work()

    assert journal.read_one(key)["stage"] == journal.DOWNLOADED
    assert app.fetched == ["d1", "d1"]


def test_a_download_that_takes_the_app_down_every_time_is_given_up(app):
    key = _grab(1)
    _cut_off(app, times=99)
    for _ in range(recovery.MAX_DDL_RESTARTS):
        assert app.restart() == {"ddl-queued-again": 1}
        assert app.work()

    assert app.restart() == {"ddl-given-up": 1}

    row = journal.read_one(key)
    assert (row["stage"], row["fail_reason"]) == (journal.FAILED, "ddl_interrupted_repeatedly")
    assert _issue() == "Snatched"
    assert _ddl()["status"] == "Failed"
    assert len(app.fetched) == 1 + recovery.MAX_DDL_RESTARTS
    assert not app.work()
    # Nor does a later start put the issue back on the list, to find the same release again.
    assert app.restart() == {}
    assert _issue() == "Snatched"
    assert len(app.fetched) == 1 + recovery.MAX_DDL_RESTARTS


def test_a_retry_after_giving_up_starts_with_all_tries(app):
    key = _grab(1)
    _cut_off(app, times=1 + recovery.MAX_DDL_RESTARTS)
    for _ in range(recovery.MAX_DDL_RESTARTS):
        app.restart()
        app.work()
    app.restart()

    assert service.requeue_ddl_item("d1")["success"]
    app.kills = 1
    app.boot()
    assert app.work()
    assert app.restart() == {"ddl-queued-again": 1}
    app.work()

    assert journal.read_one(key)["stage"] == journal.DOWNLOADED


@pytest.mark.parametrize("restarts", [0, 1])
def test_a_stopped_download_does_not_come_back(app, restarts):
    key = _grab(1)
    _cut_off(app)
    app.restart()

    activity_service.cancel_in_flight(kind="journal", release_key=key)
    for _ in range(restarts):
        app.restart()
    app.work()

    assert app.fetched == ["d1"]
    assert journal.read_one(key)["stage"] == journal.CANCELLED
    assert _ddl()["status"] == "Failed"
    assert _issue() == "Wanted"
