#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A manga scan does not look up a folder that a series in the library already uses."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, select

from comicarr.app.core import runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.manga import mangasync


@pytest.fixture
def library(monkeypatch, tmp_path):
    """An empty library; a provider search only counts and finds nothing."""
    engine = create_engine("sqlite:///%s" % (tmp_path / "library.db"))
    metadata.create_all(engine)
    root = tmp_path / "manga"
    root.mkdir()
    monkeypatch.setattr("comicarr.app.core.db.get_engine", lambda: engine)
    monkeypatch.setattr(
        runtime.current(), "config", SimpleNamespace(MANGA_DIR=str(root), MAL_ENABLED=False), raising=False
    )
    search = MagicMock(return_value={"results": []})
    monkeypatch.setattr("comicarr.app.manga.mangadex.search_manga", search)
    return SimpleNamespace(engine=engine, root=root, search=search)


def _series(library, comic_id, name, year, location, **columns):
    """Add a series with one Wanted chapter."""
    row = {"ComicID": comic_id, "ComicName": name, "ComicYear": year, "ContentType": "manga", "Status": "Active"}
    with library.engine.begin() as conn:
        conn.execute(comics.insert(), {**row, "ComicLocation": location and str(location), **columns})
        conn.execute(
            issues.insert(),
            {"IssueID": "%s-1" % comic_id, "ComicID": comic_id, "ChapterNumber": "1", "Status": "Wanted"},
        )


def _folder(library, name, file="Chapter 1.cbz"):
    folder = library.root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / file).write_bytes(b"x")
    return folder


def _rows(library):
    with library.engine.connect() as conn:
        return [
            [tuple(row) for row in conn.execute(select(table).order_by(*table.primary_key.columns))]
            for table in metadata.sorted_tables
        ]


def _looked_up(library):
    """Scan, prove that nothing was written, and return the folders that were searched for."""
    before = _rows(library)
    result = mangasync.mangaScan()
    assert _rows(library) == before
    assert result["status"] == "completed"
    assert result["errors"] == []
    searched = sorted(call.args[0] for call in library.search.call_args_list)
    # What was not searched for is not listed for review either.
    assert sorted(entry["series_name"] for entry in result["scan_results"]) == searched
    return searched


def test_stored_folders_are_not_looked_up_again(library):
    for index in range(20):
        _series(library, "md-%d" % index, "Title %d" % index, "2020", _folder(library, "Title %d (2020)" % index))
    _folder(library, "New Title (2021)")

    assert _looked_up(library) == ["New Title (2021)"]


def test_the_folder_decides_and_not_the_name(library):
    renamed = _folder(library, "Kokaku Kidotai (1991)")
    _series(library, "md-gits", "Ghost in the Shell", "1991", "%s/" % renamed)
    _series(library, "md-new", "Monster", "2020", _folder(library, "Monster (2020)"))
    _folder(library, "Monster (1994)")

    assert _looked_up(library) == ["Monster (1994)"]


@pytest.mark.parametrize(
    "stored, scanned",
    [
        ("Title (2020)", "Title (2005)"),
        ("Title (2020)", "Title (2020) [Deluxe]"),
        ("Title (2020)", "title (2020)"),
        ("Title (2020)", "Title (2020)/../Title 2 (2020)"),
        ("Moved/Title (2020)", "Title (2020)"),
        ("Shueisha/Title (2020)", "Shueisha/Title (2020)"),
        ("", "Title (2020)"),
        (None, "Title (2020)"),
    ],
)
def test_any_other_folder_is_looked_up_as_before(library, stored, scanned):
    folder = _folder(library, scanned).resolve().relative_to(library.root.resolve())
    _series(library, "md-title", "Title", "2020", None if stored is None else library.root / stored)

    assert _looked_up(library) == [folder.parts[0]]


@pytest.mark.parametrize("columns", [{"ContentType": "comic"}, {"Status": "Loading"}, {"Status": None}])
def test_comics_and_unfinished_adds_are_looked_up_as_before(library, columns):
    _series(library, "4050", "Title", "2020", _folder(library, "Title (2020)"), **columns)

    assert _looked_up(library) == ["Title (2020)"]


def test_database_that_ignores_capitals_does_not_mix_up_two_folders(library):
    """MySQL compares text without case by default."""
    _folder(library, "TITLE (2020)")
    _series(library, "md-title", "Title", "2020", library.root / "Title (2020)")
    loosened = []

    def ignore_case(_conn, _cursor, statement, parameters, *_rest):
        if '"ComicLocation" IN' in statement:
            loosened.append(statement)
            statement = statement.replace('"ComicLocation" IN', '"ComicLocation" COLLATE NOCASE IN')
        return statement, parameters

    event.listen(library.engine, "before_cursor_execute", ignore_case, retval=True)

    assert _looked_up(library) == ["TITLE (2020)"]
    assert loosened


def test_loose_file_named_like_a_stored_folder_is_looked_up_as_before(library):
    _series(library, "md-1", "Another Name", "2020", _folder(library, "Title"))
    (library.root / "Title c001.cbz").write_bytes(b"x")

    assert _looked_up(library) == ["Title"]


def test_folder_named_exactly_like_its_series_still_updates_its_chapters(library):
    _series(library, "md-title", "Title", "2020", _folder(library, "Title"))

    result = mangasync.mangaScan()

    assert (result["existing_updated"], result["chapters_marked_downloaded"]) == (1, 1)
    library.search.assert_not_called()


def test_a_scan_reads_the_file_names_of_a_folder_once(library, monkeypatch):
    """Each file was read with the names of all its siblings, so a long series took quadratic time."""
    from comicarr.app.manga import parse

    _series(library, "md-title", "Title", "2020", _folder(library, "Title"))
    for number in range(2, 21):
        _folder(library, "Title", file="Chapter %d.cbz" % number)
    siblings = MagicMock(wraps=parse.collect_folder_bare_numbers)
    monkeypatch.setattr(parse, "collect_folder_bare_numbers", siblings)

    result = mangasync.mangaScan()

    assert (result["existing_updated"], result["chapters_marked_downloaded"]) == (1, 1)
    assert siblings.call_count == 1


def test_a_folder_format_with_an_author_folder_is_read_back(library, monkeypatch):
    """ "$Publisher/$Series ($Year)": each folder below an author is a series, and not the author."""
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", "$Publisher/$Series ($Year)", raising=False)
    _series(library, "md-1", "Moon Garden", "2019", _folder(library, "Aki Mori/Moon Garden (2019)"))
    _series(library, "md-2", "Undated", "0000", _folder(library, "Aki Mori/Undated"))
    _series(library, "md-3", "Flat", "2019", _folder(library, "Flat (2019)"))
    _folder(library, "Flat (2019)/Tales of the Sea (2020)")
    _folder(library, "Aki Mori/Sun Garden 21 (2021)")
    # A library that was sorted by title before stays as it is.
    for folder in ("Volume 1 (2020)", "Title v02 (2020)", "Title 2 (2020)", "Extras (2020)", "Digital", "V3"):
        _folder(library, "Title/%s" % folder)

    assert _looked_up(library) == ["Sun Garden 21 (2021)", "Title"]


def test_a_series_below_its_author_is_imported_from_its_own_folder(library, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "FOLDER_FORMAT", "$Publisher/$Series ($Year)", raising=False)
    folder = _folder(library, "Aki Mori/Moon Garden (2019)")
    library.search.return_value = {"results": [{"comicid": "md-1", "name": "Moon Garden", "comicyear": "2019"}]}

    assert [entry["folder"] for entry in mangasync.mangaScan()["scan_results"]] == [str(folder)]
