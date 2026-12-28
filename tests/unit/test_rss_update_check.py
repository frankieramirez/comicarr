#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The start-up check of stored RSS titles is done once, also on a database Comicarr made."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.core.db import shutdown_engine
from comicarr.app.core.schema import upgrade_database
from comicarr.app.system import maintenance, migration


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "comicarr.db"
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "db_file", str(path))
    monkeypatch.setattr(runtime.current(), "maintenance_update", [])
    config = SimpleNamespace(IGNORE_SEARCH_WORDS=[], DATABASE_URL=None, SECURE_DIR=None)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(maintenance.Maintenance, "backup_files", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(maintenance.Maintenance, "toggle_logging", lambda *_args, **_kwargs: None)
    shutdown_engine()
    upgrade_database()
    yield path
    shutdown_engine()


def _start():
    """What a start does: the maintenance it asks for, which runs before a restart."""
    ctx = runtime.current()
    ctx.maintenance_update.clear()
    check = maintenance.Maintenance("db update")
    check.check_failed_update()
    check.db_update_check()
    asked = list(ctx.maintenance_update)
    if asked:
        maintenance.Maintenance("db update").update_db()
    return asked


def _query(path, sql, rows=()):
    with closing(sqlite3.connect(path)) as conn, conn:
        return conn.executemany(sql, rows) if rows else conn.execute(sql).fetchall()


def _add_unnamed_titles(path):
    # The feed parser finds neither a series nor a number in these.
    titles = [("2024-05-%02d Weekly Pack" % day,) for day in range(1, 13)]
    _query(path, "INSERT INTO rssdb (Title) VALUES (?)", titles)


def test_a_new_install_searches_its_rss_titles_only_once(database):
    assert _start() == []
    assert _query(database, "SELECT * FROM mylar_info") == [(1,)]

    _add_unnamed_titles(database)

    assert _start() == []
    assert _query(database, "SELECT * FROM mylar_info") == [(1,)]


def test_titles_without_a_name_do_not_ask_for_the_conversion_at_every_start(database):
    """An install from before the version row was kept restarted into maintenance for good."""
    _add_unnamed_titles(database)

    assert [entry["mode"] for entry in _start()] == ["rss update"]
    assert _start() == []


def test_a_mylar3_version_row_is_updated_and_not_doubled(database):
    _query(database, "INSERT INTO mylar_info VALUES (0)")

    assert _start() == []
    assert _query(database, "SELECT * FROM mylar_info") == [(1,)]


def test_titles_imported_from_mylar3_are_checked_at_the_next_start(database, tmp_path, monkeypatch):
    assert _start() == []
    mylar = tmp_path / "mylar"
    mylar.mkdir()
    (mylar / "config.ini").touch()
    with closing(sqlite3.connect(mylar / "mylar.db")) as conn, conn:
        conn.execute("CREATE TABLE comics (ComicID TEXT)")
        conn.execute("CREATE TABLE rssdb (Title TEXT UNIQUE, Link TEXT, Pubdate TEXT, Site TEXT, Size TEXT)")
        conn.executemany("INSERT INTO rssdb (Title) VALUES (?)", [("Saga %03d (2012)" % n,) for n in range(1, 13)])
    monkeypatch.setattr(migration, "_set_acquisition_reconciliation", lambda *_args: None)
    monkeypatch.setattr(migration, "_verify_migration", lambda *_args: None)

    assert migration.Mylar3Migration(str(mylar)).execute() is True

    assert [entry["mode"] for entry in _start()] == ["rss update"]
    assert _query(database, "SELECT ComicName, Issue_Number FROM rssdb ORDER BY rowid LIMIT 1") == [("Saga", "001")]
    assert _start() == []
