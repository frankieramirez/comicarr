#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""SQLite snapshots for schema upgrades, automatic startup backups and the CLI."""

import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine

from alembic import command
from comicarr.app.core import db, lifecycle, runtime, schema
from comicarr.app.system import maintenance, migration

PREVIOUS_REVISION = "0024_physical_copies"


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "comicarr.db"
    engine = create_engine("sqlite:///%s" % path)
    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(runtime.current(), "db_file", str(path), raising=False)
    yield engine
    engine.dispose()


def _upgrade_to(engine, revision):
    with engine.connect() as connection:
        command.upgrade(schema.alembic_config(engine, connection), revision)


def _backups(tmp_path):
    return sorted((tmp_path / "backups" / "upgrades").glob("*.bak"))


def test_a_pending_upgrade_leaves_a_copy_at_the_old_revision(database, tmp_path):
    _upgrade_to(database, PREVIOUS_REVISION)

    lifecycle._backup_before_upgrade()
    schema.upgrade_database(database)

    (backup,) = _backups(tmp_path)
    with sqlite3.connect(backup) as copy:
        assert copy.execute("SELECT version_num FROM alembic_version").fetchone() == (PREVIOUS_REVISION,)
    assert schema.current_revision(database) != PREVIOUS_REVISION


def test_a_current_database_is_not_copied_again(database, tmp_path):
    schema.upgrade_database(database)

    lifecycle._backup_before_upgrade()

    assert _backups(tmp_path) == []


def test_a_fresh_install_is_not_copied(database, tmp_path):
    lifecycle._backup_before_upgrade()

    assert _backups(tmp_path) == []


def test_a_failed_copy_does_not_stop_the_upgrade(database, monkeypatch):
    _upgrade_to(database, PREVIOUS_REVISION)
    monkeypatch.setattr(maintenance, "auto_backup_db", lambda *_args: False)
    errors = []
    monkeypatch.setattr(lifecycle.logger, "error", errors.append)

    lifecycle._backup_before_upgrade()

    assert "could not be backed up" in errors[0]


def test_startup_copies_before_it_upgrades():
    import inspect

    source = inspect.getsource(lifecycle.initialize)

    assert source.index("_backup_before_upgrade()") < source.index("            upgrade_database()")


@pytest.fixture
def backup_settings(tmp_path, monkeypatch):
    ctx = runtime.new_bootstrap()
    monkeypatch.setattr(runtime, "current", lambda: ctx)
    config = SimpleNamespace(
        BACKUP_ON_START=True,
        BACKUP_LOCATION=str(tmp_path / "rolling"),
        BACKUP_RETENTION=2,
        CONFIG_VERSION=19,
        DATABASE_URL=f"sqlite:///{tmp_path / 'active.db'}",
    )
    monkeypatch.setattr(ctx, "config", config)
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.setattr(ctx, "config_file", str(tmp_path / "config.ini"))
    monkeypatch.setattr(ctx, "db_file", str(tmp_path / "comicarr.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(db, "_engine", None)
    (tmp_path / "config.ini").write_text("[General]\n")
    with closing(sqlite3.connect(ctx.db_file)) as old:
        old.executescript("CREATE TABLE marker (name TEXT); INSERT INTO marker VALUES ('old default');")
    yield config
    db.shutdown_engine()


def _read_snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
        return copy.execute("SELECT name FROM marker ORDER BY rowid").fetchall()


def test_startup_and_cli_back_up_the_configured_file_including_uncheckpointed_commits(backup_settings, tmp_path):
    rolling = tmp_path / "rolling" / "comicarr.db.backup"
    backup = maintenance.Maintenance("backup")
    with closing(sqlite3.connect(tmp_path / "active.db")) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE marker (name TEXT)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO marker VALUES ('committed')")
        writer.commit()
        # The base file alone still lacks the committed row.
        assert _read_snapshot(tmp_path / "active.db") == []

        lifecycle._backup_on_start()
        assert backup.backup_files(cfg=True, dbs=True) == [
            {"status": "success", "file": "config.ini"},
            {"status": "success", "file": "comicarr database"},
        ]
        (timestamped,) = (tmp_path / "backups").glob("comicarr.db.*.bak")
        assert _read_snapshot(timestamped) == _read_snapshot(rolling) == [("committed",)]
        assert (rolling.parent / "config.ini-v19.backup").read_text() == "[General]\n"

        writer.execute("INSERT INTO marker VALUES ('next')")
        writer.commit()
        assert backup.backup_files(dbs=True) == [{"status": "success", "file": "comicarr database"}]
        assert _read_snapshot(rolling) == [("committed",), ("next",)]
        assert _read_snapshot(rolling.parent / "comicarr.db.backup.000") == [("committed",)]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_backups_do_not_broaden_permissions_on_a_private_database(backup_settings, tmp_path):
    source = tmp_path / "active.db"
    with closing(sqlite3.connect(source)) as connection:
        connection.execute("CREATE TABLE marker (name TEXT)")
    source.chmod(0o600)

    lifecycle._backup_on_start()
    assert maintenance.Maintenance("backup").backup_files(dbs=True)[0]["status"] == "success"
    (timestamped,) = (tmp_path / "backups").glob("comicarr.db.*.bak")
    for path in (timestamped, tmp_path / "rolling" / "comicarr.db.backup"):
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("dialect", ["postgresql", "mysql"])
def test_server_backups_do_not_copy_a_stale_local_database(backup_settings, tmp_path, monkeypatch, dialect):
    monkeypatch.setattr(db, "get_dialect", lambda: dialect)
    lifecycle._backup_on_start()
    assert maintenance.Maintenance("backup").backup_files(cfg=True, dbs=True) == [
        {"status": "success", "file": "config.ini"},
        {"status": "failure", "file": "comicarr database"},
    ]
    assert list((tmp_path / "backups").glob("*.bak")) == []
    assert not (tmp_path / "rolling" / "comicarr.db.backup").exists()


@pytest.mark.parametrize("uri", [None, True, False])
def test_missing_source_does_not_create_an_empty_database_or_rotate_previous_backup(backup_settings, tmp_path, uri):
    if uri is True:
        backup_settings.DATABASE_URL = f"sqlite:///file:{tmp_path / 'active.db'}?uri=true"
    elif uri is False:
        backup_settings.DATABASE_URL += "?uri=false"
    previous = tmp_path / "rolling" / "comicarr.db.backup"
    previous.parent.mkdir()
    previous.write_bytes(b"previous")
    assert maintenance.Maintenance("backup").backup_files(dbs=True) == [
        {"status": "failure", "file": "comicarr database"}
    ]
    assert not (tmp_path / "active.db").exists()
    assert previous.read_bytes() == b"previous"
    assert list(previous.parent.iterdir()) == [previous]


def test_backup_uses_the_decoded_path_of_a_file_uri(backup_settings, tmp_path):
    source = tmp_path / "custom database.db"
    backup_settings.DATABASE_URL = f"sqlite:///{source.as_uri()}?uri=true&mode=rw"
    with closing(sqlite3.connect(source)) as connection:
        connection.executescript("CREATE TABLE marker (name TEXT); INSERT INTO marker VALUES ('uri');")

    assert maintenance.Maintenance("backup").backup_files(dbs=True)[0]["status"] == "success"
    assert _read_snapshot(tmp_path / "rolling" / "comicarr.db.backup") == [("uri",)]


@pytest.mark.parametrize(
    "url", ["sqlite:///:memory:", "sqlite:///file::memory:?uri=true", "sqlite:///file:shared?mode=memory&uri=true"]
)
def test_in_memory_databases_have_no_backup_file(backup_settings, url):
    backup_settings.DATABASE_URL = url
    assert maintenance.active_sqlite_path() is None


def test_unreadable_snapshot_is_not_published_or_rotated(backup_settings, tmp_path, monkeypatch):
    source = tmp_path / "active.db"
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE marker (name TEXT)")
    backup = maintenance.Maintenance("backup")
    assert backup.backup_files(dbs=True)[0]["status"] == "success"
    previous = tmp_path / "rolling" / "comicarr.db.backup"
    original = previous.read_bytes()

    real_connect = sqlite3.connect

    def corrupt_copy_on_reopen(filename, **kwargs):
        if isinstance(filename, str) and "immutable=1" in filename:
            raise sqlite3.DatabaseError("injected verification failure")
        return real_connect(filename, **kwargs)

    monkeypatch.setattr(maintenance.sqlite3, "connect", corrupt_copy_on_reopen)
    assert backup.backup_files(dbs=True)[0]["status"] == "failure"
    assert not maintenance.auto_backup_db(str(source), previous.parent)
    assert list(previous.parent.iterdir()) == [previous]
    assert previous.read_bytes() == original


def test_mylar_import_stops_before_upgrade_or_copy_if_sqlite_backup_fails(backup_settings, tmp_path, monkeypatch):
    mylar = tmp_path / "mylar"
    mylar.mkdir()
    (mylar / "config.ini").touch()
    with closing(sqlite3.connect(mylar / "mylar.db")) as conn:
        conn.executescript("CREATE TABLE comics (ComicID TEXT); INSERT INTO comics VALUES ('new');")
    with closing(sqlite3.connect(tmp_path / "active.db")) as conn:
        conn.execute("CREATE TABLE comics (ComicID TEXT)")
    # Block backup-directory creation without relying on the process' permissions.
    (tmp_path / "backups").touch()
    states = []
    monkeypatch.setattr(migration, "_set_acquisition_reconciliation", lambda state, reason: states.append(state))
    monkeypatch.setattr(schema, "upgrade_database", lambda: pytest.fail("upgrade started without a working backup"))

    assert migration.Mylar3Migration(str(mylar)).execute() is False
    assert states == ["migrating", "failed"]
    assert runtime.current().migration_error == "SQLite backup failed before import"
    assert not runtime.current().migration_in_progress
    with closing(sqlite3.connect(tmp_path / "active.db")) as conn:
        assert conn.execute("SELECT * FROM comics").fetchall() == []
