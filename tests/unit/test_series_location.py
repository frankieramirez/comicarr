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
from types import SimpleNamespace

import pytest

from comicarr.app.common import placement
from comicarr.app.core import db, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import metadata
from comicarr.app.imports import finalization
from comicarr.app.manga import rescan as manga_rescan
from comicarr.app.manga import volumes
from comicarr.app.series import location as series_location
from comicarr.app.series import queries as series_queries
from comicarr.app.series import service as series_service

WIZARD = "18692"
OTHER = "160294"


@pytest.fixture
def library(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    comics_root = tmp_path / "Comics"
    magazines_root = tmp_path / "Magazines"
    comics_root.mkdir()
    magazines_root.mkdir()
    config = SimpleNamespace(
        DESTINATION_DIR=str(comics_root),
        MANGA_DESTINATION_DIR=None,
        COMIC_DIR=None,
        MANGA_DIR=None,
        MULTIPLE_DEST_DIRS=None,
        NEWCOM_DIR=None,
        ADDITIONAL_LIBRARY_ROOTS=str(magazines_root),
        FOLDER_FORMAT="$Series ($Year)",
        REPLACE_SPACES=False,
        FORMAT_BOOKTYPE=False,
        ANNUALS_ON=False,
    )
    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir))
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    rescans = []
    monkeypatch.setattr("comicarr.app.series.rescan.rescan_series", lambda comic_id, **kwargs: rescans.append(comic_id))
    yield SimpleNamespace(
        ctx=SimpleNamespace(config=config),
        config=config,
        comics=comics_root,
        magazines=magazines_root,
        rescans=rescans,
    )
    shutdown_engine()


def _add_series(comic_id, name, location, **extra):
    db.upsert(
        "comics",
        {
            "ComicName": name,
            "ComicYear": "1991",
            "ComicPublisher": "Wizard Press",
            "Type": "Print",
            "Status": "Active",
            "ComicLocation": str(location),
            **extra,
        },
        {"ComicID": comic_id},
    )


def _add_issue(comic_id, issue_id, location, status="Downloaded"):
    db.upsert(
        "issues",
        {"ComicID": comic_id, "Issue_Number": issue_id[-1], "Status": status, "Location": location},
        {"IssueID": issue_id},
    )


def _series(comic_id):
    return db.raw_select_one(
        "SELECT ComicLocation, dirlocked, RetainedLocations FROM comics WHERE ComicID = ?", [comic_id]
    )


def _issue_location(issue_id):
    return db.raw_select_one("SELECT Location FROM issues WHERE IssueID = ?", [issue_id])["Location"]


def _wizard_with_one_issue(library):
    old_folder = library.comics / "Wizard (1991)"
    old_folder.mkdir()
    (old_folder / "Wizard 001.cbz").write_text("issue one")
    _add_series(WIZARD, "Wizard", old_folder)
    _add_issue(WIZARD, "wiz-1", "Wizard 001.cbz")
    return old_folder


def test_wizard_moves_to_a_magazines_folder_and_leaves_its_files_owned_in_place(library):
    old_folder = _wizard_with_one_issue(library)
    other_folder = library.comics / "Saga (2012)"
    _add_series(OTHER, "Saga", other_folder)
    new_folder = library.magazines / "Wizard"

    result = series_location.change_series_location(library.ctx, WIZARD, str(new_folder))

    assert result["success"] is True
    assert result["comic_location"] == str(new_folder)
    assert result["previous_location"] == str(old_folder)
    assert result["override"] is True
    assert result["files_moved"] == 0
    assert result["files_left"] == 1
    assert new_folder.is_dir()
    assert (old_folder / "Wizard 001.cbz").is_file()
    assert _series(WIZARD)["ComicLocation"] == str(new_folder)
    assert _series(WIZARD)["dirlocked"] == 1
    assert json.loads(_series(WIZARD)["RetainedLocations"]) == [str(old_folder)]
    assert _issue_location("wiz-1") == str(old_folder / "Wizard 001.cbz")
    assert _series(OTHER)["ComicLocation"] == str(other_folder)
    assert library.rescans == [WIZARD]

    detail = series_service.get_comic_detail(library.ctx, WIZARD)
    assert detail["comic"][0]["LocationOverride"] == 1
    assert json.loads(detail["comic"][0]["RetainedLocations"]) == [str(old_folder)]
    assert detail["issues"][0]["physicalOwned"] is True
    assert detail["issues"][0]["displayState"] == "Downloaded"


def test_move_files_relocates_only_the_series_holdings(library):
    old_folder = _wizard_with_one_issue(library)
    (old_folder / "notes.txt").write_text("operator notes")
    new_folder = library.magazines / "Wizard"

    result = series_location.change_series_location(library.ctx, WIZARD, str(new_folder), move_files=True)

    assert result["success"] is True
    assert result["files_moved"] == 1
    assert result["files_left"] == 0
    assert (new_folder / "Wizard 001.cbz").read_text() == "issue one"
    assert not (old_folder / "Wizard 001.cbz").exists()
    assert (old_folder / "notes.txt").is_file()
    assert _issue_location("wiz-1") == "Wizard 001.cbz"
    assert _series(WIZARD)["RetainedLocations"] is None
    assert series_service.get_comic_detail(library.ctx, WIZARD)["issues"][0]["physicalOwned"] is True


def test_moving_every_file_out_removes_the_emptied_series_folder(library):
    old_folder = _wizard_with_one_issue(library)

    series_location.change_series_location(library.ctx, WIZARD, str(library.magazines / "Wizard"), move_files=True)

    assert not old_folder.exists()
    assert library.comics.is_dir()


def test_a_name_collision_refuses_the_move_before_anything_changes(library):
    old_folder = _wizard_with_one_issue(library)
    new_folder = library.magazines / "Wizard"
    new_folder.mkdir()
    (new_folder / "Wizard 001.cbz").write_text("someone else's file")

    with pytest.raises(series_location.SeriesLocationError, match="already exists"):
        series_location.change_series_location(library.ctx, WIZARD, str(new_folder), move_files=True)

    assert (new_folder / "Wizard 001.cbz").read_text() == "someone else's file"
    assert (old_folder / "Wizard 001.cbz").read_text() == "issue one"
    assert _series(WIZARD)["ComicLocation"] == str(old_folder)
    assert _issue_location("wiz-1") == "Wizard 001.cbz"


def test_a_move_cut_off_between_its_two_steps_can_be_finished(library):
    old_folder = _wizard_with_one_issue(library)
    new_folder = library.magazines / "Wizard"
    new_folder.mkdir()
    os.link(old_folder / "Wizard 001.cbz", new_folder / "Wizard 001.cbz")

    result = series_location.change_series_location(library.ctx, WIZARD, str(new_folder), move_files=True)

    assert (result["success"], result["files_moved"]) == (True, 1)
    assert not old_folder.exists()
    assert (new_folder / "Wizard 001.cbz").read_text() == "issue one"
    assert _issue_location("wiz-1") == "Wizard 001.cbz"


def test_one_name_seen_through_two_paths_is_not_a_move_to_finish(tmp_path):
    """As with a folder that is mounted twice. The seeded copy gives the file a second name elsewhere."""
    folder, again = tmp_path / "library", tmp_path / "again"
    folder.mkdir()
    again.symlink_to(folder)
    (folder / "a.cbz").write_text("a")
    os.link(folder / "a.cbz", tmp_path / "seeding.cbz")

    assert not series_location._moved_already(str(folder / "a.cbz"), str(again / "a.cbz"))
    assert series_location._moved_already(str(folder / "a.cbz"), str(tmp_path / "seeding.cbz"))


def test_a_partial_move_keeps_every_file_reachable_and_reports_failure(library, monkeypatch):
    old_folder = _wizard_with_one_issue(library)
    (old_folder / "Wizard 002.cbz").write_text("issue two")
    _add_issue(WIZARD, "wiz-2", "Wizard 002.cbz")
    new_folder = library.magazines / "Wizard"
    real_place = placement.place

    def place_then_fail(source, destination, purpose, **kwargs):
        if source.endswith("002.cbz"):
            raise placement.PlacementError("disk full")
        return real_place(source, destination, purpose, **kwargs)

    monkeypatch.setattr(placement, "place", place_then_fail)

    result = series_location.change_series_location(library.ctx, WIZARD, str(new_folder), move_files=True)

    assert result["success"] is False
    assert "Wizard 002.cbz" in result["error"]
    assert "disk full" not in result["error"]
    assert result["files_moved"] == 1
    assert result["files_left"] == 1
    assert (new_folder / "Wizard 001.cbz").is_file()
    assert (old_folder / "Wizard 002.cbz").is_file()
    assert _issue_location("wiz-1") == "Wizard 001.cbz"
    assert _issue_location("wiz-2") == str(old_folder / "Wizard 002.cbz")
    assert json.loads(_series(WIZARD)["RetainedLocations"]) == [str(old_folder)]
    issues = series_service.get_comic_detail(library.ctx, WIZARD)["issues"]
    assert all(issue["physicalOwned"] for issue in issues)


def test_a_destination_inside_the_current_folder_cannot_take_a_move(library):
    old_folder = _wizard_with_one_issue(library)

    with pytest.raises(series_location.SeriesLocationError, match="overlap"):
        series_location.change_series_location(library.ctx, WIZARD, str(old_folder / "nested"), move_files=True)

    assert _series(WIZARD)["ComicLocation"] == str(old_folder)


def _refused(library, folder):
    with pytest.raises(series_location.SeriesLocationError) as error:
        series_location.change_series_location(library.ctx, WIZARD, folder)
    return error.value


def test_unsafe_folders_are_refused_before_anything_changes(library, tmp_path):
    old_folder = _wizard_with_one_issue(library)
    (tmp_path / "Magazines-old").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, library.magazines / "escape")
    saga_folder = library.comics / "Saga (2012)"
    saga_folder.mkdir()
    _add_series(OTHER, "Saga", saga_folder)

    refusals = {
        "relative": _refused(library, "Magazines/Wizard"),
        "traversal": _refused(library, str(library.magazines / ".." / "outside" / "Wizard")),
        "sibling prefix": _refused(library, str(tmp_path / "Magazines-old" / "Wizard")),
        "symlink escape": _refused(library, str(library.magazines / "escape" / "Wizard")),
        "unlisted root": _refused(library, str(tmp_path / "Elsewhere" / "Wizard")),
        "root itself": _refused(library, str(library.magazines)),
        "filesystem root": _refused(library, os.sep),
        "another series": _refused(library, str(saga_folder)),
        "inside another series": _refused(library, str(saga_folder / "Wizard")),
    }

    assert all(error.status == 400 for error in refusals.values())
    assert "Saga" in str(refusals["another series"])
    assert _series(WIZARD)["ComicLocation"] == str(old_folder)
    assert _series(WIZARD)["dirlocked"] is None
    assert library.rescans == []


def _neighbours(library, count):
    for number in range(count):
        folder = library.comics / f"Neighbour {number}"
        folder.mkdir(exist_ok=True)
        _add_series(f"9{number}", f"Neighbour {number}", folder)


def _resolved_by(monkeypatch, call):
    """Paths ``call`` resolves one by one, each of which a network share answers alone."""
    resolved = []
    realpath = os.path.realpath
    with monkeypatch.context() as patched:
        patched.setattr(os.path, "realpath", lambda path, **kwargs: resolved.append(path) or realpath(path, **kwargs))
        call()
    return len(resolved)


def test_choosing_a_folder_does_not_resolve_every_other_series(library, monkeypatch):
    chosen = str(library.comics / "New")

    def choose():
        assert series_location.validate_series_folder(chosen, library.config, comic_id=WIZARD) == chosen

    _neighbours(library, 10)
    few = _resolved_by(monkeypatch, choose)
    _neighbours(library, 40)

    assert _resolved_by(monkeypatch, choose) == few


def test_an_import_of_a_new_series_does_not_resolve_every_other_series(library, monkeypatch):
    from comicarr.app.imports import metadata as import_metadata

    chosen = library.comics / "New"
    record = {"IssueID": "5001", "Issue_Number": "1", "IssueDate": "1991-01-01"}
    values = {"ComicName": "New", "ComicYear": "1991", "ComicLocation": str(chosen)}
    monkeypatch.setattr(import_metadata, "_comic_metadata", lambda series_id, deadline: (dict(values), [dict(record)]))

    def add(series_id):
        assert import_metadata.add_series_metadata(series_id)["added"] is True
        db.raw_execute("DELETE FROM comics WHERE ComicID = ?", [series_id])
        db.raw_execute("DELETE FROM issues WHERE ComicID = ?", [series_id])

    _neighbours(library, 10)
    few = _resolved_by(monkeypatch, lambda: add("777"))
    _neighbours(library, 40)
    assert _resolved_by(monkeypatch, lambda: add("777")) == few

    os.symlink(library.comics / "Neighbour 7", chosen)
    with pytest.raises(ValueError, match="overlaps an existing series"):
        import_metadata.add_series_metadata("777")


def test_a_folder_among_many_that_is_really_another_series_folder_is_refused(library):
    """One listing covers the parent, so links, other spellings and missing folders must still be told apart."""
    _wizard_with_one_issue(library)
    _neighbours(library, 10)
    real = library.magazines / "Real"
    real.mkdir()
    os.symlink(real, library.comics / "Linked")
    _add_series("801", "Linked series", library.comics / "Linked")
    _add_series("802", "Missing series", library.comics / "Not created yet")
    _add_series("803", "Slash series", f"{library.comics / 'With slash'}{os.sep}")
    _add_series("804", "Deep series", library.magazines / "Deep" / "Down")
    retained = json.dumps([str(library.comics / "Kept elsewhere")])
    (library.comics / "Kept elsewhere").mkdir()
    _add_series("805", "Retained series", library.comics / "Retained", RetainedLocations=retained)

    refusals = {
        "Linked series": real / "Wizard",
        "Missing series": library.comics / "Not created yet",
        "Slash series": library.comics / "With slash",
        "Deep series": library.magazines / "Deep",
        "Retained series": library.comics / "Kept elsewhere",
        "Neighbour 3": library.comics / "Neighbour 3" / "Wizard",
    }

    for name, folder in refusals.items():
        assert f"Folder overlaps {name}'s folder" in _refused(library, str(folder)).detail
    chosen = str(library.comics / "neighbour 3 more")
    assert series_location.validate_series_folder(chosen, library.config, comic_id=WIZARD) == chosen


def test_clearing_the_override_restores_the_automatic_folder(library):
    _wizard_with_one_issue(library)
    series_location.change_series_location(library.ctx, WIZARD, str(library.magazines / "Wizard"))

    result = series_location.change_series_location(library.ctx, WIZARD, None)

    assert result["success"] is True
    assert result["override"] is False
    assert result["comic_location"] == str(library.comics / "Wizard (1991)")
    assert _series(WIZARD)["dirlocked"] == 0
    assert _series(WIZARD)["RetainedLocations"] is None
    assert _issue_location("wiz-1") == "Wizard 001.cbz"


def test_a_running_post_processor_or_import_blocks_the_change(library):
    old_folder = _wizard_with_one_issue(library)
    new_folder = str(library.magazines / "Wizard")

    runtime.current().api_lock.acquire()
    try:
        with pytest.raises(series_location.SeriesLocationError) as busy_pp:
            series_location.change_series_location(library.ctx, WIZARD, new_folder)
    finally:
        runtime.current().api_lock.release()

    with finalization.finalization_paused():
        with pytest.raises(series_location.SeriesLocationError) as busy_import:
            series_location.change_series_location(library.ctx, WIZARD, new_folder)

    assert busy_pp.value.status == 409
    assert busy_import.value.status == 409
    assert _series(WIZARD)["ComicLocation"] == str(old_folder)


def test_unknown_series_is_reported_as_not_found(library):
    with pytest.raises(series_location.SeriesLocationError) as error:
        series_location.change_series_location(library.ctx, "missing", str(library.magazines / "Wizard"))

    assert error.value.status == 404


@pytest.mark.parametrize("status", ["Active", "Paused"])
def test_a_refreshing_series_cannot_change_folder_mid_refresh(library, monkeypatch, status):
    old_folder = _wizard_with_one_issue(library)
    monkeypatch.setattr(series_queries, "_paused_refreshes", set())
    db.upsert("comics", {"Status": status}, {"ComicID": WIZARD})
    series_queries.begin_loading(WIZARD, status)

    with pytest.raises(series_location.SeriesLocationError) as error:
        series_location.change_series_location(library.ctx, WIZARD, str(library.magazines / "Wizard"))

    assert error.value.status == 409
    assert _series(WIZARD)["ComicLocation"] == str(old_folder)


def test_reclassifying_as_manga_keeps_a_chosen_folder(library, monkeypatch):
    _wizard_with_one_issue(library)
    chosen = str(library.magazines / "Wizard")
    series_location.change_series_location(library.ctx, WIZARD, chosen)
    monkeypatch.setattr(series_service, "_manga_destination", lambda: str(library.comics.parent / "Manga"))

    result = series_service.update_content_kind(library.ctx, WIZARD, "manga")
    healed, repointed = series_service.persist_manga_location_if_needed(
        db.raw_select_one("SELECT * FROM comics WHERE ComicID = ?", [WIZARD])
    )

    assert result["content_type"] == "manga"
    assert result["location_repointed"] is False
    assert (healed, repointed) == (chosen, False)
    assert _series(WIZARD)["ComicLocation"] == chosen


def test_reclassifying_a_series_without_a_chosen_folder_still_repoints_it(library, monkeypatch):
    _wizard_with_one_issue(library)
    manga_dest = library.comics.parent / "Manga"
    monkeypatch.setattr(series_service, "_manga_destination", lambda: str(manga_dest))

    result = series_service.update_content_kind(library.ctx, WIZARD, "manga")

    assert result["location_repointed"] is True
    assert _series(WIZARD)["ComicLocation"] == str(manga_dest / "Wizard")


def test_tagging_a_left_behind_file_rewrites_it_where_it_is(library, monkeypatch, tmp_path):
    from comicarr.app.metadata import service as metadata_service

    old_folder = library.comics / "Wizard (1991)"
    old_folder.mkdir()
    (old_folder / "Wizard 001.cbr").write_text("rar issue")
    _add_series(WIZARD, "Wizard", old_folder)
    _add_issue(WIZARD, "wiz-1", "Wizard 001.cbr")
    new_folder = library.magazines / "Wizard"
    series_location.change_series_location(library.ctx, WIZARD, str(new_folder))
    library.config.CMTAG_START_YEAR_AS_VOLUME = False
    cache = tmp_path / "tag-cache"
    cache.mkdir()

    def tag(dir_name, *, filename, **kwargs):
        tagged = cache / "Wizard 001.cbz"
        tagged.write_text("tagged zip issue")
        return str(tagged)

    monkeypatch.setattr("comicarr.app.metadata.tagging.run", tag)

    metadata_service._do_manual_metatag("wiz-1")

    assert (old_folder / "Wizard 001.cbz").read_text() == "tagged zip issue"
    assert not (old_folder / "Wizard 001.cbr").exists()
    assert list(new_folder.iterdir()) == []
    assert _issue_location("wiz-1") == str(old_folder / "Wizard 001.cbz")


def test_a_folder_comicarr_cannot_write_to_is_refused_before_anything_changes(library):
    old_folder = _wizard_with_one_issue(library)
    locked = library.magazines / "Locked"
    locked.mkdir()
    os.chmod(locked, 0o555)
    try:
        with pytest.raises(series_location.SeriesLocationError, match="Could not create|cannot write"):
            series_location.change_series_location(library.ctx, WIZARD, str(locked / "Wizard"), move_files=True)
    finally:
        os.chmod(locked, 0o755)

    assert (old_folder / "Wizard 001.cbz").is_file()
    assert _series(WIZARD)["ComicLocation"] == str(old_folder)
    assert _issue_location("wiz-1") == "Wizard 001.cbz"


def test_cataloging_as_magazine_moves_to_the_magazine_root_and_keeps_files_readable(library):
    old_folder = _wizard_with_one_issue(library)
    library.config.MAGAZINE_DESTINATION_DIR = str(library.magazines)

    result = series_service.update_content_kind(library.ctx, WIZARD, "magazine")

    new_folder = library.magazines / "Wizard (1991)"
    assert result["content_type"] == "magazine"
    assert result["location_repointed"] is True
    assert result["comic_location"] == str(new_folder)
    assert new_folder.is_dir()
    assert (old_folder / "Wizard 001.cbz").is_file()
    assert _series(WIZARD)["dirlocked"] in (0, None)
    assert json.loads(_series(WIZARD)["RetainedLocations"]) == [str(old_folder)]
    assert _issue_location("wiz-1") == str(old_folder / "Wizard 001.cbz")
    assert library.rescans == [WIZARD]


def _manga_with_a_volume(library, *, folder="", issue_holds_it=False):
    old_folder = library.comics / "Example Manga"
    (old_folder / folder).mkdir(parents=True)
    (old_folder / folder / "Example Manga v01.cbz").write_text("volume one")
    (old_folder / "Example Manga c009.cbz").write_text("chapter nine")
    _add_series("md-1", "Example Manga", old_folder, ContentType="manga")
    _add_issue("md-1", "md-1-ch9", "Example Manga c009.cbz")
    if issue_holds_it:
        _add_issue("md-1", "md-1-v1", "Example Manga v01.cbz")
    volumes.record_volume("md-1", "1", volumes.DOWNLOADED, location="Example Manga v01.cbz")
    return old_folder


@pytest.mark.parametrize("folder, issue_holds_it", [("", False), ("Volumes", False), ("", True)])
def test_moving_a_manga_series_moves_its_volumes(library, folder, issue_holds_it):
    """#1782: only chapter files moved, and the old folder was forgotten."""
    old_folder = _manga_with_a_volume(library, folder=folder, issue_holds_it=issue_holds_it)
    new_folder = library.magazines / "Example Manga"

    result = series_location.change_series_location(library.ctx, "md-1", str(new_folder), move_files=True)

    assert (result["success"], result["files_moved"], result["files_left"]) == (True, 2, 0)
    assert (new_folder / "Example Manga v01.cbz").read_text() == "volume one"
    assert not (old_folder / folder / "Example Manga v01.cbz").exists()
    assert volumes.volume_rows("md-1")[0]["Location"] == "Example Manga v01.cbz"


def test_a_volume_left_in_place_keeps_its_old_folder_on_record(library):
    old_folder = _manga_with_a_volume(library)
    new_folder = library.magazines / "Example Manga"

    result = series_location.change_series_location(library.ctx, "md-1", str(new_folder))
    assert (result["files_left"], result["retained_locations"]) == (2, [str(old_folder)])

    result = series_location.change_series_location(library.ctx, "md-1", str(new_folder), move_files=True)
    assert (result["files_moved"], result["retained_locations"]) == (2, [])
    assert (new_folder / "Example Manga v01.cbz").is_file()


def test_moving_many_volumes_lists_the_series_folder_once(library, monkeypatch):
    old_folder = library.comics / "Example Manga"
    _add_series("md-1", "Example Manga", old_folder, ContentType="manga")
    for number in (10, 2, 1):
        folder = old_folder / f"Volume {number}"
        folder.mkdir(parents=True)
        (folder / f"Example Manga v{number}.cbz").write_text(f"volume {number}")
        volumes.record_volume("md-1", str(number), volumes.DOWNLOADED, location=f"Example Manga v{number}.cbz")
    volumes.record_volume("md-1", "11", volumes.DOWNLOADED, location="Example Manga v11.cbz")
    listed = []
    list_manga_files = manga_rescan.list_manga_files
    monkeypatch.setattr(
        manga_rescan, "list_manga_files", lambda folder: listed.append(folder) or list_manga_files(folder)
    )
    new_folder = library.magazines / "Example Manga"

    result = series_location.change_series_location(library.ctx, "md-1", str(new_folder), move_files=True)

    assert listed == [str(old_folder)]
    assert (result["success"], result["files_moved"], result["files_left"]) == (True, 3, 0)
    for number in (10, 2, 1):
        assert (new_folder / f"Example Manga v{number}.cbz").read_text() == f"volume {number}"


def test_a_volume_name_in_two_folders_means_the_first_one(library):
    """Folders are read in name order, the current folder before a retained one."""
    old_folder = library.comics / "Example Manga"
    kept = library.comics / "Kept"
    for folder in (old_folder / "Volume 2", old_folder / "Volume 10", kept):
        folder.mkdir(parents=True)
        (folder / "Example Manga v01.cbz").write_text(folder.name)
    (kept / "Example Manga v02.cbz").write_text("only kept")
    _add_series("md-1", "Example Manga", old_folder, ContentType="manga", RetainedLocations=json.dumps([str(kept)]))
    for number in ("1", "2"):
        volumes.record_volume("md-1", number, volumes.DOWNLOADED, location=f"Example Manga v0{number}.cbz")
    new_folder = library.magazines / "Example Manga"

    result = series_location.change_series_location(library.ctx, "md-1", str(new_folder), move_files=True)

    assert (result["success"], result["files_moved"]) == (True, 2)
    assert (new_folder / "Example Manga v01.cbz").read_text() == "Volume 10"
    assert (new_folder / "Example Manga v02.cbz").read_text() == "only kept"
