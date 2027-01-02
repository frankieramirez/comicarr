#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Regression tests for the background search queue worker."""

import queue
import random
import threading
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event, insert, select, update

import comicarr
from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController, ensure_acquisition_schema
from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.acquisition.runs import ITEM_BATCH_SIZE, MAX_RECOVERY_ATTEMPTS, RunLedger
from comicarr.app.core import lifecycle, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import (
    acquisition_run_items,
    acquisition_runs,
    activity_events,
    annuals,
    comics,
    issues,
    metadata,
)
from comicarr.app.manga import volumes
from comicarr.app.search import fast_start, service
from comicarr.app.search.commands import (
    SearchCommand,
    dispatch_pending_search_commands,
    enqueue_failed_download_retry,
    enqueue_search_command,
    enqueue_search_commands,
    evaluate_search_candidate,
    replay_search_obligations,
    searched_while_others_wait,
)
from comicarr.app.search.queue import FairSearchQueue
from comicarr.app.series import queries as series_queries
from tests.query_count import count_statements

SEARCH_MODEL_SEEDS = 12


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


class _FileCheck:
    def walk_the_walk(self):
        return {"status": False}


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


def _configure_worker(monkeypatch):
    provider_search = MagicMock()
    monkeypatch.setattr(runtime.current(), "search_lock", threading.Lock())
    monkeypatch.setattr(runtime.current(), "pack_issueids_dont_queue", {})
    monkeypatch.setattr(runtime.current(), "ddl_queued", [])
    monkeypatch.setattr(runtime.current(), "pp_queue", queue.Queue())
    monkeypatch.setattr(service, "filers", SimpleNamespace(FileHandlers=lambda **_kwargs: _FileCheck()))
    monkeypatch.setattr(comicarr.app.search, "engine", SimpleNamespace(searchforissue=provider_search))
    monkeypatch.setattr(service.time, "sleep", lambda _seconds: None)
    return provider_search


def _command(issue_id="issue-1"):
    return {"comicid": "comic-1", "issueid": issue_id, "manual": False}


def test_search_command_accepts_story_arc_entity_type():
    command = SearchCommand.from_mapping({"issueid": "SA1", "entity_type": "story_arc"})
    assert command.entity_type == "story_arc"
    assert command.persisted_payload()["entity_type"] == "story_arc"


def test_fair_search_queue_prioritizes_operator_work_without_starving_recovery():
    work = FairSearchQueue(interactive_burst=3)
    work.put({**_command("recovered"), "queue_priority": "recovery"})
    for issue_id in ("interactive-1", "interactive-2", "interactive-3", "interactive-4"):
        work.put({**_command(issue_id), "queue_priority": "interactive"})

    assert [work.get_nowait()["issueid"] for _ in range(5)] == [
        "interactive-1",
        "interactive-2",
        "interactive-3",
        "recovered",
        "interactive-4",
    ]


def test_fair_search_queue_services_recovery_during_a_routine_backlog():
    work = FairSearchQueue(interactive_burst=3)
    work.put({**_command("recovered"), "queue_priority": "recovery"})
    for issue_id in ("routine-1", "routine-2", "routine-3", "routine-4"):
        work.put({**_command(issue_id), "queue_priority": "routine"})

    assert [work.get_nowait()["issueid"] for _ in range(4)] == [
        "routine-1",
        "routine-2",
        "routine-3",
        "recovered",
    ]


def _run_command(run_id, issue_id, priority="interactive"):
    return {**_command(issue_id), "run_id": run_id, "queue_priority": priority}


def test_one_issue_search_waits_for_one_search_of_a_long_run():
    work = FairSearchQueue()
    bulk = ["bulk-%s" % number for number in range(100)]
    for issue_id in bulk:
        work.put(_run_command("bulk", issue_id))
    work.get_nowait()
    work.put(_run_command("click-1", "one"))
    work.put(_run_command("click-2", "two"))

    served = [work.get_nowait()["issueid"] for _ in range(work.qsize())]

    assert served[:4] == ["bulk-1", "one", "two", "bulk-2"]
    assert [issue_id for issue_id in served if issue_id in bulk] == bulk[1:]
    assert work.empty()


def test_steady_one_issue_searches_do_not_starve_a_long_run():
    work = FairSearchQueue()
    for number in range(10):
        work.put(_run_command("bulk", "bulk-%s" % number))

    served = []
    for number in range(20):
        if number % 2:
            work.put(_run_command("click-%s" % number, "click-%s" % number))
        served.append(work.get_nowait()["issueid"])

    assert [issue_id for issue_id in served if issue_id.startswith("bulk")] == ["bulk-%s" % n for n in range(10)]


def test_only_searches_that_do_not_wait_and_exit_are_served_during_a_hold():
    work = FairSearchQueue()
    work.put(_run_command("bulk", "bulk-1"))
    work.put({**_run_command("click", "one"), "skips_hold": True})
    work.put({**_command("scan"), "queue_priority": "routine"})

    assert work.get_during_hold()["issueid"] == "one"
    assert work.get_during_hold() is None
    work.put("exit")
    assert work.get_during_hold() == "exit"
    assert [work.get_nowait()["issueid"] for _ in range(work.qsize())] == ["bulk-1", "scan"]


@pytest.mark.parametrize(
    ("trigger", "run_id", "skips"),
    [
        ("issue_wanted", None, True),
        ("issue_retry", None, True),
        ("band_retry", None, True),
        ("issue_wanted", "a-run-of-many", False),
        ("storyarc_wanted", None, False),
        ("failed_download_retry", None, False),
        ("wanted_scan", None, False),
    ],
)
def test_only_a_one_issue_search_of_a_person_skips_the_hold(acquisition_ledger, trigger, run_id, skips):
    work = FairSearchQueue()
    enqueue_search_command(
        _command(),
        trigger=trigger,
        run_id=run_id,
        work_queue=work,
        ledger=acquisition_ledger,
        maintenance=_OpenMaintenance(),
    )

    assert SearchCommand.from_mapping(work.get_nowait()).skips_hold is skips


@pytest.mark.parametrize(("trigger", "count"), [("issue_wanted", 1), ("issue_wanted", 2), ("search_all_missing", 1)])
def test_a_confirmed_search_skips_the_hold_only_for_one_issue(acquisition_ledger, trigger, count):
    """The Wanted page and "Search all missing" both persist the run first."""
    work = FairSearchQueue()
    acquisition_ledger.create_run("run", command_kind="search", trigger=trigger)
    for number in range(count):
        acquisition_ledger.accept_item("run", "issue", "i%s" % number, payload=_command("i%s" % number))

    dispatch_pending_search_commands("run", work_queue=work, ledger=acquisition_ledger, maintenance=_OpenMaintenance())

    skips = [work.get_nowait()["skips_hold"] for _ in range(count)]
    assert skips == [trigger == "issue_wanted" and count == 1] * count


def test_scheduled_searches_stay_first_in_first_out_across_runs():
    work = FairSearchQueue()
    order = [("scan-1", "a"), ("scan-1", "b"), ("scan-2", "c"), ("scan-1", "d")]
    for run_id, issue_id in order:
        work.put(_run_command(run_id, issue_id, priority="routine"))

    assert [work.get_nowait()["issueid"] for _ in order] == ["a", "b", "c", "d"]


def test_worker_serves_one_issue_searches_early_after_a_restart(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    bulk = ["bulk-%s" % number for number in range(30)]

    lost = FairSearchQueue()
    enqueue_search_commands(
        [SearchCommand.from_mapping(_command(issue_id)) for issue_id in bulk],
        trigger="search_all_missing",
        run_id="bulk",
        scope_type="series",
        scope_id="comic-1",
        work_queue=lost,
        ledger=acquisition_ledger,
    )
    enqueue_search_command(_command("click"), trigger="issue_retry", work_queue=lost, ledger=acquisition_ledger)

    work = FairSearchQueue()
    assert replay_search_obligations(work_queue=work, ledger=acquisition_ledger) == 31
    searched = []

    def search(issue_id, **_kwargs):
        searched.append(issue_id)
        if issue_id == "bulk-1":
            enqueue_search_command(
                _command("late-click"), trigger="issue_wanted", work_queue=work, ledger=acquisition_ledger
            )
        if len(searched) == 32:
            work.put("exit")
        return {"status": False}

    provider_search.side_effect = search
    service.search_queue(work, ledger=acquisition_ledger, maintenance=_OpenMaintenance())

    assert searched[:4] == ["bulk-0", "click", "bulk-1", "late-click"]
    assert [issue_id for issue_id in searched if issue_id in bulk] == bulk


def test_fair_search_queue_prioritizes_shutdown_after_current_command():
    work = FairSearchQueue()
    work.put({**_command("requeued"), "queue_priority": "interactive"})
    work.put("exit")

    assert work.get_nowait() == "exit"


def test_replayed_search_commands_are_marked_lower_priority(acquisition_ledger):
    acquisition_ledger.create_run("replay-priority", "search", "wanted_scan")
    acquisition_ledger.accept_item(
        "replay-priority",
        "issue",
        "issue-1",
        payload={"comicid": "comic-1", "issueid": "issue-1", "manual": False},
    )
    work = FairSearchQueue()

    assert replay_search_obligations(work_queue=work, ledger=acquisition_ledger) == 1
    assert work.get_nowait()["queue_priority"] == "recovery"
    assert acquisition_ledger.get_item("replay-priority", "issue", "issue-1")["queue_priority"] == "recovery"


def test_replay_tells_the_fast_start_about_a_backlog_from_before(acquisition_ledger, monkeypatch):
    monkeypatch.setattr(fast_start, "_backlog_resumed", False)
    replay_search_obligations(work_queue=FairSearchQueue(), ledger=acquisition_ledger)
    assert fast_start._backlog_resumed is False

    acquisition_ledger.create_run("replay-pace", "search", "wanted_scan")
    acquisition_ledger.accept_item("replay-pace", "issue", "issue-1", payload={"issueid": "issue-1"})
    replay_search_obligations(work_queue=FairSearchQueue(), ledger=acquisition_ledger)

    assert fast_start._backlog_resumed is True


def test_replay_counts_each_redrive(acquisition_ledger):
    acquisition_ledger.create_run("replay-count", "search", "wanted_scan")
    acquisition_ledger.accept_item(
        "replay-count",
        "issue",
        "issue-1",
        payload={"comicid": "comic-1", "issueid": "issue-1", "manual": False},
    )

    for expected in (1, 2, 3):
        assert replay_search_obligations(work_queue=FairSearchQueue(), ledger=acquisition_ledger) == 1
        item = acquisition_ledger.get_item("replay-count", "issue", "issue-1")
        assert item["recovery_count"] == expected


def test_replay_quarantines_an_item_that_survives_the_bound(acquisition_ledger):
    """The residue reaper, end to end (#555).

    An item that keeps coming back through replay without ever terminalising
    is stuck, not interrupted. It stops being re-queued and stops counting as
    in-flight work.
    """
    acquisition_ledger.create_run("replay-bound", "search", "wanted_scan")
    acquisition_ledger.accept_item(
        "replay-bound",
        "issue",
        "issue-1",
        payload={"comicid": "comic-1", "issueid": "issue-1", "manual": False},
    )

    for _ in range(MAX_RECOVERY_ATTEMPTS):
        assert replay_search_obligations(work_queue=FairSearchQueue(), ledger=acquisition_ledger) == 1

    work = FairSearchQueue()
    assert replay_search_obligations(work_queue=work, ledger=acquisition_ledger) == 0
    assert work.empty()

    item = acquisition_ledger.get_item("replay-bound", "issue", "issue-1")
    assert item["state"] == ItemOutcome.QUARANTINED.value
    assert item["reason"] == "recovery_attempts_exhausted"
    assert acquisition_ledger.list_recoverable_items("search") == []


def _accept_searches(ledger, run_id, issue_ids):
    ledger.create_run(run_id, "search", "wanted_scan")
    ledger.accept_items(
        run_id,
        [("issue", issue_id, {"comicid": "comic-1", "issueid": issue_id}, "routine") for issue_id in issue_ids],
    )


def _set_item(issue_id, **values):
    with get_engine().begin() as conn:
        conn.execute(
            update(acquisition_run_items).where(acquisition_run_items.c.entity_id == issue_id).values(**values)
        )


def test_replay_of_a_mixed_backlog_keeps_queue_order_and_closes_only_finished_runs(acquisition_ledger):
    _accept_searches(acquisition_ledger, "run-a", ["a1", "a2-spent", "a3-malformed", "a4-running"])
    _accept_searches(acquisition_ledger, "run-b", ["b1-spent", "b2-spent"])
    _accept_searches(acquisition_ledger, "run-c", ["c1"])
    for issue_id in ("a2-spent", "b1-spent", "b2-spent"):
        _set_item(issue_id, recovery_count=MAX_RECOVERY_ATTEMPTS)
    _set_item("a3-malformed", payload_json='{"comicid": "comic-1"}')
    assert acquisition_ledger.claim_item("run-a", "issue", "a4-running")
    work = queue.Queue()

    assert replay_search_obligations(work_queue=work, ledger=acquisition_ledger) == 3

    assert [work.get_nowait()["issueid"] for _ in range(3)] == ["a1", "a4-running", "c1"]
    assert work.empty()
    items = {
        item["entity_id"]: (item["state"], item["reason"], item["recovery_count"], item["queue_priority"])
        for run_id in ("run-a", "run-b", "run-c")
        for item in acquisition_ledger.list_items(run_id)
    }
    spent = ("quarantined", "recovery_attempts_exhausted", MAX_RECOVERY_ATTEMPTS, "routine")
    assert items == {
        "a1": ("accepted", None, 1, "recovery"),
        "a2-spent": spent,
        "a3-malformed": ("quarantined", "Missing required search field: issueid", 1, "routine"),
        "a4-running": ("accepted", None, 1, "recovery"),
        "b1-spent": spent,
        "b2-spent": spent,
        "c1": ("accepted", None, 1, "recovery"),
    }
    runs = {run_id: acquisition_ledger.get_run(run_id) for run_id in ("run-a", "run-b", "run-c")}
    assert [(run["completion_state"], run["terminal_count"], run["failed_count"]) for run in runs.values()] == [
        ("running", 2, 2),
        ("failed", 2, 2),
        ("running", 0, 0),
    ]
    with get_engine().connect() as conn:
        assert conn.execute(select(activity_events.c.run_id)).scalars().all() == ["run-b"]


_ODD_SEARCHES = (
    {},
    {},
    {},
    {},
    {"state": "running", "attempt_count": 1},
    {"recovery_count": MAX_RECOVERY_ATTEMPTS - 1, "reason": "search lock held", "dispatch_state": "error"},
    {"recovery_count": MAX_RECOVERY_ATTEMPTS},
    {"recovery_count": -1, "dispatch_state": "pending", "queue_priority": "interactive"},
    {"state": "no_match"},
    {"state": "cancelled", "reason": "cancelled_by_operator"},
    {"payload_json": None},
    {"payload_json": '{"comicid": "comic-1"}'},
    {"payload_json": '{"issueid": "another", "manual": true}'},
    {"payload_json": '{"issueid": "1", "manual": "perhaps"}'},
)
# These stop a replay on the way: a payload that is not an object, an item
# without its run, and an item whose run is of another kind.
_BROKEN_SEARCHES = ({"payload_json": "[1]"}, {"run_id": "gone"}, {"run_id": "refresh-run"})


def _random_ledger(seed):
    """Fill the empty ledger, the same way for the same seed."""
    rng = random.Random(seed)
    with get_engine().begin() as conn:
        for table in (acquisition_run_items, acquisition_runs, activity_events):
            conn.execute(table.delete())
    ledger = RunLedger()
    ledger.create_run("refresh-run", "refresh", "test")
    run_ids = ["run-%s" % number for number in range(rng.randint(1, 6))]
    for run_id in run_ids:
        ledger.create_run(run_id, "search", "wanted_scan")
    issue_ids = ["%s-%s" % (rng.randint(1, 12), position) for position in range(rng.randint(1, 40))]
    for issue_id in issue_ids:
        payload = {"comicid": "comic-1", "issueid": issue_id, "comicname": "Ünï %s" % issue_id}
        ledger.accept_item(rng.choice(run_ids), rng.choice(("issue", "issue", "annual")), issue_id, payload)
    choices = _ODD_SEARCHES + (_BROKEN_SEARCHES if seed % 4 == 0 else ())
    for issue_id in issue_ids:
        changed = rng.choice(choices)
        if changed:
            _set_item(issue_id, **changed)
    # The others keep the totals a crash left behind.
    for run_id in run_ids:
        if rng.random() < 0.7:
            ledger.reconcile(run_id)


def _rows(table):
    with get_engine().connect() as conn:
        return [dict(row._mapping) for row in conn.execute(select(table).order_by(*table.primary_key))]


def _replay_and_describe():
    """Everything one replay leaves behind, without its timestamps."""
    work = queue.Queue()
    try:
        result = replay_search_obligations(work_queue=work)
    except Exception as e:
        result = (type(e).__name__, str(e))
    tables = [
        [{key: value for key, value in row.items() if not key.endswith("_at") and key != "event_id"} for row in rows]
        for rows in map(_rows, (acquisition_run_items, acquisition_runs, activity_events))
    ]
    return result, [work.get_nowait() for _ in range(work.qsize())], tables


@pytest.mark.parametrize("batch_size", (1, 3, ITEM_BATCH_SIZE))
def test_batched_replay_matches_replaying_one_search_at_a_time(acquisition_ledger, monkeypatch, batch_size):
    """Random ledgers through four restarts, which takes every search past the limit."""
    monkeypatch.setattr("comicarr.app.acquisition.runs.ITEM_BATCH_SIZE", batch_size)
    for seed in range(8):
        outcomes = []
        for batched in (False, True):
            _random_ledger(seed)
            first_id = min((row["item_id"] for row in _rows(acquisition_run_items)), default=0)
            with monkeypatch.context() as patch:
                if not batched:
                    patch.setattr("comicarr.app.search.commands._waiting_command", lambda item: None)
                restarts = [_replay_and_describe() for _ in range(MAX_RECOVERY_ATTEMPTS + 1)]
            for _result, _queued, (items, _runs, _events) in restarts:
                for row in items:
                    row["item_id"] -= first_id
            outcomes.append(restarts)
        assert outcomes[0] == outcomes[1], "seed %s" % seed


def _fail_on(statement_start, error):
    def fail(_conn, _cursor, statement, *_args):
        if statement.startswith(statement_start):
            raise error

    return fail


def test_a_batch_that_cannot_be_recorded_is_replayed_one_search_at_a_time(acquisition_ledger):
    _accept_searches(acquisition_ledger, "run-a", ["issue-1", "issue-2", "issue-3"])
    work = queue.Queue()
    refuse = _fail_on(
        "UPDATE acquisition_runs SET dispatch_state=?, updated_at=? WHERE acquisition_runs.run_id IN",
        RuntimeError("refused"),
    )
    event.listen(get_engine(), "before_cursor_execute", refuse)
    try:
        assert replay_search_obligations(work_queue=work) == 3
    finally:
        event.remove(get_engine(), "before_cursor_execute", refuse)

    assert [work.get_nowait()["issueid"] for _ in range(3)] == ["issue-1", "issue-2", "issue-3"]
    assert [item["recovery_count"] for item in acquisition_ledger.list_items("run-a")] == [1, 1, 1]


def test_a_search_claimed_while_its_batch_is_replayed_costs_the_others_nothing(acquisition_ledger, monkeypatch):
    _accept_searches(acquisition_ledger, "run-a", ["issue-1", "issue-2"])
    hand_off = RunLedger.hand_off_recoveries

    def claimed_first(ledger, items, queue_priority, **options):
        acquisition_ledger.record_outcome("run-a", "issue", "issue-2", ItemOutcome.NO_MATCH)
        return hand_off(ledger, items, queue_priority, **options)

    monkeypatch.setattr(RunLedger, "hand_off_recoveries", claimed_first)
    replay_search_obligations(work_queue=queue.Queue())

    items = {item["entity_id"]: item for item in acquisition_ledger.list_items("run-a")}
    assert (items["issue-1"]["state"], items["issue-1"]["recovery_count"]) == ("accepted", 1)
    assert items["issue-2"]["state"] == "no_match"


def test_a_crash_at_any_statement_of_a_replay_loses_no_search(acquisition_ledger):
    """``BaseException`` ends the replay as a killed process would: open work rolls back."""

    class Killed(BaseException):
        pass

    issue_ids = ["issue-%s" % number for number in range(5)]
    crashes = 0
    while True:
        run_id = "crash-%s" % crashes
        _accept_searches(acquisition_ledger, run_id, issue_ids)
        remaining = [crashes]

        def kill(*_args, remaining=remaining):
            remaining[0] -= 1
            if remaining[0] < 0:
                raise Killed()

        event.listen(get_engine(), "before_cursor_execute", kill)
        try:
            replay_search_obligations(work_queue=queue.Queue())
            break
        except Killed:
            crashes += 1
        finally:
            event.remove(get_engine(), "before_cursor_execute", kill)

        counts = {item["recovery_count"] for item in acquisition_ledger.list_items(run_id)}
        assert counts in ({0}, {1})
        work = queue.Queue()
        assert replay_search_obligations(work_queue=work) == 5
        assert [work.get_nowait()["issueid"] for _ in range(5)] == issue_ids
        with get_engine().begin() as conn:
            conn.execute(update(acquisition_run_items).values(state="no_match"))
    assert crashes > 5


def test_replay_refused_by_maintenance_keeps_every_obligation(acquisition_ledger):
    _accept_searches(acquisition_ledger, "fenced-replay", ["issue-1", "issue-2"])
    controller = MaintenanceController(get_engine())
    controller.acquire_fence("owner", "repair-1", reason="repair apply")
    work = FairSearchQueue()

    with pytest.raises(MaintenanceBlocked):
        replay_search_obligations(work_queue=work, ledger=acquisition_ledger, maintenance=controller)

    assert work.empty()
    assert [item["entity_id"] for item in acquisition_ledger.list_recoverable_items("search")] == ["issue-1", "issue-2"]


def test_replay_statement_count_does_not_grow_with_the_backlog(acquisition_ledger):
    counts = []
    for size in (2, ITEM_BATCH_SIZE):
        run_ids = ["wanted-%s-%s" % (size, number) for number in range(size)]
        for run_id in run_ids[:2]:
            _accept_searches(acquisition_ledger, run_id, [run_id])
        _accept_searches(acquisition_ledger, "bulk-%s" % size, run_ids[2:])
        with count_statements(get_engine()) as counter:
            replay_search_obligations(work_queue=FairSearchQueue(), ledger=acquisition_ledger)
        counts.append(counter.count)
        with get_engine().begin() as conn:
            conn.execute(update(acquisition_run_items).values(state="no_match"))

    assert counts[0] == counts[1]
    assert counts[1] < 15


def test_unlocked_command_reaches_provider_search_once(monkeypatch):
    provider_search = _configure_worker(monkeypatch)
    work = queue.Queue()
    work.put(_command())
    work.put("exit")

    service.search_queue(work, maintenance=_OpenMaintenance())

    provider_search.assert_called_once_with("issue-1", manual=False, entity_type="issue")


def test_held_lock_requeues_then_processes_one_command(monkeypatch):
    provider_search = _configure_worker(monkeypatch)
    runtime.current().search_lock.acquire()
    work = queue.Queue()
    work.put(_command())

    second_claim = threading.Event()
    original_get = work.get
    claims = 0

    def tracking_get(*args, **kwargs):
        nonlocal claims
        item = original_get(*args, **kwargs)
        if item != "exit":
            claims += 1
            if claims == 2:
                second_claim.set()
        return item

    monkeypatch.setattr(work, "get", tracking_get)

    def release_lock(_seconds):
        if runtime.current().search_lock.locked():
            runtime.current().search_lock.release()

    monkeypatch.setattr(service.time, "sleep", release_lock)

    worker = threading.Thread(
        target=service.search_queue,
        args=(work,),
        kwargs={"maintenance": _OpenMaintenance()},
    )
    worker.start()
    assert second_claim.wait(timeout=1)
    work.put("exit")
    worker.join(timeout=1)

    assert not worker.is_alive()
    assert claims == 2
    provider_search.assert_called_once_with("issue-1", manual=False, entity_type="issue")


def test_malformed_command_does_not_prevent_following_command(monkeypatch):
    provider_search = _configure_worker(monkeypatch)
    work = queue.Queue()
    work.put({"comicid": "comic-1"})
    work.put(_command("issue-2"))
    work.put("exit")

    service.search_queue(work, maintenance=_OpenMaintenance())

    provider_search.assert_called_once_with("issue-2", manual=False, entity_type="issue")


def test_enqueue_persists_obligation_before_queue_handoff(acquisition_ledger):
    class InspectingQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            persisted = acquisition_ledger.get_item(item["run_id"], "issue", item["issueid"])
            assert persisted["state"] == ItemOutcome.ACCEPTED.value
            super().put(item, *args, **kwargs)

    work = InspectingQueue()

    command = enqueue_search_command(
        _command(),
        trigger="test",
        work_queue=work,
        ledger=acquisition_ledger,
        run_id="search-run",
    )

    assert command.run_id == "search-run"
    assert acquisition_ledger.get_run("search-run")["accepted_count"] == 1


@pytest.mark.parametrize(
    ("annchk", "issue_id", "entity_type"),
    (("no", "issue-1", "issue"), ("yes", "annual-1", "annual")),
)
def test_failed_download_retry_persists_manual_command(acquisition_ledger, annchk, issue_id, entity_type):
    work = queue.Queue()

    command = enqueue_failed_download_retry(
        {
            "comicid": "comic-1",
            "issueid": issue_id,
            "comicname": "Saga",
            "issuenumber": "1",
            "annchk": annchk,
        },
        work_queue=work,
        ledger=acquisition_ledger,
        run_id="failed-download-retry",
    )

    queued = work.get_nowait()
    assert command.entity_type == entity_type
    assert command.manual is True
    assert queued["entity_type"] == entity_type
    assert queued["manual"] is True
    assert acquisition_ledger.get_item("failed-download-retry", entity_type, issue_id)["state"] == "accepted"


def test_fast_worker_terminal_state_does_not_fail_queue_handoff(acquisition_ledger):
    class TerminalizingQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            if isinstance(item, dict) and item.get("run_id"):
                assert acquisition_ledger.claim_item(item["run_id"], item["entity_type"], item["issueid"])
                acquisition_ledger.record_outcome(
                    item["run_id"], item["entity_type"], item["issueid"], ItemOutcome.SUCCEEDED
                )
            super().put(item, *args, **kwargs)

    command = enqueue_search_command(
        _command(),
        trigger="test",
        work_queue=TerminalizingQueue(),
        ledger=acquisition_ledger,
        run_id="fast-search-run",
    )

    item = acquisition_ledger.get_item(command.run_id, "issue", "issue-1")
    assert item["state"] == ItemOutcome.SUCCEEDED.value


def test_annual_command_retains_its_durable_entity_identity(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    work = queue.Queue()
    enqueue_search_command(
        {"comicid": "comic-1", "issueid": "annual-1", "annual": True},
        trigger="test",
        work_queue=work,
        ledger=acquisition_ledger,
        run_id="annual-search-run",
    )
    work.put("exit")

    service.search_queue(work, ledger=acquisition_ledger, maintenance=_OpenMaintenance())

    provider_search.assert_called_once_with("annual-1", manual=False, entity_type="annual")
    assert acquisition_ledger.get_item("annual-search-run", "annual", "annual-1") is not None


def test_annual_command_preserves_entity_type_through_worker(monkeypatch):
    provider_search = _configure_worker(monkeypatch)
    captured = {}

    class AnnualFileCheck:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def walk_the_walk(self):
            return {"status": False}

    monkeypatch.setattr(service, "filers", SimpleNamespace(FileHandlers=AnnualFileCheck))
    work = queue.Queue()
    work.put({**_command("annual-1"), "entity_type": "annual"})
    work.put("exit")

    service.search_queue(work, maintenance=_OpenMaintenance())

    assert captured["entity_type"] == "annual"
    provider_search.assert_called_once_with("annual-1", manual=False, entity_type="annual")


def test_explicit_annual_candidate_ignores_same_id_issue(acquisition_ledger):
    with get_engine().begin() as conn:
        conn.execute(comics.insert().values(ComicID="comic-1", Status="Active"))
        conn.execute(
            issues.insert().values(
                IssueID="shared-id",
                ComicID="comic-1",
                Status="Downloaded",
            )
        )
        conn.execute(
            annuals.insert().values(
                IssueID="shared-id",
                ComicID="comic-1",
                Status="Wanted",
                AcquisitionIntent="wanted",
                Deleted=None,
            )
        )

    candidate = series_queries.get_search_candidate_state("shared-id", entity_type="annual")

    assert candidate["LegacyStatus"] == "Wanted"
    assert candidate["AcquisitionIntent"] == "wanted"


def test_active_maintenance_blocks_new_queue_handoff_but_keeps_obligation(acquisition_ledger):
    controller = MaintenanceController(get_engine())
    controller.acquire_fence("owner", "repair-1", reason="repair apply")
    work = queue.Queue()

    with pytest.raises(MaintenanceBlocked):
        enqueue_search_command(
            _command(),
            trigger="test",
            work_queue=work,
            ledger=acquisition_ledger,
            run_id="search-blocked",
            maintenance=controller,
        )

    assert work.empty()
    assert acquisition_ledger.get_item("search-blocked", "issue", "issue-1")["state"] == "accepted"


def _enqueue_backlog(count, work, ledger, **kwargs):
    return enqueue_search_commands(
        [SearchCommand.from_mapping(_command(f"issue-{n}")) for n in range(count)],
        trigger="manual_wanted_scan",
        run_id="backlog",
        scope_type="wanted_backlog",
        scope_id="all",
        work_queue=work,
        ledger=ledger,
        **kwargs,
    )


def test_bulk_enqueue_commits_every_obligation_before_the_first_handoff(acquisition_ledger):
    accepted_at_put = []

    class InspectingQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            if not accepted_at_put:
                accepted_at_put.append(acquisition_ledger.get_run("backlog")["accepted_count"])
            super().put(item, *args, **kwargs)

    work = InspectingQueue()
    count = ITEM_BATCH_SIZE + 1

    assert _enqueue_backlog(count, work, acquisition_ledger) == []

    assert accepted_at_put == [count]
    queued = [work.get_nowait() for _ in range(work.qsize())]
    assert [item["issueid"] for item in queued] == [f"issue-{n}" for n in range(count)]
    assert {(item["run_id"], item["queue_priority"]) for item in queued} == {("backlog", "interactive")}
    assert {item["dispatch_state"] for item in acquisition_ledger.list_items("backlog")} == {"accepted"}
    assert acquisition_ledger.get_run("backlog")["dispatch_state"] == "accepted"


def test_maintenance_midway_stops_the_rest_of_a_bulk_handoff_but_keeps_it_saved(acquisition_ledger):
    controller = MaintenanceController(get_engine())

    class FencingQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            if self.empty():
                assert controller.status().active_leases == 1
                controller.acquire_fence("owner", "repair-1", reason="repair apply")
            super().put(item, *args, **kwargs)

    work = FencingQueue()
    failures = _enqueue_backlog(ITEM_BATCH_SIZE + 2, work, acquisition_ledger, maintenance=controller)

    assert work.qsize() == ITEM_BATCH_SIZE
    assert [command.issueid for command, _error in failures] == [
        f"issue-{ITEM_BATCH_SIZE}",
        f"issue-{ITEM_BATCH_SIZE + 1}",
    ]
    assert all(isinstance(error, MaintenanceBlocked) for _command, error in failures)
    assert controller.status().active_leases == 0
    pending = acquisition_ledger.list_pending_dispatch_items("backlog")
    assert [(item["dispatch_state"], item["reason"]) for item in pending] == [("error", "MaintenanceBlocked")] * 2
    assert acquisition_ledger.get_run("backlog")["dispatch_state"] == "error"


def test_a_worker_that_finishes_during_the_bulk_handoff_keeps_its_result(acquisition_ledger):
    """The bulk write must be over before a worker can touch a row: the two deadlock on MySQL."""
    states_at_put = []

    class InstantWorkerQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            row = acquisition_ledger.get_item(item["run_id"], "issue", item["issueid"])
            states_at_put.append(row["dispatch_state"])
            assert acquisition_ledger.claim_item(item["run_id"], "issue", item["issueid"])
            acquisition_ledger.record_outcome(item["run_id"], "issue", item["issueid"], ItemOutcome.NO_MATCH)

    assert _enqueue_backlog(3, InstantWorkerQueue(), acquisition_ledger) == []

    assert states_at_put == ["accepted"] * 3
    run = acquisition_ledger.get_run("backlog")
    assert (run["completion_state"], run["accepted_count"], run["no_match_count"]) == ("completed", 3, 3)


def test_bulk_handoff_that_fails_midway_only_reports_the_items_left_out(acquisition_ledger):
    class FullQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            if self.qsize() == 2:
                raise MemoryError
            super().put(item, *args, **kwargs)

    work = FullQueue()
    failures = _enqueue_backlog(4, work, acquisition_ledger)

    assert [command.issueid for command, _error in failures] == ["issue-2", "issue-3"]
    assert [item["dispatch_state"] for item in acquisition_ledger.list_items("backlog")] == [
        "accepted",
        "accepted",
        "error",
        "error",
    ]
    retry = queue.Queue()
    assert dispatch_pending_search_commands("backlog", work_queue=retry, ledger=acquisition_ledger)["dispatched"] == 2
    assert [retry.get_nowait()["issueid"] for _ in range(2)] == ["issue-2", "issue-3"]


def test_crash_between_bulk_commit_and_handoff_is_replayed_in_order(acquisition_ledger):
    class Killed(BaseException):
        pass

    class DyingQueue(queue.Queue):
        def put(self, item, *args, **kwargs):
            raise Killed

    with pytest.raises(Killed):
        _enqueue_backlog(3, DyingQueue(), acquisition_ledger)

    work = queue.Queue()
    assert replay_search_obligations(work_queue=work, ledger=acquisition_ledger) == 3
    assert [work.get_nowait()["issueid"] for _ in range(3)] == ["issue-0", "issue-1", "issue-2"]


def test_legacy_queue_item_cannot_bypass_active_maintenance(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    controller = MaintenanceController(get_engine())
    controller.acquire_fence("owner", "repair-1", reason="repair apply")
    work = queue.Queue()
    work.put(_command())
    original_put = work.put
    sleep = MagicMock()
    monkeypatch.setattr(service.time, "sleep", sleep)

    def stop_before_requeued_item(item, *args, **kwargs):
        original_put("exit")
        original_put(item, *args, **kwargs)

    monkeypatch.setattr(work, "put", stop_before_requeued_item)

    service.search_queue(work, maintenance=controller)

    provider_search.assert_not_called()
    assert work.get_nowait()["issueid"] == "issue-1"
    sleep.assert_called_once_with(5)


def test_durable_maintenance_requeue_uses_attempt_backoff(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    controller = MaintenanceController(get_engine())
    controller.acquire_fence("owner", "repair-1", reason="repair apply")
    work = queue.Queue()
    acquisition_ledger.create_run("search-backoff", "search", "test")
    acquisition_ledger.accept_item(
        "search-backoff",
        "issue",
        "issue-1",
        payload={"comicid": "comic-1", "issueid": "issue-1", "manual": False},
    )
    work.put({**_command(), "run_id": "search-backoff"})
    original_put = work.put

    def stop_after_requeue(item, *args, **kwargs):
        original_put("exit")
        original_put(item, *args, **kwargs)

    work.put = stop_after_requeue
    sleep = MagicMock()
    monkeypatch.setattr(service.time, "sleep", sleep)

    service.search_queue(work, ledger=acquisition_ledger, maintenance=controller)

    provider_search.assert_not_called()
    assert acquisition_ledger.get_item("search-backoff", "issue", "issue-1")["attempt_count"] == 1
    sleep.assert_called_once_with(5)


def test_replay_resets_running_item_without_count_inflation(acquisition_ledger):
    acquisition_ledger.create_run("search-replay", "search", "test")
    acquisition_ledger.accept_item(
        "search-replay",
        "issue",
        "issue-1",
        payload={"comicid": "comic-1", "issueid": "issue-1", "manual": False},
    )
    assert acquisition_ledger.claim_item("search-replay", "issue", "issue-1") is True
    work = queue.Queue()

    replayed = replay_search_obligations(work_queue=work, ledger=acquisition_ledger)

    assert replayed == 1
    assert work.get_nowait()["run_id"] == "search-replay"
    assert acquisition_ledger.get_item("search-replay", "issue", "issue-1")["state"] == "accepted"
    assert acquisition_ledger.get_run("search-replay")["accepted_count"] == 1


def test_live_duplicate_does_not_reclaim_a_running_search_obligation(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    acquisition_ledger.create_run("search-running", "search", "test")
    acquisition_ledger.accept_item(
        "search-running",
        "issue",
        "issue-1",
        payload={"comicid": "comic-1", "issueid": "issue-1", "manual": False},
    )
    assert acquisition_ledger.claim_item("search-running", "issue", "issue-1") is True
    work = queue.Queue()
    work.put({**_command(), "run_id": "search-running"})
    work.put("exit")

    service.search_queue(work, ledger=acquisition_ledger, maintenance=_OpenMaintenance())

    provider_search.assert_not_called()
    assert acquisition_ledger.get_item("search-running", "issue", "issue-1")["state"] == "running"


def test_in_progress_result_requeues_same_obligation(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    provider_search.side_effect = [{"status": "IN PROGRESS"}, {"status": False}]
    work = queue.Queue()
    enqueue_search_command(
        _command(),
        trigger="test",
        work_queue=work,
        ledger=acquisition_ledger,
        run_id="search-in-progress",
    )
    original_put = work.put
    requeues = []

    def put_then_stop(item, *args, **kwargs):
        original_put(item, *args, **kwargs)
        if isinstance(item, dict) and item.get("run_id") == "search-in-progress":
            requeues.append(item)
            original_put("exit")

    monkeypatch.setattr(work, "put", put_then_stop)

    service.search_queue(work, ledger=acquisition_ledger)

    item = acquisition_ledger.get_item("search-in-progress", "issue", "issue-1")
    assert len(requeues) == 1
    assert item["attempt_count"] == 2
    assert item["state"] == ItemOutcome.NO_MATCH.value
    assert acquisition_ledger.get_run("search-in-progress")["accepted_count"] == 1


def test_unknown_provider_result_is_failed_not_no_match(monkeypatch, acquisition_ledger):
    provider_search = _configure_worker(monkeypatch)
    provider_search.return_value = None
    work = queue.Queue()
    enqueue_search_command(
        _command(),
        trigger="test",
        work_queue=work,
        ledger=acquisition_ledger,
        run_id="search-unknown",
    )
    work.put("exit")

    service.search_queue(work, ledger=acquisition_ledger)

    item = acquisition_ledger.get_item("search-unknown", "issue", "issue-1")
    assert item["state"] == ItemOutcome.FAILED.value
    assert item["reason"] == "search returned no explicit outcome"
    assert acquisition_ledger.get_run("search-unknown")["no_match_count"] == 0


@pytest.mark.parametrize(
    ("release_date", "expected", "reason"),
    [
        ("2020-01-01", True, None),
        ("2999-01-01", False, "future"),
        ("0000-00-00", False, "invalid_date"),
    ],
)
def test_search_candidate_uses_shared_release_eligibility(release_date, expected, reason):
    result = evaluate_search_candidate(
        {"LegacyStatus": "Wanted", "AcquisitionIntent": "wanted", "SeriesStatus": "Active"},
        release_date=release_date,
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": expected, "reason": reason}


@pytest.mark.parametrize(
    ("series_status", "reason"),
    [("Paused", "paused"), ("Ended", "series_inactive")],
)
def test_search_candidate_requires_explicit_active_series(series_status, reason):
    result = evaluate_search_candidate(
        {"LegacyStatus": "Wanted", "AcquisitionIntent": "wanted", "SeriesStatus": series_status},
        release_date="2020-01-01",
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": False, "reason": reason}


def test_search_candidate_missing_series_is_inactive():
    result = evaluate_search_candidate(
        {"LegacyStatus": "Wanted", "SeriesStatus": None},
        release_date="2020-01-01",
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": False, "reason": "series_inactive"}


def test_search_candidate_join_miss_is_inactive_even_if_status_column_could_be_null():
    result = evaluate_search_candidate(
        {"LegacyStatus": "Wanted", "SeriesStatus": None, "SeriesComicID": None},
        release_date="2020-01-01",
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": False, "reason": "series_inactive"}


def test_search_candidate_present_series_with_null_status_stays_active():
    result = evaluate_search_candidate(
        {"LegacyStatus": "Wanted", "SeriesStatus": None, "SeriesComicID": "C1"},
        release_date="2020-01-01",
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": True, "reason": None}


def test_search_candidate_arc_one_off_without_library_series_stays_searchable():
    result = evaluate_search_candidate(
        {
            "LegacyStatus": "Wanted",
            "SeriesStatus": None,
            "SeriesComicID": None,
            "SeriesOptional": True,
        },
        release_date="2020-01-01",
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": True, "reason": None}


def test_search_candidate_optional_ended_series_stays_inactive():
    result = evaluate_search_candidate(
        {
            "LegacyStatus": "Wanted",
            "SeriesStatus": "Ended",
            "SeriesComicID": "C1",
            "SeriesOptional": True,
        },
        release_date="2020-01-01",
        digital_date=None,
        issue_date=None,
    )

    assert result == {"status": False, "reason": "series_inactive"}


def test_bulk_candidate_state_avoids_per_issue_eligibility_query(monkeypatch):
    from comicarr.app.search import engine as legacy_search

    lookup = MagicMock(side_effect=AssertionError("bulk candidate should avoid a per-item query"))
    monkeypatch.setattr(series_queries, "get_search_candidate_state", lookup)

    result = legacy_search.searchforissue_checker(
        "issue-1",
        "2020-01-01",
        None,
        None,
        {
            "ComicName": "Absolute Batman",
            "Issue_Number": "1",
            "ComicID": "comic-1",
            "candidate": {
                "LegacyStatus": "Wanted",
                "AcquisitionIntent": "wanted",
                "SeriesStatus": "Active",
            },
        },
    )

    assert result == {"status": True, "reason": None}
    lookup.assert_not_called()


@pytest.fixture
def wanted_scan_queue(acquisition_ledger, monkeypatch):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            EXTRA_NEWZNABS=[],
            EXTRA_TORZNABS=[],
            ENABLE_DDL=True,
            ENABLE_GETCOMICS=True,
            ENABLE_EXTERNAL_SERVER=False,
            EXPERIMENTAL=False,
            NEWZNAB=False,
            ENABLE_TORRENT_SEARCH=False,
            ENABLE_TORRENTS=False,
            ANNUALS_ON=False,
            FAILED_DOWNLOAD_HANDLING=False,
            FAILED_AUTO=False,
            SEARCH_STORYARCS=False,
        ),
    )
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2026-01-01")
    monkeypatch.setattr(runtime.current(), "search_lock", threading.Lock())
    work = FairSearchQueue()
    monkeypatch.setattr(runtime.current(), "search_queue", work)
    return work


def test_manual_wanted_scan_queues_eligible_backlog_outside_automatic_tier(acquisition_ledger, wanted_scan_queue):
    from comicarr.app.search import engine as legacy_search

    with get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID="160294",
                ComicName="Absolute Batman",
                ComicName_Filesafe="Absolute_Batman",
                ComicYear="2024",
                ComicPublisher="DC",
                Status="Active",
                Type="Comic",
            )
        )
        conn.execute(
            issues.insert().values(
                IssueID="old-wanted",
                ComicID="160294",
                ComicName="Absolute Batman",
                Issue_Number="1",
                Status="Wanted",
                AcquisitionIntent="wanted",
                ReleaseDate="2020-01-01",
                DateAdded="2000-01-01",
            )
        )

    result = legacy_search.searchforissue(
        acquisition_run_id="manual-backlog",
        acquisition_trigger="manual_wanted_scan",
    )

    assert result == {
        "status": "QUEUED",
        "queued_count": 1,
        "error_count": 0,
        "run_id": "manual-backlog",
    }
    assert wanted_scan_queue.get_nowait()["run_id"] == "manual-backlog"
    assert acquisition_ledger.get_run("manual-backlog")["accepted_count"] == 1


def _seed_wanted_backlog(count, prefix):
    with get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID=prefix, ComicName=prefix, ComicName_Filesafe=prefix, ComicYear="2024", Status="Active"
            )
        )
        conn.execute(
            issues.insert(),
            [
                {
                    "IssueID": f"{prefix}-{n}",
                    "ComicID": prefix,
                    "ComicName": prefix,
                    "Issue_Number": str(n),
                    "Status": "Wanted",
                    "ReleaseDate": "2020-01-01",
                    "DateAdded": "2000-01-01",
                }
                for n in range(count)
            ],
        )


def test_manual_wanted_scan_statement_count_does_not_grow_with_the_backlog(acquisition_ledger, wanted_scan_queue):
    from comicarr.app.search import engine as legacy_search

    counts = []
    for run_id, extra in (("warm-up", 1), ("small", 1), ("large", 60)):
        _seed_wanted_backlog(extra, run_id)
        with get_engine().begin() as conn:
            conn.execute(issues.update().where(issues.c.ComicID != run_id).values(Status="Skipped"))
        with count_statements(get_engine()) as counter:
            result = legacy_search.searchforissue(acquisition_run_id=run_id, acquisition_trigger="manual_wanted_scan")
        assert result["queued_count"] == extra
        counts.append(counter.count)

    assert counts[1] == counts[2]


def _scan(**options):
    from comicarr.app.search import engine as legacy_search

    return legacy_search.searchforissue(**options)["queued_count"]


def _drain(work):
    return [work.get_nowait() for _ in range(work.qsize())]


def test_scheduled_scan_leaves_issues_that_are_still_waiting(acquisition_ledger, wanted_scan_queue, monkeypatch):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(3, "first")

    assert _scan() == 3
    assert _scan() == 0

    _seed_wanted_backlog(1, "later")
    assert _scan() == 1

    queued = _drain(wanted_scan_queue)
    assert [command["issueid"] for command in queued] == ["first-0", "first-1", "first-2", "later-0"]
    assert {command["queue_priority"] for command in queued} == {"routine"}
    # One run per scan that queued something, none for the scan that did not.
    assert len({command["run_id"] for command in queued}) == 2
    for command in queued:
        run = acquisition_ledger.get_run(command["run_id"])
        assert (run["trigger"], run["scope_type"], run["scope_id"]) == ("wanted_scan", "wanted_backlog", "all")
    assert len(acquisition_ledger.list_recoverable_items("search")) == 4


def _ended_scan(ledger, work):
    """Scan, let the worker find nothing for every queued search, and return what it searched."""
    _scan()
    commands = _drain(work)
    for command in commands:
        ledger.claim_item(command["run_id"], command["entity_type"], command["issueid"])
        ledger.record_outcome(command["run_id"], command["entity_type"], command["issueid"], ItemOutcome.NO_MATCH)
    return [command["issueid"] for command in commands]


def test_new_issue_window_moves_with_the_date_while_the_server_runs(wanted_scan_queue):
    from comicarr.app.search.backlog import new_issue_cutoff

    runtime.current().config.SEARCH_TIER_CUTOFF = 14
    assert new_issue_cutoff(date(2026, 3, 20)) == "2026-03-06"
    assert new_issue_cutoff(date(2026, 5, 19)) == "2026-05-05"
    assert new_issue_cutoff() == (date.today() - timedelta(days=14)).isoformat()


def test_scheduled_scans_take_older_issues_in_turns_behind_the_new_ones(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(30, "older")
    _seed_wanted_backlog(2, "new")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.ComicID == "new").values(DateAdded="2026-02-01"))

    scans = [_ended_scan(acquisition_ledger, wanted_scan_queue) for _ in range(12)]

    for searched in scans:
        assert sorted(searched[:2]) == ["new-0", "new-1"]
        assert len(searched[2:]) == 5
    everyone = {f"older-{n}" for n in range(30)}
    older = [issue_id for searched in scans for issue_id in searched[2:]]
    assert set(older[:30]) == everyone
    # The order is read from the ledger, so nothing about it is lost in a restart.
    assert older[30:] == older[:30]


def test_a_search_someone_asked_for_counts_as_the_turn_of_an_older_issue(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(2, "asked")
    assert _ended_scan(acquisition_ledger, wanted_scan_queue) == ["asked-0"]
    assert _ended_scan(acquisition_ledger, wanted_scan_queue) == ["asked-1"]
    enqueue_search_command({"issueid": "asked-0", "comicid": "asked"}, trigger="issue_wanted")
    _drain(wanted_scan_queue)
    assert _ended_scan(acquisition_ledger, wanted_scan_queue) == ["asked-1"]


def test_every_older_issue_gets_past_a_request_limit(acquisition_ledger, wanted_scan_queue):
    """The indexer takes 2 searches a day of the 10 whose turn it is."""
    _seed_wanted_backlog(70, "limit")

    asked = _scan_for_days(42, acquisition_ledger, wanted_scan_queue, lambda day, n, issueid: n < 2)

    assert len(asked) == 70


def test_every_older_issue_gets_past_a_busy_day_of_the_week(acquisition_ledger, wanted_scan_queue):
    """The new comics of the week use up the limit, always on the day on which the same 10 have their turn."""
    _seed_wanted_backlog(70, "busy")

    asked = _scan_for_days(14, acquisition_ledger, wanted_scan_queue, lambda day, n, issueid: day % 7 != 3)

    assert len(asked) == 70


def test_issues_that_are_never_asked_for_do_not_take_the_turns_of_others(acquisition_ledger, wanted_scan_queue):
    """The only indexer of the first 40 is always at its limit."""
    _seed_wanted_backlog(70, "full")
    full = {"full-%s" % n for n in range(40)}

    asked = _scan_for_days(7, acquisition_ledger, wanted_scan_queue, lambda day, n, issueid: issueid not in full)

    assert len(asked) == 30


def test_a_long_outage_does_not_double_the_searches_of_a_day(acquisition_ledger, wanted_scan_queue, monkeypatch):
    monkeypatch.setattr("comicarr.app.search.backlog.OLDER_SEARCHES_A_DAY", 12)
    _seed_wanted_backlog(70, "down")
    a_day = []

    _scan_for_days(9, acquisition_ledger, wanted_scan_queue, lambda *args: False, a_day)

    assert a_day == [10, 12, 12, 12, 12, 12, 12, 12, 12]


def _scan_for_days(days, ledger, queue, is_asked, a_day=None):
    """The issues that an indexer was asked for. Each scheduled scan is one day."""
    from comicarr.app.search import engine as legacy_search

    asked = set()
    for day in range(days):
        searches = _scan()
        if a_day is not None:
            a_day.append(searches)
        for n, command in enumerate(_drain(queue)):
            key = (command["run_id"], command["entity_type"], command["issueid"])
            ledger.claim_item(*key)
            if is_asked(day, n, command["issueid"]):
                asked.add(command["issueid"])
                ledger.record_outcome(*key, ItemOutcome.NO_MATCH, reason="provider returned no match")
            else:
                ledger.record_outcome(*key, ItemOutcome.BLOCKED, reason=legacy_search.RATE_LIMITED_REASON)
    return asked


def test_older_issues_still_in_the_queue_use_up_the_share_of_a_scan(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(14, "slow")
    assert _scan() == 2
    assert _scan() == 0
    _drain(wanted_scan_queue)
    assert _scan() == 2


def test_older_issues_still_get_searches_when_their_last_ones_cannot_be_read(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    monkeypatch.setattr(RunLedger, "latest_item_ids", MagicMock(side_effect=RuntimeError("no ledger")))
    _seed_wanted_backlog(14, "unread")
    assert _scan() == 2


@pytest.mark.parametrize(
    "interval, total, a_scan, days",
    [
        (1440, 0, 0, 7),
        (1440, 1, 1, 1),
        (1440, 300, 43, 7),
        (1440, 700, 100, 7),
        (1440, 5000, 100, 50),
        (360, 300, 11, 7),
        (360, 5000, 25, 50),
        (10080, 300, 300, 7),
        (20160, 300, 300, 14),
    ],
)
def test_older_issues_share_a_bounded_number_of_searches(wanted_scan_queue, interval, total, a_scan, days):
    from comicarr.app.search import backlog

    runtime.current().config.SEARCH_INTERVAL = interval
    assert backlog.older_searches_a_scan(total) == a_scan
    assert backlog.older_search_days(total) == days


def test_older_searches_run_when_no_other_search_waits(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(7, "older")
    _seed_wanted_backlog(1, "new")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.ComicID == "new").values(DateAdded="2026-02-01"))
    _scan()
    enqueue_search_command({"issueid": "just-out", "comicid": "older"}, trigger="new_wanted_scan")
    enqueue_search_command({"issueid": "asked", "comicid": "older"}, trigger="issue_wanted")

    queued = [command["issueid"] for command in _drain(wanted_scan_queue)]

    assert queued == ["asked", "new-0", "just-out", "older-0"]


def test_older_searches_still_run_last_after_two_restarts(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(7, "older")
    _seed_wanted_backlog(1, "new")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.ComicID == "new").values(DateAdded="2026-02-01"))
    _scan()

    for _restart in range(2):
        work = FairSearchQueue()
        assert replay_search_obligations(work_queue=work, ledger=acquisition_ledger) == 2
        assert [(item["issueid"], item["queue_priority"]) for item in _drain(work)] == [
            ("new-0", "recovery"),
            ("older-0", "later"),
        ]


@pytest.mark.parametrize(
    "added, released, older",
    [
        ("2025-12-31", "2025-12-31", True),
        ("2025-12-31", None, True),
        ("2025-12-31", "0000-00-00", True),
        ("2025-10-01", "2026-01-01", False),
        ("2026-01-01", "1990-01-01", False),
        (None, "1990-01-01", False),
    ],
)
def test_an_issue_that_was_added_long_before_its_release_is_new_when_it_comes_out(added, released, older):
    from comicarr.app.search.backlog import is_older_issue

    assert is_older_issue(added, released, "2026-01-01") is older


def test_a_scan_searches_every_issue_that_has_just_come_out(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(14, "announced")
    with get_engine().begin() as conn:
        conn.execute(issues.update().values(DateAdded="2025-10-01", ReleaseDate="2026-01-07"))
    assert _scan() == 14


def test_a_scan_searches_what_just_came_out_before_a_backlog_that_was_added_with_it(
    acquisition_ledger, wanted_scan_queue
):
    today = date.today().isoformat()
    _seed_wanted_backlog(3, "backlog")
    _seed_wanted_backlog(1, "out")
    with get_engine().begin() as conn:
        # A cover date is often two months after the release, so it does not make an issue new.
        conn.execute(issues.update().values(DateAdded="2026-02-01", IssueDate=today))
        conn.execute(issues.update().where(issues.c.ComicID == "out").values(ReleaseDate=today))
    enqueue_search_command({"issueid": "waiting", "comicid": "backlog"}, trigger="new_wanted_scan")
    assert _scan() == 4

    queued = [command["issueid"] for command in _drain(wanted_scan_queue)]

    assert queued == ["out-0", "waiting", "backlog-0", "backlog-1", "backlog-2"]


def test_scheduled_scan_leaves_an_issue_waiting_in_a_search_someone_asked_for(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(2, "asked")
    enqueue_search_command({"issueid": "asked-1", "comicid": "asked"}, trigger="issue_wanted")

    assert _scan() == 1
    assert [command["issueid"] for command in _drain(wanted_scan_queue)] == ["asked-1", "asked-0"]


def test_scheduled_scan_leaves_searches_replayed_after_a_restart(acquisition_ledger, wanted_scan_queue, monkeypatch):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(2, "restart")
    assert _scan() == 2
    monkeypatch.setattr(runtime.current(), "search_queue", FairSearchQueue())
    assert replay_search_obligations() == 2

    assert _scan() == 0


@pytest.mark.parametrize("fault", ["cancelled", "finished", "lost_accepted", "lost_running", "never_handed_over"])
def test_scheduled_scan_queues_an_issue_again_when_no_worker_will_reach_it(
    acquisition_ledger, wanted_scan_queue, monkeypatch, fault
):
    """An open row alone must not keep an issue from ever being searched again."""
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(1, "stuck")
    if fault == "never_handed_over":
        controller = MaintenanceController(get_engine())
        epoch = controller.acquire_fence("owner", "repair-1", reason="repair apply").epoch
        assert _scan() == 0
        controller.release_fence("owner", "repair-1", epoch)
    else:
        assert _scan() == 1
        (item,) = acquisition_ledger.list_recoverable_items("search")
        key = (item["run_id"], "issue", "stuck-0")
        if fault == "cancelled":
            acquisition_ledger.record_outcome(*key, ItemOutcome.CANCELLED, reason="cancelled_by_operator")
        else:
            wanted_scan_queue.get_nowait()
        if fault == "lost_running":
            assert acquisition_ledger.claim_item(*key)
        if fault == "finished":
            acquisition_ledger.record_outcome(*key, ItemOutcome.NO_MATCH)
    assert _scan() == 1


def test_scheduled_scan_queues_while_another_search_runs(acquisition_ledger, wanted_scan_queue, monkeypatch):
    """The next scan is a day later, so this one must not be dropped for one search that is under way."""
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(3, "busy")
    enqueue_search_command({"issueid": "busy-0", "comicid": "busy"}, trigger="issue_wanted")
    searching = runtime.current().search_lock
    searching.acquire()

    service.run_scheduled_search()

    assert [command["issueid"] for command in _drain(wanted_scan_queue)] == ["busy-0", "busy-1", "busy-2"]
    assert searching.locked()


def test_scan_does_not_free_the_lock_of_a_search_that_began_meanwhile(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    from comicarr.app.search import engine as legacy_search

    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(1, "late")
    searching = runtime.current().search_lock
    rows = legacy_search._wanted_candidate_rows

    def rows_while_a_search_begins(*args):
        searching.acquire(blocking=False)
        return rows(*args)

    monkeypatch.setattr(legacy_search, "_wanted_candidate_rows", rows_while_a_search_begins)

    assert _scan() == 1
    assert searching.locked()


def test_manual_wanted_scan_still_waits_for_the_running_search(acquisition_ledger, wanted_scan_queue):
    """It queues issues that already wait too, so it stays refused while one is searched."""
    from comicarr.app.search import engine as legacy_search

    _seed_wanted_backlog(1, "asked")
    runtime.current().search_lock.acquire()

    result = legacy_search.searchforissue(acquisition_run_id="run", acquisition_trigger="manual_wanted_scan")

    assert result == {"status": "IN PROGRESS"}
    assert wanted_scan_queue.empty()


def _search_in_vain(ledger, queue, count):
    for _ in range(count):
        command = queue.get_nowait()
        key = (command["run_id"], command["entity_type"], command["issueid"])
        assert ledger.claim_item(*key)
        ledger.record_outcome(*key, ItemOutcome.NO_MATCH)


def test_a_long_backlog_is_searched_to_its_end_before_it_starts_over(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    """After a restart, the same issues would go first each day and the rest would never come up."""
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(4, "long")
    _seed_wanted_backlog(1, "out")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.ComicID == "out").values(ReleaseDate=date.today().isoformat()))
    assert _scan() == 5
    _search_in_vain(acquisition_ledger, wanted_scan_queue, 3)
    work = FairSearchQueue()
    monkeypatch.setattr(runtime.current(), "search_queue", work)
    assert replay_search_obligations() == 2
    _seed_wanted_backlog(1, "added")

    assert _scan() == 2
    assert [command["issueid"] for command in _drain(work)] == ["out-0", "added-0", "long-2", "long-3"]
    assert _scan() == 6


def test_older_searches_that_wait_do_not_keep_the_newer_ones_from_the_next_scan(acquisition_ledger, wanted_scan_queue):
    _seed_wanted_backlog(7, "older")
    _seed_wanted_backlog(1, "new")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.ComicID == "new").values(DateAdded="2026-02-01"))
    assert _scan() == 2
    _search_in_vain(acquisition_ledger, wanted_scan_queue, 1)

    assert _scan() == 1
    assert [command["issueid"] for command in _drain(wanted_scan_queue)] == ["new-0", "older-0"]


def test_scheduled_scan_queues_everything_when_the_ledger_cannot_be_read(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(2, "unread")
    assert _scan() == 2

    monkeypatch.setattr(RunLedger, "accepted_item_identities", MagicMock(side_effect=RuntimeError("locked")))
    assert _scan() == 2


def test_scheduled_scan_does_not_count_a_second_copy_of_a_search_that_was_already_claimed(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    """The worker drops a queued search whose row is claimed, so that copy will never search."""
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(1, "twin")
    assert _scan() == 1
    assert replay_search_obligations() == 1
    first = wanted_scan_queue.get_nowait()
    assert acquisition_ledger.claim_item(first["run_id"], "issue", "twin-0")

    assert _scan() == 1


class _SearchModel:
    """Random faults around the real scan, ledger, queue, replay and worker.

    The one promise under test: after a scan, letting the worker run through
    the queue reaches every Wanted issue, but for those that an unfinished run
    has asked for already. They come with the scan after that.
    """

    ISSUES = 6

    def __init__(self, seed, monkeypatch):
        self.rng = random.Random(seed)
        self.monkeypatch = monkeypatch
        self.prefix = "model-%s" % seed
        self.searched = []
        self.outcome = None
        _seed_wanted_backlog(self.ISSUES, self.prefix)
        self.wanted = {"%s-%s" % (self.prefix, number) for number in range(self.ISSUES)}
        monkeypatch.setattr(service, "_process_search_command", self._search)
        monkeypatch.setattr(service, "_record_search_worker_health", lambda *_args: None)
        monkeypatch.setattr(service.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(runtime.current(), "search_queue", FairSearchQueue())

    def _search(self, command):
        self.searched.append(command.issueid)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def _failing(self, *names):
        """The ledger loses its database for the named calls."""
        patch = self.monkeypatch.context()
        patched = patch.__enter__()
        for name in names:
            patched.setattr(RunLedger, name, MagicMock(side_effect=RuntimeError("database is locked")))
        return patch

    def work(self, outcome=None, failing=()):
        """The real worker takes one search and stops."""
        work = runtime.current().search_queue
        if not work.qsize():
            return
        turns = iter((work.get_nowait, lambda: "exit"))
        self.outcome = outcome or {"status": False}
        one_search = SimpleNamespace(get=lambda timeout: next(turns)(), put=work.put, task_done=lambda: None)
        patch = self._failing(*failing)
        try:
            service.search_queue(one_search)
        finally:
            patch.__exit__(None, None, None)

    def scan(self):
        waiting = {command["issueid"] for command in self._waiting()}
        # An unfinished run has asked for these without a match. They come again once it is done.
        had_their_turn = {issue_id for _entity_type, issue_id in searched_while_others_wait()}
        queued = _scan()
        assert queued == len(self.wanted - waiting - had_their_turn)
        return had_their_turn

    def refused_scan(self):
        controller = MaintenanceController(get_engine())
        epoch = controller.acquire_fence("owner", "repair", reason="repair apply").epoch
        assert _scan() == 0
        controller.release_fence("owner", "repair", epoch)

    def broken_scan(self):
        patch = self._failing(self.rng.choice(("create_run", "record_items_dispatch", "reconcile", "accept_items")))
        try:
            _scan()
        finally:
            patch.__exit__(None, None, None)

    def _waiting(self):
        ledger = RunLedger()
        work = runtime.current().search_queue
        copies = [work.get_nowait() for _ in range(work.qsize())]
        for command in copies:
            work.put(command)
        return [
            command
            for command in copies
            if ledger.get_item(command["run_id"], command["entity_type"], command["issueid"])["state"] == "accepted"
        ]

    def cancel(self):
        if self.rng.random() < 0.3:
            RunLedger().cancel_accepted_items("search")
        elif self._waiting():
            command = self.rng.choice(self._waiting())
            key = (command["run_id"], command["entity_type"], command["issueid"])
            RunLedger().record_outcome(*key, ItemOutcome.CANCELLED, reason="cancelled_by_operator")

    def retry(self):
        issue_id = self.rng.choice(sorted(self.wanted))
        failure = {"issueid": issue_id, "comicid": self.prefix}
        if self.rng.random() < 0.5:
            enqueue_failed_download_retry(failure)
        else:
            enqueue_search_command(failure, trigger="issue_wanted")

    def manual_scan(self):
        run_id = "%s-manual-%s" % (self.prefix, len(self.searched) + self.rng.randint(1, 10**9))
        _scan(acquisition_run_id=run_id, acquisition_trigger="manual_wanted_scan")

    def restart(self):
        if self.rng.random() < 0.5:
            self.monkeypatch.setattr(runtime.current(), "search_queue", FairSearchQueue())
        # Without a new queue this is a resume, which queues every open search twice.
        replay_search_obligations()

    def lose_the_queue(self):
        self.monkeypatch.setattr(runtime.current(), "search_queue", FairSearchQueue())

    def step(self):
        finished = [{"status": True}, {"status": False}, {"status": "BLOCKED"}, {"status": "odd"}, RuntimeError("x")]
        self.rng.choice(
            (
                self.scan,
                self.scan,
                lambda: self.work(self.rng.choice(finished)),
                lambda: self.work({"status": "IN PROGRESS"}),
                lambda: self.work(MaintenanceBlocked("fence")),
                lambda: self.work(failing=("get_item",)),
                lambda: self.work(failing=("claim_item",)),
                lambda: self.work(failing=("record_outcome",)),
                lambda: self.work({"status": "IN PROGRESS"}, failing=("record_requeue",)),
                self.cancel,
                self.retry,
                self.manual_scan,
                self.restart,
                self.lose_the_queue,
                self.refused_scan,
                self.broken_scan,
            )
        )()

    def _search_all_that_waits(self):
        assert _scan() == 0
        self.searched = []
        while runtime.current().search_queue.qsize():
            self.work()
        return set(self.searched)

    def reaches_every_wanted_issue(self):
        left_out = self.scan()
        if self._search_all_that_waits() | left_out != self.wanted:
            return False
        return self.scan() == set() and self._search_all_that_waits() == self.wanted


def test_no_fault_keeps_a_wanted_issue_from_being_searched_after_the_next_scan(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    from comicarr.app.core.tables import acquisition_run_items, acquisition_runs

    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    for seed in range(SEARCH_MODEL_SEEDS):
        with monkeypatch.context() as patch:
            model = _SearchModel(seed, patch)
            for _step in range(model.rng.randint(1, 15)):
                model.step()
            assert model.reaches_every_wanted_issue(), "seed %s" % seed
        with get_engine().begin() as conn:
            for table in (issues, comics, acquisition_run_items, acquisition_runs):
                conn.execute(table.delete())


def test_scheduled_scan_tells_an_annual_from_an_issue_with_the_same_id(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    runtime.current().config.ANNUALS_ON = True
    _seed_wanted_backlog(1, "shared")
    assert _scan() == 1
    with get_engine().begin() as conn:
        conn.execute(issues.delete())
        conn.execute(
            insert(annuals).values(
                IssueID="shared-0",
                ComicID="shared",
                ReleaseComicName="shared annual",
                Issue_Number="1",
                Status="Wanted",
                ReleaseDate="2020-01-01",
                DateAdded="2000-01-01",
            )
        )

    assert _scan() == 1
    assert _scan() == 0
    assert [command["entity_type"] for command in _drain(wanted_scan_queue)] == ["issue", "annual"]


def test_scheduled_scan_leaves_a_waiting_story_arc_issue(acquisition_ledger, wanted_scan_queue, monkeypatch):
    from comicarr.app.core.tables import storyarcs

    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    runtime.current().config.SEARCH_STORYARCS = True
    with get_engine().begin() as conn:
        conn.execute(
            insert(storyarcs).values(
                IssueID="arc-only",
                IssueArcID="arc_1",
                StoryArcID="arc",
                StoryArc="Arc",
                ComicID="not-in-library",
                ComicName="One Off",
                IssueNumber="1",
                SeriesYear="2020",
                Status="Wanted",
                ReleaseDate="2020-01-01",
                DateAdded="2000-01-01",
            )
        )

    assert _scan() == 1
    assert _scan() == 0
    # The library does not list the issue, so only the arc's own id finds it.
    [command] = _drain(wanted_scan_queue)
    assert (command["entity_type"], command["issueid"]) == ("story_arc", "arc_1")


def test_manual_scan_still_queues_issues_that_are_already_waiting(acquisition_ledger, wanted_scan_queue, monkeypatch):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    _seed_wanted_backlog(2, "both")
    assert _scan() == 2

    assert _scan(acquisition_run_id="manual", acquisition_trigger="manual_wanted_scan") == 2
    assert acquisition_ledger.get_run("manual")["accepted_count"] == 2


def test_scheduled_scan_statement_count_does_not_grow_with_the_backlog(
    acquisition_ledger, wanted_scan_queue, monkeypatch
):
    monkeypatch.setattr("comicarr.app.search.engine.new_issue_cutoff", lambda: "2000-01-01")
    counts = []
    for prefix, extra in (("warm-up", 1), ("small", 1), ("large", 60)):
        _seed_wanted_backlog(extra, prefix)
        with get_engine().begin() as conn:
            conn.execute(issues.update().where(issues.c.ComicID != prefix).values(Status="Skipped"))
        with count_statements(get_engine()) as counter:
            assert _scan() == extra
        counts.append(counter.count)

    assert counts[1] == counts[2]


def test_force_search_reports_a_scan_blocked_by_late_maintenance(acquisition_ledger, wanted_scan_queue, monkeypatch):
    """Maintenance that starts after the route check must not turn into a server error."""
    _seed_wanted_backlog(2, "late")
    monkeypatch.setattr(service, "route_health", lambda *_args, **_kwargs: {"success": True})
    MaintenanceController(get_engine()).acquire_fence("owner", "repair-1", reason="repair apply")

    result = service.force_search(SimpleNamespace())

    assert result["status"] == "failed"
    assert result["error"] == "Wanted issues could not be queued"
    assert wanted_scan_queue.empty()
    assert len(acquisition_ledger.list_pending_dispatch_items(result["run_id"])) == 2


@pytest.mark.parametrize("manual", [False, True], ids=["scheduled", "manual"])
def test_wanted_scan_skips_chapters_covered_by_owned_volumes(wanted_scan_queue, manual):
    from comicarr.app.search import engine as legacy_search

    comic_id = "md-test-manga"
    with get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID=comic_id,
                ComicName="Test Manga",
                ComicYear="2020",
                Status="Active",
                ContentType="manga",
            )
        )
        conn.execute(
            issues.insert(),
            [
                {
                    "IssueID": f"{comic_id}-ch{number}",
                    "ComicID": comic_id,
                    "ComicName": "Test Manga",
                    "Issue_Number": str(number),
                    "ChapterNumber": str(number),
                    "VolumeNumber": volume,
                    "Status": status,
                    "ReleaseDate": "2020-01-01",
                    "DateAdded": "2026-01-02",
                }
                for number, volume, status in (
                    (1, None, "Wanted"),
                    (2, "1", "Skipped"),
                    (3, "2", "Wanted"),
                )
            ],
        )
    volumes.record_volume(comic_id, 1, volumes.DOWNLOADED, location="Test Manga v01.cbz")
    volumes.record_volume(comic_id, 2, volumes.SNATCHED)

    options = {"acquisition_run_id": "manual-manga", "acquisition_trigger": "manual_wanted_scan"} if manual else {}
    result = legacy_search.searchforissue(**options)

    assert result["queued_count"] == 1
    assert wanted_scan_queue.get_nowait()["issueid"] == f"{comic_id}-ch3"
    assert wanted_scan_queue.empty()
    with get_engine().connect() as conn:
        assert conn.scalar(select(issues.c.Status).where(issues.c.IssueID == f"{comic_id}-ch1")) == "Wanted"


@pytest.mark.parametrize(("deleted", "found"), [(None, True), (0, True), (1, False)])
def test_annual_eligibility_treats_null_deleted_as_not_deleted(acquisition_ledger, deleted, found):
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID="comic-1", Status="Active"))
        conn.execute(
            insert(annuals).values(
                IssueID="annual-1",
                ComicID="comic-1",
                Status="Wanted",
                AcquisitionIntent="wanted",
                Deleted=deleted,
            )
        )

    candidate = series_queries.get_search_candidate_state("annual-1")

    assert (candidate is not None) is found


def test_startup_replays_search_and_refresh_before_workers(monkeypatch):
    from comicarr.app.search import commands
    from comicarr.app.series import add_workers

    search_replay = MagicMock(return_value=2)
    refresh_replay = MagicMock(return_value=3)
    monkeypatch.setattr(commands, "replay_search_obligations", search_replay)
    monkeypatch.setattr(add_workers, "replay_refresh_obligations", refresh_replay)
    monkeypatch.setattr(add_workers, "resume_library_imports", lambda: 4)

    result = lifecycle.replay_acquisition_obligations()

    assert result == {"search": 2, "refresh": 3, "library_import": 4}
    search_replay.assert_called_once_with(work_queue=runtime.current().search_queue)
    refresh_replay.assert_called_once_with(start_worker=True)
