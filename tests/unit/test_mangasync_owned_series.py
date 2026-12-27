#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A manga scan recognizes the series the library already holds, on real folders and rows."""

import unicodedata
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, select

from comicarr.app.core import runtime
from comicarr.app.core.tables import comics, issues, manga_volumes, metadata
from comicarr.app.manga import mangasync
from comicarr.app.series.rescan import rescan_series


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


def _series(library, comic_id, name, year, location, chapters=(), **columns):
    with library.engine.begin() as conn:
        conn.execute(
            comics.insert(),
            {
                "ComicID": comic_id,
                "ComicName": name,
                "ComicSortName": name,
                "ComicYear": year,
                "ComicLocation": None if location is None else str(location),
                "ContentType": "manga",
                "Status": "Active",
                **columns,
            },
        )
        for number, status, stored in chapters:
            conn.execute(
                issues.insert(),
                {
                    "IssueID": "%s-%s" % (comic_id, number),
                    "ComicID": comic_id,
                    "Issue_Number": str(number),
                    "ChapterNumber": str(number),
                    "Status": status,
                    "Location": stored,
                },
            )


def _files(folder, *names):
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"x")
    return folder


def _statuses(library, comic_id):
    with library.engine.connect() as conn:
        return dict(
            conn.execute(select(issues.c.ChapterNumber, issues.c.Status).where(issues.c.ComicID == comic_id)).fetchall()
        )


def _rows(library):
    with library.engine.connect() as conn:
        return {
            table.name: [
                {key: value for key, value in row.items() if key != "updated_at"}
                for row in conn.execute(select(table).order_by(*table.primary_key.columns)).mappings()
            ]
            for table in (comics, issues, manga_volumes)
        }


def test_default_folder_names_are_recognized_without_a_provider_search(library):
    for index in range(20):
        folder = _files(library.root / ("Title %d (2020)" % index), "Title %d c001.cbz" % index)
        _series(library, "md-%d" % index, "Title %d" % index, "2020", folder, [(1, "Wanted", None)])
    reads = []
    event.listen(
        library.engine,
        "before_cursor_execute",
        lambda _conn, _cursor, statement, *_rest: reads.append(statement) if "ComicSortName" in statement else None,
    )

    result = mangasync.mangaScan()

    assert result["existing_updated"] == 20
    assert result["chapters_marked_downloaded"] == 20
    assert result["scan_results"] == result["errors"] == []
    library.search.assert_not_called()
    # The whole library is read once, not once per folder.
    assert sum("WHERE" in statement and '"ComicID" = ' not in statement for statement in reads) == 1


def test_scan_writes_what_a_series_rescan_writes(library):
    folder = _files(
        library.root / "Area 51 (2020)",
        "Area 51 c001.cbz",
        "Area 51 c002.cbz",
        "Area 51 c003.cbz",
        "Area 51 c004.cbz",
        "Area 51 c005.cbz",
        "Area 51 v02.cbz",
        "Area 51 v02 (Digital).cbz",
    )
    chapters = [
        (1, "Wanted", None),
        (2, "Skipped", None),
        (3, "Downloaded", "Area 51 c003.cbz"),
        (4, "Archived", None),
        (5, "Downloaded", "Area 51 c005 renamed.cbz"),
        (6, "Wanted", None),
        (7, "Skipped", None),
        (8, "Ignored", None),
        (9, "Archived", None),
        (10, "Downloaded", "Area 51 c010.cbz"),
        (11, "Snatched", None),
        (12, "Downloaded", "Area 51 v02 (Digital).cbz"),
    ]
    _series(library, "md-area", "Area 51", "2020", folder, chapters, Status="Paused")
    before = _rows(library)

    mangasync.mangaScan()
    scanned = _rows(library)

    states = _statuses(library, "md-area")
    # Only a chapter whose file is in the folder becomes Downloaded.
    assert [states[str(number)] for number in range(1, 6)] == ["Downloaded"] * 5
    # Without a file, every state stays, including Downloaded.
    assert [states[str(number)] for number in range(6, 12)] == [
        "Wanted",
        "Skipped",
        "Ignored",
        "Archived",
        "Downloaded",
        "Snatched",
    ]
    # An older rescan stored the volume file on chapter 12: the volume holds it now.
    assert states["12"] == "Skipped"
    assert [(row["VolumeNumber"], row["Status"]) for row in scanned["manga_volumes"]] == [("2", "Downloaded")]
    assert scanned["comics"][0]["Status"] == "Paused"
    changed = {key for key, value in scanned["comics"][0].items() if value != before["comics"][0][key]}
    assert changed == {"Have"}

    # The same library, put back and rescanned from the series page instead.
    with library.engine.begin() as conn:
        for table in (manga_volumes, issues, comics):
            conn.execute(table.delete())
        for table in (comics, issues):
            conn.execute(table.insert(), before[table.name])
    rescan_series("md-area")
    assert _rows(library) == scanned


def test_folder_year_does_not_change_how_files_are_read(library):
    """The number in the series name is no chapter, also when the folder adds the year."""
    folder = _files(library.root / "Area C 5 (2020)", "Area C 5 v02.cbz")
    _series(library, "4050", "Area C 5", "2020", folder, MonitorMode="volumes")
    with library.engine.begin() as conn:
        conn.execute(issues.insert(), {"IssueID": "1", "ComicID": "4050", "Issue_Number": "2", "Status": "Wanted"})

    mangasync.mangaScan()

    issue = _rows(library)["issues"][0]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", "Area C 5 v02.cbz")


def test_folder_decides_between_series_that_share_a_title(library):
    old = _files(library.root / "Monster (1994)", "Monster c001.cbz")
    new = _files(library.root / "Monster (2020)", "Monster c002.cbz")
    chapters = [(1, "Wanted", None), (2, "Wanted", None)]
    _series(library, "md-new", "Monster", "2020", new, chapters)
    _series(library, "md-old", "Monster", "1994", old, chapters)
    # Neither series is stored here, and the title alone cannot pick one.
    _files(library.root / "Monster", "Monster c001.cbz")

    result = mangasync.mangaScan()

    assert _statuses(library, "md-old") == {"1": "Downloaded", "2": "Wanted"}
    assert _statuses(library, "md-new") == {"1": "Wanted", "2": "Downloaded"}
    assert [entry["series_name"] for entry in result["scan_results"]] == ["Monster"]


def test_renamed_series_is_recognized_by_its_folder(library):
    folder = _files(library.root / "Kokaku Kidotai (1991)", "Chapter 1.cbz")
    _series(library, "md-gits", "Ghost in the Shell", "1991", "%s/" % folder, [(1, "Wanted", None)])

    assert mangasync.mangaScan()["existing_updated"] == 1
    assert _statuses(library, "md-gits") == {"1": "Downloaded"}


def test_library_stored_through_a_symlinked_root_is_recognized(library, tmp_path):
    _files(library.root / "Kokaku Kidotai (1991)", "Chapter 1.cbz")
    link = tmp_path / "link"
    link.symlink_to(library.root, target_is_directory=True)
    _series(library, "md-gits", "Ghost in the Shell", "1991", link / "Kokaku Kidotai (1991)", [(1, "Wanted", None)])

    assert mangasync.mangaScan()["existing_updated"] == 1
    assert _statuses(library, "md-gits") == {"1": "Downloaded"}


@pytest.mark.parametrize("stored_exists", [False, True])
def test_same_title_and_year_in_another_folder_is_known_but_marks_nothing(library, tmp_path, stored_exists):
    """A file outside the series folder must not turn a Wanted chapter into one the library cannot open."""
    stored = tmp_path / "elsewhere" / "Title (2020)"
    if stored_exists:
        stored.mkdir(parents=True)
    _files(library.root / "Title (2020)", "Title c001.cbz")
    _series(library, "md-title", "Title", "2020", stored, [(1, "Wanted", None)])
    before = _rows(library)

    result = mangasync.mangaScan()

    assert result["existing_updated"] == 1
    assert result["scan_results"] == []
    assert _rows(library) == before
    library.search.assert_not_called()


def test_decomposed_folder_name_is_recognized(library):
    name = "Pok\u00e9mon Adventures (1997)"
    _files(library.root / unicodedata.normalize("NFD", name), "Chapter 1.cbz")
    _series(library, "md-pokemon", "Pok\u00e9mon Adventures", "1997", library.root / name, [(1, "Wanted", None)])

    assert mangasync.mangaScan()["existing_updated"] == 1
    library.search.assert_not_called()


def test_other_year_and_comics_are_not_taken_for_the_series(library):
    _files(library.root / "Title (2005)", "Title c001.cbz")
    _series(library, "md-title", "Title", "2020", library.root / "Title (2020)", [(1, "Wanted", None)])
    comic_folder = _files(library.root / "Hero (2011)", "Hero 001.cbz")
    _series(library, "4050", "Hero", "2011", comic_folder, [(1, "Wanted", None)], ContentType="comic")
    before = _rows(library)

    result = mangasync.mangaScan()

    assert result["existing_updated"] == 0
    assert {entry["series_name"] for entry in result["scan_results"]} == {"Title (2005)", "Hero (2011)"}
    assert _rows(library) == before


def test_loose_files_in_the_scan_root_do_not_claim_a_series_folder(library):
    _series(library, "md-1", "Another Name", "2020", library.root / "Title", [(1, "Wanted", None)])
    (library.root / "Title c001.cbz").write_bytes(b"x")

    assert mangasync.mangaScan()["existing_updated"] == 0
    assert _statuses(library, "md-1") == {"1": "Wanted"}


def test_scan_parses_each_folder_once(library, monkeypatch):
    names = ["Title c%03d.cbz" % number for number in range(30)]
    folder = _files(library.root / "Title (2020)", *names)
    _series(library, "md-title", "Title", "2020", folder)
    from comicarr.app.manga import parse

    counted = MagicMock(side_effect=parse.collect_folder_bare_numbers)
    monkeypatch.setattr(parse, "collect_folder_bare_numbers", counted)

    mangasync.mangaScan()

    assert counted.call_count == 1
