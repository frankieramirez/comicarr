#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""force_rescan rematches manga folders with BareNumberMode, not FileChecker."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from sqlalchemy import create_engine, select

from comicarr.app.core import db as comicarr_db
from comicarr.app.core import runtime
from comicarr.app.core.tables import comics, issues, manga_volumes, metadata
from comicarr.app.manga.rescan import mark_parsed_files_downloaded
from comicarr.app.series import folder_rescan


def _config():
    return SimpleNamespace(
        ANNUALS_ON=False,
        MULTIPLE_DEST_DIRS=None,
        DUPECONSTRAINT="filesize",
        IGNORE_HAVETOTAL=False,
        IGNORE_TOTAL=False,
        SNATCHED_HAVETOTAL=False,
        ENFORCE_PERMS=False,
        AUTOWANT_ALL=False,
    )


def _seed_manga(engine, tmp_path, *, bare_mode="volumes", status="Wanted", location=None, have=None):
    comic_row = {
        "ComicID": "md-naruto",
        "ComicName": "Naruto",
        "ComicPublisher": "Shueisha",
        "ComicYear": "1999",
        "ComicLocation": str(tmp_path),
        "AlternateSearch": None,
        "Type": "Print",
        "Corrected_Type": None,
        "Status": "Active",
        "ContentType": "manga",
        "BareNumberMode": bare_mode,
    }
    if have is not None:
        comic_row["Have"] = have
    issue_row = {
        "IssueID": "md-naruto-ch100",
        "ComicID": "md-naruto",
        "Issue_Number": "100",
        "Int_IssueNumber": 100000,
        "ChapterNumber": "100",
        "VolumeNumber": "12",
        "IssueName": "Chapter 100",
        "IssueDate": "2001-01-01",
        "Status": status,
        "forced_file": None,
    }
    if location is not None:
        issue_row["Location"] = location
    with engine.begin() as conn:
        conn.execute(comics.insert(), comic_row)
        conn.execute(issues.insert(), issue_row)


def _volume_rows(engine):
    with engine.connect() as conn:
        return {row["VolumeNumber"]: dict(row) for row in conn.execute(select(manga_volumes)).mappings()}


def test_force_rescan_volume_bare_file_records_the_volume(monkeypatch, tmp_path):
    """A volume file is a volume (ADR-0004), recorded like post-processing records it."""
    (tmp_path / "Naruto 12.cbr").write_bytes(b"cbz")
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(engine, tmp_path, bare_mode="volumes")

    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)
    monkeypatch.setattr(
        folder_rescan.filechecker,
        "FileChecker",
        MagicMock(side_effect=AssertionError("manga forceRescan must not use FileChecker")),
    )

    folder_rescan.force_rescan("md-naruto")

    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    volume = _volume_rows(engine)["12"]
    assert volume["Status"] == "Downloaded"
    assert volume["Location"] == "Naruto 12.cbr"
    # The chapter is not a file of its own: it reads Covered through volume 12.
    assert row["Status"] == "Wanted"
    assert row["Location"] is None
    assert comic["Have"] == 1


def test_force_rescan_empty_manga_folder_does_not_crash(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(engine, tmp_path, bare_mode="auto")
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)

    folder_rescan.force_rescan("md-naruto")

    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
    assert row["Status"] == "Wanted"


def test_force_rescan_hands_an_old_volume_location_back_to_the_volume(monkeypatch, tmp_path):
    """An older rescan stored the volume file on the chapter; metatag later made it .cbz."""
    (tmp_path / "Naruto 12.cbz").write_bytes(b"cbz")
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(
        engine,
        tmp_path,
        bare_mode="volumes",
        status="Downloaded",
        location="Naruto 12.cbr",
        have=1,
    )

    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)
    monkeypatch.setattr(
        folder_rescan.filechecker,
        "FileChecker",
        MagicMock(side_effect=AssertionError("manga forceRescan must not use FileChecker")),
    )

    folder_rescan.force_rescan("md-naruto")

    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    volume = _volume_rows(engine)["12"]
    assert volume["Status"] == "Downloaded"
    assert volume["Location"] == "Naruto 12.cbz"
    assert row["Status"] == "Skipped"
    assert row["Location"] is None
    assert comic["Have"] == 1


def test_mark_parsed_files_downloaded_repoints_stale_location_only(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(
        engine,
        tmp_path,
        status="Downloaded",
        location="Naruto 100.cbr",
        have=1,
    )
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)

    count = mark_parsed_files_downloaded(
        "md-naruto",
        [(str(tmp_path / "Naruto 100.cbz"), {"chapter_number": 100, "volume_number": None})],
    )

    assert count == 0
    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    assert row["Status"] == "Downloaded"
    assert row["Location"] == "Naruto 100.cbz"
    assert comic["Have"] == 1


def test_mark_parsed_files_downloaded_skips_matching_downloaded_location(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(
        engine,
        tmp_path,
        status="Downloaded",
        location="Naruto 100.cbz",
        have=1,
    )
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)

    count = mark_parsed_files_downloaded(
        "md-naruto",
        [(str(tmp_path / "Naruto 100.cbz"), {"chapter_number": 100, "volume_number": None})],
    )

    assert count == 0
    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    assert row["Status"] == "Downloaded"
    assert row["Location"] == "Naruto 100.cbz"
    assert comic["Have"] == 1


def test_mark_parsed_files_downloaded_keeps_chapter_location_when_volume_pack_matches(monkeypatch, tmp_path):
    (tmp_path / "Naruto c100.cbz").write_bytes(b"chapter")
    (tmp_path / "Naruto v12.cbz").write_bytes(b"volume")
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(
        engine,
        tmp_path,
        status="Downloaded",
        location="Naruto c100.cbz",
        have=1,
    )
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)

    count = mark_parsed_files_downloaded(
        "md-naruto",
        [
            (str(tmp_path / "Naruto c100.cbz"), {"chapter_number": 100, "volume_number": None}),
            (str(tmp_path / "Naruto v12.cbz"), {"chapter_number": None, "volume_number": 12}),
        ],
    )

    assert count == 1
    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    assert row["Status"] == "Downloaded"
    assert row["Location"] == "Naruto c100.cbz"
    assert comic["Have"] == 1
    assert _volume_rows(engine)["12"]["Location"] == "Naruto v12.cbz"


def test_force_rescan_ignores_nested_leftover_cbr_when_root_is_cbz(monkeypatch, tmp_path):
    (tmp_path / "Naruto 12.cbz").write_bytes(b"cbz")
    leftover = tmp_path / "old"
    leftover.mkdir()
    (leftover / "Naruto 12.cbr").write_bytes(b"cbr")
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(
        engine,
        tmp_path,
        bare_mode="volumes",
        status="Downloaded",
        location="Naruto 12.cbr",
        have=1,
    )

    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)
    monkeypatch.setattr(
        folder_rescan.filechecker,
        "FileChecker",
        MagicMock(side_effect=AssertionError("manga forceRescan must not use FileChecker")),
    )

    folder_rescan.force_rescan("md-naruto")

    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    volume = _volume_rows(engine)["12"]
    assert volume["Location"] == "Naruto 12.cbz"
    assert row["Status"] == "Skipped"
    assert row["Location"] is None
    assert comic["Have"] == 1


def test_volume_file_with_no_listed_chapters_is_recorded_not_dropped(monkeypatch, tmp_path):
    """MangaDex lists no chapters for many volumes; their files must still count."""
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(engine, tmp_path)
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)

    count = mark_parsed_files_downloaded(
        "md-naruto",
        [(str(tmp_path / "Naruto v30.cbz"), {"chapter_number": None, "volume_number": 30})],
        directory=str(tmp_path),
    )

    assert count == 1
    volume = _volume_rows(engine)["30"]
    assert volume["Status"] == "Downloaded"
    assert volume["Location"] == "Naruto v30.cbz"


def test_rescanned_volume_leaves_the_search_frontier(monkeypatch, tmp_path):
    """Before, a rescanned volume was owned only through its chapters, so blended search kept looking for it."""
    from comicarr.app.manga.acquisition import search_plan_for_series
    from comicarr.app.manga.volumes import volume_states

    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(engine, tmp_path)
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)

    mark_parsed_files_downloaded(
        "md-naruto",
        [(str(tmp_path / "Naruto v12.cbz"), {"chapter_number": None, "volume_number": 12})],
        directory=str(tmp_path),
    )

    with engine.connect() as conn:
        rows = [dict(row) for row in conn.execute(select(issues)).mappings()]
    targets = search_plan_for_series({"MonitorMode": "blended"}, rows, volume_states("md-naruto"))
    assert {"kind": "volume", "number": "12"} not in targets
    assert not [target for target in targets if target["kind"] == "chapter"]


def test_rescan_twice_counts_a_volume_once(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(engine, tmp_path)
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)
    files = [(str(tmp_path / "Naruto v12.cbz"), {"chapter_number": None, "volume_number": 12})]

    assert mark_parsed_files_downloaded("md-naruto", files, directory=str(tmp_path)) == 1
    assert mark_parsed_files_downloaded("md-naruto", files, directory=str(tmp_path)) == 0


def test_force_rescan_reads_names_with_a_title_after_the_number(monkeypatch, tmp_path):
    """Files copied in by hand often carry the chapter or volume title (#1686)."""
    (tmp_path / "Chapter 100 - The Name.cbr").write_bytes(b"cbr")
    (tmp_path / "Naruto Colored - Part 1 - v013 (v013) - The Name.cbz").write_bytes(b"cbz")
    (tmp_path / "Naruto v14 (2025) (2-in-1 Edition) (Digital) (Group + Other-DCP).cbz").write_bytes(b"cbz")
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    _seed_manga(engine, tmp_path, bare_mode="auto")
    monkeypatch.setattr(folder_rescan.db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)

    folder_rescan.force_rescan("md-naruto")

    with engine.connect() as conn:
        row = conn.execute(select(issues).where(issues.c.IssueID == "md-naruto-ch100")).mappings().one()
        comic = conn.execute(select(comics).where(comics.c.ComicID == "md-naruto")).mappings().one()
    assert (row["Status"], row["Location"]) == ("Downloaded", "Chapter 100 - The Name.cbr")
    assert {number: volume["Status"] for number, volume in _volume_rows(engine).items()} == {
        "13": "Downloaded",
        "14": "Downloaded",
    }
    assert comic["Have"] == 1


def _seed_shared_folder(monkeypatch, tmp_path, folder_name):
    """Two manga in one folder; chapter 2 of the second was imported there."""
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    monkeypatch.setattr("comicarr.app.core.db.get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "config", _config(), raising=False)
    folder = tmp_path / folder_name
    folder.mkdir()
    for number in (1, 2, 3):
        (folder / ("Never Land c%03d.cbz" % number)).write_bytes(b"x")
    series = [("md-a", "鬼滅の刃", "Kimetsu no Yaiba##Demon Slayer"), ("md-b", "約束", "Never Land")]
    with engine.begin() as conn:
        for comic_id, name, others in series:
            conn.execute(
                comics.insert().values(
                    ComicID=comic_id,
                    ComicName=name,
                    ComicYear="2016",
                    ComicLocation=str(folder),
                    AlternateSearch=others,
                    ContentType="manga",
                    Status="Active",
                )
            )
            for number in ("1", "2", "3"):
                have = comic_id == "md-b" and number == "2"
                conn.execute(
                    issues.insert().values(
                        IssueID="%s-ch%s" % (comic_id, number),
                        ComicID=comic_id,
                        Issue_Number=number,
                        ChapterNumber=number,
                        Status="Downloaded" if have else "Wanted",
                        Location="Never Land c002.cbz" if have else None,
                    )
                )

    def downloaded(comic_id):
        stmt = select(issues.c.ChapterNumber).where(issues.c.ComicID == comic_id, issues.c.Status == "Downloaded")
        with engine.connect() as conn:
            return sorted(conn.execute(stmt).scalars())

    return folder, downloaded


def test_a_file_of_another_series_in_a_shared_nameless_folder_is_not_counted(monkeypatch, tmp_path):
    folder, downloaded = _seed_shared_folder(monkeypatch, tmp_path, "(2016)")
    (folder / "Never Land c001.cbz").rename(folder / "Demon Slayer c001.cbz")

    folder_rescan.force_rescan("md-a")
    folder_rescan.force_rescan("md-b")

    assert downloaded("md-a") == ["1"]
    assert downloaded("md-b") == ["2", "3"], "a series keeps finding its own files in the old folder"


def test_a_nameless_file_belongs_to_the_series_that_imported_it(monkeypatch, tmp_path):
    folder, downloaded = _seed_shared_folder(monkeypatch, tmp_path, "(2016)")
    for path in folder.iterdir():
        path.rename(folder / path.name.replace("Never Land", "Other"))
    with comicarr_db.get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.Location.isnot(None)).values(Location="Other c002.cbz"))

    folder_rescan.force_rescan("md-a")

    assert downloaded("md-a") == ["1", "3"], "nobody has chapters 1 and 3 on record"


def test_series_that_share_a_folder_with_a_name_are_read_as_before(monkeypatch, tmp_path):
    _folder, downloaded = _seed_shared_folder(monkeypatch, tmp_path, "Shared")

    folder_rescan.force_rescan("md-a")

    assert downloaded("md-a") == ["1", "2", "3"]
