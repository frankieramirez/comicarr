#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The count of series folders shown before work resumes after a Mylar3 import."""

import threading

import pytest

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, metadata
from comicarr.app.system import series_folders


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    yield
    db.shutdown_engine()


def _series(*rows):
    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert(),
            [
                {"ComicID": str(n), "ComicSortName": "%03d" % n, "Have": have, "ComicLocation": location}
                for n, (have, location) in enumerate(rows)
            ],
        )


def test_counts_only_series_that_have_comics(tmp_path):
    (tmp_path / "Saga").mkdir()
    _series(
        (12, str(tmp_path / "Saga")),
        (3, "/old/path/Bone"),
        (0, "/old/path/Never downloaded"),
        (None, "/old/path/Unknown"),
        (2, None),
        (2, "None"),
    )

    assert series_folders.look() == {"total": 2, "checked": 2, "missing": 1, "example": "/old/path/Bone"}


def test_an_empty_library_has_nothing_to_look_for():
    assert series_folders.look() == {"total": 0, "checked": 0, "missing": 0, "example": None}


def test_a_share_that_does_not_answer_holds_neither_the_page_nor_a_second_thread(monkeypatch):
    _series((1, "/share/a"), (1, "/share/b"))
    answer = threading.Event()
    asked = []
    monkeypatch.setattr(series_folders.os.path, "isdir", lambda path: bool(asked.append(path)) or answer.wait(20))
    try:
        assert series_folders.look(wait=0.05)["checked"] == 0
        assert series_folders.look(wait=0.05) == {"total": 2, "checked": 0, "missing": 0, "example": None}
        assert asked == ["/share/a"]
    finally:
        answer.set()

    # The next visit counts again once the share is back.
    assert series_folders.look(wait=10)["checked"] == 2
