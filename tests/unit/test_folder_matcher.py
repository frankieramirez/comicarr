#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""What the folder matcher finds in a manual folder scan.

Each scenario puts files in a folder and asks which library issue, story-arc
issue or one-off each one belongs to. The expected matches were recorded from
``PostProcessor.Process()`` before it was split into a matching function and
the pipeline, so they pin the inherited rules rather than describe new ones.
"""

import datetime
import logging
import os
import pathlib
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata, nzblog, storyarcs, weekly
from comicarr.app.downloads import service as downloads_service
from comicarr.app.library import filechecker
from tests.fakes import folder_request, pipeline


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
            CHECK_FOLDER=None,
            ANNUALS_ON=True,
            FILE_OPTS="copy",
            ENABLE_META=False,
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
            STORYARCDIR=False,
            COPY2ARCDIR=False,
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _s: None),
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    yield tmp_path
    db.shutdown_engine()


@pytest.fixture
def library(tmp_path):
    series_root = tmp_path / "library" / "Absolute Batman (2024)"
    series_root.mkdir(parents=True)
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.comic_series_row(series_root)))
        conn.execute(issues.insert().values(**pipeline.comic_issue_row()))
    return series_root


def _download(tmp_path, name):
    return pipeline.write_download(tmp_path / "downloads" / name)


def _scan(folder):
    """The matches a manual scan of ``folder`` hands on, by kind."""
    from comicarr.app.downloads import postprocess_match as postprocessor
    from comicarr.app.downloads import postprocess_pipeline

    deps = postprocessor.pipeline_deps()
    refreshed = []
    matches = postprocessor.match_folder(
        "Manual Run",
        str(folder),
        refresh_series=refreshed.extend,
        rename=lambda src, dst: postprocess_pipeline._rename(deps, src, dst),
    )
    assert matches.exit is None
    if matches.find_snatched is not None:
        matches = matches.find_snatched(matches.log)
    assert matches.exit is None
    return {
        "library": [(m.comic_id, m.issue_id, m.issue_number, m.location) for m in matches.library],
        "arc_only": [(m.issue_arc_id, m.location) for m in matches.arc_only],
        "one_off": [(s["issueid"], s["comiclocation"]) for s in matches.snatched],
    }


def test_a_library_issue_matches_its_series_and_issue(tmp_path, library):
    path = _download(tmp_path, pipeline.FILENAME)

    found = _scan(path.parent)

    assert found == {
        "library": [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(path))],
        "arc_only": [],
        "one_off": [],
    }


@pytest.mark.parametrize("stored", [-999999999, 999999999999999])
@pytest.mark.parametrize(
    "name, matched",
    [
        ("Absolute Batman #FCBD (2024).cbz", ["FCBD"]),
        ("Absolute Batman #fcbd (2024).cbz", ["FCBD"]),
        ("Absolute Batman #HC (2024).cbz", []),
        ("Absolute Batman #9.X (2024).cbz", []),
        ("Absolute Batman (2024).cbz", []),
        ("Absolute Batman v01 (2024).cbz", []),
        ("Absolute Batman 001 (2024).cbz", ["1"]),
    ],
)
def test_an_issue_without_a_number_only_takes_the_file_that_says_so(tmp_path, library, name, matched, stored):
    """Every such text has the same value as a number. An import from a file's own tags stores it as 999999999999999."""
    odd = [("a1", "FCBD"), ("a2", "One-Shot")]
    with db.get_engine().begin() as conn:
        for issue_id, number in odd:
            row = {**pipeline.comic_issue_row(), "IssueID": issue_id, "Issue_Number": number, "Int_IssueNumber": stored}
            conn.execute(issues.insert().values(**row))

    found = _scan(_download(tmp_path, name).parent)

    assert [number for _comic, _issue, number, _path in found["library"]] == matched


def test_forced_tag_does_not_replace_an_existing_download(tmp_path, library):
    original = _download(tmp_path, "Absolute Batman 001 (2024).cbz")
    tagged = _download(tmp_path, "Absolute Batman 001 (2024) [__523814__].cbz")
    with zipfile.ZipFile(tagged, "a") as archive:
        archive.writestr("other.jpg", b"different edition")
    before = {path: path.read_bytes() for path in (original, tagged)}

    found = _scan(original.parent)

    assert {path: path.read_bytes() for path in before} == before
    assert found["library"] == [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(original))]


def test_forced_tag_is_removed_when_the_destination_is_free(tmp_path, library):
    tagged = _download(tmp_path, "Absolute Batman 001 (2024) [__523814__].cbz")
    original = tagged.read_bytes()
    target = tagged.with_name("Absolute Batman 001 (2024).cbz")

    found = _scan(tagged.parent)

    assert found["library"] == [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(target))]
    assert not tagged.exists()
    assert target.read_bytes() == original


@pytest.mark.parametrize("collision", [True, False])
def test_direct_folder_preserves_its_directory_when_stripping_a_tag(tmp_path, library, collision):
    from comicarr.app.downloads import postprocess_match, postprocess_pipeline

    tagged = _download(tmp_path, "Absolute Batman 001 (2024) [__523814__].cbz")
    original = tagged.read_bytes()
    target = tagged.with_name("Absolute Batman 001 (2024).cbz")
    if collision:
        target.write_bytes(b"different edition")
    deps = postprocess_match.pipeline_deps()
    found = postprocess_match.match_folder(
        tagged.name,
        str(tagged.parent),
        issueid=pipeline.ISSUE_ID,
        apicall=True,
        refresh_series=list().extend,
        rename=lambda src, dst: postprocess_pipeline._rename(deps, src, dst),
    )

    assert found.nzb_folder == str(tagged.parent)
    if collision:
        assert not found.library
        assert target.read_bytes() == b"different edition"
        assert tagged.read_bytes() == original
    else:
        assert [(m.issue_id, m.location) for m in found.library] == [(pipeline.ISSUE_ID, str(target))]
        assert target.read_bytes() == original
        assert not tagged.exists()


def test_forced_rename_refuses_a_destination_created_after_the_check(tmp_path):
    from comicarr.app.downloads.postprocess_match import pipeline_deps
    from comicarr.app.downloads.postprocess_pipeline import _rename

    source = tmp_path / "source.cbz"
    target = tmp_path / "target.cbz"
    source.write_bytes(b"incoming")
    target.write_bytes(b"original")
    with pytest.raises(OSError):
        _rename(pipeline_deps(), source, target)
    assert source.read_bytes() == b"incoming"
    assert target.read_bytes() == b"original"


def test_manga_chapter_cannot_fall_back_to_another_chapter_in_its_volume():
    from comicarr.app.downloads.postprocess_pipeline import match_manga_issue
    from comicarr.app.manga.manga_parser import parse_manga_filename

    with db.get_engine().begin() as conn:
        conn.execute(
            issues.insert().values(
                IssueID="six", ComicID="series", Issue_Number="6", ChapterNumber="6", VolumeNumber="1", Status="Wanted"
            )
        )

    assert match_manga_issue("series", parse_manga_filename("Series v1 c7.cbz")) is None
    assert match_manga_issue("series", parse_manga_filename("Series v1 c6.cbz"))["IssueID"] == "six"
    assert match_manga_issue("series", {"volume_number": 1})["IssueID"] == "six"


def test_an_annual_matches_the_annual_row(tmp_path, library):
    with db.get_engine().begin() as conn:
        conn.execute(
            annuals.insert().values(
                IssueID="annual-1",
                ComicID=pipeline.COMIC_ID,
                ReleaseComicID="annual-series",
                ReleaseComicName="Absolute Batman Annual",
                ComicName="Absolute Batman Annual",
                Issue_Number="1",
                Int_IssueNumber=1000,
                Status="Wanted",
                ReleaseDate="2024-10-09",
                IssueDate="2024-12-01",
            )
        )
    path = _download(tmp_path, "Absolute Batman Annual 001 (2024).cbz")

    found = _scan(path.parent)

    assert found == {
        "library": [(pipeline.COMIC_ID, "annual-1", "1", str(path))],
        "arc_only": [],
        "one_off": [],
    }


def test_a_file_for_no_watched_series_matches_nothing(tmp_path, library):
    path = _download(tmp_path, "Saga 054 (2018).cbz")

    found = _scan(path.parent)

    assert found == {"library": [], "arc_only": [], "one_off": []}


def test_an_owned_issue_still_matches_so_the_duplicate_check_can_see_it(tmp_path, library):
    owned = library / pipeline.FILENAME
    pipeline.write_download(owned)
    with db.get_engine().begin() as conn:
        conn.execute(
            issues.update()
            .where(issues.c.IssueID == pipeline.ISSUE_ID)
            .values(Status="Downloaded", Location=pipeline.FILENAME, ComicSize=str(owned.stat().st_size))
        )
    path = _download(tmp_path, pipeline.FILENAME)

    found = _scan(path.parent)

    assert found == {
        "library": [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(path))],
        "arc_only": [],
        "one_off": [],
    }


@pytest.fixture
def full_reads(monkeypatch):
    """The files read from start to finish, in order."""
    from comicarr.app.downloads import service

    monkeypatch.setattr(runtime.current(), "passed_file_checks", {})
    read = []
    check = service.check_file_condition
    monkeypatch.setattr(
        service, "check_file_condition", lambda path: read.append(pathlib.Path(path).name) or check(path)
    )
    return read


def test_a_second_scan_reads_only_what_changed_and_matches_the_same(tmp_path, library, full_reads, caplog):
    path = _download(tmp_path, pipeline.FILENAME)
    unmatched = _download(tmp_path, "Saga 054 (2018).cbz")
    damaged = _download(tmp_path, "Saga 055 (2018).cbz")
    damaged.write_bytes(damaged.read_bytes()[:-30])

    first = _scan(path.parent)
    assert sorted(full_reads) == sorted((path.name, unmatched.name, damaged.name))
    full_reads.clear()
    second = _scan(path.parent)

    assert first == second
    assert first["library"] == [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(path))]
    assert full_reads == [damaged.name]
    assert len([m for m in caplog.messages if "failed condition check" in m and str(damaged) in m]) == 2

    path.write_bytes(path.read_bytes()[:-30])
    assert _scan(path.parent)["library"] == []


def test_a_file_in_a_watched_arc_and_no_watched_series_is_arc_only(tmp_path, library):
    with db.get_engine().begin() as conn:
        conn.execute(
            storyarcs.insert().values(
                StoryArcID="arc-1",
                IssueArcID="arc-1_issue",
                StoryArc="Zero Year",
                ComicName="Batman",
                DynamicComicName="batman",
                ComicID="other-series",
                IssueID="other-issue",
                IssueNumber="24",
                Int_IssueNumber=24000,
                IssueName="Zero Year",
                ReadingOrder=1,
                Status="Wanted",
                IssueDate="2013-10-01",
                ReleaseDate="2013-09-11",
                SeriesYear="2011",
                Publisher="DC Comics",
                IssuePublisher="DC Comics",
                IssueYEAR="2013",
                TotalIssues=12,
                Type="Print",
                Volume="v2",
                Manual=None,
            )
        )
    path = _download(tmp_path, "Batman 024 (2013).cbz")

    found = _scan(path.parent)

    assert found == {"library": [], "arc_only": [("arc-1_issue", str(path))], "one_off": []}


def test_a_manga_chapter_matches_its_chapter_row(tmp_path):
    series_root = tmp_path / "library" / pipeline.MANGA_SERIES
    series_root.mkdir(parents=True)
    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                **pipeline.manga_series_row(series_root, LatestDate="2021-01-10", intLatestIssue=10000)
            )
        )
        for row in pipeline.manga_chapter_rows():
            conn.execute(issues.insert().values(**row))
    path = _download(tmp_path, "%s c010.cbz" % pipeline.MANGA_SERIES)

    found = _scan(path.parent)

    assert found == {
        "library": [(pipeline.MANGA_ID, pipeline.manga_chapter_id("10"), "10", str(path))],
        "arc_only": [],
        "one_off": [],
    }


def _arc_row(**overrides):
    row = dict(
        StoryArcID="arc-1",
        IssueArcID="arc-1_issue",
        StoryArc="Zero Year",
        ComicName="Batman",
        DynamicComicName="batman",
        ComicID="other-series",
        IssueID="other-issue",
        IssueNumber="24",
        Int_IssueNumber=24000,
        IssueName="Zero Year",
        ReadingOrder=1,
        Status="Wanted",
        IssueDate="2013-10-01",
        ReleaseDate="2013-09-11",
        SeriesYear="2011",
        Publisher="DC Comics",
        IssuePublisher="DC Comics",
        IssueYEAR="2013",
        TotalIssues=12,
        Type="Print",
        Volume="v2",
        Manual=None,
    )
    row.update(overrides)
    return row


def _processed(folder):
    with (
        patch("comicarr.app.downloads.snatch_record.foundsearch"),
        patch("comicarr.app.notifications.service"),
    ):
        return folder_request.process("Manual Run", folder)


def test_a_manual_scan_places_a_library_match_in_its_series_folder(tmp_path, library):
    path = _download(tmp_path, pipeline.FILENAME)

    messages = _processed(path.parent)

    assert messages[-1]["mode"] == "stop"
    assert (library / pipeline.FILENAME).exists()
    row = db.select_one(select(issues).where(issues.c.IssueID == pipeline.ISSUE_ID))
    assert row["Status"] == "Downloaded"


def test_a_manual_scan_imports_the_rest_when_one_file_is_a_dead_link(tmp_path, library):
    path = _download(tmp_path, pipeline.FILENAME)
    other = path.parent / "Another Download"
    other.mkdir()
    (other / "Strange 001 (2004).cbz").symlink_to(tmp_path / "nowhere")

    _processed(path.parent)

    assert (library / pipeline.FILENAME).exists()


def test_a_manual_scan_copies_an_arc_only_file_into_its_arc_folder(tmp_path, library, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "STORYARCDIR", True)
    monkeypatch.setattr(runtime.current().config, "COPY2ARCDIR", True)
    monkeypatch.setattr(runtime.current().config, "ARC_FILEOPS", "copy", raising=False)
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**_arc_row()))
    path = _download(tmp_path, "Batman 024 (2013).cbz")

    _processed(path.parent)

    row = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == "arc-1_issue"))
    assert row["Status"] == "Downloaded"
    assert row["Location"] is not None
    placed = pathlib.Path(row["Location"])
    assert placed.exists()
    assert placed.parent != path.parent
    assert "Zero Year" in str(placed.parent)


def _damage_unseen(path):
    """Damage a page the way a failing disk does: nothing in the metadata tells."""
    content = bytearray(path.read_bytes())
    content[200:206] = b"damage"
    path.write_bytes(content)


@pytest.fixture
def blind_metadata(monkeypatch):
    from comicarr.app.downloads import service

    monkeypatch.setattr(service, "_file_identity", lambda path: "same")


@pytest.mark.parametrize("folder", ["", "a subfolder"])
@pytest.mark.parametrize("damaged", [True, False])
def test_a_file_that_waited_in_the_folder_is_read_again_before_it_is_imported(
    tmp_path, library, full_reads, blind_metadata, caplog, folder, damaged
):
    path = _download(tmp_path, pathlib.Path(folder, pipeline.FILENAME))
    _scan(tmp_path / "downloads")
    _scan(tmp_path / "downloads")
    assert full_reads == [path.name]
    if damaged:
        _damage_unseen(path)

    _processed(tmp_path / "downloads")

    assert full_reads == [path.name] * 2
    row = db.select_one(select(issues).where(issues.c.IssueID == pipeline.ISSUE_ID))
    if damaged:
        assert list(library.iterdir()) == []
        assert row["Status"] == "Wanted"
        assert "CRC Check: File %s failed condition check (CRC error in file 001.jpg.).  Ignoring file." % path in (
            caplog.messages
        )
        assert _scan(tmp_path / "downloads")["library"] == []
    else:
        assert (library / pipeline.FILENAME).read_bytes() == path.read_bytes()
        assert row["Status"] == "Downloaded"


def test_a_damaged_file_does_not_push_out_the_copy_in_the_library(
    tmp_path, library, full_reads, blind_metadata, monkeypatch
):
    dump = tmp_path / "duplicates"
    monkeypatch.setattr(runtime.current().config, "FILE_OPTS", "move")
    monkeypatch.setattr(runtime.current().config, "DDUMP", True)
    monkeypatch.setattr(runtime.current().config, "DUPLICATE_DUMP", str(dump))
    monkeypatch.setattr(runtime.current().config, "DUPECONSTRAINT", "filesize")
    owned = library / pipeline.FILENAME
    owned.write_bytes(b"smaller")
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(Status="Downloaded", Location=pipeline.FILENAME, ComicSize="7"))
    path = _download(tmp_path, pipeline.FILENAME)
    _scan(path.parent)
    _damage_unseen(path)

    _processed(path.parent)

    assert owned.read_bytes() == b"smaller"
    assert path.exists() and not dump.exists()


def test_a_damaged_arc_only_file_is_not_copied(tmp_path, library, full_reads, blind_metadata, monkeypatch):
    _arc_folder_config(monkeypatch)
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**_arc_row()))
    path = _download(tmp_path, "Batman 024 (2013).cbz")
    _scan(path.parent)
    _damage_unseen(path)

    _processed(path.parent)

    assert _arc_row_for("arc-1_issue")["Status"] == "Wanted"
    assert [p for p in (tmp_path / "library").rglob("*") if p.is_file()] == []


def test_a_damaged_one_off_is_not_moved(tmp_path, monkeypatch):
    from comicarr.app.downloads import postprocess_match, postprocess_pipeline

    good, bad = (str(_download(tmp_path, name)) for name in ("good.cbz", "bad.cbz"))
    _damage_unseen(pathlib.Path(bad))
    processed = []
    monkeypatch.setattr(
        postprocess_pipeline,
        "process_snatched_match",
        lambda run, deps, tinfo: processed.append(tinfo["comiclocation"]),
    )
    matches = postprocess_match.FolderMatches(
        library=(),
        arc_only=(),
        snatched=({"comiclocation": bad}, {"comiclocation": good}, {"comiclocation": None}),
        exit=None,
        nzb_folder=str(tmp_path),
        issue_id=None,
        issue_arc_id=None,
        comic_id=None,
        log="",
        unread=frozenset((good, bad)),
    )

    postprocess_pipeline.process_folder_matches(folder_request.folder_run("Manual Run", tmp_path), None, matches)

    assert processed == [good, None]


@pytest.mark.parametrize("tag", ["", " [__%s__]" % pipeline.ISSUE_ID])
def test_a_download_is_read_once_when_it_is_imported_on_arrival(tmp_path, library, full_reads, caplog, tag):
    path = _download(tmp_path, "Absolute Batman 001 (2024)%s.cbz" % tag)

    _direct(path, caplog)

    assert (library / pipeline.FILENAME).exists()
    assert full_reads == [path.name]


def test_a_new_file_is_read_once_when_a_folder_scan_imports_it(tmp_path, library, full_reads):
    path = _download(tmp_path, pipeline.FILENAME)

    _processed(path.parent)

    assert (library / pipeline.FILENAME).exists()
    assert full_reads == [path.name]


def test_a_tagged_file_is_always_read_because_it_is_renamed(tmp_path, library, full_reads, blind_metadata):
    path = _download(tmp_path, "Absolute Batman 001 (2024) [__%s__].cbz" % pipeline.ISSUE_ID)
    runtime.current().passed_file_checks[str(path)] = "same"
    _damage_unseen(path)

    _processed(path.parent)

    assert full_reads == [path.name]
    assert list(library.iterdir()) == []


def _direct(path, caplog):
    """A direct run for the library issue, as the API or an import queues it."""
    with (
        patch("comicarr.app.downloads.snatch_record.foundsearch"),
        patch("comicarr.app.notifications.service"),
        caplog.at_level(logging.INFO, logger="comicarr"),
    ):
        return folder_request.process(
            path.name, path.parent, pipeline.ISSUE_ID, comicid=pipeline.COMIC_ID, apicall=True
        )


def _level_of_no_files(name, folder, caplog):
    from comicarr.app.downloads import postprocess_match

    with caplog.at_level(logging.INFO, logger="comicarr"):
        postprocess_match.match_folder(
            name, str(folder), comicid=pipeline.COMIC_ID, apicall=True, refresh_series=None, rename=None
        )
    return [r.levelname for r in caplog.records if "no files located" in r.getMessage()]


@pytest.mark.parametrize(("name", "level"), [("Manual Run", "INFO"), ("Absolute Batman Pack", "WARNING")])
def test_an_empty_folder_is_a_warning_only_for_a_named_download(tmp_path, library, caplog, name, level):
    folder = tmp_path / "done"
    folder.mkdir()

    assert _level_of_no_files(name, folder, caplog) == [level]


@pytest.mark.parametrize(
    "left",
    ["Saga 060 (2022)/saga.part01.rar", "Saga 060 (2022).zip", "One Piece v100.epub", "Saga 060 (2022).cbz"],
)
def test_a_scan_that_finds_files_but_no_comic_warns(tmp_path, library, caplog, left):
    path = tmp_path / "done" / left
    path.parent.mkdir(parents=True)
    path.write_bytes(b"" if left.endswith(".cbz") else b"x" * 100)

    assert _level_of_no_files("Manual Run", tmp_path / "done", caplog) == ["WARNING"]


def test_a_scan_that_may_not_read_a_folder_warns(tmp_path, library, caplog, monkeypatch):
    """The folders are refused here and not by their rights, which root does not have to keep."""
    (tmp_path / "done" / "Saga 060 (2022)").mkdir(parents=True)
    (tmp_path / "done" / "Saga 060 (2022)" / "Saga 060 (2022).cbz").write_bytes(b"x" * 100)
    real = os.scandir
    refused = "Saga 060 (2022)"

    def scandir(path="."):
        if str(path).endswith(refused):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    assert _level_of_no_files("Manual Run", tmp_path / "done", caplog) == ["WARNING"]


def test_a_scan_of_a_folder_that_is_not_there_warns(tmp_path, library, caplog):
    assert _level_of_no_files("Manual Run", tmp_path / "gone", caplog) == ["WARNING"]


def test_a_direct_run_that_matches_nothing_says_so(tmp_path, library, caplog):
    path = _download(tmp_path, "Detective Comics 027 (1939).cbz")

    messages = _direct(path, caplog)

    assert [(m["mode"], m["unmatched"]) for m in messages] == [("stop", True)]
    assert "[POST-PROCESSING] No matches for %s ... exiting." % path.name in caplog.messages
    assert path.exists()


def test_a_direct_run_that_matches_does_not_report_no_matches(tmp_path, library, caplog):
    path = _download(tmp_path, pipeline.FILENAME)

    _direct(path, caplog)

    assert (library / pipeline.FILENAME).exists()
    assert "No matches" not in caplog.text


def test_only_the_facade_imports_the_folder_matcher_module():
    import ast

    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / "comicarr" / "app" / "downloads" / "postprocess_match.py").read_text(encoding="utf-8")
    assert "class PostProcessor" not in source
    assert "class FolderCheck" not in source
    importers = set()
    for path in (root / "comicarr").rglob("*.py"):
        if "_vendor" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import) and any(
                a.name == "comicarr.app.downloads.postprocess_match" for a in node.names
            ):
                importers.add(path.relative_to(root).as_posix())
            elif isinstance(node, ast.ImportFrom) and (
                node.module == "comicarr.app.downloads.postprocess_match"
                or (node.module == "comicarr.app.downloads" and any(a.name == "postprocess_match" for a in node.names))
            ):
                importers.add(path.relative_to(root).as_posix())
    assert importers == {"comicarr/app/downloads/postprocessing.py"}


def test_the_snatch_lookup_runs_after_the_arc_only_files_are_placed(tmp_path, monkeypatch):
    """Placing an arc-only file can complete its snatch, so the lookup waits."""
    from comicarr.app.downloads import postprocess_match as postprocessor
    from comicarr.app.downloads import postprocess_pipeline

    order = []
    monkeypatch.setattr(postprocess_pipeline, "place_arc_only_matches", lambda run, deps, arc_only: order.append("arc"))
    monkeypatch.setattr(
        postprocess_pipeline, "dispatch_library_matches", lambda run, deps, library, arc_only: order.append("library")
    )

    def matched(**fields):
        values = dict(
            library=(),
            arc_only=(),
            snatched=(),
            exit=None,
            nzb_folder=str(tmp_path),
            issue_id=None,
            issue_arc_id=None,
            comic_id=None,
            log="matched\n",
        )
        values.update(fields)
        return postprocessor.FolderMatches(**values)

    def find_snatched(log):
        order.append("snatch")
        return matched(log=log + "looked up\n")

    run = folder_request.folder_run("Manual Run", tmp_path)
    run.log = "matched\n"
    run.narrate("placed")
    postprocess_pipeline.process_folder_matches(run, None, matched(find_snatched=find_snatched))

    assert order == ["arc", "snatch", "library"]
    assert run.log == "matched\nplaced\nlooked up\n"


def _arc_folder_config(monkeypatch):
    monkeypatch.setattr(runtime.current().config, "STORYARCDIR", True)
    monkeypatch.setattr(runtime.current().config, "COPY2ARCDIR", True)
    monkeypatch.setattr(runtime.current().config, "ARC_FILEOPS", "copy", raising=False)


def _arc_row_for(issue_arc_id):
    return db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == issue_arc_id))


def test_an_arc_only_file_whose_tagging_fails_is_still_copied(tmp_path, library, monkeypatch):
    from comicarr.app.downloads import postprocess_match as postprocessor

    _arc_folder_config(monkeypatch)
    monkeypatch.setattr(runtime.current().config, "ENABLE_META", True)
    monkeypatch.setattr(postprocessor, "_tag_file", lambda *a, **k: "fail")
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**_arc_row()))
    path = _download(tmp_path, "Batman 024 (2013).cbz")

    _processed(path.parent)

    row = _arc_row_for("arc-1_issue")
    assert row["Status"] == "Downloaded"
    assert pathlib.Path(row["Location"]).read_bytes() == path.read_bytes()


def test_two_arc_only_files_are_each_copied_from_their_own_source(tmp_path, library, monkeypatch):
    _arc_folder_config(monkeypatch)
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**_arc_row()))
        conn.execute(
            storyarcs.insert().values(
                **_arc_row(
                    IssueArcID="arc-1_issue2",
                    IssueID="other-issue-25",
                    IssueNumber="25",
                    Int_IssueNumber=25000,
                    ReadingOrder=2,
                    IssueDate="2013-11-01",
                )
            )
        )
    first = _download(tmp_path, "Batman 024 (2013).cbz")
    second = _download(tmp_path, "Batman 025 (2013).cbz")
    second.write_bytes(second.read_bytes() + b"second")

    _processed(first.parent)

    placed = {key: pathlib.Path(_arc_row_for(key)["Location"]) for key in ("arc-1_issue", "arc-1_issue2")}
    assert placed["arc-1_issue"] != placed["arc-1_issue2"]
    assert placed["arc-1_issue"].read_bytes() == first.read_bytes()
    assert placed["arc-1_issue2"].read_bytes() == second.read_bytes()


def test_the_arc_row_is_written_before_its_journal_row_reaches_moved(tmp_path, library, monkeypatch):
    """Recovery finishes a ``moved`` arc row without copying again."""
    from comicarr.app.downloads import journal

    _arc_folder_config(monkeypatch)
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**_arc_row()))
    path = _download(tmp_path, "Batman 024 (2013).cbz")
    seen = []
    real_transition = journal.record_transition

    def record_transition(key, stage, **kwargs):
        if stage in (journal.MOVED, journal.POST_PROCESSED) and kwargs.get("payload", {}).get("issuearcid"):
            seen.append((stage, _arc_row_for("arc-1_issue")["Status"]))
        return real_transition(key, stage, **kwargs)

    monkeypatch.setattr(journal, "record_transition", record_transition)

    _processed(path.parent)

    assert (journal.MOVED, "Downloaded") in seen
    assert all(status == "Downloaded" for _stage, status in seen)


MANGA_ID = "md-00000000-0000-4000-8000-000000000001"


def _manga_series(tmp_path, *, name, dynamic_name):
    series_root = tmp_path / "manga" / name
    series_root.mkdir(parents=True)
    row = pipeline.comic_series_row(series_root)
    row.update(
        ComicID=MANGA_ID,
        ComicName=name,
        ComicSortName=name,
        ComicName_Filesafe=name,
        DynamicComicName=dynamic_name,
        ComicPublisher="Example Press",
        ComicPublished="Continuing",
        Type="Manga",
        ContentType="manga",
        LatestIssue="12",
        intLatestIssue=12,
        Total=12,
    )
    issue = pipeline.comic_issue_row()
    issue.update(
        IssueID="%s-ch12" % MANGA_ID,
        ComicID=MANGA_ID,
        ComicName=name,
        Issue_Number="12",
        Int_IssueNumber=12000,
        ChapterNumber="12",
        Status="Snatched",
    )
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**row))
        conn.execute(issues.insert().values(**issue))


@pytest.mark.parametrize(
    "name, stored_key",
    [
        ("Moon Garden", "moon garden"),
        ("Sand and Sky", "sand and sky"),
    ],
)
def test_a_manga_chapter_matches_a_series_stored_with_the_old_lookup_key(tmp_path, name, stored_key):
    _manga_series(tmp_path, name=name, dynamic_name=stored_key)
    path = _download(tmp_path, "%s 12.cbz" % name)

    found = _scan(path.parent)

    assert found["library"] == [(MANGA_ID, "%s-ch12" % MANGA_ID, "12", str(path))]


def test_a_manga_chapter_matches_a_series_stored_with_the_shared_lookup_key(tmp_path):
    from comicarr.app.library import filechecker

    _manga_series(tmp_path, name="Sand and Sky", dynamic_name=filechecker.dynamic_series_key("Sand and Sky"))
    path = _download(tmp_path, "Sand and Sky 12.cbz")

    found = _scan(path.parent)

    assert found["library"] == [(MANGA_ID, "%s-ch12" % MANGA_ID, "12", str(path))]


@pytest.mark.parametrize(
    "filename",
    [
        "Moon Garden Chapter 012.cbz",
        "Moon Garden - Chapter 12.cbz",
        "Moon Garden Ch.012.cbz",
        "Moon Garden Ch 12.cbz",
        "Moon Garden c012.cbz",
    ],
)
def test_a_manga_chapter_matches_with_the_word_for_chapter_in_its_name(tmp_path, filename):
    _manga_series(tmp_path, name="Moon Garden", dynamic_name="moongarden")
    path = _download(tmp_path, filename)

    found = _scan(path.parent)

    assert found["library"] == [(MANGA_ID, "%s-ch12" % MANGA_ID, "12", str(path))]


def test_a_chapter_file_matches_a_manga_by_its_alternate_name(tmp_path):
    _manga_series(tmp_path, name="Moon Garden", dynamic_name="moongarden")
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == MANGA_ID).values(AlternateSearch="Tsuki no Niwa"))
    path = _download(tmp_path, "Tsuki no Niwa Chapter 012.cbz")

    found = _scan(path.parent)

    assert found["library"] == [(MANGA_ID, "%s-ch12" % MANGA_ID, "12", str(path))]


def test_a_series_whose_title_ends_in_chapter_keeps_its_files(tmp_path):
    _manga_series(tmp_path, name="The Final Chapter", dynamic_name="finalchapter")
    with db.get_engine().begin() as conn:
        other = dict(conn.execute(select(comics)).mappings().one(), ComicID="md-other", ComicName="The Final")
        conn.execute(comics.insert().values(**{**other, "DynamicComicName": "final"}))
    path = _download(tmp_path, "The Final Chapter 012.cbz")

    found = _scan(path.parent)

    assert found["library"] == [(MANGA_ID, "%s-ch12" % MANGA_ID, "12", str(path))]


def test_the_word_for_chapter_is_left_in_the_name_for_a_comic(tmp_path, library):
    path = _download(tmp_path, pipeline.FILENAME.replace(" 0", " Chapter 0", 1))
    assert "Chapter" in path.name

    assert _scan(path.parent)["library"] == []


def test_the_old_lookup_key_fallback_only_considers_manga(tmp_path, library):
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == pipeline.COMIC_ID).values(DynamicComicName="stale key"))
    path = _download(tmp_path, pipeline.FILENAME)

    found = _scan(path.parent)

    assert found["library"] == []


def test_a_snatched_download_that_is_placed_does_not_report_no_matches(tmp_path, library, caplog):
    with db.get_engine().begin() as conn:
        conn.execute(
            nzblog.insert().values(IssueID=pipeline.ISSUE_ID, NZBName=pipeline.RELEASE, PROVIDER=pipeline.INDEXER)
        )
    path = _download(tmp_path, pipeline.FILENAME)

    with (
        patch("comicarr.app.downloads.snatch_record.foundsearch"),
        patch("comicarr.app.notifications.service"),
        caplog.at_level(logging.INFO, logger="comicarr"),
    ):
        folder_request.process(pipeline.RELEASE, path.parent)

    assert (library / pipeline.FILENAME).exists()
    assert "No matches" not in caplog.text


def _clear_issue_dates(**dates):
    values = {"ReleaseDate": None, "DigitalDate": None, "IssueDate": None, **dates}
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == pipeline.ISSUE_ID).values(**values))


@pytest.mark.parametrize(
    "dates",
    [
        {},
        {"ReleaseDate": "0000-00-00", "IssueDate": "0000-00-00"},
        {"ReleaseDate": "", "DigitalDate": "", "IssueDate": ""},
        {"DigitalDate": "2024-10-09"},
    ],
    ids=["all-null", "placeholders", "empty-strings", "digital-only"],
)
def test_a_library_issue_with_no_usable_dates_still_matches(tmp_path, library, dates):
    """#1620: a row with NULL dates aborted the scan of the whole folder."""
    _clear_issue_dates(**dates)
    path = _download(tmp_path, pipeline.FILENAME)

    found = _scan(path.parent)

    assert found == {
        "library": [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(path))],
        "arc_only": [],
        "one_off": [],
    }


@pytest.mark.parametrize(
    ("volume", "matched"),
    [("v1", True), ("v2", False)],
    ids=["only-volume", "later-volume"],
)
def test_an_arc_issue_with_no_dates_matches_only_as_the_lone_volume(tmp_path, library, volume, matched):
    """With no date to check the filename's year against, only a lone volume settles it."""
    row = _arc_row(IssueDate=None, ReleaseDate=None, DigitalDate=None, Volume=volume)
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**row))
    path = _download(tmp_path, "Batman 024 (2013).cbz")

    found = _scan(path.parent)

    arc_only = [("arc-1_issue", str(path))] if matched else []
    assert found == {"library": [], "arc_only": arc_only, "one_off": []}


def test_a_series_with_no_latest_date_still_matches_a_dated_issue(tmp_path, library):
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == pipeline.COMIC_ID).values(LatestDate=None))
    path = _download(tmp_path, pipeline.FILENAME)

    found = _scan(path.parent)

    assert found["library"] == [(pipeline.COMIC_ID, pipeline.ISSUE_ID, "1", str(path))]


def _annual_row(issue_id, name, year, **values):
    return {
        "IssueID": issue_id,
        "ComicID": pipeline.COMIC_ID,
        "ReleaseComicID": "series-%s" % issue_id,
        "ReleaseComicName": name,
        "ComicName": name,
        "Issue_Number": "1",
        "Int_IssueNumber": 1000,
        "IssueDate": "%s-06-01" % year,
        "ReleaseDate": "%s-06-01" % year,
        "Deleted": 0,
        **values,
    }


@pytest.fixture
def yearly_annuals(library):
    with db.get_engine().begin() as conn:
        conn.execute(
            annuals.insert(),
            [
                _annual_row("annual-plain", "Absolute Batman Annual", 2024),
                _annual_row("annual-2025", "Absolute Batman 2025 Annual", 2025),
                _annual_row("annual-2026", "Absolute Batman Annual 2026", 2026),
                _annual_row("annual-2027", "Absolute Batman 2027 Annual", 2027, Deleted=1),
            ],
        )


@pytest.mark.parametrize(
    ("name", "issue_id"),
    [
        ("Absolute Batman Annual 001 (2024).cbz", "annual-plain"),
        ("Absolute Batman 2025 Annual 001 (2025).cbz", "annual-2025"),
        ("Absolute Batman Annual 2026 001 (2026).cbz", "annual-2026"),
        ("Absolute Batman 2025 Annual 001.cbz", "annual-2025"),
    ],
)
def test_an_annual_with_its_year_in_the_title_is_filed_under_its_series(tmp_path, yearly_annuals, name, issue_id):
    path = _download(tmp_path, name)

    assert _scan(path.parent)["library"] == [(pipeline.COMIC_ID, issue_id, "1", str(path))]


@pytest.mark.parametrize("on_the_pull_list", ["Absolute Batman 2025 Annual", "Absolute Batman Annual 2025"])
def test_a_yearly_annual_is_filed_while_it_is_the_last_of_its_series_on_the_pull_list(
    tmp_path, yearly_annuals, on_the_pull_list
):
    with db.get_engine().begin() as conn:
        conn.execute(
            weekly.insert().values(
                COMIC=on_the_pull_list,
                DynamicName=filechecker.dynamic_series_key(on_the_pull_list),
                ISSUE="1",
                ComicID=pipeline.COMIC_ID,
                IssueID="annual-2025",
                weeknumber="23",
                year="2025",
            )
        )
    path = _download(tmp_path, "Absolute Batman 2025 Annual 001 (2025).cbz")

    assert [m[1] for m in _scan(path.parent)["library"]] == ["annual-2025"]


@pytest.mark.parametrize(
    "name",
    [
        "Absolute Batman 2023 Annual 001 (2024).cbz",
        "Absolute Batman 2027 Annual 001 (2027).cbz",
        "Superman 2025 Annual 001 (2025).cbz",
        "Absolute Batman 2025 001 (2025).cbz",
        # The plain annual is from 2024 and another yearly one from 2026.
        "Absolute Batman 2025 Annual 001 (2024).cbz",
        "Absolute Batman 2025 Annual 001 (2026).cbz",
    ],
)
def test_only_a_yearly_annual_the_library_holds_loses_its_year(tmp_path, yearly_annuals, name):
    path = _download(tmp_path, name)

    assert _scan(path.parent)["library"] == []


def test_a_yearly_annual_stays_unmatched_while_annuals_are_off(tmp_path, yearly_annuals):
    runtime.current().config.ANNUALS_ON = False
    path = _download(tmp_path, "Absolute Batman 2025 Annual 001 (2025).cbz")

    assert _scan(path.parent)["library"] == []


def test_a_yearly_annual_that_is_a_series_of_its_own_keeps_its_file(tmp_path, yearly_annuals):
    own = {
        **pipeline.comic_series_row(tmp_path / "library" / "own"),
        "ComicID": "own",
        "ComicName": "Absolute Batman 2025 Annual",
        "ComicSortName": "Absolute Batman 2025 Annual",
        "DynamicComicName": "absolutebatman2025annual",
        "ComicYear": "2025",
    }
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**own))
        conn.execute(
            issues.insert().values(
                **{
                    **pipeline.comic_issue_row(),
                    "IssueID": "own-1",
                    "ComicID": "own",
                    "ComicName": "Absolute Batman 2025 Annual",
                    "IssueDate": "2025-06-01",
                    "ReleaseDate": "2025-06-01",
                }
            )
        )
    path = _download(tmp_path, "Absolute Batman 2025 Annual 001 (2025).cbz")

    assert [(m[0], m[1]) for m in _scan(path.parent)["library"]] == [("own", "own-1")]


def test_a_dated_annual_beside_an_undated_issue_does_not_stop_the_scan(tmp_path, library):
    _clear_issue_dates()
    with db.get_engine().begin() as conn:
        conn.execute(
            annuals.insert().values(
                IssueID="annual-1",
                ComicID=pipeline.COMIC_ID,
                ReleaseComicID="annual-series",
                ReleaseComicName="Absolute Batman Annual",
                ComicName="Absolute Batman Annual",
                Issue_Number="1",
                Int_IssueNumber=1000,
                Status="Wanted",
                ReleaseDate="2024-10-09",
                IssueDate="2024-12-01",
            )
        )
    path = _download(tmp_path, "Absolute Batman Annual 001 (2024).cbz")

    found = _scan(path.parent)

    assert found["library"] == [(pipeline.COMIC_ID, "annual-1", "1", str(path))]


@pytest.mark.parametrize(
    ("release", "digital", "cover", "expected"),
    [
        ("2024-10-09", None, "2024-12-01", "2024-10-09"),
        ("2024-10-09", "2024-10-02", "2024-12-01", "2024-10-02"),
        ("2024-10-09", "2024-11-01", "2024-12-01", "2024-10-09"),
        ("2024-10-09", "0000-00-00", "2024-12-01", "2024-10-09"),
        (None, None, "2024-12-01", "2024-12-01"),
        ("0000-00-00", "2024-10-02", "2024-12-01", "2024-12-01"),
        (None, "2024-10-02", None, "2024-10-02"),
        (None, None, None, None),
        ("", "", "", None),
        ("0000-00-00", "0000-00-00", "0000-00-00", None),
    ],
)
def test_the_date_a_filename_year_is_checked_against(release, digital, cover, expected):
    from comicarr.app.downloads.postprocess_match import issue_reference_date

    row = {"ReleaseDate": release, "DigitalDate": digital, "IssueDate": cover}

    assert issue_reference_date(row) == expected


@pytest.mark.parametrize(
    ("newest_issue", "series", "expected"),
    [
        ("2024-10-09", "2024-12-01", "2024-10-09"),
        ("2024-10-09", "2025-01-01", "2025-01-01"),
        ("2024-10-09", None, "2024-10-09"),
        (None, "2024-12-01", "2024-12-01"),
        (None, None, None),
        ("0000-00-00", "0000-00-00", None),
    ],
)
def test_the_latest_date_of_a_series(newest_issue, series, expected):
    from comicarr.app.downloads.postprocess_match import latest_series_date

    assert latest_series_date(newest_issue, series) == expected


@pytest.mark.parametrize("year", ["2026", "2025", "2024"])
def test_a_manga_volume_matches_whatever_year_its_release_names(tmp_path, year):
    """#1851: a 2026 digital release of a volume dated May 2025 was refused as the wrong series."""
    _manga_series(tmp_path, name="Moon Garden", dynamic_name="moongarden")
    with db.get_engine().begin() as conn:
        conn.execute(
            issues.update().values(
                Issue_Number="7",
                Int_IssueNumber=7000,
                ChapterNumber=None,
                IssueDate="2025-05-02",
                ReleaseDate="2025-05-02",
                DigitalDate=None,
            )
        )
    path = _download(tmp_path, "Moon Garden v07 (%s) (Digital) (Group).cbz" % year)

    assert [match[2] for match in _scan(path.parent)["library"]] == ["7"]


def _process_issue(folder, issueid=pipeline.ISSUE_ID):
    """What ``POST /api/downloads/process/issue`` does with a folder and an issue."""
    with patch("comicarr.app.downloads.snatch_record.foundsearch"), patch("comicarr.app.notifications.service"):
        return downloads_service.process_issue(pipeline.COMIC_ID, str(folder), issueid=issueid)


def _snatched(issueid):
    with db.get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID=issueid, NZBName=pipeline.RELEASE, PROVIDER=pipeline.INDEXER))


@pytest.mark.parametrize("snatched", [False, True])
def test_processing_one_issue_places_its_file_once(tmp_path, library, snatched):
    if snatched:
        _snatched(pipeline.ISSUE_ID)
    path = _download(tmp_path, pipeline.FILENAME)

    result = _process_issue(path.parent)

    assert result["success"] is True
    assert [file.suffix for file in library.iterdir()] == [".cbz"]
    assert db.select_one(select(issues.c.Status))["Status"] == "Downloaded"


def _on_the_pull_list(**row):
    """An issue of two days ago in a series that started this year, and ``row`` on the pull list. Returns a file name."""
    released = datetime.date.today() - datetime.timedelta(days=2)
    year_of_release, week_of_release, _day = released.isocalendar()
    with db.get_engine().begin() as conn:
        published = "January %s - Present" % common_dates.now()[:4]
        conn.execute(update(comics).values(ComicYear=str(released.year), ComicPublished=published))
        conn.execute(update(issues).values(ReleaseDate=str(released), IssueDate=str(released)))
        for week, year in {common_dates.current_week(), (str(week_of_release), str(year_of_release))}:
            conn.execute(weekly.insert().values(**{"ISSUE": "1", "weeknumber": week, "year": year, **row}))
    return "Absolute Batman 001 (%d).cbz" % released.year


NAMED_OTHERWISE = {"ComicID": pipeline.COMIC_ID, "COMIC": "Batman: Absolute", "DynamicName": "batmanabsolute"}
NOT_LISTED = {"ComicID": "99", "COMIC": "Nova", "DynamicName": "nova"}


@pytest.mark.parametrize("row", [NAMED_OTHERWISE, {**NAMED_OTHERWISE, "ISSUE": "7"}, NOT_LISTED])
@pytest.mark.parametrize("snatched", [True, False])
def test_a_grabbed_issue_is_placed_whatever_the_pull_list_says(tmp_path, library, row, snatched):
    """The download of a series that the pull list names in another way was refused, as of any new series not on it."""
    name = _on_the_pull_list(**row)
    if snatched:
        _snatched(pipeline.ISSUE_ID)

    _process_issue(_download(tmp_path, name).parent)

    assert [path.name for path in library.iterdir()] == [name]


@pytest.mark.parametrize(
    "name",
    [
        "Absolute Batman 002 (YEAR).cbz",
        "Batman 001 (YEAR).cbz",
        "Absolute Batman 001 (1998).cbz",
        # Its name before the dash is the series too, as a second reading.
        "Absolute Batman - Deep Cut 001 (YEAR).cbz",
    ],
)
def test_a_grabbed_issue_does_not_take_another_comic(tmp_path, library, name):
    year = _on_the_pull_list(**NAMED_OTHERWISE)[-9:-5]

    _process_issue(_download(tmp_path, name.replace("YEAR", year)).parent)

    assert list(library.iterdir()) == []


def test_a_file_in_a_folder_matches_a_series_that_the_pull_list_names_otherwise(tmp_path, library):
    path = _download(tmp_path, _on_the_pull_list(**NAMED_OTHERWISE))

    assert [match[1] for match in _scan(path.parent)["library"]] == [pipeline.ISSUE_ID]


def test_processing_a_snatched_issue_places_a_file_whose_name_says_nothing(tmp_path, library):
    _snatched(pipeline.ISSUE_ID)
    path = _download(tmp_path, "a1b2c3.cbz")

    result = _process_issue(path.parent)

    assert result["success"] is True
    assert [file.suffix for file in library.iterdir()] == [".cbz"]


@pytest.mark.parametrize(
    "issueid, filename",
    [
        (pipeline.ISSUE_ID, "Detective Comics 027 (1939).cbz"),
        ("777777", pipeline.FILENAME),
    ],
)
def test_processing_an_issue_that_was_not_snatched_and_matches_no_file_says_so(tmp_path, library, issueid, filename):
    path = _download(tmp_path, filename)

    result = _process_issue(path.parent, issueid)

    assert result["success"] is True
    assert [(message["mode"], message["unmatched"]) for message in result["data"]] == [("stop", True)]
    assert list(library.iterdir()) == []
    assert path.exists()


def test_processing_an_arc_issue_that_was_not_snatched_is_no_error(tmp_path, library):
    path = _download(tmp_path, pipeline.FILENAME)

    assert _process_issue(path.parent, "arc_1")["success"] is True
    assert path.exists()


def test_processing_an_annual_finds_its_series(tmp_path, library):
    with db.get_engine().begin() as conn:
        conn.execute(
            annuals.insert().values(
                IssueID="annual-1", ComicID=pipeline.COMIC_ID, Issue_Number="1", Int_IssueNumber=1000, Deleted=0
            )
        )
    path = _download(tmp_path, pipeline.FILENAME)

    from comicarr.app.downloads import postprocess_match

    found = postprocess_match.match_folder(
        pipeline.COMIC_ID, str(path.parent), issueid="annual-1", refresh_series=None, rename=None
    )

    assert found.comic_id == pipeline.COMIC_ID
