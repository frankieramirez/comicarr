#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An import replaces only the recorded file of its own issue, and only with the same edition.

Everything else that is in the library or in the duplicate folder is kept
(#1972, #1973, #1975, #1976).
"""

import datetime
import io
import os
import threading
import time
import zipfile

import pytest
from sqlalchemy import select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata
from comicarr.app.downloads import postprocess_match, postprocessing
from comicarr.app.series.rescan import rescan_series
from tests.fakes import pipeline

NAME = "Absolute Batman 1 (2024).cbz"


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    state = runtime.current()
    monkeypatch.setattr(state, "data_dir", str(tmp_path))
    monkeypatch.setattr(
        state,
        "config",
        pipeline.default_config(
            CHECK_FOLDER=str(tmp_path / "downloads"),
            FILE_OPTS="move",
            RENAME_FILES=True,
            FILE_FORMAT="$Series $Issue ($Year)",
            DUPECONSTRAINT="filesize",
            ENABLE_META=False,
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
        ),
        raising=False,
    )
    monkeypatch.setattr(state, "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(state, "use_nzbget", False, raising=False)
    monkeypatch.setattr(state, "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(state, "api_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(postprocess_match, "wait_until_settled", lambda _path: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    folder = tmp_path / "library" / "Absolute Batman (2024)"
    folder.mkdir(parents=True)
    just_refreshed = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**{**pipeline.comic_series_row(folder), "LastUpdated": just_refreshed}))
        conn.execute(issues.insert().values(**pipeline.comic_issue_row()))
    yield folder
    db.shutdown_engine()


def _comic(path, size, page=b"a"):
    """A comic of ``size`` bytes of pages, that nothing writes to any more."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("001.jpg", b"\xff\xd8" + page * size)
    path.write_bytes(data.getvalue())
    os.utime(path, (time.time() - 60,) * 2)
    return path.read_bytes()


def _arrives(tmp_path, name, size, page=b"n"):
    return _comic(tmp_path / "downloads" / name, size, page)


def _scan(tmp_path):
    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(tmp_path / "downloads"), "source": "monitor"})


def _files(folder):
    return {path.name: path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def _issue():
    return db.select_one(select(issues))


def _set(**values):
    with db.get_engine().begin() as conn:
        conn.execute(update(issues).values(**values))


def _downloaded(folder, size, name=NAME, **values):
    data = _comic(folder / name, size, b"o")
    _set(Status="Downloaded", Location=name, ComicSize=str(len(data)), **values)
    return data


# The duplicate folder (#1972)


@pytest.mark.parametrize("dated", [False, True])
def test_the_duplicate_folder_keeps_every_file_it_gets(tmp_path, library, dated):
    config = runtime.current().config
    config.DDUMP, config.DUPLICATE_DUMP, config.DUPLICATE_DATED_FOLDERS = True, str(tmp_path / "duplicates"), dated
    held = [_downloaded(library, 100)]
    for size in (200, 300, 400):
        held.append(_arrives(tmp_path, "Absolute Batman 001 (2024) (Digital).cbz", size))
        _scan(tmp_path)

    assert _files(library) == {NAME: held.pop()}
    kept = _files(tmp_path / "duplicates")
    assert sorted(kept) == [
        "Absolute Batman 1 (2024) (2).cbz",
        "Absolute Batman 1 (2024) (3).cbz",
        NAME,
    ]
    assert sorted(kept.values()) == sorted(held)


# Files that nobody scanned yet (#1973)


@pytest.mark.parametrize("how", ["move", "copy", "hardlink"])
@pytest.mark.parametrize("size", [50, 500])
def test_a_file_that_was_not_scanned_yet_is_kept(tmp_path, library, how, size):
    runtime.current().config.FILE_OPTS = how
    mine = _comic(library / NAME, 100)
    new = _arrives(tmp_path, "Absolute Batman 001 (2024) (Digital).cbz", size)

    _scan(tmp_path)

    other = "Absolute Batman 1 (2024) (another file).cbz"
    assert _files(library) == {NAME: mine, other: new}
    assert (_issue()["Status"], _issue()["Location"]) == ("Downloaded", other)

    rescan_series(pipeline.COMIC_ID)
    assert _issue()["Status"] == "Downloaded"


def test_a_better_copy_replaces_the_one_that_got_another_name(tmp_path, library):
    mine = _comic(library / NAME, 100)
    _arrives(tmp_path, "Absolute Batman 001 (2024) (Digital).cbz", 200)
    _scan(tmp_path)
    better = _arrives(tmp_path, "Absolute Batman 001 (2024) (Digital).cbz", 300)
    _scan(tmp_path)

    assert _files(library) == {NAME: mine, "Absolute Batman 1 (2024) (another file).cbz": better}


def test_the_same_comic_is_not_kept_twice(tmp_path, library):
    _comic(library / NAME, 100)
    new = _comic(tmp_path / "downloads" / "Absolute Batman 001 (2024) (Digital).cbz", 100)

    _scan(tmp_path)

    assert _files(library) == {NAME: new}
    assert (_issue()["Status"], _issue()["Location"]) == ("Downloaded", NAME)


def test_the_file_of_an_issue_that_is_wanted_again_is_replaced(tmp_path, library):
    _downloaded(library, 100)
    _set(Status="Wanted")
    new = _arrives(tmp_path, "Absolute Batman 001 (2024) (Digital).cbz", 50)

    _scan(tmp_path)

    assert _files(library) == {NAME: new}


# Another edition (#1975)


@pytest.mark.parametrize(
    "name",
    [
        "Absolute Batman 001 (2024) (German)",
        "Absolute Batman 001 (2024) (Covers Only)",
        "Absolute Batman 001 (1998-2001)",
        "Absolute Batman 001 (1998)",
        "Absolute Batman 001 (2024) Facsimile Edition",
    ],
)
def test_a_bigger_file_of_another_edition_does_not_replace_the_comic(tmp_path, library, name):
    old = _downloaded(library, 100)
    new = _arrives(tmp_path, name + ".cbz", 500)

    _scan(tmp_path)

    assert _files(library) == {NAME: old}
    assert _files(tmp_path / "downloads") == {name + ".cbz": new}


@pytest.mark.parametrize(
    "name",
    [
        "Absolute Batman 001 (2024) (Digital) (Example-Empire)",
        "Absolute Batman 001 (2024-2025)",
        "Absolute Batman 001",
        "Absolute Batman 001 (2024) (4 covers)",
    ],
)
def test_a_bigger_file_of_the_same_edition_still_replaces_the_comic(tmp_path, library, name):
    _downloaded(library, 100)
    new = _arrives(tmp_path, name + ".cbz", 500)

    _scan(tmp_path)

    assert _files(library) == {NAME: new}


@pytest.mark.parametrize("known", ["setting", "name"])
def test_a_library_in_another_language_still_gets_better_copies(tmp_path, library, known):
    held = NAME
    if known == "setting":
        runtime.current().config.MANGADEX_LANGUAGES = "de,en"
    else:
        runtime.current().config.RENAME_FILES = False
        held = "Absolute Batman 001 (2024) (German).cbz"
    _downloaded(library, 100, held)
    new = _arrives(tmp_path, "Absolute Batman 001 (2024) (German).cbz", 500)

    _scan(tmp_path)

    assert _files(library) == {held: new}


# A library file that is gone (#1976)


@pytest.mark.parametrize("dump", [False, True])
@pytest.mark.parametrize("status", ["Downloaded", "Archived"])
@pytest.mark.parametrize("size", [50, 100, 500])
def test_a_file_that_is_gone_makes_no_duplicate(tmp_path, library, status, size, dump):
    runtime.current().config.DDUMP = dump
    runtime.current().config.DUPLICATE_DUMP = str(tmp_path / "duplicates")
    _downloaded(library, 100)
    (library / NAME).unlink()
    _set(Status=status)
    new = _arrives(tmp_path, "Absolute Batman 001 (2024).cbz", size)

    _scan(tmp_path)

    assert _files(library) == {NAME: new}
    assert _issue()["Status"] == "Downloaded"
    assert _files(tmp_path / "duplicates") == {}


@pytest.mark.parametrize("how", ["copy", "hardlink"])
def test_a_download_that_stays_does_not_bring_back_a_comic_that_was_deleted(tmp_path, library, how):
    runtime.current().config.FILE_OPTS = how
    _arrives(tmp_path, "Absolute Batman 001 (2024).cbz", 100)
    _scan(tmp_path)
    (library / NAME).unlink()

    _scan(tmp_path)
    assert _files(library) == {}

    rescan_series(pipeline.COMIC_ID)
    _scan(tmp_path)
    assert _files(library) == {}


def test_a_pack_does_not_bring_back_a_comic_that_was_archived(tmp_path, library):
    from comicarr.app.downloads.service import duplicate_filecheck

    _downloaded(library, 100)
    (library / NAME).unlink()
    _arrives(tmp_path, "Absolute Batman 001 (2024).cbz", 100)
    path = str(tmp_path / "downloads" / "Absolute Batman 001 (2024).cbz")

    def answer(**more):
        return duplicate_filecheck(path, ComicID=pipeline.COMIC_ID, IssueID=pipeline.ISSUE_ID, **more)["action"]

    assert answer(came_along=True) == "write"
    _set(Status="Archived")
    assert (answer(), answer(came_along=True)) == ("write", "dupe_file")


def test_a_library_that_is_not_mounted_is_not_written_to(tmp_path, library):
    _downloaded(library, 100)
    (library / NAME).unlink()
    library.rmdir()
    new = _arrives(tmp_path, "Absolute Batman 001 (2024).cbz", 100)

    _scan(tmp_path)

    assert _files(tmp_path / "library") == {}
    assert _files(tmp_path / "downloads") == {"Absolute Batman 001 (2024).cbz": new}


# Annuals, which had the word twice in their name


def _annual(tmp_path, *, file_format="$Series $Annual $Issue ($Year)", series="Absolute Batman Annual", **values):
    """The annual of the series, and a download of it that is imported."""
    config = runtime.current().config
    config.ANNUALS_ON, config.FILE_FORMAT = True, file_format
    row = {**pipeline.comic_issue_row(), "IssueID": "annual", "ReleaseComicName": series, "Deleted": 0, **values}
    with db.get_engine().begin() as conn:
        conn.execute(annuals.insert().values(**row))
    new = _arrives(tmp_path, "Absolute Batman Annual 001 (2024) (Digital).cbz", 500)
    folder = str(tmp_path / "downloads")
    postprocessing.run(
        {"nzb_name": "Absolute Batman Annual 001", "nzb_folder": folder, "issueid": "annual", "apicall": True}
    )
    return new


@pytest.mark.parametrize(
    "file_format, series, name",
    [
        ("$Series $Annual $Issue ($Year)", "Absolute Batman Annual", "Absolute Batman Annual 1 (2024).cbz"),
        ("$series ($Year) $Annual $Issue", "Absolute Batman Annual", "absolute batman annual (2024) 1.cbz"),
        ("$Series $Issue ($Year)", "Absolute Batman Annual", "Absolute Batman Annual 1 (2024).cbz"),
        # What was right stays: another name, and a format without the series.
        ("$Series $Annual $Issue", "Absolute Batman Special", "Absolute Batman Special Annual 1.cbz"),
        ("$Annual $Issue ($Year)", "Absolute Batman Annual", "Annual 1 (2024).cbz"),
        ("$Issue ($Year)", "Absolute Batman Annual", "Annual 1 (2024).cbz"),
    ],
)
def test_an_annual_is_called_annual_once(tmp_path, library, file_format, series, name):
    new = _annual(tmp_path, file_format=file_format, series=series)

    assert _files(library) == {name: new}
    assert db.select_one(select(annuals))["Location"] == name


def test_an_annual_with_the_old_name_is_replaced_under_that_name(tmp_path, library):
    old = "Absolute Batman Annual Annual 1 (2024).cbz"
    size = str(len(_comic(library / old, 100)))

    new = _annual(tmp_path, Status="Downloaded", Location=old, ComicSize=size)

    assert _files(library) == {old: new}


def test_an_annual_with_the_old_name_is_still_found(tmp_path, library):
    old = "Absolute Batman Annual Annual 1 (2024).cbz"
    _comic(library / old, 100)
    runtime.current().config.ANNUALS_ON = True
    row = {
        **pipeline.comic_issue_row(),
        "IssueID": "annual",
        "ReleaseComicName": "Absolute Batman Annual",
        "ReleaseComicID": "7",
    }
    with db.get_engine().begin() as conn:
        conn.execute(annuals.insert().values(**row, Deleted=0))

    rescan_series(pipeline.COMIC_ID)

    held = db.select_one(select(annuals))
    assert (held["Status"], held["Location"], _issue()["Status"]) == ("Downloaded", old, "Wanted")
