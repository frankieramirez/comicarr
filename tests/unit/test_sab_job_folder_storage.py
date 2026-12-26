#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A SABnzbd job that left several files reports its folder, not a file."""

import types
from unittest.mock import MagicMock

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import sabnzbd
from comicarr.app.downloads.postprocess_pipeline import (
    PostProcessInputContext,
    PostProcessInputResult,
    PostProcessInputStage,
)

JOB = "Example.Comic.001.2026-GROUP"
NZBINFO = {"nzo_id": "SABnzbd_nzo_abc123", "issueid": "1", "comicid": "2", "download_info": {}}


@pytest.fixture
def downloads(tmp_path):
    """Comicarr's view of the completed folder: one job with extras, and a loose file."""
    job = tmp_path / JOB
    job.mkdir()
    (job / "Example Comic 001 (2026).cbz").write_bytes(b"x" * 64)
    (job / "release.nfo").write_bytes(b"info")
    (job / "file_id.diz").write_bytes(b"")
    (tmp_path / "Other Comic 001.cbz").write_bytes(b"x" * 64)
    return tmp_path


def _historycheck(monkeypatch, storage, *, sab_directory=None):
    config = types.SimpleNamespace(
        SAB_HOST="http://sab.example:8080",
        SAB_APIKEY="sab-key",
        SAB_VERIFY=False,
        SAB_CATEGORY="comics",
        SAB_VERSION="4.5.0",
        SAB_MOVING_DELAY=0,
        SAB_REMOVE_COMPLETED=False,
        SAB_REMOVE_FAILED=False,
        SAB_DIRECT_UNPACK=sab_directory is not None,
        SAB_DIRECTORY=sab_directory,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    slot = {
        "nzo_id": NZBINFO["nzo_id"],
        "status": "Completed",
        "script": "None",
        "storage": storage,
        "name": JOB,
        "nzb_name": JOB + ".nzb",
    }
    response = MagicMock()
    response.json.return_value = {"history": {"slots": [slot]}}
    monkeypatch.setattr(sabnzbd.requests, "get", MagicMock(return_value=response))
    return sabnzbd.SABnzbd({}).historycheck(dict(NZBINFO), keep_history=True)


@pytest.mark.parametrize(
    "storage",
    ["/sab/complete/comics/" + JOB, "D:\\sab\\complete\\comics\\" + JOB],
    ids=["posix", "windows"],
)
def test_job_folder_is_found_under_the_mapped_directory(monkeypatch, downloads, storage):
    result = _historycheck(monkeypatch, storage, sab_directory=str(downloads))

    assert result["status"] is True
    assert result["location"] == str(downloads / JOB)
    assert result["name"] == JOB


def test_job_folder_is_found_where_sabnzbd_reports_it(monkeypatch, downloads):
    result = _historycheck(monkeypatch, str(downloads / JOB))

    assert result["status"] is True
    assert result["location"] == str(downloads / JOB)
    assert result["name"] == JOB


def test_folder_of_a_repeated_download_is_found(monkeypatch, downloads):
    """SABnzbd appends ".1" when the first download's folder still exists."""
    (downloads / JOB).rename(downloads / (JOB + ".1"))

    result = _historycheck(monkeypatch, "/sab/complete/comics/%s.1" % JOB, sab_directory=str(downloads))

    assert result["status"] is True
    assert result["location"] == str(downloads / (JOB + ".1"))


def test_folder_shared_with_other_jobs_is_not_imported(monkeypatch, downloads):
    result = _historycheck(monkeypatch, str(downloads))

    assert result["status"] == "file not found"


def test_mapped_folder_with_another_name_is_not_imported(monkeypatch, downloads):
    (downloads / "comics").mkdir()
    (downloads / "comics" / "Other Comic 002.cbz").write_bytes(b"x" * 64)

    result = _historycheck(monkeypatch, "/sab/complete/comics", sab_directory=str(downloads))

    assert result["status"] == "file not found"


def test_job_folder_reported_with_a_trailing_slash_keeps_its_name(monkeypatch, downloads):
    result = _historycheck(monkeypatch, str(downloads / JOB) + "/")

    assert result["location"] == str(downloads / JOB)
    assert result["name"] == JOB


def test_job_folder_without_a_comic_is_not_a_finished_import(monkeypatch, downloads):
    comic = downloads / JOB / "Example Comic 001 (2026).cbz"
    (downloads / JOB / "nested").mkdir()
    comic.rename(downloads / JOB / "nested" / comic.name)

    result = _historycheck(monkeypatch, str(downloads / JOB))

    assert result["status"] == "file not found"


def test_folder_named_like_a_comic_does_not_count_as_one(monkeypatch, downloads):
    comic = downloads / JOB / "Example Comic 001 (2026).cbz"
    (downloads / JOB / "archive.cbz").mkdir()
    comic.rename(downloads / JOB / "archive.cbz" / comic.name)

    result = _historycheck(monkeypatch, str(downloads / JOB))

    assert result["status"] == "file not found"


def test_missing_job_folder_is_reported_as_not_found(monkeypatch, tmp_path):
    result = _historycheck(monkeypatch, "/sab/complete/comics/" + JOB, sab_directory=str(tmp_path))

    assert result["status"] == "file not found"


def test_file_storage_is_still_reported_as_its_folder_and_name(monkeypatch, downloads):
    comic = downloads / JOB / "Example Comic 001 (2026).cbz"

    result = _historycheck(monkeypatch, str(comic))

    assert result["location"] == str(downloads / JOB)
    assert result["name"] == comic.name


@pytest.mark.parametrize(
    "reported, opened",
    [("/sab/complete/comics/%s.1" % JOB, JOB + ".1"), ("/sab/complete/comics/" + JOB, JOB), ("", JOB), ("/sab/", JOB)],
    ids=["repeated", "first", "none", "no-name"],
)
def test_reported_folder_is_opened_before_one_named_like_the_release(downloads, reported, opened):
    (downloads / (JOB + ".1")).mkdir()
    context = PostProcessInputContext(
        nzb_name=JOB,
        nzb_folder=reported,
        module="",
        ddl=False,
        use_sabnzbd=True,
        use_nzbget=False,
        sab_direct_unpack=True,
        sab_directory=str(downloads),
        nzbget_directory=None,
        nzbget_category=None,
    )

    assert PostProcessInputStage().resolve(context) == PostProcessInputResult(str(downloads / opened))
