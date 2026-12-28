#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Durable acquisition run and item ledger tests."""

import random

import pytest
from sqlalchemy import event, insert

from comicarr.app.acquisition.models import DispatchState, ItemOutcome, RunState
from comicarr.app.acquisition.runs import ITEM_BATCH_SIZE, RunLedger
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import acquisition_run_items, metadata
from tests.query_count import count_statements


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    yield
    shutdown_engine()


def test_duplicate_acceptance_updates_one_obligation_and_exact_counts():
    ledger = RunLedger(get_engine())
    ledger.create_run("run-1", command_kind="search", trigger="manual", scope_type="series", scope_id="160294")

    first = ledger.accept_item("run-1", entity_type="issue", entity_id="issue-12")
    duplicate = ledger.accept_item("run-1", entity_type="issue", entity_id="issue-12")
    run = ledger.get_run("run-1")

    assert duplicate["item_id"] == first["item_id"]
    assert run["accepted_count"] == 1
    assert run["terminal_count"] == 0
    assert run["completion_state"] == RunState.RUNNING.value


def test_command_kind_and_entity_identity_are_part_of_the_durable_contract():
    ledger = RunLedger(get_engine())
    ledger.create_run("search-run", command_kind="search", trigger="scheduler")
    ledger.create_run("refresh-run", command_kind="refresh", trigger="manual")

    search_item = ledger.accept_item("search-run", entity_type="issue", entity_id="same-id")
    refresh_item = ledger.accept_item("refresh-run", entity_type="series", entity_id="same-id")

    assert search_item["command_kind"] == "search"
    assert search_item["entity_type"] == "issue"
    assert refresh_item["command_kind"] == "refresh"
    assert refresh_item["entity_type"] == "series"


def test_get_item_reads_the_run_and_exact_item_in_one_statement():
    engine = get_engine()
    ledger = RunLedger(engine)
    ledger.create_run("r", command_kind="search", trigger="manual")
    item = ledger.accept_item("r", "issue", "7", payload={"issueid": "7"})

    with count_statements(engine) as sql:
        assert ledger.get_item("r", "issue", 7) == item
        assert ledger.get_item("r", "annual", 7) is None
        assert ledger.get_item("r", "issue", 8) is None
        with pytest.raises(KeyError, match="unknown acquisition run absent"):
            ledger.get_item("absent", "issue", 7)
    assert sql.count == 4


def test_get_item_requires_the_run_command_and_preserves_a_zero_item_id():
    engine = get_engine()
    ledger = RunLedger(engine)
    ledger.create_run("r", command_kind="search", trigger="manual")
    item = ledger.accept_item("r", "issue", "1")
    with engine.begin() as conn:
        conn.execute(acquisition_run_items.insert(), {**item, "item_id": 0, "entity_id": "2"})
        conn.execute(
            acquisition_run_items.insert(), {**item, "item_id": 3, "entity_id": "3", "command_kind": "refresh"}
        )

    assert ledger.get_item("r", "issue", "2")["item_id"] == 0
    assert ledger.get_item("r", "issue", "3") is None


def test_conflicting_run_id_preserves_value_error_contract():
    ledger = RunLedger(get_engine())
    ledger.create_run("same-run", command_kind="search", trigger="manual")

    with pytest.raises(ValueError, match="different acquisition command"):
        ledger.create_run("same-run", command_kind="refresh", trigger="manual")


def test_conflicting_item_payload_preserves_value_error_contract():
    ledger = RunLedger(get_engine())
    ledger.create_run("payload-run", command_kind="search", trigger="manual")
    ledger.accept_item("payload-run", entity_type="issue", entity_id="issue-1", payload={"issueid": "first"})

    with pytest.raises(ValueError, match="payload is immutable"):
        ledger.accept_item("payload-run", entity_type="issue", entity_id="issue-1", payload={"issueid": "second"})


def _bulk_items(count, prefix="issue"):
    return [("issue", f"{prefix}-{n}", {"issueid": f"{prefix}-{n}"}, "interactive") for n in range(count)]


def test_accept_items_writes_the_same_rows_as_accept_item_in_order():
    ledger = RunLedger(get_engine())
    items = [*_bulk_items(3), ("annual", "issue-1", {"issueid": "issue-1"}, "routine")]
    ledger.create_run("single", command_kind="search", trigger="manual")
    ledger.create_run("bulk", command_kind="search", trigger="manual")
    for entity_type, entity_id, payload, queue_priority in items:
        ledger.accept_item("single", entity_type, entity_id, payload=payload, queue_priority=queue_priority)

    assert ledger.accept_items("bulk", items) == {}

    ignored = {"item_id", "run_id", "created_at", "updated_at", "completed_at"}
    single, bulk = (
        [{key: value for key, value in item.items() if key not in ignored} for item in ledger.list_items(run_id)]
        for run_id in ("single", "bulk")
    )
    assert bulk == single
    assert ledger.get_run("bulk")["accepted_count"] == 4
    assert ledger.get_run("bulk")["completion_state"] == RunState.RUNNING.value


def test_accept_items_statement_count_does_not_grow_with_the_items():
    ledger = RunLedger(get_engine())
    counts = []
    for size in (2, ITEM_BATCH_SIZE):
        ledger.create_run(f"run-{size}", command_kind="search", trigger="manual")
        with count_statements(get_engine()) as counter:
            ledger.accept_items(f"run-{size}", _bulk_items(size))
        counts.append(counter.count)

    assert counts[0] == counts[1] <= 6


def test_accept_items_refuses_only_the_items_that_break_a_rule():
    ledger = RunLedger(get_engine())
    ledger.create_run("run", command_kind="search", trigger="manual")
    ledger.accept_item("run", "issue", "issue-1", payload={"issueid": "different"})
    items = _bulk_items(4)
    items[2] = ("issue", "issue-2", {"secret": "x"}, "interactive")
    items.append(items[0])

    refused = ledger.accept_items("run", items)

    assert {position: str(error) for position, error in refused.items()} == {
        1: "accepted acquisition item payload is immutable",
        2: "payload contains non-allowlisted fields: secret",
    }
    assert [item["entity_id"] for item in ledger.list_items("run")] == ["issue-1", "issue-0", "issue-3"]
    assert ledger.get_item("run", "issue", "issue-1")["payload_json"] == '{"issueid":"different"}'
    assert ledger.get_run("run")["accepted_count"] == 3


def test_accept_items_refuses_a_terminal_run():
    ledger = RunLedger(get_engine())
    ledger.create_run("done", command_kind="search", trigger="manual")
    ledger.complete_empty_run("done")

    with pytest.raises(ValueError, match="terminal acquisition runs"):
        ledger.accept_items("done", _bulk_items(1))

    assert ledger.list_items("done") == []


def test_record_items_dispatch_leaves_finished_and_unnamed_items_unchanged():
    ledger = RunLedger(get_engine())
    ledger.create_run("run", command_kind="search", trigger="manual")
    ledger.accept_items("run", _bulk_items(3))
    ledger.record_outcome("run", "issue", "issue-0", ItemOutcome.NO_MATCH, reason="none found")

    ledger.record_items_dispatch(
        "run", [("issue", "issue-0"), ("issue", "issue-1")], DispatchState.ERROR, reason="MaintenanceBlocked"
    )

    assert [(item["dispatch_state"], item["reason"]) for item in ledger.list_items("run")] == [
        ("pending", "none found"),
        ("error", "MaintenanceBlocked"),
        ("pending", None),
    ]


def test_reconstructable_payload_is_allowlisted_bounded_and_recoverable():
    ledger = RunLedger(get_engine())
    ledger.create_run("refresh-replay", command_kind="refresh", trigger="manual")
    ledger.accept_item(
        "refresh-replay",
        entity_type="series",
        entity_id="160294",
        payload={"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"},
    )
    assert ledger.claim_item("refresh-replay", "series", "160294") is True

    restarted_ledger = RunLedger(get_engine())
    recoverable = restarted_ledger.list_recoverable_items("refresh")
    assert recoverable[0]["attempt_count"] == 1
    assert recoverable[0]["payload"] == {
        "comicid": "160294",
        "comicname": "Absolute Batman",
        "seriesyear": "2024",
    }

    restarted_ledger.record_requeue("refresh-replay", "series", "160294", reason="worker restarted")
    assert restarted_ledger.get_item("refresh-replay", "series", "160294")["state"] == "accepted"

    with pytest.raises(ValueError, match="non-allowlisted"):
        restarted_ledger.accept_item(
            "refresh-replay",
            entity_type="series",
            entity_id="other",
            payload={"comicid": "other", "api_key": "must-never-persist"},
        )


def test_dispatch_state_cannot_close_item_completion():
    ledger = RunLedger(get_engine())
    ledger.create_run("run-2", command_kind="search", trigger="scheduler")
    ledger.accept_item("run-2", entity_type="issue", entity_id="a")

    ledger.record_dispatch("run-2", DispatchState.ACCEPTED)
    run = ledger.get_run("run-2")

    assert run["dispatch_state"] == DispatchState.ACCEPTED.value
    assert run["completion_state"] == RunState.RUNNING.value
    assert run["completed_at"] is None


def test_empty_manual_scan_has_a_terminal_run_without_inventing_an_item():
    ledger = RunLedger(get_engine())
    ledger.create_run("empty-run", command_kind="search", trigger="manual_wanted_scan")

    completed = ledger.complete_empty_run("empty-run")

    assert completed["dispatch_state"] == DispatchState.ACCEPTED.value
    assert completed["completion_state"] == RunState.COMPLETED.value
    assert completed["accepted_count"] == 0
    assert completed["terminal_count"] == 0
    assert completed["completed_at"] is not None

    with pytest.raises(ValueError, match="terminal acquisition runs"):
        ledger.accept_item("empty-run", entity_type="issue", entity_id="late")


def test_terminal_item_outcomes_reconcile_run_counts_and_close_exactly_once():
    ledger = RunLedger(get_engine())
    ledger.create_run("run-3", command_kind="search", trigger="manual")
    ledger.accept_item("run-3", entity_type="issue", entity_id="a")
    ledger.accept_item("run-3", entity_type="issue", entity_id="b")

    ledger.record_outcome("run-3", "issue", "a", ItemOutcome.NO_MATCH)
    halfway = ledger.get_run("run-3")
    assert halfway["terminal_count"] == 1
    assert halfway["completion_state"] == RunState.RUNNING.value

    ledger.record_outcome("run-3", "issue", "b", ItemOutcome.SUCCEEDED)
    complete = ledger.get_run("run-3")
    assert complete["accepted_count"] == 2
    assert complete["terminal_count"] == 2
    assert complete["no_match_count"] == 1
    assert complete["succeeded_count"] == 1
    assert complete["completion_state"] == RunState.COMPLETED.value
    assert complete["completed_at"] is not None

    ledger.record_outcome("run-3", "issue", "b", ItemOutcome.SUCCEEDED)
    assert ledger.get_run("run-3")["terminal_count"] == 2


def test_recoverable_items_are_the_open_ones_of_the_kind_and_finished_searches_are_not_read():
    rng = random.Random(7)
    kinds = ("search", "refresh", "add")
    rows = [
        {
            "run_id": "run-%s" % (index % 9),
            "command_kind": rng.choice(kinds),
            "entity_type": rng.choice(("issue", "annual", "series")),
            "entity_id": str(index),
            "state": rng.choice([outcome.value for outcome in ItemOutcome]),
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
        }
        for index in range(600)
    ]
    with get_engine().begin() as conn:
        conn.execute(insert(acquisition_run_items), rows)
    ledger = RunLedger(get_engine())
    statements = []
    event.listen(get_engine(), "before_cursor_execute", lambda *args: statements.append((args[2], args[3])))

    for kind in (*kinds, " Search ", "unknown", None):
        wanted = None if kind is None else kind.strip().lower()
        expected = [
            row["entity_id"]
            for row in rows
            if row["state"] in ("accepted", "running") and wanted in (None, row["command_kind"])
        ]
        assert [item["entity_id"] for item in ledger.list_recoverable_items(kind)] == expected

    for statement, parameters in list(statements):
        with get_engine().connect() as conn:
            plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)]
        assert "acquisition_run_items_state_completed" in plan[0]
