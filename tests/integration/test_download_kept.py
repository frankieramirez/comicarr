#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


"""A finished download that Comicarr can read but not remove is imported once, and Activity says that it stays."""

import errno
import os

import pytest
from sqlalchemy import select

from comicarr.app.common import placement
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import activity_events, comics, issues
from comicarr.app.downloads import postprocessing
from tests.fakes import pipeline
from tests.integration.test_left_behind import SECOND, sab  # noqa: F401


@pytest.fixture
def refused(sab, monkeypatch):  # noqa: F811
    """Nothing in the finished folder can be renamed away or removed, as for the files of another user."""

    def guard(name):
        real = getattr(os, name)

        def call(path, *args, **kwargs):
            if os.fspath(path).startswith(str(sab.finished)):
                raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, call)

    for name in ("rename", "unlink", "remove", "rmdir"):
        guard(name)
    # The app sets this one at its start.
    monkeypatch.setattr(runtime.current().config, "DUPECONSTRAINT", "filesize")
    copies = []
    real_copy = placement._copy2_whole
    monkeypatch.setattr(placement, "_copy2_whole", lambda *paths: copies.append(paths) or real_copy(*paths))
    sab.copies = copies
    return sab


def _imports():
    rows = db.select_all(
        select(activity_events).where(activity_events.c.activity == "import", activity_events.c.status == "succeeded")
    )
    return [(row["reason_code"], row["reason_detail"]) for row in rows]


def test_the_comic_is_imported_at_the_first_scan_and_never_copied_again(refused):
    [path] = refused.lands(refused.grab(), pipeline.FILENAME)

    refused.scan()
    assert refused.status() == "Downloaded"
    refused.scan(times=20)
    refused.sweep()
    refused.restart()

    assert refused.placed() == [pipeline.FILENAME]
    assert len(refused.copies) == 1
    assert path.is_file()
    assert refused.told() == []


def test_activity_says_once_that_the_download_stays(refused):
    [path] = refused.lands(refused.grab(), pipeline.FILENAME)

    refused.scan(times=5)

    said = [detail for code, detail in _imports() if code == "download_not_removed"]
    assert said == [str(path)]


def test_a_second_comic_of_the_same_folder_still_comes_in(refused):
    folder = refused.finished / "comics" / pipeline.RELEASE
    refused.lands(refused.grab(), pipeline.FILENAME)
    refused.scan()
    refused.want(SECOND)
    pipeline.write_download(folder / pipeline.FILENAME.replace("001", "002"))

    refused.scan(times=3)

    assert (refused.status(), refused.status(SECOND)) == ("Downloaded", "Downloaded")
    assert len(refused.placed()) == 2
    assert len(refused.copies) == 2


def test_a_manga_volume_is_imported_and_said_to_stay(refused, tmp_path, monkeypatch):
    root = tmp_path / "manga" / pipeline.MANGA_SERIES
    root.mkdir(parents=True)
    monkeypatch.setattr(runtime.current().config, "MANGA_DESTINATION_DIR", str(root.parent))
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.manga_series_row(root)))
        for row in pipeline.manga_chapter_rows():
            conn.execute(issues.insert().values(**row))
    folder = refused.finished / "comics" / "Sakamoto.Days.c009"
    path = pipeline.write_download(folder / "Sakamoto Days c009.cbz")

    postprocessing.run(
        {
            "nzb_name": folder.name,
            "nzb_folder": str(folder),
            "issueid": pipeline.manga_chapter_id("9"),
            "comicid": pipeline.MANGA_ID,
            "apicall": True,
        }
    )

    assert refused.status(pipeline.manga_chapter_id("9")) == "Downloaded"
    assert (root / path.name).is_file()
    assert path.is_file()
    assert _imports() == [("download_not_removed", str(path))]
