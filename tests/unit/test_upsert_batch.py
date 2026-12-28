#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""``db.UpsertBatch`` stores what a loop of ``db.upsert`` stores, in fewer transactions."""

import random

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.exc import OperationalError

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import issues, metadata
from comicarr.app.manga import add as manga_add


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(db.time, "sleep", slept.append)
    return slept


def _rows(engine):
    with engine.connect() as conn:
        return [tuple(row) for row in conn.execute(text("SELECT rowid, * FROM issues ORDER BY rowid"))]


def _ids(engine):
    with engine.connect() as conn:
        return conn.execute(select(issues.c.IssueID).order_by(text("rowid"))).scalars().all()


def _commits(engine):
    commits = []
    event.listen(engine, "commit", commits.append)
    return commits


def _random_upserts(rng):
    columns = ["Status", "Location", "DateAdded", "ComicID", "IssueName"]
    shapes = [rng.sample(columns, rng.randint(1, len(columns))) for _ in range(rng.randint(1, 4))]
    pairs = []
    for _ in range(rng.randint(2, 260)):
        key = rng.choice([None, ""]) if rng.random() < 0.02 else str(rng.randint(1, rng.choice([5, 400])))
        values = {name: rng.choice([None, "", "Wanted", "Ü 漫画", "a'b ?"]) for name in rng.choice(shapes)}
        pairs.append((values, {"IssueID": key}))
    return pairs


@pytest.mark.parametrize("seed", range(12))
def test_a_batch_stores_the_same_rows_in_the_same_order_as_single_upserts(engine, seed):
    """Repeated, empty and missing keys, mixed columns, and rows that are already stored."""
    rng = random.Random(seed)
    stored, pairs = _random_upserts(rng)[:50], _random_upserts(rng)
    results = []
    for grouped in (False, True):
        with engine.begin() as conn:
            conn.execute(issues.delete())
        for values, key in stored:
            db.upsert("issues", values, key)
        if grouped:
            with db.UpsertBatch("issues") as batch:
                for values, key in pairs:
                    batch.add(values, key)
        else:
            for values, key in pairs:
                db.upsert("issues", values, key)
        results.append(_rows(engine))
    assert results[0] == results[1]


def test_a_batch_commits_once_per_hundred_rows(engine):
    commits = _commits(engine)

    with db.UpsertBatch("issues") as batch:
        for i in range(250):
            batch.add({"Status": "Skipped"}, {"IssueID": str(i)})

    assert len(commits) == 3
    assert _ids(engine) == [str(i) for i in range(250)]


def test_a_long_manga_series_is_not_written_one_chapter_at_a_time(engine):
    commits = _commits(engine)

    created, total = manga_add._upsert_placeholder_manga_chapters("md-1", "Example", 250)

    assert (created, total, len(commits)) == (250, 250, 3)
    assert _ids(engine) == ["md-1-ch%d" % n for n in range(1, 251)]


def test_one_bad_row_fails_alone_after_the_rows_before_it_are_stored(engine):
    with pytest.raises(Exception, match="not supported"):
        with db.UpsertBatch("issues") as batch:
            for i in range(10):
                batch.add({"Status": ["unsupported"] if i == 6 else "Skipped"}, {"IssueID": str(i)})

    assert _ids(engine) == ["0", "1", "2", "3", "4", "5"]


def test_an_error_between_rows_keeps_the_rows_already_added(engine):
    with pytest.raises(ValueError, match="bad date"):
        with db.UpsertBatch("issues") as batch:
            batch.add({"Status": "Skipped"}, {"IssueID": "1"})
            batch.add({"Status": "Skipped"}, {"IssueID": "2"})
            raise ValueError("bad date")

    assert _ids(engine) == ["1", "2"]


def test_a_batch_on_the_callers_connection_is_kept_or_undone_with_it(engine):
    def store(error=None):
        with engine.begin() as conn:
            with db.UpsertBatch("issues", conn) as batch:
                for i in range(150):
                    batch.add({"Status": "Skipped"}, {"IssueID": str(i)})
                if error:
                    raise error

    with pytest.raises(ValueError, match="bad date"):
        store(ValueError("bad date"))
    assert _ids(engine) == []

    store()
    assert len(_ids(engine)) == 150


def test_a_single_upsert_that_loses_a_deadlock_is_tried_again(engine, sleeps):
    _refuse_writes(engine, "Deadlock found when trying to get lock; try restarting transaction", 1)

    db.upsert("issues", {"Status": "Downloaded"}, {"IssueID": "1"})

    assert sleeps == [1]
    assert _ids(engine) == ["1"]


def test_a_transaction_that_keeps_failing_raises_after_five_tries(engine, sleeps):
    refused = _refuse_writes(engine, "server closed the connection unexpectedly", 100)

    with pytest.raises(OperationalError, match="server closed"):
        db.run_transaction(lambda conn: db.upsert_many_conn(conn, "issues", [({"Status": "x"}, {"IssueID": "1"})]))

    assert (len(refused), len(sleeps)) == (5, 4)


def _refuse_writes(engine, message, times):
    refused = []

    @event.listens_for(engine, "before_cursor_execute")
    def refuse(_conn, _cursor, statement, *_args):
        if statement.startswith("INSERT") and len(refused) < times:
            refused.append(statement)
            raise OperationalError(statement, None, Exception(message))

    return refused


def test_a_locked_database_is_tried_again_like_a_single_upsert(engine, sleeps):
    _refuse_writes(engine, "database is locked", 4)

    with db.UpsertBatch("issues") as batch:
        for i in range(3):
            batch.add({"Status": "Skipped"}, {"IssueID": str(i)})

    assert sleeps == [1, 1, 1, 1]
    assert _ids(engine) == ["0", "1", "2"]


def test_a_database_that_stays_locked_fails_after_five_tries(engine, sleeps):
    refused = _refuse_writes(engine, "database is locked", 100)

    with pytest.raises(OperationalError, match="failed after 5 retries"):
        with db.UpsertBatch("issues") as batch:
            for i in range(3):
                batch.add({"Status": "Skipped"}, {"IssueID": str(i)})

    assert len(refused) == len(sleeps) == 5


def test_a_deadlock_is_not_mistaken_for_a_lock_by_a_title_that_says_locked(engine, sleeps):
    _refuse_writes(engine, "deadlock detected", 1)

    with db.UpsertBatch("issues") as batch:
        for i in range(3):
            batch.add({"ComicName": "Unlocked is locked"}, {"IssueID": str(i)})

    assert sleeps == []
    assert _ids(engine) == ["0", "1", "2"]


@pytest.mark.parametrize("dialect", [postgresql.dialect(), mysql.dialect()], ids=lambda dialect: dialect.name)
def test_database_servers_get_one_statement_per_run_of_alike_rows(monkeypatch, dialect):
    """PostgreSQL refuses a statement that names a row twice, so a repeated key starts a new one."""
    monkeypatch.setattr(db, "get_dialect", lambda: dialect.name)
    pairs = [({"Status": "Skipped"}, {"IssueID": key}) for key in ("1", "2", "3", "2", "4")]
    pairs.append(({"Status": "Wanted", "Location": None}, {"IssueID": "5"}))

    statements = db._build_grouped_upserts("issues", pairs)

    compiled = [stmt.compile(dialect=dialect) for stmt, params in statements if params is None]
    keys = [[v for name, v in c.params.items() if name.startswith("IssueID")] for c in compiled]
    assert keys == [["1", "2", "3"], ["2", "4"], ["5"]]
