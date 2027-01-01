#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tests for the manual import finalization interface."""

import errno
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest
from sqlalchemy import create_engine, insert, select

from comicarr.app.common import placement
from comicarr.app.config.registry import REGISTRY, readable_keys, writable_keys
from comicarr.app.core import runtime
from comicarr.app.core.tables import importresults
from comicarr.app.imports import finalization
from comicarr.app.imports import queries as import_queries
from comicarr.app.series import router as series_router


def _config(
    *,
    move=False,
    rename=False,
    file_opts="move",
    imp_file_opts=None,
    metadata=False,
    enable_meta=False,
    cbr2cbz_only=False,
):
    return SimpleNamespace(
        IMP_MOVE=move,
        IMP_RENAME=rename,
        IMP_METADATA=metadata,
        ENABLE_META=enable_meta,
        CBR2CBZ_ONLY=cbr2cbz_only,
        FILE_FORMAT="$Series $Issue",
        # Finalization ignored FILE_OPTS entirely before #342 and always moved,
        # so "move" is the setting under which every pre-existing test here was
        # written. The link and copy modes are new behaviour, covered below.
        FILE_OPTS=file_opts,
        IMP_FILE_OPTS=imp_file_opts,
        ARC_FILEOPS=file_opts,
        ARC_FILEOPS_SOFTLINK_RELATIVE=False,
    )


def _ctx(
    *,
    move=False,
    rename=False,
    file_opts="move",
    imp_file_opts=None,
    metadata=False,
    enable_meta=False,
    cbr2cbz_only=False,
):
    return SimpleNamespace(
        config=_config(
            move=move,
            rename=rename,
            file_opts=file_opts,
            imp_file_opts=imp_file_opts,
            metadata=metadata,
            enable_meta=enable_meta,
            cbr2cbz_only=cbr2cbz_only,
        )
    )


def _row(import_id, source_path, *, issue_number=None, filename=None, status="Unmatched"):
    return {
        "impID": import_id,
        "ComicLocation": str(source_path),
        "ComicFilename": filename or source_path.name,
        "IssueNumber": issue_number,
        "Status": status,
    }


@contextmanager
def _environment(rows, target_directory, *, series_id="mal-123", series_name="Berserk"):
    with (
        patch.object(finalization.import_queries, "get_import_rows", return_value=rows),
        patch.object(finalization.import_queries, "get_issue_id", return_value=None),
        patch.object(finalization.import_queries, "mark_imported") as mark_imported,
        patch.object(finalization.series_queries, "get_comic_name", return_value=series_name),
        patch.object(
            finalization.series_queries,
            "get_comic_for_import",
            return_value={"ComicName": series_name, "ComicLocation": str(target_directory)},
        ),
    ):
        yield mark_imported


@pytest.fixture(autouse=True)
def _mock_logger():
    with patch.object(finalization, "logger"):
        yield


def test_preflight_rejects_missing_records_before_adding_manga():
    ctx = SimpleNamespace(config=SimpleNamespace())

    with (
        patch.object(finalization.import_queries, "get_import_rows", return_value=[]),
        patch("comicarr.app.manga.add.add_myanimelist") as add_manga,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="Missing import record") as exc_info:
            finalization.finalize_manual_match(ctx, ["imp-1"], "mal-123")

    assert exc_info.value.phase == "preflight"
    add_manga.assert_not_called()


def test_scalar_import_id_is_treated_as_one_identifier(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()

    with (
        _environment([_row("imp-1", source)], target_directory),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        result = finalization.finalize_manual_match(_ctx(), "imp-1", "mal-123")

    assert result.matched == 1


def test_unexpected_failure_uses_public_error_type():
    with patch.object(finalization.import_queries, "get_import_rows", side_effect=RuntimeError("database offline")):
        with pytest.raises(finalization.ImportFinalizationError, match="database offline") as exc_info:
            finalization.finalize_manual_match(_ctx(), ["imp-1"], "mal-123")

    assert exc_info.value.phase == "finalization"


def test_move_mode_finalizes_through_one_interface(tmp_path):
    source_directory = tmp_path / "inbox"
    target_directory = tmp_path / "library" / "Berserk"
    source_directory.mkdir()
    target_directory.mkdir(parents=True)
    source = source_directory / "chapter 1.cbz"
    source.write_text("chapter")
    rows = [_row("imp-1", source, issue_number="1")]
    events = []

    with (
        _environment(rows, target_directory),
        patch.object(finalization.import_queries, "get_issue_id", return_value="mal-123-ch1"),
        patch.object(
            finalization.import_queries, "mark_imported", side_effect=lambda *_args, **_kwargs: events.append("commit")
        ) as mark_imported,
        patch(
            "comicarr.app.series.rescan.rescan_series", side_effect=lambda *_args: events.append("rescan")
        ) as force_rescan,
    ):
        result = finalization.finalize_manual_match(_ctx(move=True), [" imp-1 ", "imp-1"], "mal-123")

    assert result == finalization.ImportFinalizationResult(1, "mal-123", "Berserk", 1, 0)
    assert not source.exists()
    assert (target_directory / source.name).read_text() == "chapter"
    force_rescan.assert_called_once_with("mal-123")
    mark_imported.assert_called_once_with(
        [("imp-1", "mal-123-ch1")], "mal-123", "Berserk", match_source="manual", match_confidence=100, in_place=False
    )
    assert events == ["rescan", "commit"]


def test_missing_manga_is_added_only_after_preflight(tmp_path):
    source = tmp_path / "chapter 1.cbz"
    target_directory = tmp_path / "library" / "Berserk"
    source.write_text("chapter")
    target_directory.mkdir(parents=True)
    rows = [_row("imp-1", source, issue_number="1")]

    with (
        _environment(rows, target_directory),
        patch.object(finalization.series_queries, "get_comic_name", return_value=None),
        patch.object(
            finalization.series_queries,
            "get_comic_for_import",
            return_value={
                "ComicName": "Berserk",
                "ComicLocation": str(target_directory),
                "Status": "Paused",
                "LastUpdated": "2026-10-12 00:00:00",
            },
        ),
        patch(
            "comicarr.app.series.comic_add.add_comic",
            return_value={"status": "complete", "comicid": "mal-123", "comicname": "Berserk"},
        ) as add,
        patch.object(finalization.import_queries, "get_new_series_issue_id", return_value="mal-123-ch1"),
        patch.object(finalization.import_queries, "require_issue_resolution"),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        result = finalization.finalize_manual_match(_ctx(), ["imp-1"], "mal-123", add_missing=True)

    assert result.series_name == "Berserk"
    add.assert_called_once_with("mal-123", metadata_only=True)


def test_issue_ids_resolve_per_record_with_fallback(tmp_path):
    first = tmp_path / "chapter 1.cbz"
    second = tmp_path / "chapter x.cbz"
    target_directory = tmp_path / "library"
    first.write_text("one")
    second.write_text("two")
    target_directory.mkdir()
    rows = [_row("imp-1", first, issue_number="1"), _row("imp-2", second, issue_number="x")]

    with (
        _environment(rows, target_directory) as mark_imported,
        patch.object(finalization.import_queries, "get_issue_id", side_effect=["chapter-1", None]),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        finalization.finalize_manual_match(
            _ctx(),
            ["imp-1", "imp-2"],
            "mal-123",
            fallback_issue_id="fallback",
        )

    mark_imported.assert_called_once_with(
        [("imp-1", "chapter-1"), ("imp-2", "fallback")],
        "mal-123",
        "Berserk",
        match_source="manual",
        match_confidence=100,
        in_place=True,
    )


def test_move_preflight_rejects_existing_destination(tmp_path):
    source = tmp_path / "inbox" / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.parent.mkdir()
    target_directory.mkdir()
    source.write_text("new")
    (target_directory / source.name).write_text("existing")

    with (
        _environment([_row("imp-1", source)], target_directory) as mark_imported,
        patch("comicarr.app.series.rescan.rescan_series") as force_rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="already exists") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.phase == "preflight"
    assert source.read_text() == "new"
    force_rescan.assert_not_called()
    mark_imported.assert_not_called()


def test_move_does_not_overwrite_destination_created_at_transfer_boundary(tmp_path):
    source = tmp_path / "inbox" / "chapter.cbz"
    target_directory = tmp_path / "library"
    destination = target_directory / source.name
    source.parent.mkdir()
    target_directory.mkdir()
    source.write_text("new")
    original_link = os.link
    link_attempted = False

    def link_with_late_destination(source_path, destination_path):
        nonlocal link_attempted
        if destination_path == str(destination) and not link_attempted:
            link_attempted = True
            destination.write_text("external")
        return original_link(source_path, destination_path)

    with (
        _environment([_row("imp-1", source)], target_directory) as mark_imported,
        patch.object(placement.os, "link", side_effect=link_with_late_destination),
        patch("comicarr.app.series.rescan.rescan_series") as force_rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="File exists") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.phase == "move"
    assert source.read_text() == "new"
    assert destination.read_text() == "external"
    force_rescan.assert_not_called()
    mark_imported.assert_not_called()


def test_no_clobber_move_preserves_cross_filesystem_behavior(tmp_path):
    source = tmp_path / "inbox" / "chapter.cbz"
    destination = tmp_path / "library" / "chapter.cbz"
    source.parent.mkdir()
    destination.parent.mkdir()
    source.write_text("chapter")
    original_link = os.link
    attempts = 0

    def cross_filesystem_once(source_path, destination_path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.EXDEV, "cross-device link")
        return original_link(source_path, destination_path)

    with patch.object(placement.os, "link", side_effect=cross_filesystem_once):
        placement.place(
            str(source),
            str(destination),
            placement.Purpose.IMPORT,
            on_existing=placement.OnExisting.REFUSE,
            config=_config(move=True),
        )

    assert not source.exists()
    assert destination.read_text() == "chapter"
    assert list(destination.parent.glob(".comicarr-import-*")) == []


def test_preflight_rejects_missing_source_file(tmp_path):
    source = tmp_path / "missing.cbz"
    target_directory = tmp_path / "library"
    target_directory.mkdir()

    with patch.object(finalization.import_queries, "get_import_rows", return_value=[_row("imp-1", source)]):
        with pytest.raises(finalization.ImportFinalizationError, match="does not exist") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.phase == "preflight"


@pytest.mark.parametrize("target_value", [None, "file"])
def test_preflight_rejects_invalid_target_directory(tmp_path, target_value):
    source = tmp_path / "chapter.cbz"
    source.write_text("chapter")
    target = None if target_value is None else tmp_path / "not-a-directory"
    if target is not None:
        target.write_text("file")

    with (
        patch.object(finalization.import_queries, "get_import_rows", return_value=[_row("imp-1", source)]),
        patch.object(finalization.series_queries, "get_comic_name", return_value="Berserk"),
        patch.object(
            finalization.series_queries,
            "get_comic_for_import",
            return_value={"ComicName": "Berserk", "ComicLocation": None if target is None else str(target)},
        ),
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="no library directory|not a directory"):
            finalization.finalize_manual_match(_ctx(), ["imp-1"], "mal-123")


def test_move_preflight_rejects_duplicate_destinations(tmp_path):
    first = tmp_path / "one" / "chapter.cbz"
    second = tmp_path / "two" / "chapter.cbz"
    target_directory = tmp_path / "library"
    first.parent.mkdir()
    second.parent.mkdir()
    target_directory.mkdir()
    first.write_text("one")
    second.write_text("two")
    rows = [_row("imp-1", first), _row("imp-2", second)]

    with _environment(rows, target_directory) as mark_imported:
        with pytest.raises(finalization.ImportFinalizationError, match="same destination"):
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1", "imp-2"], "mal-123")

    assert first.exists() and second.exists()
    mark_imported.assert_not_called()


@pytest.mark.parametrize(
    "series_id, kind, name",
    [
        ("md-1", None, "Moon Garden v01.cbz"),
        ("123", "manga", "Moon Garden v01.cbz"),
        ("123", "comic", "Moon Garden 1 (2019).cbz"),
    ],
)
def test_a_manga_file_keeps_its_name_when_imports_are_renamed(tmp_path, series_id, kind, name):
    source = tmp_path / "Moon Garden v01.cbz"
    target_directory = tmp_path / "library"
    source.write_text("volume")
    target_directory.mkdir()

    with (
        _environment([_row("imp-1", source, issue_number="1")], target_directory),
        patch("comicarr.app.downloads.service.rename_param", return_value={"nfilename": "Moon Garden 1 (2019).cbz"}),
        patch.object(
            finalization.series_queries, "get_series_location", return_value={"ComicID": series_id, "ContentType": kind}
        ),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        finalization.finalize_manual_match(_ctx(move=True, rename=True), ["imp-1"], series_id)

    assert [path.name for path in target_directory.iterdir()] == [name]


def test_rename_failure_keeps_original_filename(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()

    with (
        _environment([_row("imp-1", source, issue_number="1")], target_directory),
        patch("comicarr.app.downloads.service.rename_param", side_effect=ValueError("bad format")),
        patch.object(finalization.series_queries, "get_series_location", return_value={"ContentType": "comic"}),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        finalization.finalize_manual_match(_ctx(move=True, rename=True), ["imp-1"], "mal-123")

    assert (target_directory / "chapter.cbz").exists()


def test_second_move_failure_rolls_back_first_move(tmp_path):
    first = tmp_path / "inbox" / "one.cbz"
    second = tmp_path / "inbox" / "two.cbz"
    target_directory = tmp_path / "library"
    first.parent.mkdir()
    target_directory.mkdir()
    first.write_text("one")
    second.write_text("two")
    rows = [_row("imp-1", first), _row("imp-2", second)]
    original_place = placement.place

    def fail_second_move(source_path, destination_path, purpose, **kwargs):
        if source_path == str(second):
            raise placement.PlacementError("disk full")
        return original_place(source_path, destination_path, purpose, **kwargs)

    with (
        _environment(rows, target_directory) as mark_imported,
        patch.object(placement, "place", side_effect=fail_second_move),
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="disk full") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1", "imp-2"], "mal-123")

    assert exc_info.value.rollback_failed is False
    assert first.read_text() == "one" and second.read_text() == "two"
    mark_imported.assert_not_called()


def test_rescan_failure_rolls_back_and_reconciles(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()

    with (
        _environment([_row("imp-1", source)], target_directory) as mark_imported,
        patch(
            "comicarr.app.series.rescan.rescan_series", side_effect=[RuntimeError("scan failed"), None]
        ) as force_rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="scan failed") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.phase == "rescan"
    assert exc_info.value.rollback_failed is False
    assert source.exists()
    assert force_rescan.call_args_list == [call("mal-123"), call("mal-123")]
    mark_imported.assert_not_called()


def test_database_failure_after_move_restores_files_and_reconciles(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()

    with (
        _environment([_row("imp-1", source)], target_directory),
        patch.object(finalization.import_queries, "mark_imported", side_effect=RuntimeError("database unavailable")),
        patch("comicarr.app.series.rescan.rescan_series") as force_rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="database unavailable") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.phase == "commit"
    assert exc_info.value.rollback_failed is False
    assert source.exists()
    assert not (target_directory / source.name).exists()
    assert force_rescan.call_args_list == [call("mal-123"), call("mal-123")]


def test_database_failure_surfaces_incomplete_rollback(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()

    def fail_reverse_move(destination_path, source_path):
        raise OSError("permission denied")

    with (
        _environment([_row("imp-1", source)], target_directory),
        patch.object(finalization.import_queries, "mark_imported", side_effect=RuntimeError("database unavailable")),
        patch.object(placement, "restore_moved_file", side_effect=fail_reverse_move),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="rollback incomplete") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.rollback_failed is True
    assert (target_directory / source.name).exists()


def test_database_failure_does_not_overwrite_recreated_source_during_rollback(tmp_path):
    source = tmp_path / "inbox" / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.parent.mkdir()
    target_directory.mkdir()
    source.write_text("chapter")

    def recreate_source(*_args, **_kwargs):
        source.write_text("external")
        raise RuntimeError("database unavailable")

    with (
        _environment([_row("imp-1", source)], target_directory),
        patch.object(finalization.import_queries, "mark_imported", side_effect=recreate_source),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="rollback incomplete") as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.rollback_failed is True
    assert source.read_text() == "external"
    assert (target_directory / source.name).read_text() == "chapter"


def test_database_failure_surfaces_missing_source_and_destination_during_rollback(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()

    def delete_moved_file(*_args, **_kwargs):
        (target_directory / source.name).unlink()
        raise RuntimeError("database unavailable")

    with (
        _environment([_row("imp-1", source)], target_directory),
        patch.object(finalization.import_queries, "mark_imported", side_effect=delete_moved_file),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        with pytest.raises(
            finalization.ImportFinalizationError, match="source and destination are missing"
        ) as exc_info:
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "mal-123")

    assert exc_info.value.rollback_failed is True


def test_archive_mode_deduplicates_directories_and_is_retryable_after_commit_failure(tmp_path):
    source_directory = tmp_path / "inbox"
    target_directory = tmp_path / "library"
    source_directory.mkdir()
    target_directory.mkdir()
    first = source_directory / "one.cbz"
    second = source_directory / "two.cbz"
    first.write_text("one")
    second.write_text("two")
    rows = [_row("imp-1", first), _row("imp-2", second)]

    with (
        _environment(rows, target_directory),
        patch.object(finalization.import_queries, "mark_imported", side_effect=RuntimeError("database unavailable")),
        patch("comicarr.app.series.rescan.rescan_series") as force_rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError) as exc_info:
            finalization.finalize_manual_match(_ctx(), ["imp-1", "imp-2"], "mal-123")

    assert exc_info.value.phase == "commit"
    assert exc_info.value.rollback_failed is False
    assert first.exists() and second.exists()
    assert force_rescan.call_args_list == [
        call("mal-123", archive=str(source_directory), files=[str(first), str(second)]),
        call("mal-123"),
    ]


def test_process_lock_prevents_finalizations_from_interleaving(tmp_path):
    source = tmp_path / "chapter.cbz"
    target_directory = tmp_path / "library"
    source.write_text("chapter")
    target_directory.mkdir()
    row = _row("imp-1", source)
    state_lock = threading.Lock()
    active = 0
    maximum_active = 0

    def load_rows(_ids):
        nonlocal active, maximum_active
        with state_lock:
            active += 1
            maximum_active = max(maximum_active, active)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return [row]

    with (
        patch.object(finalization.import_queries, "get_import_rows", side_effect=load_rows),
        patch.object(finalization.import_queries, "get_issue_id", return_value=None),
        patch.object(finalization.import_queries, "mark_imported"),
        patch.object(finalization.series_queries, "get_comic_name", return_value="Berserk"),
        patch.object(
            finalization.series_queries,
            "get_comic_for_import",
            return_value={"ComicName": "Berserk", "ComicLocation": str(target_directory)},
        ),
        patch("comicarr.app.series.rescan.rescan_series"),
    ):
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(finalization.finalize_manual_match, _ctx(), ["imp-1"], "mal-123") for _ in range(2)
            ]
            for future in futures:
                future.result()

    assert maximum_active == 1


def test_mark_imported_rolls_back_all_updates_when_one_record_is_no_longer_pending():
    engine = create_engine("sqlite://")
    importresults.create(engine)
    with engine.begin() as conn:
        conn.execute(
            insert(importresults),
            [
                {"impID": "imp-1", "Status": "Unmatched"},
                {"impID": "imp-2", "Status": "Imported"},
            ],
        )

    with patch.object(import_queries.db, "get_engine", return_value=engine):
        with pytest.raises(import_queries.ImportRecordChangedError, match="imp-2"):
            import_queries.mark_imported(
                [("imp-1", "issue-1"), ("imp-2", "issue-2")],
                "mal-123",
                "Berserk",
            )

    with engine.connect() as conn:
        rows = {row.impID: row.Status for row in conn.execute(select(importresults.c.impID, importresults.c.Status))}
    assert rows == {"imp-1": "Unmatched", "imp-2": "Imported"}


def test_mark_imported_treats_imported_status_case_insensitively():
    engine = create_engine("sqlite://")
    importresults.create(engine)
    with engine.begin() as conn:
        conn.execute(insert(importresults), {"impID": "imp-1", "Status": "imported"})

    with patch.object(import_queries.db, "get_engine", return_value=engine):
        with pytest.raises(import_queries.ImportRecordChangedError, match="imp-1"):
            import_queries.mark_imported([("imp-1", None)], "mal-123", "Berserk")


def test_mark_imported_does_not_recreate_a_deleted_record():
    engine = create_engine("sqlite://")
    importresults.create(engine)

    with patch.object(import_queries.db, "get_engine", return_value=engine):
        with pytest.raises(import_queries.ImportRecordChangedError, match="imp-missing"):
            import_queries.mark_imported([("imp-missing", None)], "mal-123", "Berserk")

    with engine.connect() as conn:
        assert conn.execute(select(importresults.c.impID)).all() == []


def test_get_issue_id_prefers_chapter_number_then_falls_back_to_issue_number():
    with patch.object(import_queries.db, "select_one", side_effect=[None, {"IssueID": "issue-row"}]) as select_one:
        result = import_queries.get_issue_id("mal-123", "1")

    assert result == "issue-row"
    assert select_one.call_count == 2

    with patch.object(import_queries.db, "select_one", return_value={"IssueID": "chapter-row"}) as select_one:
        result = import_queries.get_issue_id("mal-123", "1")

    assert result == "chapter-row"
    assert select_one.call_count == 1


def test_router_preserves_success_response_shape():
    expected = finalization.ImportFinalizationResult(2, "mal-123", "Berserk", 2, 0)
    with patch.object(series_router.import_finalization, "finalize_manual_match", return_value=expected):
        response = series_router.match_import(
            {"imp_ids": ["imp-1", "imp-2"], "comic_id": "mal-123"},
            ctx=_ctx(),
        )

    assert response == {
        "success": True,
        "matched": 2,
        "imported": 2,
        "comic_id": "mal-123",
        "comic_name": "Berserk",
        "moved": 2,
        "archived": 0,
    }


@pytest.mark.parametrize(
    ("imp_ids", "stored_name", "request_name", "expected_name"),
    [
        ([""], "Stored Series", "Request Series", "Stored Series"),
        (",,", None, "Request Series", "Request Series"),
    ],
)
def test_router_preserves_normalized_empty_success_response(
    imp_ids,
    stored_name,
    request_name,
    expected_name,
):
    with (
        patch.object(series_router.series_queries, "get_comic_name", return_value=stored_name),
        patch.object(series_router.import_finalization, "finalize_manual_match") as finalize,
    ):
        response = series_router.match_import(
            {
                "imp_ids": imp_ids,
                "comic_id": "mal-123",
                "comic_name": request_name,
            },
            ctx=_ctx(),
        )

    assert response == {
        "success": True,
        "matched": 0,
        "imported": 0,
        "comic_id": "mal-123",
        "comic_name": expected_name,
        "moved": 0,
        "archived": 0,
    }
    finalize.assert_not_called()


def test_router_preserves_error_response_shape():
    error = finalization.ImportFinalizationError("disk full", phase="move")
    with patch.object(series_router.import_finalization, "finalize_manual_match", side_effect=error):
        response = series_router.match_import(
            {"imp_ids": ["imp-1"], "comic_id": "mal-123"},
            ctx=_ctx(),
        )

    assert response.status_code == 500
    assert json.loads(response.body) == {"detail": "disk full"}


class TestFinalizationHonoursFileOpts:
    """Finalization always moved, whatever FILE_OPTS said.

    The link and copy modes exist precisely so the download folder survives, so
    an operator running one of them lost their source file on every manual
    import. These are new behaviour -- there is no prior art to characterize.
    """

    @staticmethod
    def _finalize(tmp_path, file_opts):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")

        with (
            _environment([_row("imp-1", source)], target_directory) as mark_imported,
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            result = finalization.finalize_manual_match(_ctx(move=True, file_opts=file_opts), ["imp-1"], "mal-123")

        return source, target_directory / source.name, result, mark_imported

    @pytest.mark.parametrize("file_opts", ("copy", "hardlink", "softlink"))
    def test_source_preserving_modes_leave_the_operators_file_alone(self, tmp_path, file_opts):
        source, destination, result, mark_imported = self._finalize(tmp_path, file_opts)

        assert source.exists(), "%s must not consume the import source" % file_opts
        assert not source.is_symlink(), "an import must not replace the inbox file with a link"
        assert source.read_text() == "chapter"
        assert destination.exists()
        assert result.moved == 1
        mark_imported.assert_called_once()

    def test_move_still_consumes_the_source(self, tmp_path):
        source, destination, _result, _mark = self._finalize(tmp_path, "move")

        assert not source.exists()
        assert destination.read_text() == "chapter"

    def test_hardlink_publishes_one_inode_under_two_names(self, tmp_path):
        source, destination, _result, _mark = self._finalize(tmp_path, "hardlink")

        assert os.path.samefile(source, destination)

    def test_softlink_points_the_library_at_the_inbox_file(self, tmp_path):
        source, destination, _result, _mark = self._finalize(tmp_path, "softlink")

        assert destination.is_symlink()
        assert os.path.realpath(destination) == os.path.realpath(source)

    @pytest.mark.parametrize("file_opts", ("copy", "hardlink", "softlink"))
    def test_an_existing_destination_is_still_refused(self, tmp_path, file_opts):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("new")
        (target_directory / source.name).write_text("the operator's file")

        with (
            _environment([_row("imp-1", source)], target_directory) as mark_imported,
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            with pytest.raises(finalization.ImportFinalizationError, match="already exists"):
                finalization.finalize_manual_match(_ctx(move=True, file_opts=file_opts), ["imp-1"], "mal-123")

        assert (target_directory / source.name).read_text() == "the operator's file"
        assert source.read_text() == "new"
        mark_imported.assert_not_called()


class TestRollbackUnderSourcePreservingModes:
    """Rolling back a copy or a link means removing the destination.

    Moving it back would be wrong: the source never left. Under hardlink the two
    paths are one inode, so a naive move-back would destroy the only name.
    """

    @pytest.mark.parametrize("file_opts", ("copy", "hardlink", "softlink"))
    def test_a_later_failure_removes_the_placed_file_and_keeps_both_sources(self, tmp_path, file_opts):
        first = tmp_path / "inbox" / "one.cbz"
        second = tmp_path / "inbox" / "two.cbz"
        target_directory = tmp_path / "library"
        first.parent.mkdir()
        target_directory.mkdir()
        first.write_text("one")
        second.write_text("two")
        original_place = placement.place

        def fail_second(source_path, destination_path, purpose, **kwargs):
            if source_path == str(second):
                raise placement.PlacementError("disk full")
            return original_place(source_path, destination_path, purpose, **kwargs)

        with (
            _environment([_row("imp-1", first), _row("imp-2", second)], target_directory) as mark_imported,
            patch.object(placement, "place", side_effect=fail_second),
        ):
            with pytest.raises(finalization.ImportFinalizationError, match="disk full") as exc_info:
                finalization.finalize_manual_match(_ctx(move=True, file_opts=file_opts), ["imp-1", "imp-2"], "mal-123")

        assert exc_info.value.rollback_failed is False
        assert first.read_text() == "one", "the first source must survive its rollback"
        assert second.read_text() == "two"
        assert not (target_directory / first.name).exists(), "the placed file must be removed, not moved back"
        mark_imported.assert_not_called()

    @pytest.mark.parametrize("file_opts", ("copy", "hardlink", "softlink"))
    def test_a_database_failure_removes_the_placed_file(self, tmp_path, file_opts):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")

        with (
            _environment([_row("imp-1", source)], target_directory),
            patch.object(
                finalization.import_queries, "mark_imported", side_effect=RuntimeError("database unavailable")
            ),
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            with pytest.raises(finalization.ImportFinalizationError, match="database unavailable"):
                finalization.finalize_manual_match(_ctx(move=True, file_opts=file_opts), ["imp-1"], "mal-123")

        assert source.read_text() == "chapter"
        assert not (target_directory / source.name).exists()

    def test_rollback_reads_what_happened_not_what_was_configured(self, tmp_path):
        """A hardlink that hit EXDEV ran as a copy. Rollback must follow the
        result, not FILE_OPTS -- otherwise the mode it reads is a lie."""
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")
        real_link = os.link
        seen = []

        def exdev_on_the_first_publish(source_path, destination_path, *args, **kwargs):
            seen.append(destination_path)
            if len(seen) == 1:
                raise OSError(errno.EXDEV, "cross-device link")
            return real_link(source_path, destination_path, *args, **kwargs)

        with (
            _environment([_row("imp-1", source)], target_directory),
            patch.object(placement.os, "link", side_effect=exdev_on_the_first_publish),
            patch.object(
                finalization.import_queries, "mark_imported", side_effect=RuntimeError("database unavailable")
            ),
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            with pytest.raises(finalization.ImportFinalizationError) as exc_info:
                finalization.finalize_manual_match(_ctx(move=True, file_opts="hardlink"), ["imp-1"], "mal-123")

        assert exc_info.value.rollback_failed is False, "rollback must not have tried to move a copy back"
        assert source.read_text() == "chapter"
        assert not (target_directory / source.name).exists()


def test_imp_file_opts_is_an_optional_import_override():
    key = REGISTRY["IMP_FILE_OPTS"]
    assert key.type is str
    assert key.section == "Import"
    assert key.default == ""
    assert key.readable is True
    assert key.writable is True
    assert "IMP_FILE_OPTS" in readable_keys()
    assert "IMP_FILE_OPTS" in writable_keys()
    file_opts = REGISTRY["FILE_OPTS"]
    assert file_opts.readable is False
    assert file_opts.writable is False


class TestImportFileOptsIndependentOfFileOpts:
    """IMP_FILE_OPTS is the import-only override. FILE_OPTS stays the download mode."""

    def test_move_imports_while_file_opts_stays_copy(self, tmp_path):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")

        with (
            _environment([_row("imp-1", source)], target_directory) as mark_imported,
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            result = finalization.finalize_manual_match(
                _ctx(move=True, file_opts="copy", imp_file_opts="move"),
                ["imp-1"],
                "mal-123",
            )

        assert result.moved == 1
        assert not source.exists()
        assert (target_directory / source.name).read_text() == "chapter"
        mark_imported.assert_called_once()

    def test_database_failure_rolls_back_a_move_when_file_opts_is_copy(self, tmp_path):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")

        with (
            _environment([_row("imp-1", source)], target_directory),
            patch.object(
                finalization.import_queries, "mark_imported", side_effect=RuntimeError("database unavailable")
            ),
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            with pytest.raises(finalization.ImportFinalizationError, match="database unavailable") as exc_info:
                finalization.finalize_manual_match(
                    _ctx(move=True, file_opts="copy", imp_file_opts="move"),
                    ["imp-1"],
                    "mal-123",
                )

        assert exc_info.value.rollback_failed is False
        assert source.read_text() == "chapter"
        assert not (target_directory / source.name).exists()

    def test_copy_imports_keep_the_source_while_file_opts_is_move(self, tmp_path):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")

        with (
            _environment([_row("imp-1", source)], target_directory),
            patch("comicarr.app.series.rescan.rescan_series"),
        ):
            result = finalization.finalize_manual_match(
                _ctx(move=True, file_opts="move", imp_file_opts="copy"),
                ["imp-1"],
                "mal-123",
            )

        assert result.moved == 1
        assert source.read_text() == "chapter"
        assert (target_directory / source.name).read_text() == "chapter"

    @pytest.mark.parametrize("imp_file_opts", ("move", "copy", "hardlink", "softlink"))
    def test_archive_mode_ignores_the_import_operation(self, tmp_path, imp_file_opts):
        source = tmp_path / "inbox" / "chapter.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_text("chapter")

        with (
            _environment([_row("imp-1", source)], target_directory),
            patch("comicarr.app.series.rescan.rescan_series") as force_rescan,
        ):
            result = finalization.finalize_manual_match(
                _ctx(move=False, file_opts="copy", imp_file_opts=imp_file_opts),
                ["imp-1"],
                "mal-123",
            )

        assert result.archived == 1
        assert result.moved == 0
        assert source.read_text() == "chapter"
        assert list(target_directory.iterdir()) == []
        assert force_rescan.call_args_list == [
            call("mal-123", archive=str(source.parent), files=[str(source)]),
            call("mal-123"),
        ]


class TestWriteMetadataOnImport:
    """IMP_METADATA was registered and shown in Settings but never read.

    Inbox auto-import and POST /api/series/import/match both end in
    finalize_manual_match, so tagging lives here — the same cmtag.run post-
    processing and the metatag API already call. Failure must not roll back a
    committed import, and a CBR->CBZ rename must rescan so Location is the
    final file.
    """

    @pytest.fixture(autouse=True)
    def _series_arguments(self):
        with patch(
            "comicarr.app.metadata.service.cmtag_series_arguments",
            return_value={"comversion": "v2016", "readingorder": None, "agerating": "Teen"},
        ) as series_arguments:
            yield series_arguments

    @staticmethod
    def _finalize(
        tmp_path,
        *,
        metadata,
        enable_meta=False,
        cbr2cbz_only=False,
        move=True,
        file_opts="copy",
        cmtag_return,
        issue_id="cv-1",
    ):
        source = tmp_path / "inbox" / "issue 1.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_bytes(b"untagged")
        events = []

        def mark(*_args, **_kwargs):
            events.append("commit")

        def tagger(*_args, **kwargs):
            events.append("tag")
            if callable(cmtag_return):
                return cmtag_return(kwargs["filename"])
            return cmtag_return

        with (
            _environment([_row("imp-1", source, issue_number="1")], target_directory),
            patch.object(finalization.import_queries, "get_issue_id", return_value=issue_id),
            patch.object(finalization.import_queries, "mark_imported", side_effect=mark) as mark_imported,
            patch(
                "comicarr.app.series.rescan.rescan_series",
                side_effect=lambda *_args, **_kwargs: events.append("rescan"),
            ),
            patch("comicarr.app.metadata.tagging.run", side_effect=tagger) as mock_cmtag,
        ):
            result = finalization.finalize_manual_match(
                _ctx(
                    move=move,
                    file_opts=file_opts,
                    metadata=metadata,
                    enable_meta=enable_meta,
                    cbr2cbz_only=cbr2cbz_only,
                ),
                ["imp-1"],
                "cv-100",
            )

        destination = target_directory / source.name if move else source
        return result, mock_cmtag, mark_imported, events, source, destination

    def test_imp_metadata_off_does_not_invoke_the_tagger(self, tmp_path):
        _result, mock_cmtag, mark_imported, events, _source, destination = self._finalize(
            tmp_path, metadata=False, enable_meta=True, cmtag_return="unused"
        )

        mock_cmtag.assert_not_called()
        mark_imported.assert_called_once()
        assert destination.read_bytes() == b"untagged"
        assert events == ["rescan", "commit"]

    def test_imp_metadata_on_invokes_the_tagger_when_enable_meta_is_on(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"tagged")

        _result, mock_cmtag, _mark, events, _source, destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, cmtag_return=str(tagged)
        )

        mock_cmtag.assert_called_once()
        assert mock_cmtag.call_args.kwargs["filename"] == str(destination)
        assert mock_cmtag.call_args.kwargs["issueid"] == "cv-1"
        assert mock_cmtag.call_args.kwargs["manualmeta"] is True
        assert destination.read_bytes() == b"tagged"
        assert events == ["rescan", "commit", "tag"]

    def test_tags_reach_a_share_that_refuses_modes(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"tagged")

        with patch.object(placement.os, "chmod", side_effect=PermissionError(errno.EPERM, "refused")):
            _result, _cmtag, _mark, _events, _source, destination = self._finalize(
                tmp_path, metadata=True, enable_meta=True, cmtag_return=str(tagged)
            )

        assert destination.read_bytes() == b"tagged"
        assert os.listdir(destination.parent) == [destination.name]

    def test_imp_metadata_on_without_enable_meta_or_cbr2cbz_skips_tagging(self, tmp_path):
        _result, mock_cmtag, mark_imported, _events, _source, destination = self._finalize(
            tmp_path, metadata=True, enable_meta=False, cbr2cbz_only=False, cmtag_return="unused"
        )

        mock_cmtag.assert_not_called()
        mark_imported.assert_called_once()
        assert destination.read_bytes() == b"untagged"

    def test_cbr2cbz_only_still_runs_the_tagger(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"tagged")

        _result, mock_cmtag, _mark, _events, _source, _destination = self._finalize(
            tmp_path, metadata=True, enable_meta=False, cbr2cbz_only=True, cmtag_return=str(tagged)
        )

        mock_cmtag.assert_called_once()

    @pytest.mark.parametrize("sentinel", ["fail", "corrupt", "unrar error"])
    def test_a_tagging_sentinel_does_not_roll_back_the_import(self, tmp_path, sentinel):
        result, _cmtag, mark_imported, events, source, destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, cmtag_return=sentinel
        )

        assert result.matched == 1
        mark_imported.assert_called_once()
        assert destination.read_bytes() == b"untagged"
        assert source.exists(), "copy mode must leave the inbox original"
        assert events == ["rescan", "commit", "tag"]

    def test_the_activity_names_an_imported_file_that_stayed_untagged(self, tmp_path):
        from comicarr.app.metadata.tagging import NotTagged

        with patch("comicarr.app.activity.producers.emit_tag_activity") as emit:
            self._finalize(
                tmp_path, metadata=True, enable_meta=True, cmtag_return=NotTagged("fail", "untaggable_format")
            )

        emit.assert_called_once()
        assert emit.call_args.args == ("failed",)
        assert emit.call_args.kwargs["issueid"] == "cv-1"
        assert emit.call_args.kwargs["reason_code"] == "untaggable_format"

    def test_a_tagging_exception_does_not_roll_back_the_import(self, tmp_path):
        def boom(_filename):
            raise RuntimeError("comictagger missing")

        result, _cmtag, mark_imported, _events, _source, destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, cmtag_return=boom
        )

        assert result.matched == 1
        mark_imported.assert_called_once()
        assert destination.read_bytes() == b"untagged"

    def test_cbr_to_cbz_replaces_the_placed_file_and_rescans(self, tmp_path):
        source = tmp_path / "inbox" / "issue 1.cbr"
        target_directory = tmp_path / "library"
        cache = tmp_path / "cache"
        source.parent.mkdir()
        target_directory.mkdir()
        cache.mkdir()
        source.write_bytes(b"rar")
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"cbz")
        events = []

        with (
            _environment([_row("imp-1", source, issue_number="1")], target_directory),
            patch.object(finalization.import_queries, "get_issue_id", return_value="cv-1"),
            patch.object(
                finalization.import_queries,
                "mark_imported",
                side_effect=lambda *_args, **_kwargs: events.append("commit"),
            ),
            patch(
                "comicarr.app.series.rescan.rescan_series",
                side_effect=lambda *_args, **_kwargs: events.append("rescan"),
            ) as force_rescan,
            patch("comicarr.app.metadata.tagging.run", return_value=str(tagged)) as mock_cmtag,
        ):
            result = finalization.finalize_manual_match(
                _ctx(move=True, file_opts="copy", metadata=True, enable_meta=True),
                ["imp-1"],
                "cv-100",
            )

        assert result.matched == 1
        mock_cmtag.assert_called_once()
        assert mock_cmtag.call_args.kwargs["filename"] == str(target_directory / "issue 1.cbr")
        assert not (target_directory / "issue 1.cbr").exists()
        assert (target_directory / "issue 1.cbz").read_bytes() == b"cbz"
        assert events == ["rescan", "commit", "rescan"]
        assert force_rescan.call_count == 2

    def test_archive_in_place_tags_the_source_file(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"tagged")

        _result, mock_cmtag, mark_imported, _events, source, _destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, move=False, cmtag_return=str(tagged)
        )

        mock_cmtag.assert_called_once()
        assert mock_cmtag.call_args.kwargs["filename"] == str(source)
        assert source.read_bytes() == b"tagged"
        mark_imported.assert_called_once()

    def test_files_without_an_issue_id_are_not_tagged(self, tmp_path):
        _result, mock_cmtag, mark_imported, _events, _source, destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, cmtag_return="unused", issue_id=None
        )

        mock_cmtag.assert_not_called()
        mark_imported.assert_called_once()
        assert destination.read_bytes() == b"untagged"

    def test_tagger_gets_the_series_fields_post_processing_passes(self, tmp_path, _series_arguments):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"tagged")

        _result, mock_cmtag, _mark, _events, _source, _destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, cmtag_return=str(tagged)
        )

        _series_arguments.assert_called_once_with("cv-1", "cv-100", None, None, None)
        assert mock_cmtag.call_args.kwargs["comversion"] == "v2016"
        assert mock_cmtag.call_args.kwargs["agerating"] == "Teen"
        assert "readingorder" in mock_cmtag.call_args.kwargs

    def test_tagging_runs_after_the_finalization_lock_is_released(self, tmp_path):
        held_during_tagging = []

        def tagger(_filename):
            held_during_tagging.append(finalization._FINALIZATION_LOCK.locked())
            return "fail"

        self._finalize(tmp_path, metadata=True, enable_meta=True, cmtag_return=tagger)

        assert held_during_tagging == [False], "a slow ComicTagger run must not block other imports"

    def test_hardlink_import_leaves_the_inbox_original_untouched(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"tagged")

        _result, _cmtag, _mark, _events, source, destination = self._finalize(
            tmp_path, metadata=True, enable_meta=True, file_opts="hardlink", cmtag_return=str(tagged)
        )

        assert destination.read_bytes() == b"tagged"
        assert source.read_bytes() == b"untagged", "tagging must not write through the shared inode"
        assert not os.path.samefile(source, destination)
        assert [p.name for p in destination.parent.iterdir()] == [destination.name], "no staged temp file left"

    def test_archive_in_place_cbr_to_cbz_rescans_the_import_directory(self, tmp_path):
        source = tmp_path / "inbox" / "issue 1.cbr"
        target_directory = tmp_path / "library"
        cache = tmp_path / "cache"
        source.parent.mkdir()
        target_directory.mkdir()
        cache.mkdir()
        source.write_bytes(b"rar")
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"cbz")

        with (
            _environment([_row("imp-1", source, issue_number="1")], target_directory),
            patch.object(finalization.import_queries, "get_issue_id", return_value="cv-1"),
            patch("comicarr.app.series.rescan.rescan_series") as force_rescan,
            patch("comicarr.app.metadata.tagging.run", return_value=str(tagged)),
        ):
            finalization.finalize_manual_match(
                _ctx(move=False, metadata=True, enable_meta=True),
                ["imp-1"],
                "cv-100",
            )

        inbox = os.path.abspath(source.parent)
        assert (source.parent / "issue 1.cbz").read_bytes() == b"cbz"
        assert not source.exists()
        # Import archive + series rescan, then the same pair again for the .cbz.
        assert force_rescan.call_args_list[-2:] == [
            call("cv-100", archive=inbox, files=[os.path.join(inbox, "issue 1.cbz")]),
            call("cv-100"),
        ]

    def test_cbr_to_cbz_never_overwrites_an_existing_cbz(self, tmp_path):
        source = tmp_path / "inbox" / "issue 1.cbr"
        target_directory = tmp_path / "library"
        cache = tmp_path / "cache"
        source.parent.mkdir()
        target_directory.mkdir()
        cache.mkdir()
        source.write_bytes(b"rar")
        (target_directory / "issue 1.cbz").write_bytes(b"existing")
        tagged = cache / "issue 1.cbz"
        tagged.write_bytes(b"cbz")

        with (
            _environment([_row("imp-1", source, issue_number="1")], target_directory),
            patch.object(finalization.import_queries, "get_issue_id", return_value="cv-1"),
            patch("comicarr.app.series.rescan.rescan_series"),
            patch("comicarr.app.metadata.tagging.run", return_value=str(tagged)),
        ):
            result = finalization.finalize_manual_match(
                _ctx(move=True, file_opts="copy", metadata=True, enable_meta=True),
                ["imp-1"],
                "cv-100",
            )

        assert result.matched == 1
        assert (target_directory / "issue 1.cbz").read_bytes() == b"existing"
        assert (target_directory / "issue 1.cbr").read_bytes() == b"rar"


@pytest.mark.parametrize("move", [True, False])
@pytest.mark.parametrize("absolute", [True, False])
def test_auto_import_protects_existing_issue_file(tmp_path, move, absolute):
    source = tmp_path / "inbox.cbz"
    source.write_bytes(b"new file")
    library = tmp_path / "library"
    library.mkdir()
    existing = library / "previous.cbz"
    existing.write_bytes(b"original file")
    rows = [_row("imp-1", source, issue_number="1")]
    with (
        _environment(rows, library, series_id="cv-1") as mark_imported,
        patch.object(finalization.import_queries, "get_issue_id", return_value="issue-1"),
        patch.object(
            finalization.series_queries,
            "get_issue_full",
            return_value=[
                {
                    "IssueID": "issue-1",
                    "Location": str(existing) if absolute else existing.name,
                }
            ],
        ),
        patch("comicarr.app.series.rescan.rescan_series") as rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="Possible duplicate") as exc_info:
            finalization.finalize_manual_match(_ctx(move=move), ["imp-1"], "cv-1", match_source="inbox-auto")
    assert exc_info.value.phase == "preflight"
    assert existing.read_bytes() == b"original file"
    assert source.read_bytes() == b"new file"
    mark_imported.assert_not_called()
    rescan.assert_not_called()


def test_unnumbered_auto_import_protects_existing_series_files(tmp_path):
    source = tmp_path / "X-Men.cbz"
    source.write_bytes(b"new")
    library = tmp_path / "library"
    library.mkdir()
    existing = library / "issue1.cbz"
    existing.write_bytes(b"original")
    with (
        _environment([_row("imp-1", source)], library),
        patch.object(finalization.series_queries, "get_issues_full", return_value=[{"Location": existing.name}]),
        patch("comicarr.app.series.rescan.rescan_series") as rescan,
    ):
        with pytest.raises(finalization.ImportFinalizationError, match="Possible duplicate"):
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "cv-1", match_source="inbox-auto")
    assert source.read_bytes() == b"new"
    assert existing.read_bytes() == b"original"
    rescan.assert_not_called()


def test_auto_duplicate_leaves_database_issue_and_import_unchanged(tmp_path):
    from comicarr.app.core.tables import comics, issues

    source = tmp_path / "inbox.cbz"
    source.write_bytes(b"new")
    library = tmp_path / "library"
    library.mkdir()
    existing = library / "old.cbz"
    existing.write_bytes(b"original")
    engine = create_engine("sqlite://")
    for table in (comics, issues, importresults):
        table.create(engine)
    with engine.begin() as conn:
        conn.execute(insert(comics), {"ComicID": "cv-1", "ComicName": "X-Men", "ComicLocation": str(library)})
        conn.execute(
            insert(issues),
            {
                "IssueID": "issue-1",
                "ComicID": "cv-1",
                "Issue_Number": "1",
                "Location": existing.name,
                "Status": "Downloaded",
            },
        )
        conn.execute(insert(importresults), _row("imp-1", source, issue_number="1"))
    with (
        patch.object(import_queries.db, "get_engine", return_value=engine),
        patch("comicarr.app.series.rescan.rescan_series") as rescan,
    ):
        with pytest.raises(finalization.ImportDuplicateError):
            finalization.finalize_manual_match(_ctx(move=True), ["imp-1"], "cv-1", match_source="inbox-auto")
    with engine.connect() as conn:
        issue = conn.execute(select(issues)).mappings().one()
        pending = conn.execute(select(importresults)).mappings().one()
    assert issue["Location"] == "old.cbz"
    assert issue["Status"] == "Downloaded"
    assert pending["Status"] == "Unmatched"
    assert pending["ComicID"] is None
    assert source.read_bytes() == b"new"
    assert existing.read_bytes() == b"original"
    rescan.assert_not_called()
    engine.dispose()


@pytest.mark.usefixtures("files_have_settled")
@pytest.mark.parametrize("unselected", [True, False])
def test_auto_archive_rescan_consumes_only_selected_files(tmp_path, unselected):
    from comicarr.app.core.tables import comics, issues, metadata
    from comicarr.app.imports import importinbox

    inbox = tmp_path / "inbox" / "X-Men"
    inbox.mkdir(parents=True)
    library = tmp_path / "library"
    library.mkdir()
    old = tmp_path / "old.cbz"
    old.write_bytes(b"original")
    incoming1 = inbox / "X-Men 001 (2024).cbz"
    if unselected:
        incoming1.write_bytes(b"new one")
    incoming2 = inbox / "X-Men 002 (2024).cbz"
    incoming2.write_bytes(b"new two")
    torrent_copy = inbox / ("a" * 40 + ".copy") / "X-Men 003 (2024).cbz"
    torrent_copy.parent.mkdir()
    torrent_copy.write_bytes(b"torrent copy")
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            comics.insert(),
            dict(
                ComicID="cv-1",
                ComicName="X-Men",
                ComicPublisher="Marvel",
                ComicYear="2024",
                ComicLocation=str(library),
                Type="Print",
                Status="Active",
            ),
        )
        for number in (1, 2):
            conn.execute(
                issues.insert(),
                dict(
                    IssueID=f"issue-{number}",
                    ComicID="cv-1",
                    Issue_Number=str(number),
                    Int_IssueNumber=number * 1000,
                    IssueDate="2024-01-01",
                    Status="Archived" if number == 1 else "Wanted",
                    Location=str(old) if number == 1 else None,
                ),
            )
        if unselected:
            conn.execute(
                importresults.insert(),
                dict(
                    impID=importinbox._filepath_to_impid(str(incoming1)),
                    ComicLocation=str(incoming1),
                    ComicFilename=incoming1.name,
                    IssueNumber="1",
                    Status="Imported",
                ),
            )
    config = SimpleNamespace(
        AUTO_IMPORT_CONFIDENCE=85,
        IMP_MOVE=False,
        IMP_METADATA=False,
        ENABLE_META=False,
        CBR2CBZ_ONLY=False,
        ANNUALS_ON=False,
        MULTIPLE_DEST_DIRS=None,
        DUPECONSTRAINT="filesize",
        IGNORE_HAVETOTAL=False,
        IGNORE_TOTAL=False,
        SNATCHED_HAVETOTAL=False,
        ENFORCE_PERMS=False,
        AUTOWANT_ALL=False,
        IGNORE_SEARCH_WORDS=[],
        ENABLE_TORRENTS=False,
    )
    with (
        patch.object(import_queries.db, "get_engine", return_value=engine),
        patch.object(runtime.current(), "config", config),
        patch("comicarr.app.core.runtime.get_runtime_if_initialized", return_value=SimpleNamespace(config=config)),
    ):
        key, info = next(iter(importinbox._collect_file_groups(str(tmp_path / "inbox")).items()))
        result = importinbox._match_group(key, info, importinbox._load_library_series())
    with engine.connect() as conn:
        issue1 = conn.execute(select(issues).where(issues.c.IssueID == "issue-1")).mappings().one()
        pending = (
            conn.execute(
                select(importresults).where(importresults.c.impID == importinbox._filepath_to_impid(str(incoming2)))
            )
            .mappings()
            .one()
        )
    assert issue1["Location"] == str(old)
    assert old.read_bytes() == b"original"
    assert incoming2.read_bytes() == b"new two"
    assert result == {"auto_imported": 1, "queued_for_review": 0}
    assert pending["Status"] == "Imported"
    engine.dispose()


@pytest.fixture
def drop_folder(tmp_path, monkeypatch, files_have_settled):
    """An import folder whose files are imported in place, with a library of three comics and two manga."""
    from comicarr.app.core import db
    from comicarr.app.core.tables import comics, issues, metadata
    from comicarr.app.imports import importinbox

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    config = SimpleNamespace(
        IMPORT_DIR=str(inbox),
        AUTO_IMPORT_ENABLED=True,
        AUTO_IMPORT_CONFIDENCE=80,
        IMP_MOVE=False,
        IMP_METADATA=False,
        ANNUALS_ON=False,
        MULTIPLE_DEST_DIRS=None,
        DUPECONSTRAINT="filesize",
        IGNORE_HAVETOTAL=False,
        IGNORE_TOTAL=False,
        SNATCHED_HAVETOTAL=False,
        ENFORCE_PERMS=False,
        AUTOWANT_ALL=False,
        IGNORE_SEARCH_WORDS=[],
        ENABLE_TORRENTS=False,
    )
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    names = {
        "1": "Harbor Lights",
        "2": "Copper Moon",
        "3": "Glass Orchard",
        "md-1": "Night Garden",
        "md-2": "Paper Moon",
    }
    with db.get_engine().begin() as conn:
        for comic_id, name in names.items():
            folder = tmp_path / "library" / name
            folder.mkdir(parents=True)
            manga = comic_id.startswith("md-")
            conn.execute(
                comics.insert(),
                dict(
                    ComicID=comic_id,
                    ComicName=name,
                    ComicSortName=name,
                    ComicPublisher="P",
                    ComicYear="2026",
                    ComicLocation=str(folder),
                    Type="Print",
                    Status="Active",
                    ContentType="manga" if manga else "comic",
                ),
            )
            for number in range(1, 6):
                conn.execute(
                    issues.insert(),
                    dict(
                        IssueID="%s-%d" % (comic_id, number),
                        ComicID=comic_id,
                        Issue_Number=str(number),
                        ChapterNumber=str(number) if manga else None,
                        Int_IssueNumber=number * 1000,
                        IssueDate="2026-01-01",
                        Status="Skipped",
                    ),
                )

    def owned():
        rows = db.select_all(select(issues).where(issues.c.Location.is_not(None)))
        return {row["IssueID"]: (row["Status"], row["Location"]) for row in rows}

    def waiting():
        rows = db.select_all(select(importresults).where(importresults.c.Status != "Imported"))
        return {row["ComicFilename"]: row["Status"] for row in rows}

    yield SimpleNamespace(path=inbox, scan=importinbox.inboxScan, owned=owned, waiting=waiting, config=config)
    db.shutdown_engine()


def _comic(folder, name, content=b"x"):
    path = folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.mark.parametrize("one_at_a_time", [True, False])
def test_loose_files_of_several_series_are_all_imported_in_place(drop_folder, one_at_a_time):
    names = [
        "%s %s (2026).cbz" % (name, number) for name in ("Harbor Lights", "Copper Moon") for number in ("001", "002")
    ]
    for name in names:
        _comic(drop_folder.path, name)
        if one_at_a_time:
            drop_folder.scan()
    drop_folder.scan()

    assert drop_folder.waiting() == {}
    assert drop_folder.owned() == {
        "1-1": ("Archived", names[0]),
        "1-2": ("Archived", names[1]),
        "2-1": ("Archived", names[2]),
        "2-2": ("Archived", names[3]),
    }
    assert sorted(path.name for path in drop_folder.path.iterdir()) == sorted(names)


@pytest.mark.parametrize("folder", [".", "Harbor Lights (2026)"])
def test_a_second_copy_beside_an_issue_imported_in_place_waits_for_a_person(drop_folder, folder):
    first = _comic(drop_folder.path, "Harbor Lights 001 (2026).cbz")
    drop_folder.scan()
    second = _comic(drop_folder.path / folder, "Harbor Lights 001 (2026) (c2c).cbz", b"a longer file")
    drop_folder.scan()

    assert drop_folder.owned() == {"1-1": ("Archived", first.name)}
    assert drop_folder.waiting() == {second.name: "Possible Duplicate"}

    first.unlink()
    drop_folder.scan()

    assert drop_folder.owned() == {"1-1": ("Archived", second.name)}
    assert drop_folder.waiting() == {}


@pytest.mark.parametrize("by_hand", [True, False])
def test_manga_imported_in_place_does_not_take_the_chapters_of_its_neighbours(drop_folder, by_hand):
    from comicarr.app.imports import candidates

    _comic(drop_folder.path, "Night Garden c001.cbz")
    _comic(drop_folder.path, "Paper Moon c003.cbz")
    drop_folder.config.AUTO_IMPORT_ENABLED = not by_hand
    drop_folder.scan()
    if by_hand:
        assert candidates.import_confident(SimpleNamespace(config=drop_folder.config))["imported"] == 2

    assert drop_folder.owned() == {
        "md-1-1": ("Downloaded", "Night Garden c001.cbz"),
        "md-2-3": ("Downloaded", "Paper Moon c003.cbz"),
    }


def test_an_ignored_file_is_not_imported_by_a_later_scan(drop_folder):
    from comicarr.app.imports import importinbox
    from comicarr.app.series import queries as series_queries

    ignored = _comic(drop_folder.path, "Harbor Lights 001 (2026).cbz")
    drop_folder.config.AUTO_IMPORT_ENABLED = False
    drop_folder.scan()
    series_queries.ignore_import(importinbox._filepath_to_impid(str(ignored)))
    drop_folder.config.AUTO_IMPORT_ENABLED = True
    drop_folder.scan()

    assert drop_folder.owned() == {}

    series_queries.ignore_import(importinbox._filepath_to_impid(str(ignored)), ignore=False)
    drop_folder.scan()

    assert drop_folder.owned() == {"1-1": ("Archived", ignored.name)}


def test_issue_years_reads_cover_and_release(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, event, insert

    from comicarr.app.core import db
    from comicarr.app.core.tables import issues, metadata

    engine = create_engine("sqlite:///%s" % (tmp_path / "library.db"))
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    dates = {
        "1": ("2017-01-01", "2016-11-16"),
        "2": ("0000-00-00", "2016-12-21"),
        "3": (None, None),
        "4": ("0000-00-00", ""),
    }
    with engine.begin() as conn:
        for number, (cover, release) in dates.items():
            conn.execute(
                insert(issues).values(
                    IssueID=number, ComicID="c", Issue_Number=number, IssueDate=cover, ReleaseDate=release
                )
            )

    reads = []
    event.listen(engine, "before_cursor_execute", lambda _c, _cur, statement, *_: reads.append(statement))
    assert [import_queries.issue_years("c", number) for number in ("1", "2", "3", "4", "5", None)] == [
        {"2016", "2017"},
        {"2016"},
        None,
        None,
        set(),
        set(),
    ]
    # Every file that waits in the import folder asks this at every scan, once for each run of its title.
    assert len(reads) == 5
    engine.dispose()
