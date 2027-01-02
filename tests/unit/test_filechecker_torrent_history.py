#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Folder scans read the processed torrent history only for eligible archives."""

import os
from types import SimpleNamespace

import pytest

from comicarr.app.common import configured
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import issues, snatched
from comicarr.app.library import filechecker
from comicarr.app.library.filechecker import FileChecker
from tests.query_count import count_statements


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setattr(
        runtime.current(), "config", SimpleNamespace(ENABLE_TORRENTS=True, IGNORE_SEARCH_WORDS=[".pdf"])
    )
    db.shutdown_engine()
    engine = db.get_engine()
    issues.create(engine)
    snatched.create(engine)
    path = tmp_path / "incoming"
    path.mkdir()
    yield path, engine
    db.shutdown_engine()


def test_scan_skips_torrent_history_without_an_eligible_archive(folder):
    path, engine = folder
    checker = FileChecker(pp_mode=True)
    with count_statements(engine) as sql:
        assert checker.traverse_directories(str(path)) == []
        (path / ".AppleDouble").mkdir()
        for name in ["readme.txt", "ignored.pdf", "._comic.cbz", ".AppleDouble/comic.cbr"]:
            (path / name).write_bytes(b"data")
        assert checker.traverse_directories(str(path)) == []
    assert sql.count == 0


def test_scan_reuses_even_empty_history_and_sees_new_matches_on_next_scan(folder):
    path, engine = folder
    (path / "sub").mkdir()
    archive = path / "one.CBZ"
    archive.write_bytes(b"one")
    (path / "sub" / "two.cb7").write_bytes(b"two")
    (path / "zero.cbr").touch()
    checker = FileChecker(pp_mode=True)
    with count_statements(engine) as sql:
        files = checker.traverse_directories(str(path))
    assert {item["filename"] for item in files} == {"one.CBZ", "two.cb7"}
    assert sql.count == 1

    with engine.begin() as conn:
        conn.execute(issues.insert(), {"IssueID": "1", "Status": "Downloaded"})
        conn.execute(
            snatched.insert(),
            [
                {"IssueID": "1", "Status": status, "crc": configured.crc(str(archive))}
                for status in ("Snatched", "Post-Processed")
            ],
        )
    with count_statements(engine) as sql:
        assert checker.traverse_directories(str(path)) == [
            {"directory": str(path / "sub"), "filename": "two.cb7", "comicsize": 3}
        ]
    assert sql.count == 1


@pytest.mark.parametrize(("torrents", "postprocess"), [(False, True), (True, False)])
def test_scan_without_torrent_checks_never_reads_history(folder, torrents, postprocess):
    path, engine = folder
    runtime.current().config.ENABLE_TORRENTS = torrents
    (path / "comic.cbz").write_bytes(b"comic")
    with count_statements(engine) as sql:
        assert len(FileChecker(pp_mode=postprocess).traverse_directories(str(path))) == 1
    assert sql.count == 0


@pytest.mark.parametrize("torrents", [False, True])
def test_one_bad_file_does_not_end_the_scan_of_a_downloads_folder(folder, monkeypatch, torrents):
    path, _ = folder
    monkeypatch.setattr(runtime.current().config, "ENABLE_TORRENTS", torrents)
    warnings = []
    monkeypatch.setattr(filechecker.logger, "warn", warnings.append)
    for place in (path, path / "sub"):
        place.mkdir(exist_ok=True)
        (place / "good.cbz").write_bytes(b"good")
        (place / "gone.cbz").symlink_to(path / "nowhere")
        try:
            with open(os.path.join(os.fsencode(place), b"\xdcbel 001.cbz"), "wb") as f:
                f.write(b"latin-1 name")
        except OSError:
            pytest.skip("this filesystem takes UTF-8 names only")

    found = FileChecker(pp_mode=True, skip_bad=True).traverse_directories(str(path))

    assert [(item["directory"], item["filename"]) for item in found] == [
        (None, "good.cbz"),
        (str(path / "sub"), "good.cbz"),
    ]
    assert len(warnings) == 4
    for line in warnings:
        line.encode("utf-8")


def test_a_scan_names_the_first_of_many_bad_files_and_counts_the_rest(folder, monkeypatch):
    path, _ = folder
    warnings = []
    monkeypatch.setattr(filechecker.logger, "warn", warnings.append)
    for number in range(40):
        (path / ("gone %d.cbz" % number)).symlink_to(path / "nowhere")

    assert FileChecker(pp_mode=True, skip_bad=True).traverse_directories(str(path)) == []

    assert len(warnings) == 6
    assert warnings[-1] == "Skipping 35 more files for such reasons"


@pytest.mark.parametrize("pp_mode", [False, True])
def test_an_unreadable_file_still_ends_the_scan_of_a_library_or_one_download(folder, pp_mode):
    path, _ = folder
    (path / "sub").mkdir()
    (path / "sub" / "gone.cbz").symlink_to(path / "nowhere")

    with pytest.raises(OSError):
        FileChecker(pp_mode=pp_mode).traverse_directories(str(path))
