#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import json
import os
import shutil
import threading
import time
from types import SimpleNamespace

import pytest

from comicarr.app.core import db, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import manga_volumes, metadata
from comicarr.app.imports import finalization
from comicarr.app.series import moved_library
from comicarr.app.series import queries as series_queries
from comicarr.app.series import router as series_router

HUSH = "Hush 001 (2002).cbz"


@pytest.fixture
def library(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    new = tmp_path / "new"
    (new / "comics").mkdir(parents=True)
    (new / "manga").mkdir()
    config = SimpleNamespace(DESTINATION_DIR=str(new / "comics"), MANGA_DESTINATION_DIR=str(new / "manga"))
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(moved_library, "_last", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    yield SimpleNamespace(config=config, old=tmp_path / "old", new=new, tmp=tmp_path)
    if moved_library._last is not None:
        moved_library._last.worker.join(10)
    shutdown_engine()


def _series(comic_id, folder, *files, status="Active"):
    db.upsert("comics", {"ComicName": comic_id, "ComicLocation": str(folder), "Status": status}, {"ComicID": comic_id})
    for number, name in enumerate(files):
        db.upsert(
            "issues",
            {"ComicID": comic_id, "Status": "Downloaded", "Location": name},
            {"IssueID": "%s-%d" % (comic_id, number)},
        )


def _file(folder, name=HUSH):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("comic")
    return folder


def _preview(fresh=False):
    answer = moved_library.preview(fresh)
    moved_library._last.worker.join(10)
    return moved_library.preview() if answer["looking"] else answer


def _folder(comic_id):
    return series_queries.get_series_location(comic_id)["ComicLocation"]


def test_series_follow_the_library_after_a_click(library):
    _file(library.new / "comics" / "DC" / "Hush (2002)")
    _file(library.new / "manga" / "Berserk", "Berserk v01.cbz")
    _series("comic", library.old / "library" / "DC" / "Hush (2002)", HUSH)
    _series("manga", library.old / "manga" / "Berserk")
    with get_engine().begin() as conn:
        conn.execute(
            manga_volumes.insert().values(
                VolumeID="v1",
                ComicID="manga",
                VolumeNumber="1",
                Status="Downloaded",
                updated_at="",
                Location="Berserk v01.cbz",
            )
        )
    _series("wanted only", library.old / "library" / "Marvel" / "New Run (2026)")
    _series("not there", library.old / "library" / "DC" / "Lost (2003)", "Lost 001.cbz")
    _series("elsewhere", library.tmp / "other" / "Empty (2004)")

    answer = _preview()

    assert (answer["looking"], answer["count"], answer["lost"], answer["left"]) == (False, 3, 2, 1)
    assert {"old": str(library.old / "library/DC/Hush (2002)"), "new": str(library.new / "comics/DC/Hush (2002)")} in (
        answer["examples"]
    )
    assert _folder("comic") == str(library.old / "library" / "DC" / "Hush (2002)")

    assert series_router.follow_moved_folders() == {"success": True, "changed": 3}

    assert _folder("comic") == str(library.new / "comics" / "DC" / "Hush (2002)")
    assert _folder("manga") == str(library.new / "manga" / "Berserk")
    assert _folder("wanted only") == str(library.new / "comics" / "Marvel" / "New Run (2026)")
    assert _folder("not there") == str(library.old / "library" / "DC" / "Lost (2003)")
    assert _folder("elsewhere") == str(library.tmp / "other" / "Empty (2004)")
    assert not library.old.exists()
    assert _preview()["count"] == 0


def test_setting_the_folder_back_undoes_it(library):
    _file(library.new / "comics" / "Hush (2002)")
    old = _file(library.old / "Hush (2002)")
    _series("1", old, HUSH)
    # The old place still works, so this is offered and not called a loss.
    assert (_preview()["count"], _preview()["lost"]) == (1, 0)
    assert moved_library.follow() == 1

    library.config.DESTINATION_DIR = str(library.old)

    assert moved_library.follow() == 1
    assert _folder("1") == str(old)


@pytest.mark.parametrize(
    "case", ["share away", "same name only", "old has more", "two copies", "taken", "two into one", "a root", "link"]
)
def test_series_stay_when_it_is_not_certain(library, case):
    comics = library.new / "comics"
    old = library.old / "Hush (2002)"
    files = [HUSH]
    if case == "share away":
        old = comics / "Hush (2002)"
        shutil.rmtree(library.new)
    elif case == "same name only":
        _file(comics / "Hush (2002)", "Another 001.cbz")
    elif case == "old has more":
        _file(old), _file(old, "Hush 002 (2002).cbz"), _file(comics / "Hush (2002)")
        files.append("Hush 002 (2002).cbz")
    elif case == "two copies":
        _file(comics / "Hush (2002)"), _file(library.new / "manga" / "Hush (2002)")
    elif case == "taken":
        _series("other", _file(comics / "Hush (2002)"), HUSH)
    elif case == "two into one":
        _file(comics / "Hush (2002)")
        _series("other", library.tmp / "third" / "Hush (2002)", HUSH)
    elif case == "a root":
        old = library.old / "comics"
        library.config.MANGA_DIR = str(library.new)
        _file(comics)
    elif case == "link":
        _file(comics / "Hush (2002)")
        library.old.symlink_to(comics)
    _series("1", old, *files)

    assert _preview()["count"] == 0
    # Counted among those that stay, unless a rule about two series decided or it is one place.
    assert _preview()["left"] == (0 if case in ("taken", "two into one", "a root", "link") else 1)
    assert moved_library.follow() == 0
    assert _folder("1") == str(old)


def test_an_empty_folder_that_a_refresh_made_again_counts_as_gone(library):
    _file(library.new / "comics" / "Hush (2002)")
    old = _file(library.old / "Hush (2002)", "cover.jpg")
    _series("1", old, HUSH)

    assert (_preview()["count"], _preview()["lost"]) == (1, 1)


@pytest.mark.skipif(os.name == "nt", reason="these are native paths there")
@pytest.mark.parametrize("old", ["C:\\Comics\\DC\\Hush (2002)", "\\\\nas\\media\\DC\\Hush (2002)", "D:/DC/Hush (2002)"])
def test_folders_of_a_windows_install_are_found(library, old):
    _file(library.new / "comics" / "DC" / "Hush (2002)")
    _series("1", old, HUSH)

    assert moved_library.follow() == 1
    assert _folder("1") == str(library.new / "comics" / "DC" / "Hush (2002)")


def test_a_folder_that_cannot_be_read_is_left_alone(library, monkeypatch):
    _file(library.new / "comics" / "Hush (2002)")
    old = _file(library.old / "Hush (2002)", "cover.jpg")
    _series("1", old, HUSH)
    scandir = os.scandir

    def broken(folder):
        if str(folder).startswith(str(library.old)):
            raise OSError(5, "Input/output error")
        return scandir(folder)

    monkeypatch.setattr(moved_library.os, "scandir", broken)

    assert _preview()["count"] == 0


def test_a_library_that_did_not_move_costs_one_listing_and_no_question_about_files(library, monkeypatch):
    for number in range(30):
        _series(str(number), _file(library.new / "comics" / ("Series %d" % number)), HUSH)
    listed = []
    scandir = os.scandir
    monkeypatch.setattr(moved_library.os, "scandir", lambda folder: listed.append(folder) or scandir(folder))
    monkeypatch.setattr(moved_library, "_known_files", lambda folders: pytest.fail("not needed"))

    assert _preview()["count"] == 0
    _preview()
    assert listed == [str(library.new / "comics")]


def test_a_share_that_does_not_answer_delays_nobody(library, monkeypatch):
    _series("1", library.old / "Hush (2002)", HUSH)
    answered = threading.Event()
    looks = []

    def hanging(*args):
        looks.append(args)
        answered.wait(10)
        return {"changes": [], "lost": 0, "left": 0, "examples": []}

    monkeypatch.setattr(moved_library, "_find", hanging)
    monkeypatch.setattr(moved_library, "WAIT_SECONDS", 0.05)
    try:
        started = time.monotonic()
        assert moved_library.preview()["looking"] is True
        # Another folder is saved while the first look still hangs: no second one is added.
        library.config.DESTINATION_DIR = str(library.new)
        assert moved_library.preview(fresh=True)["looking"] is True
        assert series_router.follow_moved_folders().status_code == 503
        assert time.monotonic() - started < 5
        assert len(looks) == 1
    finally:
        answered.set()
    assert _preview()["looking"] is False
    assert len(looks) == 2


def test_nothing_changes_while_files_are_filed_or_the_series_refreshes(library):
    _file(library.new / "comics" / "Hush (2002)")
    _series("1", library.old / "Hush (2002)", HUSH)
    _preview()

    with finalization.finalization_paused():
        response = series_router.follow_moved_folders()
    assert (response.status_code, "being finalized" in json.loads(response.body)["detail"]) == (409, True)
    assert _folder("1") == str(library.old / "Hush (2002)")

    _series("1", library.old / "Hush (2002)", HUSH, status="Loading")
    assert moved_library.follow() == 0
    _series("1", library.old / "Hush (2002)", HUSH)
    assert moved_library.follow() == 1


def test_a_folder_saved_during_the_click_stops_it(library, monkeypatch):
    _file(library.new / "comics" / "Hush (2002)")
    _series("1", library.old / "Hush (2002)", HUSH)
    _preview()
    paused = moved_library.series_location._library_writes_paused

    def saved_meanwhile():
        library.config.DESTINATION_DIR = str(library.tmp)
        return paused()

    monkeypatch.setattr(moved_library.series_location, "_library_writes_paused", saved_meanwhile)

    assert series_router.follow_moved_folders().status_code == 409
    assert _folder("1") == str(library.old / "Hush (2002)")


def test_a_new_series_without_a_folder_does_not_follow_one_that_was_moved_by_hand(library):
    _file(library.new / "manga" / "Berserk", "Berserk v01.cbz")
    _series("moved", library.new / "comics" / "Berserk", "Berserk v01.cbz")
    _series("new", library.new / "comics" / "New Run (2026)")

    assert moved_library.follow() == 1
    assert _folder("moved") == str(library.new / "manga" / "Berserk")
    assert _folder("new") == str(library.new / "comics" / "New Run (2026)")
