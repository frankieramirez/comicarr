#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Exercise database selection without connecting to a server."""

import sqlite3
import sys
from contextlib import closing

import pytest
from sqlalchemy import create_engine, event, inspect, text

from comicarr.app.core import db
from comicarr.app.core.schema import upgrade_database
from tests.integration import conftest
from tests.integration.test_upgrade_matrix import build


def _marked_database(path):
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript("CREATE TABLE marker (id INTEGER); INSERT INTO marker VALUES (7);")
    return f"sqlite:///{path}"


def test_dialect_fixture_ignores_application_url(request, monkeypatch, tmp_path):
    application = tmp_path / "application.db"
    monkeypatch.setenv("DATABASE_URL", _marked_database(application))
    monkeypatch.delenv("COMICARR_TEST_DATABASE_URL", raising=False)
    before = application.read_bytes()

    url = request.getfixturevalue("dialect_url")
    assert url == f"sqlite:///{tmp_path / 'data' / 'comicarr.db'}"
    assert str(db.get_engine().url) == url
    upgrade_database(db.get_engine())
    assert application.read_bytes() == before


@pytest.mark.parametrize(
    "url",
    [
        "invalid",
        "sqlite:////tmp/application.db",
        "postgresql://localhost/comicarr",
        "mysql+pymysql://database.example/comicarr_test",
        "postgresql://localhost/comicarr_test?dbname=production",
        "mysql+pymysql://localhost/comicarr_test?database=production",
    ],
)
def test_dialect_fixture_rejects_unsafe_targets_before_connecting(request, monkeypatch, url):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("COMICARR_TEST_DATABASE_URL", url)
    monkeypatch.setattr(conftest, "create_engine", lambda _: pytest.fail("attempted a connection"))
    with pytest.raises(pytest.UsageError, match="COMICARR_TEST_DATABASE_URL"):
        request.getfixturevalue("dialect_url")


@pytest.mark.parametrize(("actual", "error"), [("production", "except comicarr_test"), ("comicarr_test", "nonempty")])
def test_dialect_fixture_checks_actual_database_before_cleanup(request, monkeypatch, tmp_path, actual, error):
    # Simulate the server's DATABASE() response on a local SQLite file.
    path = tmp_path / "server.db"
    engine = create_engine(_marked_database(path))
    before = path.read_bytes()
    event.listen(engine, "connect", lambda conn, _: conn.create_function("DATABASE", 0, lambda: actual))
    monkeypatch.setattr(conftest, "create_engine", lambda _: engine)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("COMICARR_TEST_DATABASE_URL", "mysql+pymysql://127.0.0.1/comicarr_test")
    with pytest.raises(pytest.UsageError, match=error):
        request.getfixturevalue("dialect_url")
    assert path.read_bytes() == before


def test_server_cleanup_refuses_tables_outside_the_suite():
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda conn, _: conn.create_function("DATABASE", 0, lambda: "comicarr_test"))
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num TEXT)"))
            connection.execute(text("CREATE TABLE marker (id INTEGER)"))
            with pytest.raises(pytest.UsageError, match="unexpected tables"):
                conftest._cleanup_server(connection)
            assert set(inspect(connection).get_table_names()) == {"alembic_version", "marker"}
            connection.execute(text("DROP TABLE marker"))
            conftest._cleanup_server(connection)
            assert not inspect(connection).get_table_names()
    finally:
        engine.dispose()


def test_fixture_rebuild_isolates_release_home_and_database(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///application.db")
    monkeypatch.setenv("COMICARR_TEST_DATABASE_URL", "sqlite:///another.db")
    monkeypatch.setattr(build, "_extract_mylar_tag", lambda *_: None)
    monkeypatch.setattr(
        build,
        "MYLAR_SCRIPT",
        r"""
import os
import sys
from pathlib import Path
assert "DATABASE_URL" not in os.environ and "COMICARR_TEST_DATABASE_URL" not in os.environ
path = Path(sys.argv[2]) / "config.ini"
path.write_text(f"[General]\nct_settingspath = {Path.home() / '.ComicTagger'}\nother = /keep/.ComicTagger\n")
print("ok")
""",
    )
    _, config = build.build_row("Mylar3 mid", mylar_python=sys.executable)
    assert config == "[General]\nct_settingspath = /root/.ComicTagger\nother = /keep/.ComicTagger\n"
