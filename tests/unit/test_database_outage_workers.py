#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A database that is away for a while does not cost the workers their queue."""

import collections
import queue
import sqlite3
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DatabaseError, OperationalError, ProgrammingError

from comicarr.app.acquisition.maintenance import MaintenanceController, ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, pacing, runtime
from comicarr.app.core.tables import metadata
from comicarr.app.downloads import service as downloads
from comicarr.app.search import engine, service
from comicarr.app.series import watchlist_refresh

ISSUES = ("1", "2", "3", "4")


def _sqlite_error(message, code):
    error = sqlite3.OperationalError(message)
    error.sqlite_errorcode = code
    return OperationalError("statement", {}, error)


FULL = _sqlite_error("database or disk is full", sqlite3.SQLITE_FULL)


class _PostgresError(Exception):
    def __init__(self, pgcode):
        super().__init__("postgres")
        self.pgcode = pgcode


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (FULL, True),
        (_sqlite_error("database is locked", sqlite3.SQLITE_BUSY_SNAPSHOT), True),
        (_sqlite_error("disk I/O error", sqlite3.SQLITE_IOERR_SHMSIZE), True),
        (_sqlite_error("attempt to write a readonly database", sqlite3.SQLITE_READONLY), False),
        (_sqlite_error("no such column: locked", sqlite3.SQLITE_ERROR), False),
        (DatabaseError("s", {}, sqlite3.DatabaseError("database disk image is malformed")), False),
        (OperationalError("Upsert failed after 5 retries", None, None), False),
        (OperationalError("s", {}, _PostgresError(None)), True),
        (OperationalError("s", {}, _PostgresError("57P01")), True),
        (OperationalError("s", {}, _PostgresError("53100")), True),
        (OperationalError("s", {}, _PostgresError("57014")), False),
        (OperationalError("s", {}, _PostgresError("40P01")), False),
        (OperationalError("s", {}, Exception(2003, "Can't connect")), True),
        (OperationalError("s", {}, Exception(1054, "Unknown column")), False),
        (ProgrammingError("s", {}, _PostgresError("42P01")), False),
        (ValueError("database is locked"), False),
    ],
)
def test_only_a_database_that_is_away_counts_as_an_outage(error, expected):
    assert db.is_unavailable(error) is expected


class Outage:
    """The database fails every statement from the ``begin``-th on, until ``lasts`` seconds were waited."""

    def __init__(self, begin, lasts=100):
        self.begin = begin
        self.lasts = lasts
        self.statements = 0
        self.waited = []

    def statement(self, *_args):
        self.statements += 1
        if self.statements > self.begin and sum(self.waited) < self.lasts:
            raise FULL

    @property
    def came(self):
        return self.statements > self.begin

    def wait(self, seconds):
        self.waited.append(seconds)
        assert len(self.waited) < 200
        return False


@pytest.fixture
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///%s" % (tmp_path / "outage.db"))
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    monkeypatch.setattr(runtime.current(), "stopping", threading.Event())
    monkeypatch.setattr(runtime.current(), "import_lock", False)
    monkeypatch.setattr(runtime.current(), "last_refresh_ended", None)
    monkeypatch.setattr(runtime.current(), "search_lock", threading.Lock())
    yield
    db.shutdown_engine()


def _begin(monkeypatch, outage):
    monkeypatch.setattr(pacing, "wait", outage.wait)
    monkeypatch.setattr(pacing, "stopped_within", outage.wait)
    event.listen(db.get_engine(), "before_cursor_execute", outage.statement)


class _UntilEmpty(queue.Queue):
    """Ends its worker once nothing waits any more."""

    def get(self, block=True, timeout=None):
        try:
            return super().get(block=False)
        except queue.Empty:
            return "exit"


def _queued(kind, entity_type, ids, **fields):
    ledger = RunLedger()
    ledger.create_run("run", kind, "test")
    work = _UntilEmpty()
    for number in ids:
        ledger.accept_item("run", entity_type, number)
        work.put({"comicid": number, "comicname": "Series", "run_id": "run", **{key: number for key in fields}})
    return work


def _states(entity_type):
    return {number: RunLedger().get_item("run", entity_type, number)["state"] for number in ISSUES}


def _search_through(monkeypatch, outage):
    searched = collections.Counter()

    def search(command):
        searched[command.issueid] += 1
        return {"status": False}

    monkeypatch.setattr(engine, "without_feeds", nullcontext)
    monkeypatch.setattr(service, "_process_search_command", search)
    monkeypatch.setattr(service, "_record_search_worker_health", lambda *_args, **_kwargs: None)
    work = _queued("search", "issue", ISSUES, issueid=True)
    _begin(monkeypatch, outage)
    service.search_queue(work)
    return searched


@pytest.mark.parametrize("begin", range(0, 61, 3))
def test_every_search_is_made_after_an_outage_at_any_statement(monkeypatch, database, begin):
    outage = Outage(begin)

    searched = _search_through(monkeypatch, outage)

    assert outage.came
    assert set(searched) == set(ISSUES)
    # Only the one that the outage cut off may be asked for again.
    assert sum(searched.values()) <= len(ISSUES) + 1
    assert _states("issue") == dict.fromkeys(ISSUES, "no_match")


def test_a_search_that_the_database_keeps_failing_is_not_made_for_ever(monkeypatch, database):
    def full(*_args, **_kwargs):
        raise FULL

    monkeypatch.setattr(RunLedger, "record_outcome", full)

    searched = _search_through(monkeypatch, Outage(10**9))

    assert searched == dict.fromkeys(ISSUES, service._KEEP_THROUGH_OUTAGES + 1)


@pytest.mark.parametrize("begin", range(0, 57, 3))
def test_every_refresh_is_made_after_an_outage_at_any_statement(monkeypatch, database, begin):
    refreshed = collections.Counter()
    monkeypatch.setattr(
        watchlist_refresh, "refresh_series_list", lambda comicids, calledfrom: refreshed.update(comicids)
    )
    work = _queued("refresh", "series", ISSUES)
    outage = Outage(begin)
    _begin(monkeypatch, outage)

    watchlist_refresh.run_refresh_queue(work)

    assert outage.came
    assert set(refreshed) == set(ISSUES)
    assert _states("series") == dict.fromkeys(ISSUES, "succeeded")


def test_a_failed_refresh_is_recorded_after_the_outage(monkeypatch, database):
    outage = Outage(10**9)

    def fails(_comicids, calledfrom):
        outage.begin = outage.statements + 2  # After its lease is given back.
        raise watchlist_refresh.RefreshFailed()

    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", fails)
    monkeypatch.setattr(watchlist_refresh, "_report_refresh_failed", lambda *_args: None)
    work = _queued("refresh", "series", ISSUES)
    _begin(monkeypatch, outage)

    watchlist_refresh.run_refresh_queue(work)

    assert _states("series") == dict.fromkeys(ISSUES, "failed")


@pytest.mark.parametrize("worker", ["search", "refresh"])
def test_a_stop_during_the_outage_is_not_held_up_and_keeps_the_queue(monkeypatch, database, worker):
    ctx = runtime.current()
    if worker == "search":
        work = _queued("search", "issue", ISSUES, issueid=True)
        target = service.search_queue
    else:
        work = _queued("refresh", "series", ISSUES)
        target = watchlist_refresh.run_refresh_queue
    waits = threading.Event()
    stopped_within = pacing.stopped_within

    def waiting(seconds):
        waits.set()
        return stopped_within(3600)

    outage = Outage(0)
    monkeypatch.setattr(db.pacing, "stopped_within", waiting)
    event.listen(db.get_engine(), "before_cursor_execute", outage.statement)
    thread = threading.Thread(target=target, args=(work,), daemon=True)
    monkeypatch.setattr(ctx, "search_pool", thread)
    monkeypatch.setattr(ctx, "search_parked", threading.Event())
    thread.start()
    assert waits.wait(20)

    ctx.stopping.set()

    if worker == "search":
        # The shutdown does not wait for a parked search worker.
        assert ctx.search_parked.wait(20)
    else:
        thread.join(20)
        assert not thread.is_alive()
    outage.lasts = 0
    entity_type = "issue" if worker == "search" else "series"
    assert _states(entity_type) == dict.fromkeys(ISSUES, "accepted")


def test_a_long_outage_is_told_again_every_ten_minutes(monkeypatch):
    now = [0]
    told = []
    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(db.logger, "error", told.append)

    def wait(seconds):
        now[0] += seconds
        return now[0] > 3600

    def full():
        raise FULL

    monkeypatch.setattr(pacing, "stopped_within", wait)

    assert db.keep_trying(full, "The search queue") is False
    assert len(told) == 6
    assert "(0 minutes so far)" in told[0]
    assert "(50 minutes so far)" in told[-1]


@pytest.mark.parametrize("monitor", ["nzb", "torrent"])
def test_a_download_is_still_watched_after_an_outage(monkeypatch, database, monitor):
    MaintenanceController()
    ctx = runtime.current()
    seen = []
    monkeypatch.setattr(ctx, "return_nzb_queue", queue.Queue())
    monkeypatch.setattr(ctx, "use_nzbget", True)
    monkeypatch.setattr(ctx, "use_sabnzbd", False)
    monkeypatch.setattr(downloads, "_stopped_or_replaced", lambda item: seen.append(item["name"]) or True)
    work = queue.Queue()
    work.put({"name": "a", "NZBID": "1", "hash": "1", "clientmode": "nzbget"})
    work.put({"name": "b", "NZBID": "2", "hash": "2", "clientmode": "nzbget"})
    outage = Outage(0)

    def wait(seconds):
        outage.wait(seconds)
        if len(seen) == 2:
            ctx.stopping.set()
        return ctx.stopping.is_set()

    get = work.get

    def get_or_exit(*_args, **_kwargs):
        return get() if work.qsize() else "exit"

    monkeypatch.setattr(work, "get", get_or_exit)
    monkeypatch.setattr(pacing, "stopped_within", wait)
    event.listen(db.get_engine(), "before_cursor_execute", outage.statement)

    (downloads.nzb_monitor if monitor == "nzb" else downloads.worker_main)(work)

    assert sorted(seen) == ["a", "b"]


def test_the_errors_of_sqlite_itself(tmp_path):
    """The codes above are the ones that SQLite gives."""

    def error(path, statement, *setup, uri=False):
        with pytest.raises(sqlite3.Error) as raised:
            connection = sqlite3.connect(path, uri=uri, timeout=0)
            for line in setup:
                connection.execute(line)
            connection.execute(statement)
        kind = OperationalError if isinstance(raised.value, sqlite3.OperationalError) else DatabaseError
        return db.is_unavailable(kind(statement, {}, raised.value))

    path = tmp_path / "library.db"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("create table t (a)")
    (tmp_path / "damaged.db").write_bytes(b"not a database" * 500)

    assert error(path, "insert into t values (zeroblob(99999))", "pragma max_page_count = 2")
    assert error(tmp_path / "missing" / "library.db", "select 1")
    assert not error("file:%s?mode=ro" % path, "insert into t values (1)", uri=True)
    assert not error(tmp_path / "damaged.db", "select * from t")
    assert not error(path, "select locked from t")
    holder.execute("begin immediate")
    assert error(path, "insert into t values (1)")
    holder.close()
