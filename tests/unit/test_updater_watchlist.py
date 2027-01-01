#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import datetime
import json
import queue
import re
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from sqlalchemy import create_engine, select

from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController, ensure_acquisition_schema
from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.common import dates as common_dates
from comicarr.app.core import job_history, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, comics, issues, jobhistory, metadata
from comicarr.app.metadata import cv
from comicarr.app.series import add, add_workers, folder_rescan, watchlist_refresh
from comicarr.app.series import queries as series_queries


class _LeaseContext:
    def __enter__(self):
        return SimpleNamespace(lease_id="test", epoch=0)

    def __exit__(self, *_args):
        return False


class _OpenMaintenance:
    def lease(self, *_args, **_kwargs):
        return _LeaseContext()

    def assert_lease_current(self, _lease):
        return True


def test_bulk_issue_update_persists_issue_location(monkeypatch):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(issues.insert(), {"IssueID": "issue-1", "Status": "Wanted"})

    monkeypatch.setattr(watchlist_refresh.db, "get_engine", lambda: engine)

    folder_rescan._bulk_update_issue_rows(
        issues,
        [
            {
                "IssueID": "issue-1",
                "Status": "Downloaded",
                "ComicSize": "123",
                "Location": "Absolute Batman 001.cbz",
            }
        ],
        ("Status", "ComicSize", "Location"),
    )

    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "issue-1")).mappings().one()

    assert row["Status"] == "Downloaded"
    assert row["Location"] == "Absolute Batman 001.cbz"


@pytest.fixture
def acquisition_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    ledger = RunLedger(get_engine())
    yield ledger
    shutdown_engine()


def test_refresh_worker_survives_legacy_missing_year_payload(monkeypatch):
    refresh_queue = queue.Queue()
    refresh_queue.put({"comicid": "1", "comicname": "Legacy Series"})
    refresh_queue.put({"comicid": "2", "comicname": "Current Series", "seriesyear": "2026"})
    refresh_queue.put("exit")
    update = MagicMock()
    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", update)
    monkeypatch.setattr(watchlist_refresh.pacing, "stopped_within", lambda _seconds: False)

    watchlist_refresh.run_refresh_queue(refresh_queue, maintenance=_OpenMaintenance())

    assert update.call_args_list == [
        call(["1"], calledfrom="refresh"),
        call(["2"], calledfrom="refresh"),
    ]


class _RefreshClock:
    """Runs refreshes that take ten seconds each; time passes only there and in waits."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        self.spans = []
        monkeypatch.setattr(runtime.current(), "last_refresh_ended", None)
        monkeypatch.setattr(watchlist_refresh, "time", self)
        monkeypatch.setattr(watchlist_refresh.pacing, "stopped_within", self.sleep)
        monkeypatch.setattr(watchlist_refresh, "refresh_series_list", self._refresh)

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def _refresh(self, comic_ids, calledfrom=None):
        started = self.now
        self.now += 10
        self.spans.append((started, self.now))
        if comic_ids == ["broken"]:
            raise RuntimeError("metadata provider failed")

    def work(self, *comic_ids):
        """One worker's life: these refreshes, then retirement."""
        commands = queue.Queue()
        for comic_id in comic_ids:
            commands.put({"comicid": comic_id, "comicname": "Series"})
        commands.put("exit")
        watchlist_refresh.run_refresh_queue(commands, maintenance=_OpenMaintenance())


def test_a_single_refresh_starts_at_once(monkeypatch):
    clock = _RefreshClock(monkeypatch)

    clock.work("1")

    assert clock.spans == [(1000, 1010)]


def test_refreshes_in_a_batch_keep_three_seconds_between_them(monkeypatch):
    clock = _RefreshClock(monkeypatch)

    clock.work("1", "broken", "3")

    assert clock.spans == [(1000, 1010), (1013, 1023), (1026, 1036)]


def test_a_new_worker_keeps_the_distance_to_the_last_refresh(monkeypatch):
    """An idle worker retires after a second, so a click right after a refresh starts a new one."""
    clock = _RefreshClock(monkeypatch)

    clock.work("1")
    clock.now += 1
    clock.work("2")
    clock.now += 60
    clock.work("3")

    assert clock.spans == [(1000, 1010), (1013, 1023), (1083, 1093)]


def test_idle_refresh_worker_cannot_retire_across_concurrent_enqueue():
    refresh_queue = queue.Queue()
    started = threading.Event()
    result = []

    def attempt_retirement():
        started.set()
        result.append(add_workers.refresh_worker_should_retire(refresh_queue))

    with add_workers._REFRESH_WORKER_LOCK:
        worker = threading.Thread(target=attempt_retirement)
        worker.start()
        assert started.wait(timeout=1)
        refresh_queue.put({"comicid": "160294"})
    worker.join(timeout=1)

    assert not worker.is_alive()
    assert result == [False]


def test_refresh_thread_persists_before_queue_handoff(monkeypatch, acquisition_ledger):
    class InspectingQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            persisted = acquisition_ledger.get_item(item["run_id"], "series", item["comicid"])
            assert persisted["state"] == "accepted"
            super().put(item, *args, **kwargs)

    refresh_queue = InspectingQueue()
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)

    add_workers.queue_refreshes(
        [{"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"}],
        ledger=acquisition_ledger,
        run_id="refresh-run",
        trigger="test",
        start_worker=False,
    )

    assert refresh_queue.get_nowait()["run_id"] == "refresh-run"
    assert acquisition_ledger.get_run("refresh-run")["accepted_count"] == 1


def test_active_maintenance_blocks_refresh_handoff_but_keeps_obligation(monkeypatch, acquisition_ledger):
    refresh_queue = queue.Queue()
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    controller = MaintenanceController(get_engine())
    controller.acquire_fence("owner", "repair-1", reason="repair apply")

    with pytest.raises(MaintenanceBlocked):
        add_workers.queue_refreshes(
            [{"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"}],
            ledger=acquisition_ledger,
            run_id="refresh-blocked",
            trigger="test",
            start_worker=False,
            maintenance=controller,
        )

    assert refresh_queue.empty()
    assert acquisition_ledger.get_item("refresh-blocked", "series", "160294")["state"] == "accepted"


def test_refresh_replay_resets_running_item_without_count_inflation(monkeypatch, acquisition_ledger):
    acquisition_ledger.create_run("refresh-replay", "refresh", "test")
    acquisition_ledger.accept_item(
        "refresh-replay",
        "series",
        "160294",
        payload={"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"},
    )
    acquisition_ledger.claim_item("refresh-replay", "series", "160294")
    refresh_queue = queue.Queue()
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)

    replayed = add_workers.replay_refresh_obligations(ledger=acquisition_ledger, start_worker=False)

    assert replayed == 1
    assert refresh_queue.get_nowait()["run_id"] == "refresh-replay"
    assert acquisition_ledger.get_item("refresh-replay", "series", "160294")["state"] == "accepted"
    assert acquisition_ledger.get_run("refresh-replay")["accepted_count"] == 1


def test_refresh_replay_preserves_weekly_mode_arguments(monkeypatch, acquisition_ledger):
    refresh_queue = queue.Queue()
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    add_workers.queue_refreshes(
        {
            "r_mode": "updateissuedata",
            "comicid": "160294",
            "comicname": "Absolute Batman",
            "seriesyear": "2024",
            "calledfrom": "weeklycheck",
            "serieslast_updated": "2026-07-10 08:00:00",
        },
        ledger=acquisition_ledger,
        run_id="refresh-weekly",
        trigger="test",
        start_worker=False,
    )
    refresh_queue.get_nowait()
    acquisition_ledger.claim_item("refresh-weekly", "series", "160294")

    add_workers.replay_refresh_obligations(ledger=acquisition_ledger, start_worker=False)

    replayed = refresh_queue.get_nowait()
    assert replayed["run_id"] == "refresh-weekly"
    assert replayed["r_mode"] == "updateissuedata"
    assert replayed["calledfrom"] == "weeklycheck"
    assert replayed["serieslast_updated"] == "2026-07-10 08:00:00"


def test_import_lock_requeues_refresh_before_durable_claim(monkeypatch, acquisition_ledger):
    refresh_queue = queue.Queue()
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    monkeypatch.setattr(runtime.current(), "import_lock", True)
    monkeypatch.setattr(watchlist_refresh.time, "sleep", lambda _seconds: None)
    add_workers.queue_refreshes(
        [{"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"}],
        ledger=acquisition_ledger,
        run_id="refresh-import-lock",
        trigger="test",
        start_worker=False,
    )
    original_put = refresh_queue.put

    def stop_before_requeued_item(item, *args, **kwargs):
        original_put("exit")
        original_put(item, *args, **kwargs)

    monkeypatch.setattr(refresh_queue, "put", stop_before_requeued_item)

    watchlist_refresh.run_refresh_queue(refresh_queue, ledger=acquisition_ledger)

    item = acquisition_ledger.get_item("refresh-import-lock", "series", "160294")
    assert item["state"] == "accepted"
    assert item["attempt_count"] == 0


def test_durable_refresh_failure_does_not_kill_following_item(monkeypatch, acquisition_ledger):
    refresh_queue = queue.Queue()
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    monkeypatch.setattr(runtime.current(), "import_lock", False)
    monkeypatch.setattr(watchlist_refresh.pacing, "stopped_within", lambda _seconds: False)
    update = MagicMock(side_effect=[RuntimeError("metadata provider failed"), None])
    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", update)
    add_workers.queue_refreshes(
        [
            {"comicid": "1", "comicname": "Broken Series", "seriesyear": "2024"},
            {"comicid": "2", "comicname": "Current Series", "seriesyear": "2026"},
        ],
        ledger=acquisition_ledger,
        run_id="refresh-poison",
        trigger="test",
        start_worker=False,
    )
    refresh_queue.put("exit")

    watchlist_refresh.run_refresh_queue(refresh_queue, ledger=acquisition_ledger)

    failed = acquisition_ledger.get_item("refresh-poison", "series", "1")
    succeeded = acquisition_ledger.get_item("refresh-poison", "series", "2")
    assert failed["state"] == "failed"
    assert failed["reason"] == "metadata provider failed"
    assert succeeded["state"] == "succeeded"
    assert update.call_count == 2


def _configure_updater(monkeypatch, *, annuals_on, rows, cv_results):
    refresh_thread = MagicMock()
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(ANNUALS_ON=annuals_on, BACKFILL_TIMESPAN=15),
    )
    monkeypatch.setattr(runtime.current(), "db_backfill", False)
    monkeypatch.setattr(runtime.current(), "updater_status", "Waiting")
    monkeypatch.setattr(runtime.current(), "refresh_queue", queue.Queue())
    monkeypatch.setattr(add, "refresh_series", refresh_thread)
    monkeypatch.setattr(
        watchlist_refresh,
        "cv",
        SimpleNamespace(
            updated_at=cv.updated_at,
            getComic=lambda **_kwargs: {
                "count": max(1, len(cv_results)),
                "totalcount": max(1, len(cv_results)),
                "results": cv_results,
            },
        ),
    )
    monkeypatch.setattr(watchlist_refresh.db, "select_one", MagicMock(return_value=None))
    monkeypatch.setattr(watchlist_refresh.db, "select_all", MagicMock(return_value=rows))
    monkeypatch.setattr(watchlist_refresh.db, "upsert", MagicMock())
    monkeypatch.setattr(job_history, "job_management", MagicMock())
    monkeypatch.setattr(common_dates, "utctimestamp", MagicMock(return_value="now"))
    return refresh_thread


def test_watchlist_updater_skips_non_comicvine_series_ids(monkeypatch):
    refresh_thread = _configure_updater(
        monkeypatch,
        annuals_on=False,
        cv_results=[
            {
                "comicid": {"id": 123},
                "last_updated": "2026-07-10 08:00:00",
            }
        ],
        rows=[
            {
                "ComicID": "mal-1",
                "ComicName": "Manga Series",
                "Status": "Active",
                "ComicYear": "2026",
                "LastUpdated": "2026-07-01 08:00:00",
                "Total": 10,
            },
            {
                "ComicID": "123",
                "ComicName": "Comic Series",
                "Status": "Active",
                "ComicYear": "2026",
                "LastUpdated": "2026-07-01 08:00:00",
                "Total": 10,
            },
        ],
    )

    watchlist_refresh.run_scheduled_refresh()

    refresh_thread.assert_called_once_with([{"comicid": 123, "comicname": "Comic Series", "seriesyear": "2026"}])


@pytest.mark.parametrize("r_mode, refreshed", [(None, False), ("manualannual", True)])
def test_watchlist_updater_does_not_queue_a_waiting_series_again(monkeypatch, r_mode, refreshed):
    refresh_thread = _configure_updater(
        monkeypatch,
        annuals_on=False,
        cv_results=[{"comicid": {"id": 123}, "last_updated": "2026-07-10 08:00:00"}],
        rows=[
            {
                "ComicID": "123",
                "ComicName": "Comic Series",
                "Status": "Active",
                "ComicYear": "2026",
                "LastUpdated": "2026-07-01 08:00:00",
                "Total": 10,
            }
        ],
    )
    waiting = {"comicid": "123", "comicname": "Comic Series", "seriesyear": "2026", "run_id": "r", "r_mode": r_mode}
    runtime.current().refresh_queue.put(waiting)

    watchlist_refresh.run_scheduled_refresh()

    assert refresh_thread.called is refreshed


def test_watchlist_updater_keeps_annual_release_lookup_id_as_text(monkeypatch):
    refresh_thread = _configure_updater(
        monkeypatch,
        annuals_on=True,
        cv_results=[],
        rows=[
            {
                "ComicID": "456",
                "ComicName": None,
                "Status": "Active",
                "ComicYear": "2026",
                "LastUpdated": None,
                "Total": 0,
                "ReleaseComicID": None,
            }
        ],
    )

    watchlist_refresh.run_scheduled_refresh()

    refresh_thread.assert_called_once_with([{"comicid": 456, "comicname": None, "seriesyear": "2026"}])
    annual_lookup = watchlist_refresh.db.select_one.call_args.args[0]
    release_id = next(iter(annual_lookup.compile().params.values()))
    assert release_id == "456"
    assert isinstance(release_id, str)


def _run_db_updater_with_stored(monkeypatch, last_date):
    """Run the scheduled DB Updater against a real SQLite jobhistory row.

    ComicVine is stubbed to report an outage so the run stops right after it
    picks its start date, which is what these tests check.
    """
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            jobhistory.insert(),
            {"JobName": "DB Updater", "prev_run_datetime": "2026-10-01 00:00:00", "last_date": last_date},
        )
    monkeypatch.setattr(watchlist_refresh.db, "get_engine", lambda: engine)
    monkeypatch.setattr(job_history, "job_management", MagicMock())
    get_comic = MagicMock(return_value=False)
    monkeypatch.setattr(watchlist_refresh.cv, "getComic", get_comic)

    watchlist_refresh.run_scheduled_refresh(sched=True)

    get_comic.assert_called_once()
    return get_comic.call_args.kwargs["dateinfo"]


def test_db_updater_reads_text_last_date(monkeypatch):
    # jobhistory.last_date is TEXT, so SQLite returns the epoch as a string (#1592).
    assert _run_db_updater_with_stored(monkeypatch, "1791798533") == "2026-10-12 09:48:53"


def test_db_updater_falls_back_to_previous_run_when_last_date_unreadable(monkeypatch):
    assert _run_db_updater_with_stored(monkeypatch, "not-a-timestamp") == "2026-10-01 00:00:00"


def test_db_updater_reads_the_previous_run_in_the_format_it_is_stored(monkeypatch):
    assert watchlist_refresh._utc_text("2026-10-01T00:00:00+00:00") == "2026-10-01 00:00:00"
    assert watchlist_refresh._utc_text("2026-10-01 00:00:00") == "2026-10-01 00:00:00"
    assert watchlist_refresh._utc_text(None) is None


@pytest.fixture
def updater(monkeypatch):
    """The DB Updater on a real database, with ComicVine's HTTP session faked."""
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    local = datetime.datetime.fromtimestamp(NOW - 3600).strftime("%Y-%m-%d %H:%M:%S")
    with engine.begin() as conn:
        series = {"ComicYear": "2026", "Status": "Active", "LastUpdated": local}
        conn.execute(comics.insert(), [{**series, "ComicID": i, "ComicName": "Series " + i} for i in ("7001", "7002")])
        conn.execute(annuals.insert(), {"IssueID": "1", "ComicID": "7002", "ReleaseComicID": "9002", "Deleted": 0})
    asked, queued = [], []
    answers = []

    def get(url, **_kwargs):
        asked.append(re.search(r"date_last_updated:([^&|]*)", url).group(1))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        total, changes = answer
        results = [{"id": 1, "issue_number": "1", "volume": {"id": i}, "date_last_updated": at} for i, at in changes]
        body = {"status_code": 1, "number_of_total_results": total, "results": results}
        return SimpleNamespace(status_code=200, text=json.dumps(body), content=b"", json=lambda: body)

    ctx = runtime.current()
    config = SimpleNamespace(
        ANNUALS_ON=True,
        COMICVINE_API="key",
        CV_VERIFY=True,
        CV_CACHE_ENABLED=False,
        PROBLEM_DATES=[],
        BACKFILL_TIMESPAN=10,
    )
    monkeypatch.setattr(ctx, "config", config)
    monkeypatch.setattr(ctx, "cv_url", "https://cv.example/api/")
    monkeypatch.setattr(ctx, "cv_session", SimpleNamespace(get=get))
    monkeypatch.setattr(ctx, "cv_rate_limiter", MagicMock())
    monkeypatch.setattr(ctx, "db_backfill", False)
    monkeypatch.setattr(ctx, "refresh_queue", queue.Queue())
    monkeypatch.setattr(ctx, "scheduler", MagicMock(get_job=lambda _id: None))
    monkeypatch.setattr(job_history, "refresh_statuses", lambda: None)
    monkeypatch.setattr(watchlist_refresh.db, "get_engine", lambda: engine)
    monkeypatch.setattr(add, "refresh_series", lambda watch: queued.extend(x["comicid"] for x in watch))
    clock = [NOW]
    monkeypatch.setattr(watchlist_refresh, "time", SimpleNamespace(time=lambda: clock[0], mktime=time.mktime))
    monkeypatch.setattr(common_dates, "utctimestamp", lambda: clock[0])

    def run(at, *replies):
        clock[0] = at
        answers[:] = replies
        asked.clear()
        queued.clear()
        watchlist_refresh.run_scheduled_refresh()
        return list(asked), list(queued)

    def row():
        with engine.connect() as conn:
            return dict(conn.execute(select(jobhistory)).mappings().one())

    return SimpleNamespace(run=run, row=row, engine=engine)


NOW = 1790000000  # 2026-09-21 14:13:20 UTC, 07:13:20 in ComicVine's time


def test_db_updater_asks_for_everything_since_the_last_good_run(updater):
    day = 86400
    asked, queued = updater.run(NOW, (1, [(7001, "2026-09-21 07:00:00")]))
    assert asked == ["2026-09-20 07:13:20"], "the first run asks for a day"
    assert queued == [7001], "it changed 13 minutes ago, after its refresh an hour ago"

    asked, _ = updater.run(NOW + day, ConnectionError("dropped"))
    assert asked == ["2026-09-21 07:13:20"]
    assert updater.row()["last_failure_timestamp"], "an unanswered run is no success"

    asked, _ = updater.run(NOW + 2 * day, (0, []))
    assert asked == ["2026-09-21 07:13:20"], "what the failed run missed is asked for again"

    asked, _ = updater.run(NOW + 3 * day, (0, []))
    assert asked == ["2026-09-23 07:13:20"]


def test_db_updater_refreshes_the_series_of_a_changed_annual_once(updater):
    changes = [(7001, "2026-09-21 05:00:00"), (9002, "2026-09-21 07:00:00"), (7002, "2026-09-21 07:01:00")]
    _, queued = updater.run(NOW, (3, changes))
    assert queued == [7002], "7001 changed before its last refresh"


def test_db_updater_goes_on_after_the_page_comicvine_did_not_send(updater):
    page = [(7001, "2026-09-21 07:00:00")] * 100
    _, queued = updater.run(NOW, (150, page), ConnectionError("dropped"))
    assert queued == [7001]
    asked, _ = updater.run(NOW + 600, (0, []))
    assert asked == ["2026-09-21 07:00:00"]


def test_db_updater_names_its_own_error(updater, monkeypatch):
    monkeypatch.setattr(watchlist_refresh.cv, "getComic", MagicMock(side_effect=KeyError("x")))
    updater.run(NOW)
    assert "KeyError" in updater.row()["last_error"]


def _ended(ledger, run_id, series, *reasons):
    """Refresh ``series`` once for each reason: None is a success."""
    for number, reason in enumerate(reasons):
        run = "%s-%s-%d" % (run_id, series, number)
        ledger.create_run(run, command_kind="refresh", trigger="test")
        ledger.accept_item(run, "series", series, payload={"comicid": series})
        assert ledger.claim_item(run, "series", series)
        ledger.record_outcome(run, "series", series, ItemOutcome.FAILED if reason else ItemOutcome.SUCCEEDED, reason)


@pytest.mark.parametrize(
    "ended, again",
    [
        ([], False),
        ([None], False),
        (["refresh_failed"], True),
        ([None, "refresh_failed"], True),
        (["refresh_failed", None], False),
        (["refresh_failed"] * 3, True),
        (["refresh_failed"] * 4, False),
        (["refresh_failed"] * 4 + [None, "refresh_failed"], True),
        (["('Connection broken: IncompleteRead')"], True),
        (["comicvine_series_gone"], False),
    ],
)
def test_db_updater_refreshes_a_series_again_whose_refresh_failed(updater, ended, again):
    """Its change was in an earlier answer, and each run only asks for what changed since."""
    assert ensure_acquisition_schema(updater.engine).ready
    ledger = RunLedger(updater.engine)
    _ended(ledger, "one", "7001", *ended)
    _ended(ledger, "other", "7002", None)

    _, queued = updater.run(NOW, (1, [(5, "2026-09-21 07:00:00")]))

    assert queued == ([7001] if again else [])


def test_db_updater_refreshes_a_changed_series_once_when_its_last_refresh_failed(updater):
    assert ensure_acquisition_schema(updater.engine).ready
    _ended(RunLedger(updater.engine), "one", "7001", "refresh_failed")

    _, queued = updater.run(NOW, (1, [(7001, "2026-09-21 07:00:00")]))

    assert queued == [7001]


def test_db_updater_refreshes_a_series_that_an_earlier_version_left_on_loading(updater):
    with updater.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "7002").values(Status="Loading"))

    _, queued = updater.run(NOW, (1, [(5, "2026-09-21 07:00:00")]))

    assert queued == [7002]


def test_db_updater_does_not_start_a_running_refresh_a_second_time(updater):
    with updater.engine.begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "7002").values(Status="Loading"))

    series_queries.status_before_loading("7002", "Active")
    try:
        _, queued = updater.run(NOW, (1, [(5, "2026-09-21 07:00:00")]))
    finally:
        series_queries.end_loading("7002")

    assert queued == []
