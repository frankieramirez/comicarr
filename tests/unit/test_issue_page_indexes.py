#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The issues_wanted and issues_release_date indexes: who uses them, and that no answer or order depends on them."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, create_mock_engine, event, insert, select, text

from alembic import command
from comicarr.app.core import db, runtime
from comicarr.app.core.schema import alembic_config, autogenerate_include_object, current_revision, upgrade_database
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.search import engine as search_engine
from comicarr.app.series import queries as series_queries
from comicarr.app.storyarcs import queries as arc_queries

WEEK = ("2026-01-04", "2026-01-10")
NEW_INDEXES = ("issues_release_date", "issues_wanted")

# Two volumes with one sort title, stored in turns, and dates that run against the stored order.
ISSUES = [
    ("a3", "a", "Wanted", "2026-01-10"),
    ("b3", "b", "Wanted", "2026-01-09"),
    ("a2", "a", "Wanted", "2026-01-07 00:00:00"),
    ("b1", "b", "Wanted", "2026-01-05"),
    ("a1", "a", "Wanted", "2026-01-04"),
    ("a4", "a", "Wanted", "2026-01-11"),
    ("a5", "a", "Wanted", None),
    ("a6", "a", "wanted", "2026-01-05"),
    ("a7", "a", "Wanted ", "2026-01-05"),
    ("a8", "a", None, "2026-01-05"),
    ("a9", "a", "Downloaded", "2026-01-10T10:00"),
    ("b2", "b", "Snatched", "2026-01-08"),
    ("b0", "b", "Downloaded", "2026-01-06"),
    ("b9", "b", "Downloaded", "2026"),
    ("lost", "gone", "Wanted", "2026-01-05"),
    ("c1", "c", "Skipped", "2026-01-05"),
]


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            insert(comics),
            [{"ComicID": key, "ComicName": "Saga", "ComicSortName": "Saga"} for key in ("c", "b", "a")],
        )
        conn.execute(
            insert(issues),
            [
                {"IssueID": issue, "ComicID": comic, "ComicName": "Saga", "Status": status, "ReleaseDate": date}
                for issue, comic, status, date in ISSUES
            ],
        )
    yield engine
    db.shutdown_engine()


def _plans(engine, read):
    """Every query plan of ``read``, one text for each statement."""
    plans = []

    def explain(_conn, cursor, statement, parameters, _context, _many):
        plan = cursor.connection.cursor().execute("EXPLAIN QUERY PLAN " + statement, parameters)
        plans.append(" | ".join(row[3] for row in plan))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        read()
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    return plans


def _make_newest(conn, name):
    """SQLite breaks a tie between indexes by their age, which differs between installs."""
    sql = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = :name"), {"name": name}).scalar_one()
    conn.execute(text("DROP INDEX " + name))
    conn.exec_driver_sql(sql)


@pytest.fixture(params=["issues_wanted", "issues_release_date", "issues_status", "issues_status_comicname"])
def any_install(request, library):
    with library.begin() as conn:
        _make_newest(conn, request.param)
    return library


@pytest.mark.parametrize("statistics", [False, True])
def test_library_wanted_count_and_releases_do_not_read_every_wanted_row(any_install, statistics):
    if statistics:
        with any_install.begin() as conn:
            conn.execute(text("ANALYZE"))
    covering = "SEARCH issues USING COVERING INDEX issues_wanted"

    assert covering in _plans(any_install, series_queries.list_comics)[0]
    assert all(covering in plan for plan in _plans(any_install, lambda: series_queries.list_comics_paginated(1)))
    _page, count = _plans(any_install, lambda: series_queries.get_wanted_issues(1))
    assert covering in count
    for downloaded in (False, True):
        (releases,) = _plans(any_install, lambda: arc_queries.get_library_releases(*WEEK, downloaded))
        # Then only the rows it found are read, each by its rowid.
        found, _, week = releases.partition("LIST SUBQUERY")
        assert "USING INTEGER PRIMARY KEY (rowid=?)" in found or "issues_comicid (ComicID=? AND rowid=?)" in found
        assert "SEARCH issues USING COVERING INDEX issues_release_date (ReleaseDate>? AND ReleaseDate<?)" in week


@pytest.mark.parametrize("statistics", [False, True])
def test_other_queries_never_use_the_indexes(any_install, statistics):
    if statistics:
        with any_install.begin() as conn:
            conn.execute(text("ANALYZE"))
    reads = [
        lambda: series_queries.get_wanted_issues(),
        lambda: series_queries.get_wanted_issues(100),
        lambda: series_queries.get_wanted_issues(100, search="saga"),
        lambda: series_queries.get_wanted_issues(100, comic_id="a"),
        lambda: search_engine._wanted_candidate_rows(issues, ["Wanted"]),
        lambda: search_engine._wanted_candidate_rows(issues, ["Wanted"], issues.c.ReleaseDate >= "2026-01-01"),
        lambda: db.select_all(
            select(issues.c.ReleaseDate).where(issues.c.ComicID == "a").order_by(issues.c.ReleaseDate)
        ),
        lambda: db.select_all(select(issues).where(issues.c.ReleaseDate >= "2026-01-01")),
    ]
    for read in reads:
        plans = _plans(any_install, read)
        assert plans
        assert not [plan for plan in plans if "issues_wanted" in plan or "issues_release_date" in plan]


@pytest.mark.parametrize("statistics", [False, True])
def test_releases_keep_their_order_within_a_sort_title(any_install, statistics):
    if statistics:
        with any_install.begin() as conn:
            conn.execute(text("ANALYZE"))

    def listed(downloaded):
        return [row["IssueID"] for row in arc_queries.get_library_releases(*WEEK, downloaded)]

    assert listed(False) == ["a3", "b3", "a2", "b1", "a1"]
    # By status first: this is the order SQLite gave before the index.
    assert listed(True) == ["a9", "b0", "b2", "a3", "b3", "a2", "b1", "a1"]


def test_wanted_counts_agree_with_the_rows(any_install):
    listed = [row["IssueID"] for row in series_queries.get_wanted_issues()]

    assert sorted(listed) == ["a1", "a2", "a3", "a4", "a5", "b1", "b3"]
    assert series_queries.get_wanted_issues(2)["total"] == len(listed)
    assert series_queries.get_wanted_issues(1, search="saga")["total"] == len(listed)
    assert series_queries.get_wanted_issues(1, comic_id="b")["total"] == 2
    assert {row["ComicID"]: row["Wanted"] for row in series_queries.list_comics()} == {"a": 5, "b": 2, "c": 0}


def test_answers_stay_the_same_when_the_indexes_are_missing(library):
    """A migration that failed on a full disk leaves the pages working."""

    def answers():
        return (
            series_queries.list_comics(),
            series_queries.get_wanted_issues(2),
            arc_queries.get_library_releases(*WEEK),
            arc_queries.get_library_releases(*WEEK, include_downloaded=True),
        )

    with_indexes = answers()
    with library.begin() as conn:
        for name in NEW_INDEXES:
            conn.execute(text("DROP INDEX " + name))

    assert answers() == with_indexes
    assert "issues_status" in _plans(library, series_queries.list_comics)[0]


def _new_indexes(engine):
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'index' ORDER BY name"))
        return {name: sql for name, sql in rows if name in NEW_INDEXES}


def test_upgrade_adds_the_indexes_and_downgrade_removes_them(tmp_path):
    engine = create_engine("sqlite:///%s" % (tmp_path / "before-page-indexes.db"))
    upgrade_database(engine)
    fresh = _new_indexes(engine)
    assert tuple(fresh) == NEW_INDEXES

    # From the version before, and from a start that was cut off after none, one or both of them.
    for missing in (NEW_INDEXES, NEW_INDEXES[:1], NEW_INDEXES[1:], ()):
        with engine.begin() as conn:
            for name in missing:
                conn.execute(text("DROP INDEX " + name))
            conn.execute(text("UPDATE alembic_version SET version_num = '0025_storyarcs_empty_rows'"))
        assert upgrade_database(engine) == "0027_mangadex_fallback_dates"
        # A query must repeat the condition of the index, so both ways to create it must agree.
        assert _new_indexes(engine) == fresh
    command.check(alembic_config(engine))

    with engine.connect() as conn:
        command.downgrade(alembic_config(engine, conn), "0025_storyarcs_empty_rows")
        conn.commit()
    assert current_revision(engine) == "0025_storyarcs_empty_rows"
    assert not _new_indexes(engine)
    engine.dispose()


@pytest.mark.parametrize("dialect", ["postgresql", "mysql"])
def test_servers_do_not_get_the_indexes_and_do_not_report_them_missing(dialect):
    # MySQL would refuse one: ReleaseDate is TEXT there, which needs a prefix length.
    created = []
    server = create_mock_engine("%s://" % dialect, lambda ddl, *_args, **_kwargs: created.append(str(ddl.element.name)))
    issues.create(server, checkfirst=False)
    new = [index for index in issues.indexes if index.name in NEW_INDEXES]
    for index in new:
        index.create(server, checkfirst=False)
    assert len(new) == 2
    assert "issues_status" in created
    assert not set(NEW_INDEXES) & set(created)

    include = autogenerate_include_object(SimpleNamespace(dialect=SimpleNamespace(name=dialect)))
    assert not [index for index in new if include(index, index.name, "index", False, None)]
    plain = next(index for index in issues.indexes if index.name == "issues_status")
    assert include(plain, plain.name, "index", False, None) is True
