#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tagging that renames an issue's file keeps the stored Location on the new file.

The tagger turns a .cbr into a .cbz and the original is deleted. The series
rescan that follows (the real one runs here) records a file name only for
files it can match to the series, so tagging has to store the new name itself.
"""

import errno
import os
from types import SimpleNamespace

import pytest

from comicarr.app.core import db, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import metadata
from comicarr.app.metadata import service as metadata_service
from comicarr.app.metadata import tagging

SERIES = "4050"
MATCHED = "Hero Story Deluxe Edition 001 (2018)"
UNMATCHED = "Hero Story 001 (2008)"


@pytest.fixture
def library(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    folder = tmp_path / "Comics" / "Hero Story (2018)"
    folder.mkdir(parents=True)
    cache = tmp_path / "cache"
    cache.mkdir()
    config = SimpleNamespace(
        ANNUALS_ON=True,
        AUTOWANT_ALL=False,
        CMTAG_START_YEAR_AS_VOLUME=False,
        DUPECONSTRAINT="filesize",
        ENABLE_TORRENTS=False,
        ENFORCE_PERMS=False,
        IGNORE_HAVETOTAL=False,
        IGNORE_SEARCH_WORDS=[],
        IGNORE_TOTAL=False,
        MULTIPLE_DEST_DIRS=None,
        READ2FILENAME=False,
        SNATCHED_HAVETOTAL=False,
    )
    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir))
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    db.upsert(
        "comics",
        {
            "ComicName": "Hero Story (Deluxe Edition)",
            "ComicYear": "2018",
            "ComicPublisher": "Example Press",
            "Type": "Print",
            "Status": "Active",
            "ComicLocation": str(folder),
        },
        {"ComicID": SERIES},
    )

    def tag(dir_name, *, filename, **kwargs):
        tagged = cache / (os.path.splitext(os.path.basename(filename))[0] + ".cbz")
        tagged.write_text("tagged")
        return str(tagged)

    monkeypatch.setattr(tagging, "run", tag)
    yield SimpleNamespace(config=config, folder=folder, cache=cache)
    shutdown_engine()


def _add(table, issue_id, location, **extra):
    db.upsert(
        table,
        {
            "ComicID": SERIES,
            "ComicName": "Hero Story (Deluxe Edition)",
            "Issue_Number": "1",
            "Int_IssueNumber": 1000,
            "IssueDate": "2018-01-01",
            "Status": "Downloaded",
            "Location": str(location),
            **extra,
        },
        {"IssueID": issue_id},
    )


def _location(table, issue_id):
    return db.raw_select_one("SELECT Location FROM %s WHERE IssueID = ?" % table, [issue_id])["Location"]


@pytest.mark.parametrize("stem", [UNMATCHED, MATCHED], ids=["name-the-rescan-cannot-match", "name-the-rescan-matches"])
def test_converted_file_is_recorded_under_its_new_name(library, stem):
    (library.folder / (stem + ".cbr")).write_text("rar")
    _add("issues", "hero-1", stem + ".cbr")

    metadata_service._do_manual_metatag("hero-1")

    assert [f.name for f in library.folder.iterdir()] == [stem + ".cbz"]
    assert _location("issues", "hero-1") == stem + ".cbz"


def test_left_behind_file_keeps_its_absolute_path(library, tmp_path):
    old_folder = tmp_path / "Old" / "Hero Story (2018)"
    old_folder.mkdir(parents=True)
    (old_folder / (UNMATCHED + ".cbr")).write_text("rar")
    _add("issues", "hero-1", old_folder / (UNMATCHED + ".cbr"))

    metadata_service._do_manual_metatag("hero-1")

    assert _location("issues", "hero-1") == str(old_folder / (UNMATCHED + ".cbz"))


def test_annual_is_updated_in_the_annuals_table(library):
    stem = "Hero Story Annual 001 (2008)"
    (library.folder / (UNMATCHED + ".cbr")).write_text("rar")
    (library.folder / (stem + ".cbr")).write_text("rar")
    _add("issues", "hero-1", UNMATCHED + ".cbr")
    _add(
        "annuals",
        "hero-annual-1",
        stem + ".cbr",
        ReleaseComicID="4051",
        ReleaseComicName="Hero Story (Deluxe Edition) Annual",
    )

    metadata_service._do_manual_metatag("hero-annual-1")

    assert _location("annuals", "hero-annual-1") == stem + ".cbz"
    assert _location("issues", "hero-1") == UNMATCHED + ".cbr"


def test_failed_copy_leaves_the_location_alone(library, monkeypatch):
    (library.folder / (UNMATCHED + ".cbr")).write_text("rar")
    _add("issues", "hero-1", UNMATCHED + ".cbr")
    monkeypatch.setattr(tagging, "run", lambda *a, **k: str(library.cache / (UNMATCHED + ".cbz")))  # never created

    metadata_service._do_manual_metatag("hero-1")

    assert (library.folder / (UNMATCHED + ".cbr")).exists()
    assert _location("issues", "hero-1") == UNMATCHED + ".cbr"


def test_copy_that_falls_back_to_the_secondary_folder_is_recorded_too(library, tmp_path, monkeypatch):
    """Location is a bare file name, which the lookup also tries in the secondary folder."""
    secondary = tmp_path / "Secondary" / library.folder.name
    secondary.mkdir(parents=True)
    library.config.MULTIPLE_DEST_DIRS = str(secondary.parent)
    (library.folder / (UNMATCHED + ".cbr")).write_text("rar")
    _add("issues", "hero-1", UNMATCHED + ".cbr")
    real_copy = metadata_service.placement.copy_with_mode

    def copy(src, dst):
        if str(dst).startswith(str(library.folder)):
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", dst)
        return real_copy(src, dst)

    monkeypatch.setattr(metadata_service.placement, "copy_with_mode", copy)

    metadata_service._do_manual_metatag("hero-1")

    assert (secondary / (UNMATCHED + ".cbz")).exists()
    assert _location("issues", "hero-1") == UNMATCHED + ".cbz"


def test_name_differing_only_in_case_is_not_rewritten(library):
    """The original is kept when only the case differs, so its Location stays valid."""
    (library.folder / (UNMATCHED + ".CBZ")).write_text("zip")
    _add("issues", "hero-1", UNMATCHED + ".CBZ")

    metadata_service._do_manual_metatag("hero-1")

    assert _location("issues", "hero-1") == UNMATCHED + ".CBZ"
    assert [f.name for f in library.folder.iterdir()] == [UNMATCHED + ".CBZ"]
    assert (library.folder / (UNMATCHED + ".CBZ")).read_text() == "tagged"


def test_conversion_preserves_an_existing_sibling_and_reports_failure(library):
    source = library.folder / (MATCHED + ".cbr")
    sibling = source.with_suffix(".cbz")
    source.write_bytes(b"rar")
    sibling.write_bytes(b"another edition")
    _add("issues", "hero-1", source.name)

    result = metadata_service.manual_metatag(None, "hero-1")

    assert result["success"] is False
    assert source.read_bytes() == b"rar"
    assert sibling.read_bytes() == b"another edition"
    assert _location("issues", "hero-1") == source.name
    assert set(library.folder.iterdir()) == {source, sibling}


def test_a_file_that_keeps_its_tags_is_left_alone_and_succeeds(library, monkeypatch):
    source = library.folder / (MATCHED + ".cbz")
    source.write_bytes(b"original")
    before = source.stat()
    _add("issues", "hero-1", source.name)
    monkeypatch.setattr(tagging, "run", lambda *a, filename, **k: filename)

    assert metadata_service.manual_metatag(None, "hero-1")["success"] is True
    after = source.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert source.read_bytes() == b"original"
    assert list(library.folder.iterdir()) == [source]
    assert _location("issues", "hero-1") == source.name


def test_failed_retag_does_not_truncate_the_original(library, monkeypatch):
    source = library.folder / (MATCHED + ".cbz")
    source.write_bytes(b"original")
    _add("issues", "hero-1", source.name)

    def interrupted_copy(src, dst):
        dst.write_bytes(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(metadata_service.placement, "copy_with_mode", interrupted_copy)
    assert metadata_service.manual_metatag(None, "hero-1")["success"] is False
    assert source.read_bytes() == b"original"
    assert list(library.folder.iterdir()) == [source]


@pytest.mark.parametrize("extension", (".cbz", ".cbr"))
def test_a_library_without_hard_links_or_modes_takes_tags_and_conversions(library, monkeypatch, extension):
    def refuse(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(metadata_service.placement.os, "link", refuse)
    monkeypatch.setattr(metadata_service.placement.os, "chmod", refuse)
    (library.folder / (MATCHED + extension)).write_bytes(b"original")
    _add("issues", "hero-1", MATCHED + extension)

    assert metadata_service.manual_metatag(None, "hero-1")["success"] is True

    assert {path.name: path.read_bytes() for path in library.folder.iterdir()} == {MATCHED + ".cbz": b"tagged"}
    assert _location("issues", "hero-1") == MATCHED + ".cbz"


def test_a_conversion_without_hard_links_keeps_an_existing_sibling(library, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(metadata_service.placement.os, "link", refuse)
    source = library.folder / (MATCHED + ".cbr")
    sibling = source.with_suffix(".cbz")
    source.write_bytes(b"rar")
    sibling.write_bytes(b"another edition")
    _add("issues", "hero-1", source.name)

    assert metadata_service.manual_metatag(None, "hero-1")["success"] is False
    assert {path: path.read_bytes() for path in library.folder.iterdir()} == {
        source: b"rar",
        sibling: b"another edition",
    }
