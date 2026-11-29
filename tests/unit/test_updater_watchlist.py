#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import datetime
import queue
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from sqlalchemy import create_engine, select

from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController, ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.common import dates as common_dates
from comicarr.app.core import db as real_db
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import issues, jobhistory, metadata
from comicarr.app.series import add, add_workers, folder_rescan, watchlist_refresh
from comicarr.app.system import service as system_service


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
    monkeypatch.setattr(watchlist_refresh.time, "sleep", lambda _seconds: None)

    watchlist_refresh.run_refresh_queue(refresh_queue, maintenance=_OpenMaintenance())

    assert update.call_args_list == [
        call(["1"], calledfrom="refresh"),
        call(["2"], calledfrom="refresh"),
    ]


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
    monkeypatch.setattr(watchlist_refresh.time, "sleep", lambda _seconds: None)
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
    monkeypatch.setattr(runtime.current(), "refresh_queue", SimpleNamespace(queue=[]))
    monkeypatch.setattr(add, "refresh_series", refresh_thread)
    monkeypatch.setattr(
        watchlist_refresh,
        "cv",
        SimpleNamespace(
            getComic=lambda **_kwargs: {
                "count": max(1, len(cv_results)),
                "totalcount": max(1, len(cv_results)),
                "results": cv_results,
            }
        ),
    )
    monkeypatch.setattr(watchlist_refresh.db, "select_one", MagicMock(return_value=None))
    monkeypatch.setattr(watchlist_refresh.db, "select_all", MagicMock(return_value=rows))
    monkeypatch.setattr(watchlist_refresh.db, "upsert", MagicMock())
    monkeypatch.setattr(system_service, "job_management", MagicMock())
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


# --- #1592: jobhistory.last_date read/write -------------------------------------------------

_REPORTED_LAST_DATE = "1791798533"  # the value SQLite returned in #1592
_REPORTED_CUTOFF = "2026-10-12 09:48:53"
_NOW = datetime.datetime(2026, 11, 28, 12, 0, 0, tzinfo=datetime.timezone.utc)


def _jobhistory_row(last_date=None, prev_run_datetime=None, prev_run_timestamp=None):
    return {
        "prev_run_datetime": prev_run_datetime,
        "last_run_completed": "True",
        "last_date": last_date,
        "prev_run_timestamp": prev_run_timestamp,
    }


def _capture_cv_cutoff(monkeypatch, *, totalcount=1, results=()):
    # The checkpoints below are fixed dates and the parser rejects future
    # ones, so pin the updater's clock instead of depending on the machine date.
    monkeypatch.setattr(watchlist_refresh, "_utcnow", lambda: _NOW)
    calls = []

    def get_comic(**kwargs):
        calls.append(kwargs)
        return {"count": max(1, len(results)), "totalcount": totalcount, "results": list(results)}

    monkeypatch.setattr(watchlist_refresh, "cv", SimpleNamespace(getComic=get_comic))
    return calls


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (_REPORTED_LAST_DATE, _REPORTED_CUTOFF),
        (" 1791798533 ", _REPORTED_CUTOFF),
        ("1791798533.0", _REPORTED_CUTOFF),
        (1791798533, _REPORTED_CUTOFF),
        (1791798533.75, _REPORTED_CUTOFF),
        ("2026-10-12T09:48:53+00:00", _REPORTED_CUTOFF),
        ("2026-10-12T09:48:53Z", _REPORTED_CUTOFF),
        ("2026-10-12T05:48:53-04:00", _REPORTED_CUTOFF),
        ("2026-10-12 09:48:53", _REPORTED_CUTOFF),
        ("2026-10-12 09:48:53.123456", _REPORTED_CUTOFF),
        ("2026-10-13", "2026-10-13 00:00:00"),
        (datetime.datetime(2026, 10, 12, 9, 48, 53), _REPORTED_CUTOFF),
        (datetime.datetime(2026, 10, 12, 9, 48, 53, tzinfo=datetime.timezone.utc), _REPORTED_CUTOFF),
    ],
)
def test_parse_utc_checkpoint_accepts_stored_forms(value, expected):
    parsed = watchlist_refresh._parse_utc_checkpoint(value, _NOW)

    assert parsed.tzinfo is not None
    assert parsed.strftime("%Y-%m-%d %H:%M:%S") == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "not a date",
        "2026-13-45",
        "nan",
        "inf",
        "-inf",
        float("nan"),
        float("inf"),
        0,
        "0",
        -5,
        1e300,
        True,
        "9999999999",
        b"1791798533",
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00+01:00",
    ],
)
def test_parse_utc_checkpoint_treats_unusable_values_as_missing(value):
    assert watchlist_refresh._parse_utc_checkpoint(value, _NOW) is None


def test_checkpoint_text_is_whole_epoch_seconds_or_null():
    assert watchlist_refresh._checkpoint_text(1791798533) == "1791798533"
    assert watchlist_refresh._checkpoint_text(1791798533.9) == "1791798533"
    assert watchlist_refresh._checkpoint_text(None) is None


@pytest.mark.parametrize("last_date", [_REPORTED_LAST_DATE, 1791798533, 1791798533.0, "2026-10-12 09:48:53"])
def test_scheduled_refresh_uses_stored_update_point(monkeypatch, last_date):
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    calls = _capture_cv_cutoff(monkeypatch)
    # A run a minute ago must not block a job that has a stored update point.
    recent = _NOW.timestamp() - 60
    watchlist_refresh.db.select_one.return_value = _jobhistory_row(last_date=last_date, prev_run_timestamp=recent)

    watchlist_refresh.run_scheduled_refresh()

    assert [c["dateinfo"] for c in calls] == [_REPORTED_CUTOFF]


@pytest.mark.parametrize("last_date", [None, "", "garbage", "nan", "9999999999"])
def test_scheduled_refresh_falls_back_to_previous_run(monkeypatch, last_date):
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    calls = _capture_cv_cutoff(monkeypatch)
    watchlist_refresh.db.select_one.return_value = _jobhistory_row(
        last_date=last_date,
        prev_run_datetime="2026-10-12T09:48:53+00:00",
        prev_run_timestamp=1791798533.0,
    )

    watchlist_refresh.run_scheduled_refresh()

    assert [c["dateinfo"] for c in calls] == [_REPORTED_CUTOFF]


def test_scheduled_refresh_falls_back_when_checkpoint_overflows_utc(monkeypatch):
    # Parses as a datetime, but shifting -01:00 to UTC lands past year 9999.
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    calls = _capture_cv_cutoff(monkeypatch)
    watchlist_refresh.db.select_one.return_value = _jobhistory_row(
        last_date="9999-12-31T23:59:59-01:00",
        prev_run_datetime="2026-10-12T09:48:53+00:00",
        prev_run_timestamp=1791798533.0,
    )

    watchlist_refresh.run_scheduled_refresh()

    assert [c["dateinfo"] for c in calls] == [_REPORTED_CUTOFF]


def test_scheduled_refresh_uses_previous_run_timestamp_when_datetime_is_unreadable(monkeypatch):
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    calls = _capture_cv_cutoff(monkeypatch)
    watchlist_refresh.db.select_one.return_value = _jobhistory_row(
        last_date=None, prev_run_datetime="junk", prev_run_timestamp="1791798533"
    )

    watchlist_refresh.run_scheduled_refresh()

    assert [c["dateinfo"] for c in calls] == [_REPORTED_CUTOFF]


def test_scheduled_refresh_skips_when_run_recently_without_update_point(monkeypatch):
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    calls = _capture_cv_cutoff(monkeypatch)
    recent = _NOW.timestamp() - 60
    watchlist_refresh.db.select_one.return_value = _jobhistory_row(
        last_date="garbage", prev_run_timestamp=recent, prev_run_datetime="2026-10-12 09:48:53"
    )

    watchlist_refresh.run_scheduled_refresh()

    assert calls == []
    system_service.job_management.assert_not_called()


@pytest.mark.parametrize("row", [None, _jobhistory_row(last_date="garbage")])
def test_scheduled_refresh_uses_backfill_window_without_any_usable_run(monkeypatch, row):
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    runtime.current().config.BACKFILL_LENGTH = 2
    calls = _capture_cv_cutoff(monkeypatch)
    watchlist_refresh.db.select_one.return_value = row

    watchlist_refresh.run_scheduled_refresh()

    expected = (_NOW - datetime.timedelta(weeks=2)).strftime("%Y-%m-%d %H:%M:%S")
    assert [c["dateinfo"] for c in calls] == [expected]


def test_scheduled_refresh_round_trips_text_checkpoint_through_sqlite(monkeypatch):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        # Store the integer the way #1592's database did; TEXT affinity turns it into '1791798533'.
        conn.execute(jobhistory.insert(), {"JobName": "DB Updater", "last_date": 1791798533})
        assert conn.execute(select(jobhistory.c.last_date)).scalar_one() == _REPORTED_LAST_DATE

    real_select_one, real_upsert = real_db.select_one, real_db.upsert
    _configure_updater(monkeypatch, annuals_on=False, rows=[], cv_results=[])
    monkeypatch.setattr(watchlist_refresh.db, "get_engine", lambda: engine)
    monkeypatch.setattr(watchlist_refresh.db, "select_one", real_select_one)
    monkeypatch.setattr(watchlist_refresh.db, "upsert", real_upsert)
    # 1500+ results: the updater stores the newest result as the next update point.
    calls = _capture_cv_cutoff(
        monkeypatch,
        totalcount=1500,
        results=[{"comicid": {"id": 1}, "last_updated": "2026-11-01 10:00:00"}],
    )

    watchlist_refresh.run_scheduled_refresh()

    with engine.connect() as conn:
        stored = conn.execute(select(jobhistory.c.last_date)).scalar_one()
        stored_type = conn.exec_driver_sql("SELECT typeof(last_date) FROM jobhistory").scalar_one()
    assert calls[0]["dateinfo"] == _REPORTED_CUTOFF
    assert stored == "1793527200"
    assert stored_type == "text"

    watchlist_refresh.run_scheduled_refresh()

    assert calls[1]["dateinfo"] == "2026-11-01 10:00:00"
