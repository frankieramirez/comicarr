#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The benchmark library is the same every time for the same seed."""

import datetime
import hashlib
import os
import random
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select, text

from comicarr.app.core import db, runtime
from comicarr.app.core.schema import upgrade_database
from comicarr.app.core.tables import comics, issues, snatched, storyarcs
from tests.benchmark import __main__ as cli
from tests.benchmark import run as benchmark
from tests.benchmark.library import BENCHMARK, Spec, generate, library_files, series_sizes

TODAY = datetime.date(2026, 11, 13)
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


def _digest(root):
    engine = create_engine("sqlite:///%s" % (root / "data" / "comicarr.db"))
    digest = hashlib.sha256()
    with engine.connect() as conn:
        for table in (comics, issues, storyarcs, snatched):
            for row in conn.execute(select(table).order_by(*table.c)).all():
                # Paths differ between the two folders; everything else must not.
                digest.update(repr(tuple(str(v).replace(str(root), "<root>") for v in row)).encode())
    engine.dispose()
    return digest.hexdigest()


def test_same_seed_gives_the_same_library(tmp_path):
    first = generate(tmp_path / "a", seed=7, today=TODAY)
    second = generate(tmp_path / "b", seed=7, today=TODAY)

    assert first == second
    arc_rows = first["rows"].pop("storyarcs")
    assert 50 * 6 <= arc_rows <= 50 * 24
    assert first["rows"] == {
        "comics": 400,
        "issues": 20_000,
        "snatched": 5_000,
        "activity_events": 5_000,
        "weekly": 500,
        "wanted": 2_000,
    }
    assert first["files"] == 15_000
    assert library_files(tmp_path / "a") == library_files(tmp_path / "b")
    assert len(library_files(tmp_path / "a")) == 15_000
    assert _digest(tmp_path / "a") == _digest(tmp_path / "b")


def test_series_sizes_are_a_long_tail_that_sums_exactly():
    sizes = series_sizes(random.Random(1), BENCHMARK)
    assert len(sizes) == 400
    assert sum(sizes) == 20_000
    assert max(sizes) == sizes[0] == 500
    assert min(sizes) >= 1
    small = sum(1 for s in sizes if s <= 5)
    assert 40 <= small <= 160, small


def test_run_exits_non_zero_when_a_ceiling_is_missed(monkeypatch, capsys, tmp_path):
    def fake_run(_folder, only=None):
        return {
            "operations": [
                {"label": "Library list API", "median_s": 0.02, "ceiling_s": 0.5, "met": True},
                {"label": "Full library rescan", "median_s": 400.0, "ceiling_s": 300, "met": False},
            ]
        }

    monkeypatch.setattr(cli, "run", fake_run)
    output = tmp_path / "results.json"
    assert cli.main(["run", str(tmp_path), "--output", str(output)]) == 1
    printed = capsys.readouterr()
    assert "Full library rescan  400.00 s  300.00 s  MISSED" in printed.out
    assert "Library list API     20 ms     500 ms    met" in printed.out
    assert "Missed: Full library rescan" in printed.err
    assert output.exists()

    monkeypatch.setattr(cli, "run", lambda _folder, only=None: {"operations": fake_run(None)["operations"][:1]})
    assert cli.main(["run", str(tmp_path)]) == 0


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


def test_the_0_2x_row_is_seeded_at_library_size_and_upgrades(tmp_path):
    generate(tmp_path / "lib", seed=3, spec=SMALL, today=TODAY)
    database = benchmark.seed_upgrade_row(tmp_path / "lib", tmp_path / "row.db")
    engine = create_engine("sqlite:///%s" % database)
    try:
        upgrade_database(engine)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM issues")).scalar() == 200
            assert conn.execute(text("SELECT COUNT(*) FROM comics")).scalar() == 10
            assert conn.execute(text("SELECT COUNT(*) FROM snatched")).scalar() == 40
            # The fixture's own small library is gone.
            assert conn.execute(text("SELECT COUNT(*) FROM comics WHERE ComicID = '900001'")).scalar() == 0
    finally:
        engine.dispose()
