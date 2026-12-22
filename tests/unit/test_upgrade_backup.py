#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The database is copied before a new version migrates it, and only then."""

import sqlite3

import pytest
from sqlalchemy import create_engine

from alembic import command
from comicarr.app.core import db, lifecycle, runtime, schema
from comicarr.app.system import maintenance

PREVIOUS_REVISION = "0024_physical_copies"


@pytest.fixture
def database(tmp_path, monkeypatch):
    path = tmp_path / "comicarr.db"
    engine = create_engine("sqlite:///%s" % path)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(schema, "get_engine", lambda: engine)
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
