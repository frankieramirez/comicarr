#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Per-item post-processing functions (#1225, stage 6 of the migration map).

Each test drives ``process_comic_issue`` or ``process_manga_download`` directly
against a real SQLite database and real files, with the legacy collaborators
(tagger, totals, foundsearch, weekly hook) replaced by recording fakes.
"""

import threading
import types
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import insert, select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.common import disk_space
from comicarr.app.common.placement import PlacementError, Purpose, place
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, comics, issues, metadata, nzblog, pipeline_journal, storyarcs
from comicarr.app.downloads import journal, postprocess_pipeline, postprocessing
from comicarr.app.downloads.postprocess_pipeline import (
    ABORTED,
    COMPLETED,
    PostProcessComicMatch,
    PostProcessContext,
    PostProcessItemDeps,
    PostProcessJournalStage,
    PostProcessRun,
    dispatch_library_matches,
    place_arc_only_matches,
    process_comic_issue,
    process_manga_download,
    tidy_manga_folder,
)
from tests.fakes.pipeline import comic_archive


class Config:
    """Real values for what the path branches on; False for everything else."""

    def __init__(self, **overrides):
        self.__dict__.update(
            dict(
                FILE_OPTS="move",
                ARC_FILEOPS="copy",
                ARC_FILEOPS_SOFTLINK_RELATIVE=False,
                RENAME_FILES=False,
                ENFORCE_PERMS=False,
                IGNORE_SEARCH_WORDS=[],
                FILE_FORMAT="",
                LOWERCASE_FILENAMES=False,
                REPLACE_SPACES=False,
                REPLACE_CHAR="_",
                POST_PROCESSING=True,
                HIGHCOUNT=0,
                ZERO_LEVEL=False,
                ZERO_LEVEL_N="none",
                CHMOD_FILE="0644",
                ARC_FOLDERFORMAT="$arc",
            )
        )
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return False


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if runtime.current().log_level is None:
        monkeypatch.setattr(runtime.current(), "log_level", 0, raising=False)
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    yield
    shutdown_engine()


@pytest.fixture
def library(tmp_path):
    download = tmp_path / "download"
    download.mkdir()
    series_folder = tmp_path / "library" / "Saga"
    series_folder.mkdir(parents=True)
    with get_engine().begin() as conn:
        conn.execute(
            insert(comics).values(
                ComicID="C1",
                ComicName="Saga",
                ComicLocation=str(series_folder),
                ComicYear="2012",
                ComicVersion=None,
                Type="None",
                ComicPublisher="Image",
                ComicPublished="2012-2018",
                ComicImageURL="",
                Corrected_SeriesYear="2012",
            )
        )
        conn.execute(
            insert(issues).values(
                IssueID="I1",
                ComicID="C1",
                ComicName="Saga",
                Issue_Number="1",
                Status="Snatched",
                IssueDate="2012-03-14",
                ReleaseDate="2012-03-14",
            )
        )
        conn.execute(insert(nzblog).values(IssueID="I1", NZBName="Saga 001.cbz"))
    return types.SimpleNamespace(download=download, series_folder=series_folder, root=tmp_path)


class Fakes:
    """Recording stand-ins for the legacy collaborators."""

    def __init__(self, place_fn=place):
        self.placements = []
        self.found = []
        self.totals_calls = []
        self.weekly = []
        self._place = place_fn

    def deps(self, manga_destination=None):
        def _place(src, dst, purpose, **kwargs):
            self.placements.append((src, dst, purpose))
            return self._place(src, dst, purpose, **kwargs)

        return PostProcessItemDeps(
            place=_place,
            tag_file=MagicMock(side_effect=AssertionError("tagging is off")),
            validate_directory=lambda path, create, module=None: True,
            set_permissions=lambda path: True,
            weekly_check=lambda *a, **k: self.weekly.append((a, k)),
            totals=lambda *a, **k: self.totals_calls.append((a, k)),
            foundsearch=lambda *a, **k: self.found.append((a, k)),
            read_cover=lambda _path: None,
            manga_destination=lambda: manga_destination,
        )


def _run(download, *, comic_id="C1", issue_id="I1", release_key="rk-I1", nzb_name="Saga 001.cbz"):
    context = PostProcessContext(
        issue_id=issue_id,
        issue_arc_id=None,
        comic_id=comic_id,
        nzb_name=nzb_name,
        nzb_folder=str(download),
        api_call=False,
        ddl=False,
        canonical_release_key=release_key,
        log_module="[POST-PROCESSING]",
    )
    return PostProcessRun(context=context, nzb_name=nzb_name, nzb_folder=str(download))


def _stage(key):
    with get_engine().connect() as conn:
        row = conn.execute(select(pipeline_journal.c.stage).where(pipeline_journal.c.release_key == key)).fetchone()
    return row[0] if row else None


def _journal_rows():
    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(pipeline_journal))]


def _row(table, **where):
    stmt = select(table)
    for column, value in where.items():
        stmt = stmt.where(getattr(table.c, column) == value)
    with get_engine().connect() as conn:
        found = conn.execute(stmt).fetchone()
    return dict(found._mapping) if found else None


def _claim(key, issue_id):
    journal.record_transition(key, journal.POST_PROCESSING, issueid=issue_id)


# ---------------------------------------------------------------------------
# a comic issue
# ---------------------------------------------------------------------------


def test_a_comic_issue_is_placed_reconciled_and_completed(library):
    (library.download / "Saga 001.cbz").write_bytes(b"issue one")
    _claim("rk-I1", "I1")
    fakes = Fakes()
    run = _run(library.download)

    with patch.object(runtime.current(), "config", Config()):
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", "1"), run, fakes.deps())

    placed = library.series_folder / "Saga 001.cbz"
    assert result.outcome == COMPLETED
    assert result.queued is True
    assert result.placed_path == str(placed)
    assert placed.read_bytes() == b"issue one"
    assert not (library.download / "Saga 001.cbz").exists()
    assert [p[2] for p in fakes.placements] == [Purpose.SERIES]
    assert fakes.found[0][0] == ("C1", "I1")
    assert fakes.found[0][1]["down"] == "True"
    assert _row(issues, IssueID="I1")["Status"] == "Downloaded"
    assert _row(nzblog, IssueID="I1") is None
    assert _stage("rk-I1") == journal.POST_PROCESSED
    assert run.messages[-1]["mode"] == "stop"
    assert run.messages[-1]["issueid"] == "I1"
    assert "Post Processing SUCCESSFUL!" in run.log


@pytest.mark.parametrize(
    "number, name", [("FCBD", "FCBD"), ("One-Shot", "One-Shot"), ("Alpha", "Alpha"), ("A/B", "A-B")]
)
@pytest.mark.parametrize("rename", [True, False])
def test_an_issue_without_a_number_is_placed_under_its_words(library, number, name, rename):
    with get_engine().begin() as conn:
        conn.execute(update(issues).values(Issue_Number=number))
    (library.download / "release.cbz").write_bytes(b"issue")
    _claim("rk-I1", "I1")
    settings = Config(RENAME_FILES=rename, FILE_FORMAT="$Series $Issue ($Year)", ZERO_LEVEL=True, ZERO_LEVEL_N="00x")

    with patch.object(runtime.current(), "config", settings):
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", number), _run(library.download), Fakes().deps())

    assert result.outcome == COMPLETED
    assert [file.name for file in library.series_folder.iterdir()] == [
        "Saga %s (2012).cbz" % name if rename else "release.cbz"
    ]
    assert _row(issues, IssueID="I1")["Status"] == "Downloaded"


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_failed_tag_does_not_turn_a_monitored_folder_into_a_cache(library, mode):
    download = library.download.rename(library.root / "comicarr_monitor")
    source = download / "Saga 001.cbz"
    source.write_bytes(b"issue one")
    sibling = download / "Other 001.cbz"
    sibling.write_bytes(b"another series")
    _claim("rk-I1", "I1")
    deps = Fakes().deps()
    deps.tag_file.side_effect = None
    deps.tag_file.return_value = "fail"
    config = Config(ENABLE_META=True, CACHE_DIR=str(library.root), CHECK_FOLDER=str(download), FILE_OPTS=mode)
    run = _run(download, nzb_name="Manual Run")
    manual = {"ComicLocation": str(source), "ForcedMatch": False}
    with patch.object(runtime.current(), "config", config):
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", "1", manual=manual), run, deps)

    assert result.outcome == COMPLETED
    assert (library.series_folder / source.name).read_bytes() == b"issue one"
    assert sibling.read_bytes() == b"another series"
    assert source.exists() == (mode == "copy")


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("tagged", [False, True])
def test_a_move_keeps_the_library_file_when_the_download_is_already_in_place(library, manual, tagged):
    placed = library.series_folder / "Saga 001.cbz"
    placed.write_bytes(b"issue one")
    # The same folder can be configured under two different paths.
    library.download.rmdir()
    library.download.symlink_to(library.series_folder, target_is_directory=True)
    source = library.download / placed.name
    match = {"ComicLocation": str(source), "ForcedMatch": False} if manual else None
    run = _run(library.download, nzb_name="Manual Run" if manual else placed.name)
    _claim("rk-I1", "I1")
    deps = Fakes().deps()
    if tagged:
        cache = library.root / "comicarr_tagged"
        cache.mkdir()
        tagged_file = cache / placed.name
        tagged_file.write_bytes(b"tagged")
        deps.tag_file.side_effect = None
        deps.tag_file.return_value = str(tagged_file)

    config = Config(ENABLE_META=tagged, CACHE_DIR=str(library.root))
    with patch.object(runtime.current(), "config", config):
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", "1", manual=match), run, deps)

    assert result.outcome == COMPLETED
    assert placed.read_bytes() == (b"tagged" if tagged else b"issue one")
    assert _row(issues, IssueID="I1")["Status"] == "Downloaded"
    if tagged:
        assert not cache.exists()


def test_a_failed_placement_stops_with_the_release_still_owed(library):
    (library.download / "Saga 001.cbz").write_bytes(b"issue one")
    _claim("rk-I1", "I1")

    def _refuse(*a, **k):
        raise PlacementError("library is read-only")

    run = _run(library.download)
    with patch.object(runtime.current(), "config", Config()):
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", "1"), run, Fakes(_refuse).deps())

    assert result.outcome == "stopped"
    assert (library.download / "Saga 001.cbz").exists()
    assert _stage("rk-I1") == journal.POST_PROCESSING
    assert _row(nzblog, IssueID="I1") is not None


# ---------------------------------------------------------------------------
# an annual
# ---------------------------------------------------------------------------


def test_an_annual_is_reconciled_as_an_annual(library):
    with get_engine().begin() as conn:
        conn.execute(
            insert(annuals).values(
                IssueID="AN1",
                ComicID="C1",
                ComicName="Saga",
                ReleaseComicName="Saga Annual",
                Issue_Number="1",
                Status="Snatched",
                IssueDate="2013-06-01",
                ReleaseDate="2013-06-01",
                Deleted=0,
            )
        )
    (library.download / "Saga Annual 001.cbz").write_bytes(b"annual")
    _claim("rk-AN1", "AN1")
    fakes = Fakes()
    run = _run(library.download, issue_id="AN1", release_key="rk-AN1", nzb_name="Saga Annual 001.cbz")

    with patch.object(runtime.current(), "config", Config()):
        result = process_comic_issue(PostProcessComicMatch("C1", "AN1", "1"), run, fakes.deps())

    assert result.outcome == COMPLETED
    assert (library.series_folder / "Saga Annual 001.cbz").exists()
    assert fakes.found[0][1]["mode"] == "want_ann"
    assert _row(annuals, IssueID="AN1")["Status"] == "Downloaded"
    assert _row(issues, IssueID="I1")["Status"] == "Snatched"
    assert "Annual detected." in run.log
    assert _stage("rk-AN1") == journal.POST_PROCESSED


# ---------------------------------------------------------------------------
# a duplicate: the same release processed twice
# ---------------------------------------------------------------------------


def test_a_duplicate_run_writes_nothing_twice_and_notifies_once(library):
    _claim("rk-I1", "I1")
    notifiers = MagicMock()
    notifiers.send_later = lambda send, *args, keep: send(*args)
    config = Config(SLACK_ENABLED=True)

    first = Fakes()
    (library.download / "Saga 001.cbz").write_bytes(b"issue one")
    with patch.object(runtime.current(), "config", config), patch("comicarr.app.notifications.service", notifiers):
        process_comic_issue(PostProcessComicMatch("C1", "I1", "1"), _run(library.download), first.deps())

        # What the real foundsearch records, and what marks the issue as
        # already reconciled when the same file comes back.
        placed = library.series_folder / "Saga 001.cbz"
        with get_engine().begin() as conn:
            conn.execute(issues.update().where(issues.c.IssueID == "I1").values(ComicSize=str(placed.stat().st_size)))

        # The same release arrives again (a re-grab, or a re-run after restart).
        library.download.mkdir(exist_ok=True)
        (library.download / "Saga 001.cbz").write_bytes(b"issue one")
        second = Fakes()
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", "1"), _run(library.download), second.deps())

    assert result.outcome == COMPLETED
    assert notifiers.SLACK.return_value.notify.call_count == 1
    assert len(first.found) == 1
    assert second.found == [], "the second run must not reconcile the issue again"
    assert _stage("rk-I1") == journal.POST_PROCESSED


# ---------------------------------------------------------------------------
# an issue in a watched arc
# ---------------------------------------------------------------------------


@pytest.fixture
def arc(library):
    arc_root = library.root / "arcs"
    arc_root.mkdir()
    with get_engine().begin() as conn:
        conn.execute(
            insert(storyarcs).values(
                StoryArcID="SA1",
                StoryArc="The Chosen",
                IssueArcID="A1",
                IssueID="I1",
                ComicID="C1",
                ComicName="Saga",
                IssueNumber="1",
                ReadingOrder=1,
                Publisher="Image",
                IssuePublisher="Image",
                IssueDate="2012-03-14",
                SeriesYear="2012",
                Status="Snatched",
            )
        )
        conn.execute(insert(nzblog).values(IssueID="SA1", NZBName="Saga 001.cbz"))
    return arc_root


def _arc_config(arc_root, **overrides):
    return Config(COPY2ARCDIR=True, STORYARCDIR=True, STORYARC_LOCATION=str(arc_root), **overrides)


def _arc_match(library):
    grabbed = library.download / "Saga 001.cbz"
    grabbed.write_bytes(b"issue one")
    return PostProcessComicMatch(
        "C1",
        "I1",
        "1",
        manual={
            "ComicID": "C1",
            "IssueID": "I1",
            "IssueArcID": "A1",
            "ForcedMatch": False,
            "ComicLocation": str(grabbed),
        },
    )


def _arc_key():
    return PostProcessJournalStage().release_key(_run(None).context, issue_arc_id="A1")


def test_an_arc_issue_is_copied_to_the_arc_under_its_own_journal_key(library, arc):
    _claim("rk-I1", "I1")
    fakes = Fakes()
    run = _run(library.download)

    with patch.object(runtime.current(), "config", _arc_config(arc)):
        result = process_comic_issue(_arc_match(library), run, fakes.deps())

    library_file = library.series_folder / "Saga 001.cbz"
    arc_file = arc / "The Chosen" / "Saga 001.cbz"
    assert result.outcome == COMPLETED
    assert [p[2] for p in fakes.placements] == [Purpose.SERIES, Purpose.ARC]
    assert fakes.placements[1][0] == str(library_file)
    assert library_file.exists() and arc_file.exists()

    arc_key = _arc_key()
    assert arc_key != "rk-I1"
    assert _stage("rk-I1") == journal.POST_PROCESSED
    assert _stage(arc_key) == journal.POST_PROCESSED
    arc_row = _row(storyarcs, IssueArcID="A1")
    assert arc_row["Status"] == "Downloaded"
    assert arc_row["Location"] == str(arc_file)


def _die_on_arc(src, dst, purpose, **kwargs):
    if purpose is Purpose.ARC:
        raise PlacementError("process killed")
    return place(src, dst, purpose, **kwargs)


def test_a_restart_before_the_arc_copy_finishes_it_on_recover(library, arc, monkeypatch):
    """The library issue completes, then the process dies before the arc copy.

    Recovery makes the copy from the placed library file: the download is gone
    and the library placement is not repeated.
    """
    _claim("rk-I1", "I1")
    fakes = Fakes(_die_on_arc)
    with patch.object(runtime.current(), "config", _arc_config(arc)):
        result = process_comic_issue(_arc_match(library), _run(library.download), fakes.deps())

    library_file = library.series_folder / "Saga 001.cbz"
    arc_file = arc / "The Chosen" / "Saga 001.cbz"
    arc_key = _arc_key()
    assert result.outcome == ABORTED
    assert _stage("rk-I1") == journal.POST_PROCESSED
    assert _stage(arc_key) == journal.POST_PROCESSING
    assert not arc_file.exists()
    assert not (library.download / "Saga 001.cbz").exists()

    library_stat = library_file.stat()
    executed = []
    monkeypatch.setattr(runtime.current(), "api_lock", threading.Lock(), raising=False)
    with (
        patch.object(runtime.current(), "config", _arc_config(arc)),
        patch.object(postprocessing, "_execute", side_effect=lambda item: executed.append(item)),
    ):
        outcome = postprocessing.recover(arc_key)

    assert outcome.action == "arc-copy-finished"
    assert executed == [], "recovery must not re-run post-processing for the download"
    assert arc_file.read_bytes() == b"issue one"
    assert library_file.stat().st_ino == library_stat.st_ino, "the library file must not be placed again"
    assert _stage(arc_key) == journal.POST_PROCESSED
    assert _row(storyarcs, IssueArcID="A1")["Location"] == str(arc_file)


def test_recovering_an_arc_copy_already_made_only_records_it(library, arc, monkeypatch):
    """A crash after the arc copy's ``moved``: recovery records it, copies nothing."""
    _claim("rk-I1", "I1")
    with patch.object(runtime.current(), "config", _arc_config(arc)):
        process_comic_issue(_arc_match(library), _run(library.download), Fakes(_die_on_arc).deps())
    arc_key = _arc_key()
    arc_file = arc / "The Chosen" / "Saga 001.cbz"
    arc_file.parent.mkdir(parents=True, exist_ok=True)
    arc_file.write_bytes(b"made before the crash")
    journal.record_transition(
        arc_key, journal.MOVED, payload={"arc_copy": True, "arc_destination": str(arc_file)}, issueid="A1"
    )

    monkeypatch.setattr(runtime.current(), "api_lock", threading.Lock(), raising=False)
    with (
        patch.object(runtime.current(), "config", _arc_config(arc)),
        patch("comicarr.app.common.placement.place", side_effect=AssertionError("must not copy again")),
    ):
        outcome = postprocessing.recover(arc_key)

    assert outcome.action == "arc-copy-finished"
    assert arc_file.read_bytes() == b"made before the crash"
    assert _stage(arc_key) == journal.POST_PROCESSED
    arc_row = _row(storyarcs, IssueArcID="A1")
    assert arc_row["Status"] == "Downloaded"
    assert arc_row["Location"] == str(arc_file)


# ---------------------------------------------------------------------------
# a manga chapter
# ---------------------------------------------------------------------------


def _arc_only_match(library):
    """A downloaded file that belongs to the watched arc and no watched series."""
    grabbed = library.download / "Saga 001.cbz"
    grabbed.write_bytes(b"arc only")
    return {
        "ComicLocation": str(grabbed),
        "Filename": "Saga 001.cbz",
        "IssueID": "I1",
        "IssueArcID": "A1",
        "StoryArc": "The Chosen",
        "StoryArcID": "SA1",
        "Publisher": "Image",
        "SeriesYear": "2012",
        "Volume": None,
        "ComicID": "C1",
        "ComicName": "Saga",
        "IssueNumber": "1",
        "IssueYear": "2012",
        "ReadingOrder": 1,
    }


def _arc_only_key():
    return PostProcessJournalStage().release_key(_run(None, issue_id=None).context, issue_arc_id="A1")


def test_an_arc_only_move_keeps_the_file_already_in_the_arc_folder(library, arc):
    library.download = arc / "The Chosen"
    library.download.mkdir()
    ml = _arc_only_match(library)
    run = _run(library.download, issue_id=None)
    with patch.object(runtime.current(), "config", _arc_config(arc, ARC_FILEOPS="move")):
        place_arc_only_matches(run, Fakes().deps(), [ml])

    assert (library.download / ml["Filename"]).read_bytes() == b"arc only"
    assert _row(storyarcs, IssueArcID="A1")["Status"] == "Downloaded"


def test_an_arc_only_move_interrupted_after_placement_finishes_on_recover(library, arc, monkeypatch):
    """``move`` consumes the source, then the process dies before the arc row is written (#1296).

    The claim names where the file went, so recovery records the placed file
    instead of re-driving a download that is no longer there.
    """
    from comicarr.app.downloads import postprocess_pipeline

    ml = _arc_only_match(library)
    run = _run(library.download, issue_id=None)
    config = _arc_config(arc, ARC_FILEOPS="move")
    (arc / "The Chosen").mkdir()  # validate_directory is faked
    with (
        patch.object(runtime.current(), "config", config),
        patch.object(postprocess_pipeline, "_mark_arc_row_downloaded", side_effect=RuntimeError("process killed")),
        pytest.raises(RuntimeError),
    ):
        place_arc_only_matches(run, Fakes().deps(), [ml])

    arc_file = arc / "The Chosen" / "Saga 001.cbz"
    key = _arc_only_key()
    assert arc_file.read_bytes() == b"arc only"
    assert not (library.download / "Saga 001.cbz").exists()
    assert _stage(key) == journal.POST_PROCESSING
    assert _row(storyarcs, IssueArcID="A1")["Status"] == "Snatched"

    executed = []
    monkeypatch.setattr(runtime.current(), "api_lock", threading.Lock(), raising=False)
    with (
        patch.object(runtime.current(), "config", config),
        patch.object(postprocessing, "_execute", side_effect=lambda item: executed.append(item)),
    ):
        outcome = postprocessing.recover(key)

    assert outcome.action == "arc-only-finished"
    assert executed == [], "recovery must not re-drive a download the move consumed"
    assert _stage(key) == journal.POST_PROCESSED
    arc_row = _row(storyarcs, IssueArcID="A1")
    assert arc_row["Status"] == "Downloaded"
    assert arc_row["Location"] == str(arc_file)


def test_an_arc_only_claim_without_the_placed_file_is_re_driven(library, arc, monkeypatch):
    """No file at the destination means placement never happened; the source is re-driven."""
    from comicarr.app.downloads import postprocess_pipeline

    ml = _arc_only_match(library)
    run = _run(library.download, issue_id=None)
    with (
        patch.object(runtime.current(), "config", _arc_config(arc, ARC_FILEOPS="move")),
        patch.object(disk_space, "get_free_space", return_value=False),
    ):
        place_arc_only_matches(run, Fakes().deps(), [ml])

    key = _arc_only_key()
    assert _stage(key) == journal.POST_PROCESSING
    assert (library.download / "Saga 001.cbz").exists()
    assert postprocess_pipeline.recover_arc_only_placement(key, journal.read_one(key), _payload(key)) is None


def _payload(key):
    return journal.load_payload(journal.read_one(key)["payload_json"])


def test_a_manga_chapter_is_placed_and_marked_downloaded(tmp_path):
    download = tmp_path / "download"
    download.mkdir()
    chapter = comic_archive()
    (download / "Chainsaw Man 165.cbz").write_bytes(chapter)
    manga_root = tmp_path / "manga"
    with get_engine().begin() as conn:
        conn.execute(
            insert(comics).values(
                ComicID="md-csm",
                ComicName="Chainsaw Man",
                ComicLocation=str(manga_root / "Chainsaw Man"),
                ComicYear="2018",
                ContentType="manga",
                ComicPublisher="Shueisha",
            )
        )
        conn.execute(
            insert(issues).values(
                IssueID="md-csm-ch165",
                ComicID="md-csm",
                ComicName="Chainsaw Man",
                Issue_Number="165",
                ChapterNumber="165",
                Status="Snatched",
                IssueDate="2024-04-01",
            )
        )
    _claim("rk-manga", None)
    fakes = Fakes()
    run = _run(download, comic_id="md-csm", issue_id=None, release_key="rk-manga", nzb_name="Chainsaw Man 165.cbz")

    with patch.object(runtime.current(), "config", Config(MANGA_DESTINATION_DIR=str(manga_root))):
        result = process_manga_download(run, fakes.deps(manga_destination=str(manga_root)))

    placed = manga_root / "Chainsaw Man" / "Chainsaw Man 165.cbz"
    assert result.outcome == COMPLETED
    assert result.issue_id == "md-csm-ch165"
    assert placed.read_bytes() == chapter
    assert _row(issues, IssueID="md-csm-ch165")["Status"] == "Downloaded"
    assert fakes.found == [], "manga reconciles through the series queries, not foundsearch"
    assert _stage("rk-manga") == journal.POST_PROCESSED
    assert run.messages[-1] == {
        "self.log": run.log,
        "mode": "stop",
        "comicid": "md-csm",
        "issueid": "md-csm-ch165",
    }


@pytest.fixture
def announced(monkeypatch):
    """The completion messages that go out; one of them can be made to fail."""
    sent = []

    def notify(_self, item, *, completed):
        if completed:
            sent.append(postprocess_pipeline._completion_lines(item)[0])
            if announced_error:
                raise announced_error.pop()
        return completed

    announced_error = []
    monkeypatch.setattr(postprocess_pipeline.PostProcessNotifyStage, "notify", notify)
    return types.SimpleNamespace(sent=sent, error=announced_error)


def _manga_download(tmp_path, names, *, chapters=range(1, 13), key="rk-manga"):
    download = tmp_path / "download"
    download.mkdir()
    for name in names:
        (download / name).write_bytes(comic_archive())
    root = tmp_path / "manga"
    with get_engine().begin() as conn:
        conn.execute(
            insert(comics).values(
                ComicID="md-csm",
                ComicName="Chainsaw Man",
                ComicLocation=str(root / "Chainsaw Man"),
                ComicYear="2018",
                ContentType="manga",
            )
        )
        for n in chapters:
            conn.execute(
                insert(issues).values(
                    IssueID="md-csm-ch%d" % n,
                    ComicID="md-csm",
                    ComicName="Chainsaw Man",
                    Issue_Number=str(n),
                    ChapterNumber=str(n),
                    Status="Snatched",
                )
            )
    _claim(key, None)

    def go():
        run = _run(download, comic_id="md-csm", issue_id=None, release_key=key, nzb_name=names[0])
        with patch.object(runtime.current(), "config", Config(MANGA_DESTINATION_DIR=str(root), FILE_OPTS="copy")):
            return process_manga_download(run, Fakes().deps(manga_destination=str(root)))

    return go


@pytest.mark.parametrize(
    "names, told",
    [
        (["Chainsaw Man 012.cbz"], "Chainsaw Man (2018) #12"),
        (["Chainsaw Man v03.cbz"], "Chainsaw Man (2018) v3"),
        (["Chainsaw Man %03d.cbz" % n for n in range(1, 13)], "Chainsaw Man (2018) #1-12"),
        (["Chainsaw Man v0%d.cbz" % n for n in (1, 2, 3)], "Chainsaw Man (2018) v1-3"),
        (["Chainsaw Man 004.cbz", "Chainsaw Man 007.cbz", "Chainsaw Man v01.cbz"], "Chainsaw Man (2018) #4,7,v1"),
        (["Chainsaw Man %03d.cbz" % n for n in range(1, 13, 2)], "Chainsaw Man (2018) #1,3,5,7,9..."),
    ],
)
def test_a_manga_download_is_announced_once(tmp_path, announced, names, told):
    go = _manga_download(tmp_path, names)

    assert go().outcome == COMPLETED
    assert announced.sent == [told]

    go()
    assert announced.sent == [told], "a second run of a completed download says nothing"


def test_a_manga_download_that_matches_nothing_is_not_announced(tmp_path, announced):
    go = _manga_download(tmp_path, ["Chainsaw Man 099.cbz"])

    go()
    assert announced.sent == []


def test_a_message_that_fails_does_not_stop_a_manga_import(tmp_path, announced):
    announced.error.append(OSError("no thread to be had"))

    assert _manga_download(tmp_path, ["Chainsaw Man 012.cbz"])().outcome == COMPLETED
    assert len(announced.sent) == 1
    assert _row(issues, IssueID="md-csm-ch12")["Status"] == "Downloaded"
    assert _stage("rk-manga") == journal.POST_PROCESSED


def test_manga_cleanup_does_not_treat_an_overlapping_series_folder_as_a_tagging_cache(tmp_path):
    folder = tmp_path / "comicarr_series"
    folder.mkdir()
    placed = folder / "Chainsaw Man 165.cbz"
    placed.write_bytes(b"chapter")
    with patch.object(runtime.current(), "config", Config(ENABLE_META=True, CACHE_DIR=str(tmp_path))):
        tidy_manga_folder(_run(folder))

    assert placed.read_bytes() == b"chapter"


def test_a_manga_download_with_no_destination_stops(tmp_path):
    download = tmp_path / "download"
    download.mkdir()
    (download / "Chainsaw Man 165.cbz").write_bytes(comic_archive())
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID="md-csm", ComicName="Chainsaw Man"))
    run = _run(download, comic_id="md-csm", issue_id=None, release_key="rk-manga")

    with patch.object(runtime.current(), "config", Config()):
        result = process_manga_download(run, Fakes().deps(manga_destination=None))

    assert result.outcome == "stopped"
    assert "No manga destination directory configured" in run.log
    assert (download / "Chainsaw Man 165.cbz").exists()
    assert _journal_rows() == []


def test_an_issue_is_not_saved_over_the_file_of_another_issue(library):
    """A file format without the issue number gives every issue the same name."""
    other = library.series_folder / "Saga.cbz"
    other.write_bytes(b"issue two")
    with get_engine().begin() as conn:
        conn.execute(
            insert(issues).values(
                IssueID="I2", ComicID="C1", Issue_Number="2", Status="Downloaded", Location="Saga.cbz"
            )
        )
    (library.download / "Saga 001.cbz").write_bytes(b"issue one")
    _claim("rk-I1", "I1")

    with patch.object(runtime.current(), "config", Config(RENAME_FILES=True, FILE_FORMAT="$Series")):
        result = process_comic_issue(PostProcessComicMatch("C1", "I1", "1"), _run(library.download), Fakes().deps())

    assert result.outcome == COMPLETED
    assert other.read_bytes() == b"issue two"
    assert (library.series_folder / "Saga #1.cbz").read_bytes() == b"issue one"


def test_an_issue_still_replaces_its_own_file(library):
    placed = library.series_folder / "Saga.cbz"
    placed.write_bytes(b"old copy")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "I1").values(Location="Saga.cbz"))
    (library.download / "Saga 001.cbz").write_bytes(b"new copy")
    _claim("rk-I1", "I1")

    with patch.object(runtime.current(), "config", Config(RENAME_FILES=True, FILE_FORMAT="$Series")):
        process_comic_issue(PostProcessComicMatch("C1", "I1", "1"), _run(library.download), Fakes().deps())

    assert placed.read_bytes() == b"new copy"
    assert [path.name for path in library.series_folder.iterdir()] == ["Saga.cbz"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_download_of_several_issues_is_closed_by_the_grabbed_one(library, fails):
    """Another issue of the same download must not close it before the grabbed one is in the library."""
    matches = []
    with get_engine().begin() as conn:
        conn.execute(
            insert(issues).values(
                IssueID="I2", ComicID="C1", ComicName="Saga", Issue_Number="2", Status="Wanted", IssueDate="2012-04-14"
            )
        )
    for issue_id, number in (("I2", "2"), ("I1", "1")):
        path = library.download / ("Saga 00%s.cbz" % number)
        path.write_bytes(comic_archive())
        matches.append(
            {
                "ComicLocation": str(path),
                "ComicID": "C1",
                "IssueID": issue_id,
                "IssueNumber": number,
                "ComicName": "Saga",
                "SeriesYear": "2012",
                "AnnualType": None,
                "ForcedMatch": False,
                "One-Off": False,
            }
        )
    _claim("rk-I1", "I1")
    stages = []

    def _place(src, dst, purpose, **kwargs):
        stages.append(_stage("rk-I1"))
        if fails and "001" in src:
            raise PlacementError("library is read-only")
        return place(src, dst, purpose, **kwargs)

    deps = Fakes(_place).deps()
    with patch.object(runtime.current(), "config", Config()):
        dispatch_library_matches(_run(library.download), deps, matches, [])

    assert stages == [journal.POST_PROCESSING] * 2
    assert _row(issues, IssueID="I2")["Status"] == "Downloaded"
    assert _row(issues, IssueID="I1")["Status"] == ("Snatched" if fails else "Downloaded")
    assert _stage("rk-I1") == (journal.POST_PROCESSING if fails else journal.POST_PROCESSED)


@pytest.fixture
def manga(tmp_path):
    download = tmp_path / "download"
    download.mkdir()
    folder = tmp_path / "manga" / "Example"
    with get_engine().begin() as conn:
        conn.execute(
            insert(comics).values(
                ComicID="md-1", ComicName="Example", ComicLocation=str(folder), ComicYear="2018", ContentType="manga"
            )
        )
        for number in ("9", "10"):
            conn.execute(
                insert(issues).values(
                    IssueID="c" + number,
                    ComicID="md-1",
                    ComicName="Example",
                    Issue_Number=number,
                    ChapterNumber=number,
                    Status="Snatched",
                    IssueDate="2024-04-01",
                )
            )
    _claim("rk-c9", "c9")
    return types.SimpleNamespace(download=download, folder=folder, root=tmp_path)


def _import_manga(manga, *names, tag_file=None, **config):
    for name in names:
        (manga.download / name).write_bytes(comic_archive())
    deps = Fakes().deps(manga_destination=str(manga.folder.parent))
    if tag_file:
        deps.tag_file.side_effect = tag_file
    run = _run(manga.download, comic_id="md-1", issue_id="c9", release_key="rk-c9", nzb_name="Example 009")
    with patch.object(runtime.current(), "config", Config(MANGA_DESTINATION_DIR=str(manga.folder.parent), **config)):
        return process_manga_download(run, deps)


def test_a_file_of_another_manga_stays_in_the_download(manga):
    _import_manga(manga, "Completely Other Title c200.cbz")

    assert (manga.download / "Completely Other Title c200.cbz").exists()
    assert not manga.folder.exists() or not list(manga.folder.iterdir())
    assert _stage("rk-c9") == journal.MANUAL_REVIEW


def test_the_grabbed_chapter_closes_a_manga_download_of_several(manga):
    _import_manga(manga, "Example 009.cbz", "Example 010.cbz")

    assert [_row(issues, IssueID=i)["Status"] for i in ("c9", "c10")] == ["Downloaded"] * 2
    rows = _journal_rows()
    assert [(row["stage"], row["issueid"]) for row in rows] == [(journal.POST_PROCESSED, "c9")]


def test_the_folder_of_a_tagged_manga_copy_is_removed(manga):
    cache = manga.root / "comicarr_tagged"

    def tag(_folder, issueid=None, filename=None):
        cache.mkdir()
        tagged = cache / "Example 009.cbz"
        tagged.write_bytes(b"tagged")
        return str(tagged)

    _import_manga(manga, "Example 009.cbz", tag_file=tag, ENABLE_META=True, CACHE_DIR=str(manga.root))

    assert (manga.folder / "Example 009.cbz").read_bytes() == b"tagged"
    assert not cache.exists()
