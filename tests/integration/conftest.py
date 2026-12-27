#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Disposable databases for the migration, support bundle and upgrade suites."""

import os

import pytest
from sqlalchemy import MetaData, create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from comicarr.app.core import db
from comicarr.app.core.tables import metadata

# The dialect suites also construct legacy and deliberately invalid schemas.
TEST_TABLES = set(metadata.tables) | {"alembic_version", "comics_legacy", "readinglist", "unrelated_data"}


def _server_engine(url):
    try:
        target = make_url(url)
    except (ArgumentError, ValueError):
        raise pytest.UsageError("Invalid COMICARR_TEST_DATABASE_URL") from None

    if (
        target.drivername not in {"postgresql", "mysql+pymysql"}
        or target.host not in {"127.0.0.1", "localhost", "::1"}
        or target.database != "comicarr_test"
        or target.query
        or os.environ.get("DATABASE_URL")
    ):
        raise pytest.UsageError(
            "Unset DATABASE_URL and point COMICARR_TEST_DATABASE_URL at a local, empty "
            "PostgreSQL or MySQL database named comicarr_test, without URL options"
        )
    return create_engine(target)


def _verify_database(connection):
    if connection.dialect.name == "postgresql":
        name, schema = connection.execute(text("SELECT current_database(), current_schema()")).one()
        if schema != "public":
            raise pytest.UsageError("Expected the public schema in comicarr_test")
    else:
        name = connection.execute(text("SELECT DATABASE()")).scalar_one()
    if name != "comicarr_test":
        raise pytest.UsageError("Refusing to modify any database except comicarr_test")


def _cleanup_server(connection):
    _verify_database(connection)
    tables = MetaData()
    tables.reflect(bind=connection)
    if set(tables.tables) - TEST_TABLES:
        raise pytest.UsageError("Refusing to drop unexpected tables in comicarr_test")
    tables.drop_all(bind=connection)


@pytest.fixture
def dialect_url(tmp_path, monkeypatch):
    """Expose only a fresh SQLite file or a verified, empty server to the app."""
    url = os.environ.get("COMICARR_TEST_DATABASE_URL")
    server = None
    if url:
        server = _server_engine(url)
    else:
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        database = data_dir / "comicarr.db"
        url = f"sqlite:///{database}"
        if make_url(url).database != str(database):
            raise pytest.UsageError("Unsafe temporary SQLite path")

    try:
        if server is not None:
            with server.connect() as connection:
                _verify_database(connection)
                inspector = inspect(connection)
                if inspector.get_table_names() or inspector.get_view_names():
                    raise pytest.UsageError("Refusing to reset a nonempty comicarr_test database")

        db.shutdown_engine()
        monkeypatch.setenv("DATABASE_URL", url)
        try:
            yield url
        finally:
            db.shutdown_engine()
            # Only clean up a database verified as empty before this case.
            if server is not None:
                with server.begin() as connection:
                    _cleanup_server(connection)
    finally:
        if server is not None:
            server.dispose()
