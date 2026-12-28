#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The lists a page shows are read from SQLite in one step, with the same values.

The driver gives up the interpreter lock for every row it steps to, so the rows
it steps to are what a page waits for while a background job computes.
"""

import json
import random
import sqlite3

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import OperationalError

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.downloads import queries as download_queries
from comicarr.app.series import queries as series_queries
from comicarr.app.storyarcs import queries as storyarc_queries
from comicarr.app.weekly import queries as weekly_queries

EXACT = [
    None,
    "",
    " ",
    "0",
    "1.0",
    "null",
    '["a"]',
    '{"a": 1}',
    '"\\/\n\t\r\x01\x7f\u2028',
    "a\x00b",
    "</script>",
    "é😀",
    "é" * 3000,
    0,
    -1,
    2**53 + 1,
    2**63 - 1,
    -(2**63),
]
INEXACT = [0.1, 3.0, -0.0, 1e300, 1 / 3, float("inf"), float("-inf"), b"", b"abc", b"\x00", b"\x01", b"\x0b", b"\xff"]


@pytest.fixture(autouse=True)
def driver_rows(tmp_path, monkeypatch):
    """A fresh SQLite database, and the number of rows its driver has stepped to."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    stepped = []

    class CountingCursor(sqlite3.Cursor):
        def fetchone(self):
            row = super().fetchone()
            stepped.extend([1] if row is not None else [])
            return row

        def fetchall(self):
            rows = super().fetchall()
            stepped.extend([1] * len(rows))
            return rows

    class CountingConnection(sqlite3.Connection):
        def cursor(self, factory=CountingCursor):
            return super().cursor(factory)

    @event.listens_for(db.get_engine(), "do_connect")
    def _count(_dialect, _record, _args, params):
        params["factory"] = CountingConnection

    metadata.create_all(db.get_engine())
    yield stepped
    db.shutdown_engine()


def _run(sql, rows):
    with db.get_engine().begin() as conn:
        conn.connection.driver_connection.executemany(sql, rows)


def _assert_same(stmt):
    expected = db.select_all(stmt)
    got = db.select_all_at_once(stmt)
    # repr tells 1 from 1.0 and "1", and shows the order of rows and of keys.
    assert repr(got) == repr(expected)
    return got


@pytest.mark.parametrize("seed", range(12))
def test_every_stored_value_comes_back_the_same(seed):
    rng = random.Random(seed)
    values = EXACT + (INEXACT if seed % 3 == 0 else [])
    names = [column.name for column in comics.c if column.name != "ComicID"]
    # Without declared types SQLite keeps each value as it was written.
    with db.get_engine().begin() as conn:
        conn.exec_driver_sql("DROP TABLE comics")
        conn.exec_driver_sql("CREATE TABLE comics (ComicID, %s)" % ", ".join('"%s"' % name for name in names))
    _run(
        "INSERT INTO comics VALUES (%s)" % ", ".join("?" * (len(names) + 1)),
        [[str(row)] + [rng.choice(values) for _ in names] for row in range(rng.choice((0, 1, 7, 40)))],
    )

    _assert_same(select(*series_queries.COMICS_COLUMNS))
    _assert_same(select(*series_queries.COMICS_COLUMNS).order_by(comics.c.ComicSortName))
    _assert_same(select(comics.c.ComicID, comics.c.Have).order_by(comics.c.Status.desc()).limit(5).offset(2))
    _assert_same(select(comics.c.ComicName, func.count().label("n")).group_by(comics.c.ComicName))


@pytest.mark.parametrize("value", INEXACT, ids=repr)
def test_a_value_json_cannot_carry_is_read_the_usual_way(value):
    _run("INSERT INTO comics (ComicID, ComicImage) VALUES (?, ?)", [["a", "x"], ["b", value]])
    with db.get_engine().begin() as conn:
        conn.exec_driver_sql("CREATE TABLE loose (IssueID, ComicID)")
        conn.exec_driver_sql("DROP TABLE issues")
        conn.exec_driver_sql("ALTER TABLE loose RENAME TO issues")
    _run("INSERT INTO issues VALUES (?, ?)", [["1", "x"], ["2", value]])

    _assert_same(select(comics.c.ComicID, comics.c.ComicImage))
    rows = _assert_same(select(issues.c.IssueID, issues.c.ComicID))
    assert type(rows[1]["ComicID"]) is type(value)


def test_text_that_is_not_utf8_still_fails_the_same_way():
    with db.get_engine().begin() as conn:
        conn.exec_driver_sql("INSERT INTO comics (ComicID, ComicName) VALUES ('a', CAST(x'41ff42' AS TEXT))")
    stmt = select(comics.c.ComicID, comics.c.ComicName)

    with pytest.raises(OperationalError) as usual:
        db.select_all(stmt)
    with pytest.raises(OperationalError) as at_once:
        db.select_all_at_once(stmt)
    assert str(at_once.value) == str(usual.value)


def test_sqlite_without_json_reads_the_usual_way():
    _run("INSERT INTO comics (ComicID, ComicName) VALUES (?, ?)", [["a", "A"], ["b", "B"]])
    with db.get_engine().connect() as conn:

        def missing(*_args):
            raise ValueError("no such function")

        conn.connection.driver_connection.create_function("json_array", -1, missing)
        rows = db.fetch_at_once(conn, select(comics.c.ComicID, comics.c.ComicName).order_by(comics.c.ComicID))
        conn.connection.invalidate()
    assert rows == [{"ComicID": "a", "ComicName": "A"}, {"ComicID": "b", "ComicName": "B"}]


def test_a_very_long_text_comes_back_whole():
    _run("INSERT INTO comics (ComicID, Description) VALUES (?, ?)", [["a", "é\n" * 2_000_000], ["b", "end"]])
    _assert_same(select(comics.c.ComicID, comics.c.Description))


@pytest.mark.parametrize("ordered", [False, True])
def test_the_statement_runs_as_it_would_alone(ordered):
    """SQLite must not merge it into the query around it, which could change the order of rows."""
    stmt = select(comics.c.ComicName, issues.c.IssueID).join(issues, comics.c.ComicID == issues.c.ComicID)
    if ordered:
        stmt = stmt.order_by(comics.c.ComicName)
    seen = []
    event.listen(db.get_engine(), "before_cursor_execute", lambda _c, _u, sql, args, *_: seen.append((sql, args)))
    _assert_same(stmt)
    plans = []
    with db.get_engine().connect() as conn:
        for sql, args in list(seen):
            plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, args).fetchall()
            plans.append([row.detail for row in plan])
    alone, packed = plans
    assert packed[0].startswith(("CO-ROUTINE", "MATERIALIZE"))
    assert packed[1 : 1 + len(alone)] == alone


ROWS = 60


@pytest.fixture
def library():
    """60 rows for every list, with many ties in the orders the pages ask for."""
    ids = [str(n) for n in range(ROWS)]
    # Names repeat, so most rows tie in the order a page asks for.
    _run(
        "INSERT INTO comics (ComicID, ComicName, ComicSortName, Status, ContentType)"
        " VALUES (?, ?, ?, 'Active', 'manga')",
        [[n, "S%d" % (int(n) % 7), "S%d" % (int(n) % 7)] for n in ids],
    )
    _run(
        "INSERT INTO comics (ComicID, ComicName, ComicSortName, Status) VALUES (?, 'C', 'C', 'Active')",
        [["c" + n] for n in ids],
    )
    _run(
        "INSERT INTO issues (IssueID, ComicID, Issue_Number, Int_IssueNumber, Status) VALUES (?, '1', ?, ?, 'Wanted')",
        [["i" + n, n, int(n) // 3] for n in reversed(ids)],
    )
    _run(
        "INSERT INTO storyarcs (IssueArcID, StoryArcID, StoryArc, ComicName, Status) VALUES (?, ?, 'Arc', 'S', 'Wanted')",
        [["s" + n, "arc" + n] for n in ids],
    )
    _run(
        "INSERT INTO weekly (COMIC, ISSUE, SHIPDATE, STATUS, ComicID, IssueID, weeknumber, year)"
        " VALUES (?, '1', '2026-01-07', 'Wanted', ?, ?, '2', '2026')",
        [["S%d" % (int(n) % 7), n, "w" + n] for n in ids],
    )
    _run(
        "INSERT INTO acquisition_run_items (run_id, command_kind, entity_type, entity_id, state, dispatch_state,"
        " queue_priority, attempt_count, recovery_count, created_at, updated_at)"
        " VALUES ('r', 'search', 'issue', ?, 'no_match', 'done', 'normal', 1, 0, '2026-01-01', '2026-01-01')",
        [["i" + n] for n in ids],
    )
    _run(
        "INSERT INTO snatched (IssueID, ComicName, Size, DateAdded, Status) VALUES (?, 'S', 5000000000, ?, 'Snatched')",
        [["i" + n, "2026-01-01"] for n in ids],
    )
    return ids


PAGE_READS = {
    "library": lambda ids: series_queries.list_comics(),
    "names": lambda ids: series_queries.list_comic_names(),
    "library page": lambda ids: series_queries.list_comics_paginated(ROWS)["results"],
    "issues": lambda ids: series_queries.get_issues("1"),
    "wanted": lambda ids: series_queries.get_wanted_issues(),
    "wanted page": lambda ids: series_queries.get_wanted_issues(limit=ROWS)["results"],
    "last searches": lambda ids: series_queries.get_latest_search_items_by_entity_ids(["i" + n for n in ids]),
    "arcs": lambda ids: storyarc_queries.list_arcs(),
    "upcoming": lambda ids: storyarc_queries.get_upcoming("02", "2026"),
    "week": lambda ids: weekly_queries.get_weekly_releases(2, "2026"),
    "week's series": lambda ids: weekly_queries.get_library_series(ids),
    "week's issues": lambda ids: weekly_queries.get_library_issues(ids),
    "manga": lambda ids: weekly_queries.get_library_manga(),
    "comics": lambda ids: weekly_queries.get_library_comics(),
    "history": lambda ids: download_queries.get_history(limit=ROWS)["results"],
}


@pytest.mark.parametrize("read", PAGE_READS.values(), ids=PAGE_READS)
def test_a_page_takes_its_list_in_one_step(library, driver_rows, monkeypatch, read):
    read(library)  # connect first
    driver_rows.clear()
    rows = read(library)
    assert len(rows) >= ROWS
    # The second one is the page's total.
    assert len(driver_rows) <= 2

    monkeypatch.setattr(db, "_fetch_packed", lambda _conn, _stmt: None)
    usual = read(library)
    assert json.dumps(rows) == json.dumps(usual)
