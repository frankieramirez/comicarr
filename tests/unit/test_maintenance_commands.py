#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The ``Comicarr.py maintenance`` commands that failed on every run.

``--exportjson`` opened its file in binary mode, ``--importdatabase`` was
missing from the dispatch check and read rows by name, and ``--fixslashes``
added bytes to a string.
"""

import json
import re
import sqlite3
from pathlib import Path

import pytest

from comicarr.app.core import runtime
from comicarr.app.system.maintenance import Maintenance, collapse_separators


def test_json_export_writes_every_series_id(tmp_path, monkeypatch):
    database = tmp_path / "comicarr.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE comics (ComicID TEXT)")
        conn.executemany("INSERT INTO comics VALUES (?)", [("4050-1",), ("4050-2",)])
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "db_file", str(database))
    output = tmp_path / "export.json"

    Maintenance("json-export", output=str(output)).json_export()

    assert json.loads(output.read_text(encoding="utf-8")) == [{"ComicID": "4050-1"}, {"ComicID": "4050-2"}]


def test_database_import_adds_every_series_from_the_other_database(tmp_path, monkeypatch):
    other = tmp_path / "other.db"
    with sqlite3.connect(other) as conn:
        conn.execute("CREATE TABLE comics (ComicName TEXT, ComicID TEXT)")
        conn.executemany("INSERT INTO comics VALUES (?, ?)", [("One", "1"), ("Two", "2")])
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    added = []

    def add_series(comicid, calledfrom=None):
        added.append(comicid)
        return {"status": "complete", "comicname": "Series", "year": "2020"}

    monkeypatch.setattr("comicarr.app.system.maintenance.add_series", add_series)

    Maintenance("database-import", file=str(other)).database_import()

    assert added == ["1", "2"]


def test_every_maintenance_action_reaches_the_dispatch():
    source = (Path(__file__).parents[2] / "Comicarr.py").read_text(encoding="utf-8")
    dispatch = source[source.index("runtime.current().maintenance_update\n") :]
    guard, actions = dispatch.split("# Start up a temporary maintenance server", 1)
    handled = set(re.findall(r"(?:el)?if (args_\w+)(?: is True)?:", actions.split("restart automatically")[0]))

    assert "args_importdatabase" in handled
    assert handled <= set(re.findall(r"args_\w+", guard))


def test_fix_slashes_corrects_only_doubled_separators(tmp_path, monkeypatch):
    database = tmp_path / "comicarr.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE comics (ComicID TEXT, ComicLocation TEXT)")
        conn.executemany("INSERT INTO comics VALUES (?, ?)", [("1", "/comics//One"), ("2", "/comics/Two")])
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "db_file", str(database))

    Maintenance("fixslashes").fix_slashes()

    with sqlite3.connect(database) as conn:
        rows = conn.execute("SELECT ComicID, ComicLocation FROM comics ORDER BY ComicID").fetchall()
    assert rows == [("1", "/comics/One"), ("2", "/comics/Two")]


@pytest.mark.parametrize(
    ("path", "sep", "expected"),
    [
        ("//comics///One//Two", "/", "/comics/One/Two"),
        ("C:\\comics\\\\One", "\\", "C:\\comics\\One"),
        ("\\\\server\\share\\\\One", "\\", "\\\\server\\share\\One"),
    ],
)
def test_collapse_separators(path, sep, expected):
    assert collapse_separators(path, sep) == expected
