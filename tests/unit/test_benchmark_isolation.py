#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Benchmark writes must stay inside the generated library and scratch copies."""

import os
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text

from comicarr.app.core import db, runtime
from tests.benchmark import run as benchmark
from tests.benchmark.library import Spec, generate

SMALL = Spec(
    comic_series=8,
    manga_series=2,
    issues=200,
    files=120,
    wanted=30,
    story_arcs=2,
    history=40,
    largest_series=50,
    pull_list=10,
    pull_followed=4,
)


@pytest.mark.parametrize("fail", [False, True])
def test_generate_and_run_ignore_the_application_database(tmp_path, monkeypatch, fail):
    application = tmp_path / "application.db"
    url = f"sqlite:///{application}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(DATABASE_URL=url))
    cached = create_engine(url)
    monkeypatch.setattr(db, "_engine", cached)

    library = tmp_path / "library"
    generate(library, seed=3, spec=SMALL)
    original = library / "data" / "comicarr.db"
    assert original.is_file()
    with closing(sqlite3.connect(original)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM issues").fetchone() == (200,)
    before = original.read_bytes()

    def initialize(config_file):
        scratch = Path(config_file).parent / "comicarr.db"
        assert scratch != original
        assert db.get_engine().url.database == str(scratch)
        with db.get_engine().begin() as connection:
            connection.execute(text("CREATE TABLE measured (id INTEGER)"))

    def rescan():
        with db.get_engine().begin() as connection:
            connection.execute(text("INSERT INTO measured VALUES (1)"))
        if fail:
            raise RuntimeError("measurement failed")

    monkeypatch.setattr(benchmark.lifecycle, "initialize", initialize)
    monkeypatch.setattr(benchmark, "rescan_all", rescan)
    monkeypatch.setattr(benchmark, "api_client", nullcontext)
    with pytest.raises(RuntimeError, match="measurement failed") if fail else nullcontext():
        benchmark.run(library, only=["rescan"])

    assert os.environ["DATABASE_URL"] == url
    assert db.get_engine() is cached
    cached.dispose()
    assert not application.exists()
    assert original.read_bytes() == before


def test_startup_pins_the_child_to_its_own_copy(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "comicarr.db").write_bytes(b"scratch")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///application.db")

    def start(command, *, env, **kwargs):
        child = Path(command[command.index("--datadir") + 1])
        assert child != data
        assert (child / "comicarr.db").read_bytes() == b"scratch"
        assert env["DATABASE_URL"] == f"sqlite:///{child / 'comicarr.db'}"
        return MagicMock(**{"poll.return_value": None})

    monkeypatch.setattr(benchmark.subprocess, "Popen", start)
    monkeypatch.setattr(benchmark, "_free_port", lambda: 8090)
    monkeypatch.setattr(benchmark.urllib.request, "urlopen", lambda *a, **kw: nullcontext(SimpleNamespace(status=200)))
    benchmark.start_once(data)
    assert os.environ["DATABASE_URL"] == "sqlite:///application.db"
