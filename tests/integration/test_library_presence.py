#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A library whose disk is gone keeps its records, and nothing is written beside it."""

import pytest
from sqlalchemy import select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import issues, pipeline_journal
from comicarr.app.downloads import journal, postprocess_pipeline, postprocessing
from comicarr.app.imports import finalization
from comicarr.app.library import presence
from comicarr.app.library.directories import validateAndCreateDirectory
from comicarr.app.manga import volumes
from comicarr.app.search import health
from comicarr.app.series import comic_add, folder_rescan
from comicarr.app.series.location import SeriesLocationError, _prepare_folder
from tests.fakes import pipeline
from tests.fakes import sabnzbd as sab_fake
from tests.fakes.sabnzbd import FakeSabnzbd
from tests.integration.test_left_behind import SECOND, _setup

COMIC = "Absolute Batman 002 (2024).cbz"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    fake = FakeSabnzbd().install(monkeypatch)
    root = tmp_path / "library"
    setup = _setup(
        fake,
        tmp_path,
        monkeypatch,
        SAB_HOST=fake.host,
        SAB_APIKEY=fake.apikey,
        SAB_CATEGORY=fake.category,
        SAB_VERSION=sab_fake.VERSION,
        SAB_MOVING_DELAY=0,
        DESTINATION_DIR=str(root),
    )
    monkeypatch.setattr(runtime.current(), "missing_libraries", set())
    monkeypatch.setattr(runtime.current().config, "MULTIPLE_DEST_DIRS", None, raising=False)
    setup.share = tmp_path / "share"
    setup.mount = root
    pipeline.write_download(setup.library / COMIC)
    _listed(COMIC)
    yield setup
    db.shutdown_engine()


def _listed(location):
    db.upsert("issues", {"Status": "Downloaded", "Location": location}, {"IssueID": SECOND})


def _unmount(setup):
    """Leave the empty mount point, as an unmounted share does."""
    setup.mount.rename(setup.share)
    setup.mount.mkdir()


def _mount(setup):
    assert list(setup.mount.iterdir()) == []
    setup.mount.rmdir()
    setup.share.rename(setup.mount)


def _missing(setup):
    return presence.library_is_missing(str(setup.library))


def _row():
    return db.select_one(select(pipeline_journal))


def test_a_download_waits_for_the_disk_and_is_imported_once_it_is_back(setup):
    setup.lands(setup.grab(), pipeline.FILENAME)
    _unmount(setup)

    setup.scan(times=3)
    setup.restart()
    setup.sweep()

    assert list(setup.mount.iterdir()) == []
    assert (setup.status(), setup.status(SECOND)) == ("Snatched", "Downloaded")
    assert setup.told() == []
    assert health.get_search_health(runtime.current().config)["missing_libraries"] == [str(setup.mount)]

    _mount(setup)
    setup.sweep()
    setup.scan()

    assert setup.status() == "Downloaded"
    assert len(setup.placed()) == 2
    assert health.get_search_health(runtime.current().config)["missing_libraries"] == []


def test_waiting_for_the_disk_spends_no_attempts(setup, monkeypatch):
    """Without a folder to scan, only the sweep comes back for the download."""
    [path] = setup.lands(setup.grab(), pipeline.FILENAME)
    _unmount(setup)
    request = {
        "nzb_name": pipeline.RELEASE,
        "nzb_folder": str(path.parent),
        "issueid": pipeline.ISSUE_ID,
        "comicid": pipeline.COMIC_ID,
        "apicall": True,
        "journal_release_key": _row()["release_key"],
    }
    for _ in range(8):
        postprocessing.run(request)

    assert (_row()["stage"], setup.told()) == (journal.POST_PROCESSING, [])
    with monkeypatch.context() as patch:
        patch.setattr(postprocessing, "recover", lambda key: pytest.fail("the disk is still gone"))
        setup.sweep()

    _mount(setup)
    setup.sweep()

    assert setup.status() == "Downloaded"
    assert len(setup.placed()) == 2


def test_a_rescan_leaves_the_records_of_a_missing_library_alone(setup):
    _unmount(setup)

    folder_rescan.force_rescan(pipeline.COMIC_ID)

    assert setup.status(SECOND) == "Downloaded"


def test_a_rescan_still_sees_a_comic_that_was_removed(setup):
    (setup.library / COMIC).unlink()

    folder_rescan.force_rescan(pipeline.COMIC_ID)

    assert setup.status(SECOND) == "Archived"


@pytest.mark.parametrize("gone", ["empty", "no folder"])
def test_no_series_folder_is_made_beside_the_share(setup, gone):
    _unmount(setup)
    if gone == "no folder":
        setup.mount.rmdir()

    assert validateAndCreateDirectory(str(setup.library), True) is False
    with pytest.raises(finalization.ImportFinalizationError, match="Is its disk connected"):
        finalization._ensure_target_directory(str(setup.library))
    with pytest.raises(SeriesLocationError, match="Is its disk connected"):
        _prepare_folder(str(setup.library))
    assert not setup.library.exists()


def test_a_refresh_goes_on_and_makes_no_folder(setup, monkeypatch):
    class Reached(Exception):
        pass

    def provider(*_args, **_kwargs):
        raise Reached

    monkeypatch.setattr(comic_add.cv, "getComic", provider)
    monkeypatch.setattr("comicarr.app.series.service.ComicSort", lambda **_kwargs: None)
    monkeypatch.setattr(runtime.current().config, "CREATE_FOLDERS", True)
    _unmount(setup)

    with pytest.raises(Reached):
        comic_add.add_comic(pipeline.COMIC_ID)

    assert list(setup.mount.iterdir()) == []


def test_a_manga_volume_waits_too(setup):
    db.upsert("comics", {"ContentType": "manga"}, {"ComicID": pipeline.COMIC_ID})
    with db.get_engine().begin() as conn:
        conn.execute(issues.delete())
    volumes.record_volume(pipeline.COMIC_ID, "1", volumes.DOWNLOADED, location="v01.cbz")
    _unmount(setup)
    path = pipeline.write_download(setup.finished / "job" / "Absolute Batman v02.cbz")
    run = postprocess_pipeline.PostProcessRun(
        context=postprocess_pipeline.PostProcessContext(
            None, None, pipeline.COMIC_ID, "job", str(path.parent), True, False, None, "[TEST]"
        ),
        nzb_name="job",
        nzb_folder=str(path.parent),
        extensions=(".cbz",),
        module="[TEST]",
    )

    result = postprocess_pipeline.process_manga_download(
        run, type("Deps", (), {"manga_destination": staticmethod(lambda: str(setup.mount))})()
    )

    assert result.outcome == postprocess_pipeline.STOPPED
    assert run.messages[-1]["library_missing"] is True
    assert list(setup.mount.iterdir()) == []


def _folder(setup, monkeypatch):
    (setup.mount / "start again").mkdir()


def _file(setup, monkeypatch):
    (setup.mount / "start again.txt").touch()


def _nothing_listed(setup, monkeypatch):
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(Status="Wanted", Location=None))


def _listed_elsewhere(setup, monkeypatch):
    _listed(str(setup.share / setup.library.name / COMIC))


def _second_folders(setup, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "MULTIPLE_DEST_DIRS", str(setup.share))


def _another_library(setup, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "DESTINATION_DIR", str(setup.root / "new"))


@pytest.mark.parametrize("why", [_folder, _file, _nothing_listed, _listed_elsewhere, _second_folders, _another_library])
def test_an_empty_library_that_is_not_missing_is_used(setup, monkeypatch, why):
    _unmount(setup)
    assert _missing(setup)

    why(setup, monkeypatch)

    assert not _missing(setup)
    presence.look_again()
    assert runtime.current().missing_libraries == set()
    assert validateAndCreateDirectory(str(setup.library), True) is True


@pytest.mark.parametrize("name", [".hidden", "StoryArcs/Arc"])
def test_what_comicarr_makes_by_itself_is_no_sign_of_the_disk(setup, monkeypatch, name):
    monkeypatch.setattr(runtime.current().config, "STORYARC_LOCATION", str(setup.mount / "StoryArcs"), raising=False)
    _unmount(setup)
    (setup.mount / name).mkdir(parents=True)

    assert _missing(setup)


def test_a_new_series_in_a_library_that_is_there_needs_no_look_at_the_database(setup, monkeypatch):
    monkeypatch.setattr(presence, "_lists_files", lambda root: pytest.fail("not needed"))

    assert not presence.library_is_missing(str(setup.mount / "New Series (2026)"))


def test_a_check_that_fails_stops_nothing(setup, monkeypatch):
    _unmount(setup)
    monkeypatch.setattr(presence, "_lists_files", lambda root: 1 / 0)

    assert not _missing(setup)
