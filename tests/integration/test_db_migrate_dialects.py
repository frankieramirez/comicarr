#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""``Comicarr.py migrate`` brings every table along, on every supported SQL dialect."""

import pytest
from sqlalchemy import Integer, Numeric, create_engine, select, text

from comicarr.app.core.schema import upgrade_database
from comicarr.app.core.tables import (
    acquisition_maintenance,
    activity_events,
    ai_chat_messages,
    metadata,
    pipeline_journal,
    weekly,
)
from comicarr.app.system.db_migrate import ALL_TABLES, NOT_COPIED, migrate, validate

pytestmark = pytest.mark.slow


def _row(table, number):
    """A row with a value in every column."""
    values = {}
    for column in table.columns:
        if isinstance(column.type, (Integer, Numeric)):
            values[column.name] = number
        else:
            values[column.name] = ("%s-%s" % (column.name, number))[: getattr(column.type, "length", None) or 64]
    return values


@pytest.fixture
def source(tmp_path):
    """A database of this version with two rows in every table."""
    url = "sqlite:///%s" % (tmp_path / "source.db")
    engine = create_engine(url)
    upgrade_database(engine)
    with engine.begin() as conn:
        for name, table in metadata.tables.items():
            if name != "acquisition_schema_versions":
                conn.execute(table.insert(), [_row(table, 1), _row(table, 2)])
        # The app stops new work while this row says so.
        conn.execute(
            acquisition_maintenance.update()
            .where(acquisition_maintenance.c.control_id == "acquisition")
            .values(active=1, epoch=7, reason="repair")
        )
    yield engine
    engine.dispose()


@pytest.fixture
def target(dialect_url):
    engine = create_engine(dialect_url)
    yield engine
    engine.dispose()


def _rows(engine, table):
    with engine.connect() as conn:
        return sorted((tuple(row) for row in conn.execute(select(table))), key=str)


def test_every_table_is_either_copied_or_named_as_left_behind():
    assert set(ALL_TABLES) | set(NOT_COPIED) == set(metadata.tables)
    assert not set(ALL_TABLES) & set(NOT_COPIED)
    assert {"pipeline_journal", "activity_events", "acquisition_runs", "ai_chat_messages"} <= set(ALL_TABLES)


def test_every_table_arrives_with_its_rows(source, target, dialect_url, capsys):
    assert migrate(source.url.render_as_string(hide_password=False), dialect_url) is True

    output = capsys.readouterr().out
    assert "Verification: PASSED" in output
    for name in ALL_TABLES:
        assert _rows(target, metadata.tables[name]) == _rows(source, metadata.tables[name]), name
    for name in NOT_COPIED:
        assert ("%s " % name in output.partition("=== Verification ===")[2]) is True, name


def test_new_rows_are_numbered_after_the_copied_ones(source, target, dialect_url):
    assert migrate(source.url.render_as_string(hide_password=False), dialect_url) is True

    for table in (activity_events, weekly):
        key = table.autoincrement_column.name
        row = {name: value for name, value in _row(table, 3).items() if name != key}
        with target.begin() as conn:
            assert conn.execute(table.insert().values(row)).inserted_primary_key[0] > 2


def test_a_text_that_must_have_a_value_is_kept(source, target, dialect_url):
    with source.begin() as conn:
        conn.execute(ai_chat_messages.update().where(ai_chat_messages.c.seq == 1).values(content="None"))
        conn.execute(ai_chat_messages.update().where(ai_chat_messages.c.seq == 1).values(results="None"))

    assert migrate(source.url.render_as_string(hide_password=False), dialect_url) is True

    with target.connect() as conn:
        row = conn.execute(select(ai_chat_messages).where(ai_chat_messages.c.seq == 1)).one()
    assert (row.content, row.results) == ("None", None)


def test_a_database_without_the_newer_tables_still_moves(source, target, dialect_url, capsys):
    with source.begin() as conn:
        for name in metadata.tables:
            if name.startswith("acquisition_") or name == "pipeline_journal":
                conn.execute(text("DROP TABLE %s" % name))
        conn.execute(text("CREATE TABLE readinglist (ComicName TEXT)"))
        conn.execute(text("INSERT INTO readinglist VALUES ('Example Tales')"))

    assert migrate(source.url.render_as_string(hide_password=False), dialect_url) is True

    assert "readinglist                NOT COPIED (not a table of this Comicarr version)" in capsys.readouterr().out
    with target.connect() as conn:
        assert conn.execute(select(acquisition_maintenance.c.active)).scalars().all() == [0]
        assert conn.execute(select(pipeline_journal)).all() == []


def test_an_empty_control_table_keeps_the_row_of_the_upgrade(source, target, dialect_url):
    with source.begin() as conn:
        conn.execute(acquisition_maintenance.delete())

    assert migrate(source.url.render_as_string(hide_password=False), dialect_url) is True

    with target.connect() as conn:
        assert conn.execute(select(acquisition_maintenance.c.control_id)).scalars().all() == ["acquisition"]


def test_the_dry_run_names_what_stays_behind(source, dialect_url, capsys):
    assert validate(source.url.render_as_string(hide_password=False), dialect_url) is True

    output = capsys.readouterr().out
    assert "pipeline_journal" in output
    assert "interactive_search_sessions  NOT COPIED (expires within minutes)" in output
