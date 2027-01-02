"""
Unit tests for comicarr/importinbox.py — Import Inbox Scanner.

Tests cover file grouping, auto-matching against library series,
queuing unmatched files for review, and concurrent scan prevention.
"""

import os
import random
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from comicarr.app.core import runtime
from comicarr.app.imports import finalization


@pytest.fixture(autouse=True)
def _mock_globals():
    """Patch comicarr globals so importinbox can be imported without app init."""
    mock_config = MagicMock()
    mock_config.IMPORT_DIR = "/import"
    mock_config.AUTO_IMPORT_CONFIDENCE = 80
    mock_config.AUTO_IMPORT_ENABLED = True

    with (
        patch.object(runtime.current(), "config", mock_config),
        patch("comicarr.app.imports.importinbox.logger") as mock_log,
        patch("comicarr.app.imports.importinbox.db") as mock_db,
        patch("comicarr.app.imports.queries.get_issue_id", return_value="issue-1") as get_issue_id,
        patch("comicarr.app.imports.queries.get_import_rows", return_value=[]),
        patch("comicarr.app.imports.queries.issue_years", return_value=set()),
    ):
        yield {"config": mock_config, "logger": mock_log, "db": mock_db, "get_issue_id": get_issue_id}


@pytest.fixture
def importinbox():
    """Import importinbox fresh for each test and reset globals."""
    from comicarr.app.imports import importinbox as ib

    ib.INBOX_SCAN_STATUS = None
    ib.INBOX_SCAN_PROGRESS = {
        "total_files": 0,
        "processed_files": 0,
        "auto_imported": 0,
        "queued_for_review": 0,
        "current_group": None,
        "errors": [],
    }
    if ib._SCAN_LOCK.locked():
        ib._SCAN_LOCK.release()
    return ib


class TestCollectFileGroups:
    """Tests for _collect_file_groups directory walking."""

    def test_groups_files_by_parent_directory(self, importinbox):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/import/Batman", [], ["Batman 001.cbz", "Batman 002.cbz"]),
                ("/import/Superman", [], ["Superman 001.cbr"]),
            ]
            result = importinbox._collect_file_groups("/import")

        batman_key = "folder:%s" % importinbox._filepath_to_impid("/import/Batman")
        superman_key = "folder:%s" % importinbox._filepath_to_impid("/import/Superman")
        assert result[batman_key]["group_name"] == "Batman"
        assert len(result[batman_key]["files"]) == 2
        assert result[superman_key]["group_name"] == "Superman"
        assert len(result[superman_key]["files"]) == 1

    @pytest.mark.parametrize("place", [b"", b"Batman", b"Sup\xe9rman"])
    def test_a_name_that_is_not_utf8_does_not_end_the_scan(self, importinbox, tmp_path, place):
        (tmp_path / "Batman 001.cbz").write_bytes(b"comic")
        folder = os.path.join(os.fsencode(tmp_path), place)
        try:
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, b"\xdcbel 001.cbz"), "wb") as f:
                f.write(b"comic")
        except OSError:
            pytest.skip("this filesystem takes UTF-8 names only")

        with patch.object(importinbox, "is_arriving", return_value=False):
            groups = importinbox._collect_file_groups(str(tmp_path))

        assert [group["files"] for group in groups.values()] == [[str(tmp_path / "Batman 001.cbz")]]

    def test_issue_186_nested_manga_folders_stay_separate(self, importinbox):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/import/Manga A", [], ["chapter 1.cbz", "chapter 2.cbz"]),
                ("/import/Manga B", [], ["chapter 1.cbz", "chapter 2.cbz"]),
            ]
            result = importinbox._collect_file_groups("/import")

        manga_a_key = "folder:%s" % importinbox._filepath_to_impid("/import/Manga A")
        manga_b_key = "folder:%s" % importinbox._filepath_to_impid("/import/Manga B")
        assert set(result.keys()) == {manga_a_key, manga_b_key}
        assert result[manga_a_key]["group_name"] == "Manga A"
        assert len(result[manga_a_key]["files"]) == 2
        assert result[manga_b_key]["group_name"] == "Manga B"
        assert len(result[manga_b_key]["files"]) == 2

    def test_folder_group_keys_do_not_collapse_similar_normalized_names(self, importinbox):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/import/Batman", [], ["001.cbz"]),
                ("/import/Batman - Year One", [], ["001.cbz"]),
            ]
            result = importinbox._collect_file_groups("/import")

        assert len(result) == 2
        assert sorted(group["group_name"] for group in result.values()) == [
            "Batman",
            "Batman - Year One",
        ]
        assert all(key.startswith("folder:") for key in result)

    def test_root_files_grouped_individually(self, importinbox):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/import", [], ["Batman 001.cbz", "Superman 001.cbr"]),
            ]
            result = importinbox._collect_file_groups("/import")

        assert len(result) == 2
        assert sorted(group["group_name"] for group in result.values()) == ["Batman", "Superman"]
        assert all(key.startswith("file:") for key in result)

    def test_skips_non_comic_files(self, importinbox):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [
                ("/import/Batman", [], ["cover.jpg", "Batman 001.cbz"]),
            ]
            result = importinbox._collect_file_groups("/import")

        batman_key = "folder:%s" % importinbox._filepath_to_impid("/import/Batman")
        assert len(result[batman_key]["files"]) == 1

    def test_empty_directory(self, importinbox):
        with patch("os.walk") as mock_walk:
            mock_walk.return_value = [("/import", [], [])]
            result = importinbox._collect_file_groups("/import")

        assert result == {}


class TestLoadLibrarySeries:
    """Tests for loading the library fields used by inbox matching."""

    def test_uses_dynamic_comic_name_as_dynamic_name(self, importinbox, _mock_globals):
        mock_row = MagicMock()
        mock_row._mapping = {
            "ComicID": "mal-100",
            "ComicName": "One Piece",
            "ComicSortName": "One Piece",
            "DynamicName": "one piece",
        }
        mock_conn = MagicMock()
        mock_conn.execute.return_value = [mock_row]
        mock_engine = MagicMock()
        mock_engine.connect.return_value.__enter__ = lambda _context: mock_conn
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        _mock_globals["db"].get_engine.return_value = mock_engine

        result = importinbox._load_library_series()

        assert result == [dict(mock_row._mapping)]
        stmt = mock_conn.execute.call_args.args[0]
        assert stmt.selected_columns.DynamicName.element.name == "DynamicComicName"


class TestMatchGroup:
    """Tests for _match_group — matching file groups against library."""

    def test_high_confidence_auto_imports(self, importinbox, _mock_globals):
        from unittest.mock import ANY

        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        files = ["/import/Batman/001.cbz", "/import/Batman/002.cbz"]

        with (
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": files},
                series_list,
            )

        assert result["auto_imported"] == 2
        assert result["queued_for_review"] == 0
        assert _mock_globals["db"].upsert.call_count == 2
        pending = _mock_globals["db"].upsert.call_args_list[0].args[1]
        assert pending["Status"] == "Not Imported"
        assert pending["MatchSource"] == "inbox-auto"
        finalize.assert_called_once_with(
            ANY,
            [importinbox._filepath_to_impid(filepath) for filepath in files],
            "cv-100",
            series_name="Batman",
            fallback_issue_id=None,
            match_source="inbox-auto",
            match_confidence=100,
        )

    @pytest.mark.parametrize(
        "filename",
        ["Midnight X-Men #001 (2026).cbz", "Midnight X-Men #1 (2026).cbz", "Midnight X-Men 001 (2026).cbz"],
    )
    def test_auto_import_records_issue_number_with_or_without_hash(self, importinbox, _mock_globals, filename):
        series = {"ComicID": "cv-200", "ComicName": "Midnight X-Men", "DynamicName": "midnightxmen"}

        with patch("comicarr.app.imports.finalization.finalize_manual_match"):
            result = importinbox._match_group(
                "file:midnight",
                {"group_name": "Midnight X-Men", "files": ["/import/" + filename]},
                [series],
            )

        assert result == {"auto_imported": 1, "queued_for_review": 0}
        _mock_globals["get_issue_id"].assert_called_once_with("cv-200", "1")
        assert _mock_globals["db"].upsert.call_args.args[1]["IssueNumber"] == "1"

    def test_finalization_failure_queues_group_for_review(self, importinbox, _mock_globals):
        from comicarr.app.imports.finalization import ImportFinalizationError

        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        files = ["/import/Batman/001.cbz", "/import/Batman/002.cbz"]

        with (
            patch(
                "comicarr.app.imports.finalization.finalize_manual_match",
                side_effect=ImportFinalizationError("destination exists", phase="preflight"),
            ),
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": files},
                series_list,
            )

        assert result["auto_imported"] == 0
        assert result["queued_for_review"] == 2
        assert _mock_globals["db"].upsert.call_count == 2

    def test_rescan_skips_already_imported_files(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        files = ["/import/Batman/001.cbz", "/import/Batman/002.cbz"]
        imported_row = {"impID": importinbox._filepath_to_impid(files[0]), "Status": "Imported"}

        with (
            patch("comicarr.app.imports.queries.get_import_rows", return_value=[imported_row]),
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": files},
                series_list,
            )

        assert result["auto_imported"] == 1
        assert result["queued_for_review"] == 0
        assert _mock_globals["db"].upsert.call_count == 1
        finalize.assert_called_once()
        assert finalize.call_args.args[1] == [importinbox._filepath_to_impid(files[1])]

    def test_rescan_with_whole_group_already_imported_is_a_noop(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        files = ["/import/Batman/001.cbz"]
        imported_row = {"impID": importinbox._filepath_to_impid(files[0]), "Status": "Imported"}

        with (
            patch("comicarr.app.imports.queries.get_import_rows", return_value=[imported_row]),
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": files},
                series_list,
            )

        assert result["auto_imported"] == 0
        assert result["queued_for_review"] == 0
        _mock_globals["db"].upsert.assert_not_called()
        finalize.assert_not_called()

    def test_review_branch_skips_already_imported_files(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        files = ["/import/Batman/001.cbz", "/import/Batman/002.cbz"]
        imported_row = {"impID": importinbox._filepath_to_impid(files[0]), "Status": "Imported"}

        _mock_globals["config"].AUTO_IMPORT_CONFIDENCE = 101

        with (
            patch("comicarr.app.imports.queries.get_import_rows", return_value=[imported_row]),
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": files},
                series_list,
            )

        assert result["auto_imported"] == 0
        assert result["queued_for_review"] == 1
        _mock_globals["db"].upsert.assert_called_once()
        queued_values = _mock_globals["db"].upsert.call_args.args[1]
        queued_keys = _mock_globals["db"].upsert.call_args.args[2]
        assert queued_values["Status"] == "Not Imported"
        assert queued_keys == {"impID": importinbox._filepath_to_impid(files[1])}
        finalize.assert_not_called()

    def test_low_confidence_queues_for_review(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]

        result = importinbox._match_group(
            "folder:unknown",
            {"group_name": "Completely Unknown Series", "files": ["/import/Unknown/001.cbz"]},
            series_list,
        )

        assert result["auto_imported"] == 0
        assert result["queued_for_review"] == 1

    def test_no_series_in_library(self, importinbox, _mock_globals):

        result = importinbox._match_group(
            "folder:batman",
            {"group_name": "Batman", "files": ["/import/Batman/chapter 1.cbz"]},
            [],
        )

        assert result["auto_imported"] == 0
        assert result["queued_for_review"] == 1
        _mock_globals["db"].upsert.assert_called_once()
        queued_values = _mock_globals["db"].upsert.call_args.args[1]
        assert queued_values["DynamicName"] == "folder:batman"
        assert queued_values["ComicName"] == "Batman"
        assert queued_values["IssueNumber"] == "1"

    def test_multiple_series_takes_highest(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
            {
                "ComicID": "cv-200",
                "ComicName": "Batman Beyond",
                "ComicSortName": "Batman Beyond",
                "DynamicName": "batmanbeyond",
            },
        ]

        # Exact match to "Batman" should win
        with (
            patch.object(importinbox, "_finalize_auto_import_group", return_value=True),
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": ["/import/Batman/001.cbz"]},
                series_list,
            )

        assert result["auto_imported"] == 1

    def test_issue_1068_missing_issue_in_matched_series_queues_for_review(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-mad", "ComicName": "MAD Magazine", "ComicSortName": "MAD Magazine", "DynamicName": "mad"},
        ]
        filepath = "/import/MAD Magazine 090.cbz"
        _mock_globals["get_issue_id"].return_value = None

        with (
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "file:mad",
                {"group_name": "MAD Magazine", "files": [filepath]},
                series_list,
            )

        assert result == {"auto_imported": 0, "queued_for_review": 1}
        finalize.assert_not_called()
        _mock_globals["get_issue_id"].assert_called_once_with("cv-mad", "90")
        queued = _mock_globals["db"].upsert.call_args.args[1]
        assert queued["MatchSource"] == "inbox"
        assert queued["SuggestedComicID"] == "cv-mad"
        assert queued["SuggestedComicName"] == "MAD Magazine"
        assert queued["MatchConfidence"] >= 80

    def test_issue_1102_shared_generic_word_does_not_match_wizard_to_mad(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-mad", "ComicName": "MAD Magazine", "ComicSortName": "MAD Magazine", "DynamicName": "mad"},
            {
                "ComicID": "cv-wizard",
                "ComicName": "Wizard: The Comics Magazine",
                "ComicSortName": "Wizard: The Comics Magazine",
                "DynamicName": "wizardthecomicsmagazine",
            },
        ]
        filepath = "/import/Wizard Magazine 090.cbz"
        _mock_globals["get_issue_id"].return_value = "issue-90"

        with (
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "file:wizard",
                {"group_name": "Wizard Magazine", "files": [filepath]},
                series_list,
            )

        assert result == {"auto_imported": 0, "queued_for_review": 1}
        finalize.assert_not_called()
        queued = _mock_globals["db"].upsert.call_args.args[1]
        assert queued["SuggestedComicID"] == "cv-wizard"

    def test_issue_1068_only_files_missing_from_the_series_go_to_review(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        files = ["/import/Batman/001.cbz", "/import/Batman/002.cbz"]
        _mock_globals["get_issue_id"].side_effect = lambda _series_id, number: "issue-1" if number == "1" else None

        with (
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": files},
                series_list,
            )

        assert result == {"auto_imported": 1, "queued_for_review": 1}
        assert finalize.call_args.args[1] == [importinbox._filepath_to_impid(files[0])]
        sources = [call.args[1]["MatchSource"] for call in _mock_globals["db"].upsert.call_args_list]
        assert sorted(sources) == ["inbox", "inbox-auto"]

    def test_unsupported_file_without_issue_number_requires_review(self, importinbox, _mock_globals):
        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        _mock_globals["get_issue_id"].return_value = None

        with (
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(
                "folder:batman",
                {"group_name": "Batman", "files": ["/import/Batman/Batman.cbz"]},
                series_list,
            )

        assert result == {"auto_imported": 0, "queued_for_review": 1}
        finalize.assert_not_called()
        _mock_globals["get_issue_id"].assert_not_called()

    @pytest.mark.parametrize(("offset", "auto_imported"), [(0, 1), (1, 0)])
    def test_auto_import_threshold_comes_from_config(self, importinbox, _mock_globals, offset, auto_imported):
        from comicarr.app.imports.scanutil import name_similarity

        series_list = [
            {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman", "DynamicName": "batman"},
        ]
        confidence = int(name_similarity("Batman Beyond", "Batman") * 100)
        _mock_globals["config"].AUTO_IMPORT_CONFIDENCE = confidence + offset

        with (
            patch("comicarr.app.imports.finalization.finalize_manual_match"),
        ):
            result = importinbox._match_group(
                "folder:beyond",
                {"group_name": "Batman Beyond", "files": ["/import/Batman Beyond/001.cbz"]},
                series_list,
            )

        assert result == {"auto_imported": auto_imported, "queued_for_review": 1 - auto_imported}

    def test_config_without_auto_import_toggle_keeps_auto_import_enabled(self, importinbox, _mock_globals):
        del _mock_globals["config"].AUTO_IMPORT_ENABLED
        files = ["/import/Batman/001.cbz"]
        series = {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman"}
        with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
            result = importinbox._match_group("folder:batman", {"group_name": "Batman", "files": files}, [series])
        assert result == {"auto_imported": 1, "queued_for_review": 0}
        finalize.assert_called_once()

    def test_disabled_auto_import_preserves_exact_match_for_review(self, importinbox, _mock_globals):
        _mock_globals["config"].AUTO_IMPORT_ENABLED = False
        files = ["/import/Batman/001.cbz", "/import/Batman/002.cbz"]
        series = {"ComicID": "cv-100", "ComicName": "Batman", "ComicSortName": "Batman"}
        with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
            result = importinbox._match_group("folder:batman", {"group_name": "Batman", "files": files}, [series])
        assert result == {"auto_imported": 0, "queued_for_review": 2}
        finalize.assert_not_called()
        assert _mock_globals["db"].upsert.call_count == 2
        for call in _mock_globals["db"].upsert.call_args_list:
            values = call.args[1]
            assert values["Status"] == "Not Imported"
            assert values["SuggestedComicID"] == "cv-100"
            assert values["SuggestedComicName"] == "Batman"
            assert values["MatchConfidence"] == 100

    def test_auto_import_confidence_setting_defaults_to_80(self):
        from comicarr.app.config.registry import REGISTRY

        key = REGISTRY["AUTO_IMPORT_CONFIDENCE"]
        assert (key.type, key.section, key.default) == (int, "Import", 80)
        assert key.readable and key.writable


class TestInboxScan:
    """Tests for the main inboxScan function."""

    def test_happy_path(self, importinbox, _mock_globals):
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_conn.execute.return_value = []
        mock_engine.connect.return_value.__enter__ = lambda s: mock_conn
        mock_engine.connect.return_value.__exit__ = MagicMock(return_value=False)
        _mock_globals["db"].get_engine.return_value = mock_engine

        with (
            patch("os.path.isdir", return_value=True),
            patch.object(
                importinbox,
                "_collect_file_groups",
                return_value={
                    "folder:batman": {"group_name": "Batman", "files": ["/import/Batman/001.cbz"]},
                    "folder:unknown": {"group_name": "Unknown", "files": ["/import/Unknown/001.cbz"]},
                },
            ),
            patch.object(
                importinbox,
                "_match_group",
                side_effect=[
                    {"auto_imported": 1, "queued_for_review": 0},
                    {"auto_imported": 0, "queued_for_review": 1},
                ],
            ),
        ):
            result = importinbox.inboxScan()

        assert result["status"] == "completed"
        assert result["auto_imported"] == 1
        assert result["queued_for_review"] == 1

    def test_empty_import_dir(self, importinbox):
        with (
            patch("os.path.isdir", return_value=True),
            patch.object(importinbox, "_collect_file_groups", return_value={}),
        ):
            result = importinbox.inboxScan()

        assert result["status"] == "completed"
        assert result["total_files"] == 0

    def test_import_dir_not_configured(self, importinbox, _mock_globals):
        _mock_globals["config"].IMPORT_DIR = None
        result = importinbox.inboxScan()
        assert result["status"] == "skipped"

    def test_concurrent_scan_rejected(self, importinbox):
        importinbox._SCAN_LOCK.acquire()
        try:
            result = importinbox.inboxScan()
            assert result["status"] == "already_running"
        finally:
            importinbox._SCAN_LOCK.release()

    def test_nonexistent_import_dir(self, importinbox):
        with patch("os.path.isdir", return_value=False):
            result = importinbox.inboxScan()
        assert result["status"] == "error"
        assert result["reason"] == "directory_not_found"


@pytest.mark.usefixtures("files_have_settled")
class TestScanWork:
    """A scan compares each title with the library once and reads each folder's siblings once."""

    @staticmethod
    def _scan(importinbox, inbox, series_list):
        with patch.object(importinbox, "_load_library_series", return_value=series_list):
            runtime.current().config.IMPORT_DIR = str(inbox)
            return importinbox.inboxScan()

    def test_loose_files_of_one_title_are_compared_with_the_library_once(self, importinbox, tmp_path):
        from comicarr.app.imports import scanutil

        for number in range(1, 41):
            (tmp_path / ("Quantum Gardens %03d (2012).cbz" % number)).touch()
        series_list = [{"ComicID": str(i), "ComicName": "Harbor Letters %s" % chr(66 + i)} for i in range(20)]

        with patch.object(scanutil, "SequenceMatcher", wraps=scanutil.SequenceMatcher) as compared:
            result = self._scan(importinbox, tmp_path, series_list)

        assert result["queued_for_review"] == 40
        assert 0 < compared.call_count <= len(series_list)

    @pytest.mark.parametrize("auto_import", [True, False])
    def test_folder_siblings_are_read_once(self, importinbox, _mock_globals, tmp_path, auto_import):
        from comicarr.app.manga import parse

        _mock_globals["config"].AUTO_IMPORT_ENABLED = auto_import
        (tmp_path / "Naruto").mkdir()
        for number in range(1, 31):
            (tmp_path / "Naruto" / ("Naruto %d.cbz" % number)).touch()

        with (
            patch.object(parse, "collect_folder_bare_numbers", wraps=parse.collect_folder_bare_numbers) as siblings,
            patch("comicarr.app.imports.finalization.finalize_manual_match"),
        ):
            result = self._scan(importinbox, tmp_path, [{"ComicID": "md-1", "ComicName": "Naruto"}])

        assert result["auto_imported"] == (30 if auto_import else 0)
        assert siblings.call_count == 1
        recorded = {call.args[1]["IssueNumber"] for call in _mock_globals["db"].upsert.call_args_list}
        assert recorded == {str(number) for number in range(1, 31)}

    def test_one_failing_group_does_not_stop_files_of_the_same_title(self, importinbox, _mock_globals, tmp_path):
        for number in (1, 2, 3):
            (tmp_path / ("Quantum Gardens %03d.cbz" % number)).touch()

        def upsert(_table, values, _key):
            if "002" in values["ComicFilename"]:
                raise RuntimeError("disk full")

        _mock_globals["db"].upsert.side_effect = upsert
        result = self._scan(importinbox, tmp_path, [{"ComicID": "1", "ComicName": "Harbor Letters"}])

        assert result["queued_for_review"] == 2
        assert [error["error"] for error in result["errors"]] == ["disk full"]


class TestLibraryMatcher:
    """The matcher skips work, never a different answer."""

    TITLES = (
        "Batman", "Batman Beyond", "The Batman", "Batman 2", "Batman 66", "Detective Comics", "Action Comics",
        "Wizard Magazine", "MAD Magazine", "Magazine", "The Comics", "100 Bullets", "20th Century Boys", "2000 AD",
        "Naruto", "Boruto", "One Piece", "X-Men '97", "X-Men", "Uncanny X-Men", "ナルト", "Pokémon", "A", "!!!",
    )  # fmt: skip

    def test_matches_a_plain_search_of_every_series(self, importinbox):
        from comicarr.app.imports.scanutil import name_similarity, normalize_title

        rng = random.Random(11)

        def variant(title):
            letters = list(title)
            for _ in range(rng.randrange(3)):
                letters[rng.randrange(len(letters))] = rng.choice("abeimnt 27")
            return "".join(letters) + rng.choice(["", "", " Magazine", " Tales", " 2"])

        library = [
            {
                "ComicID": str(i),
                "ComicName": rng.choice([None, variant(title), title, title]),
                "ComicSortName": rng.choice([None, title, variant(title)]),
                "DynamicName": title.lower(),
                "ComicYear": rng.choice([None, "", "1999", "2012", "2012"]),
            }
            for i, title in enumerate(self.TITLES * 4)
        ]

        def plain_score(name, years, series):
            names = [series["ComicName"], series["ComicSortName"]]
            names = names if any(names) else [series["DynamicName"]]
            if years and series["ComicYear"] and years != {series["ComicYear"]}:
                return 0.0
            digits = re.findall(r"\d+", normalize_title(name))
            return max(
                (name_similarity(name, n) for n in names if n and re.findall(r"\d+", normalize_title(n)) == digits),
                default=0.0,
            )

        matcher = importinbox._LibraryMatcher(library)
        tied = 0
        for _ in range(1500):
            name = variant(rng.choice(self.TITLES))
            years = rng.choice([set(), {"1999"}, {"2012"}, {"1999", "2012"}])
            scores = [plain_score(name, years, series) for series in library]
            best = max(scores)
            ties = {series["ComicID"] for series, score in zip(library, scores, strict=True) if score == best > 0}
            expected = (library[scores.index(best)] if best else None, best, ties)
            assert matcher.best(name, years) == expected, (name, years)
            tied += len(ties) > 1
        assert tied > 100


class TestGetScanProgress:
    """Tests for progress polling."""

    def test_returns_current_state(self, importinbox):
        importinbox.INBOX_SCAN_STATUS = "scanning"
        progress = importinbox.get_scan_progress()
        assert progress["status"] == "scanning"


class TestAutoImportWritesMetadata:
    """Inbox auto-import goes through finalize_manual_match, which must honour IMP_METADATA."""

    @pytest.fixture(autouse=True)
    def _series_arguments(self):
        with patch(
            "comicarr.app.metadata.service.cmtag_series_arguments",
            return_value={"comversion": None, "readingorder": None, "agerating": None},
        ):
            yield

    @staticmethod
    def _config(*, metadata, enable_meta=False, cbr2cbz_only=False):
        return SimpleNamespace(
            IMP_MOVE=True,
            IMP_RENAME=False,
            IMP_METADATA=metadata,
            ENABLE_META=enable_meta,
            CBR2CBZ_ONLY=cbr2cbz_only,
            FILE_FORMAT="",
            FILE_OPTS="copy",
            ARC_FILEOPS="copy",
            ARC_FILEOPS_SOFTLINK_RELATIVE=False,
        )

    def _run(self, tmp_path, importinbox, *, metadata, enable_meta=False, cbr2cbz_only=False, cmtag_return):
        source = tmp_path / "inbox" / "001.cbz"
        target_directory = tmp_path / "library"
        source.parent.mkdir()
        target_directory.mkdir()
        source.write_bytes(b"untagged")
        imp_id = importinbox._filepath_to_impid(str(source))
        ctx = SimpleNamespace(
            config=self._config(metadata=metadata, enable_meta=enable_meta, cbr2cbz_only=cbr2cbz_only)
        )
        row = {
            "impID": imp_id,
            "ComicLocation": str(source),
            "ComicFilename": source.name,
            "IssueNumber": "1",
            "Status": "Not Imported",
        }

        with (
            patch("comicarr.app.core.runtime.get_runtime_if_initialized", return_value=ctx),
            patch.object(finalization.import_queries, "get_import_rows", return_value=[row]),
            patch.object(finalization.import_queries, "get_issue_id", return_value="cv-1"),
            patch.object(finalization.series_queries, "get_issue_full", return_value=[]),
            patch.object(finalization.import_queries, "mark_imported"),
            patch.object(finalization.series_queries, "get_comic_name", return_value="Batman"),
            patch.object(
                finalization.series_queries,
                "get_comic_for_import",
                return_value={"ComicName": "Batman", "ComicLocation": str(target_directory)},
            ),
            patch("comicarr.app.series.rescan.rescan_series"),
            patch("comicarr.app.metadata.tagging.run", return_value=cmtag_return) as mock_cmtag,
        ):
            ok = importinbox._finalize_auto_import_group(
                [str(source)],
                {"ComicID": "cv-100", "ComicName": "Batman"},
                100,
            )

        return ok, mock_cmtag, target_directory / source.name

    def test_imp_metadata_on_tags_auto_imported_files(self, tmp_path, importinbox):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "001.cbz"
        tagged.write_bytes(b"tagged")

        ok, mock_cmtag, destination = self._run(
            tmp_path, importinbox, metadata=True, enable_meta=True, cmtag_return=str(tagged)
        )

        assert ok is True
        mock_cmtag.assert_called_once()
        assert mock_cmtag.call_args.kwargs["filename"] == str(destination)
        assert mock_cmtag.call_args.kwargs["issueid"] == "cv-1"
        assert destination.read_bytes() == b"tagged"

    def test_imp_metadata_off_does_not_tag_auto_imported_files(self, tmp_path, importinbox):
        ok, mock_cmtag, destination = self._run(
            tmp_path, importinbox, metadata=False, enable_meta=True, cmtag_return="unused"
        )

        assert ok is True
        mock_cmtag.assert_not_called()
        assert destination.read_bytes() == b"untagged"

    def test_imp_metadata_on_without_enable_meta_skips_tagging(self, tmp_path, importinbox):
        ok, mock_cmtag, destination = self._run(
            tmp_path, importinbox, metadata=True, enable_meta=False, cmtag_return="unused"
        )

        assert ok is True
        mock_cmtag.assert_not_called()
        assert destination.read_bytes() == b"untagged"

    def test_cbr2cbz_only_tags_auto_imported_files(self, tmp_path, importinbox):
        cache = tmp_path / "cache"
        cache.mkdir()
        tagged = cache / "001.cbz"
        tagged.write_bytes(b"tagged")

        ok, mock_cmtag, _destination = self._run(
            tmp_path,
            importinbox,
            metadata=True,
            enable_meta=False,
            cbr2cbz_only=True,
            cmtag_return=str(tagged),
        )

        assert ok is True
        mock_cmtag.assert_called_once()

    def test_tagging_failure_does_not_fail_auto_import(self, tmp_path, importinbox):
        ok, mock_cmtag, destination = self._run(
            tmp_path, importinbox, metadata=True, enable_meta=True, cmtag_return="fail"
        )

        assert ok is True
        mock_cmtag.assert_called_once()
        assert destination.read_bytes() == b"untagged"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("X-Men", "xmen"),
        ("X-Men '97", "xmen 97"),
        ("X-Men ’97", "xmen 97"),
        ("X-Men 2099", "xmen 2099"),
        ("Batman: Year One", "batman year one"),
        ("Batman - Year One", "batman year one"),
    ],
)
def test_title_identity_preserves_words_and_digits(title, expected):
    from comicarr.app.imports.scanutil import normalize_title

    assert normalize_title(title) == expected


@pytest.mark.parametrize(
    "filename, expected_id",
    [
        ("X-Men 001 (2024).cbz", "new"),
        ("X-Men '97 002 (2024).cbz", "97"),
        ("X-Men ’97 002 (2024).cbz", "97"),
    ],
)
def test_inbox_selects_title_and_year(importinbox, _mock_globals, filename, expected_id):
    series = [
        {"ComicID": "old", "ComicName": "X-Men", "ComicYear": "1991", "DynamicName": "xmen"},
        {"ComicID": "new", "ComicName": "X-Men", "ComicYear": "2024", "DynamicName": "xmen"},
        {"ComicID": "97", "ComicName": "X-Men '97", "ComicYear": "2024", "DynamicName": "xmen"},
    ]
    with (
        patch("os.walk", return_value=[("/import", [], [filename])]),
        patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
    ):
        groups = importinbox._collect_file_groups("/import")
        key, info = next(iter(groups.items()))
        result = importinbox._match_group(key, info, series)

    assert result == {"auto_imported": 1, "queued_for_review": 0}
    assert finalize.call_args.args[2] == expected_id
    assert _mock_globals["db"].upsert.call_args.args[1]["IssueNumber"] in ("1", "2")


def test_equal_volumes_queue_even_at_full_confidence(importinbox, _mock_globals):
    series = [{"ComicID": str(i), "ComicName": "X-Men", "ComicYear": "2024"} for i in range(2)]
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group(
            "group", {"group_name": "X-Men", "files": ["/import/X-Men 001 (2024).cbz"]}, series
        )
    assert result == {"auto_imported": 0, "queued_for_review": 1}
    finalize.assert_not_called()
    assert _mock_globals["db"].upsert.call_args.args[1]["Status"] == "Not Imported"


@pytest.mark.parametrize(
    "files",
    [
        ["/import/X-Men 001 (1991).cbz", "/import/X-Men 002 (2024).cbz"],
        ["/import/X-Men 001.cbz"],
    ],
)
def test_multiple_volumes_without_one_year_queue(importinbox, files):
    series = [
        {"ComicID": "old", "ComicName": "X-Men", "ComicYear": "1991"},
        {"ComicID": "new", "ComicName": "X-Men", "ComicYear": "2024"},
    ]
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group("group", {"group_name": "X-Men", "files": files}, series)
    assert result == {"auto_imported": 0, "queued_for_review": len(files)}
    finalize.assert_not_called()


def test_wrong_year_or_numbered_identity_is_never_auto_imported(importinbox, _mock_globals):
    _mock_globals["config"].AUTO_IMPORT_CONFIDENCE = 1
    series = [{"ComicID": "old", "ComicName": "X-Men", "ComicYear": "1991"}]
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group(
            "group", {"group_name": "X-Men '97", "files": ["/import/X-Men '97 001 (2024).cbz"]}, series
        )
    assert result == {"auto_imported": 0, "queued_for_review": 1}
    finalize.assert_not_called()


def test_possible_duplicate_is_visible_in_review_queue(importinbox, _mock_globals):
    from comicarr.app.imports.finalization import ImportDuplicateError

    files = ["/import/X-Men 001 (2024).cbz"]
    series = {"ComicID": "new", "ComicName": "X-Men", "ComicYear": "2024"}
    with patch(
        "comicarr.app.imports.finalization.finalize_manual_match",
        side_effect=ImportDuplicateError("Possible duplicate"),
    ):
        result = importinbox._match_group("group", {"group_name": "X-Men", "files": files}, [series])
    assert result == {"auto_imported": 0, "queued_for_review": 1}
    assert _mock_globals["db"].upsert.call_args.args[1]["Status"] == "Possible Duplicate"
    assert _mock_globals["db"].upsert.call_args.args[2] == {"impID": importinbox._filepath_to_impid(files[0])}


def test_imported_file_does_not_supply_year_for_pending_volume(importinbox):
    files = ["/import/X-Men 001 (1991).cbz", "/import/X-Men 002 (2024).cbz"]
    imported = {"impID": importinbox._filepath_to_impid(files[0]), "Status": "Imported"}
    series = [
        {"ComicID": "old", "ComicName": "X-Men", "ComicYear": "1991"},
        {"ComicID": "new", "ComicName": "X-Men", "ComicYear": "2024"},
    ]
    with (
        patch("comicarr.app.imports.queries.get_import_rows", return_value=[imported]),
        patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
    ):
        result = importinbox._match_group("group", {"group_name": "X-Men", "files": files}, series)
    assert result == {"auto_imported": 1, "queued_for_review": 0}
    assert finalize.call_args.args[2] == "new"


def test_folder_match_does_not_override_explicit_filename_identity(importinbox, _mock_globals):
    files = ["/import/X-Men/X-Men 001 (2024).cbz", "/import/X-Men/X-Men '97 002 (2024).cbz"]
    series = [
        {"ComicID": "base", "ComicName": "X-Men", "ComicYear": "2024"},
        {"ComicID": "97", "ComicName": "X-Men '97", "ComicYear": "2024"},
    ]
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group("folder", {"group_name": "X-Men", "files": files}, series)
    assert result == {"auto_imported": 1, "queued_for_review": 1}
    assert finalize.call_args.args[1] == [importinbox._filepath_to_impid(files[0])]
    queued = [
        entry.args[1] for entry in _mock_globals["db"].upsert.call_args_list if entry.args[1]["MatchSource"] == "inbox"
    ]
    assert queued[0]["ComicFilename"] == "X-Men '97 002 (2024).cbz"


def test_filename_can_use_selected_series_sort_name(importinbox):
    series = {"ComicID": "flash", "ComicName": "The Flash", "ComicSortName": "Flash", "ComicYear": "2024"}
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group(
            "folder", {"group_name": "Flash", "files": ["/import/Flash/Flash 001 (2024).cbz"]}, [series]
        )
    assert result == {"auto_imported": 1, "queued_for_review": 0}
    finalize.assert_called_once()


def test_unsupported_unnumbered_title_goes_to_review(importinbox):
    series = {"ComicID": "base", "ComicName": "X-Men", "ComicYear": "2024"}
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group(
            "folder", {"group_name": "X-Men (2024)", "files": ["/import/X-Men (2024)/X-Men '97 (2024).cbz"]}, [series]
        )
    assert result == {"auto_imported": 0, "queued_for_review": 1}
    finalize.assert_not_called()


@pytest.mark.parametrize("word", ["Annual", "Special", "Unlimited"])
@pytest.mark.parametrize("extra_in_file", [True, False], ids=["in-the-file", "in-the-library"])
def test_a_name_with_one_more_word_goes_to_review(importinbox, _mock_globals, word, extra_in_file):
    name, longer = "Example City Stories", "Example City Stories %s" % word
    in_file, in_library = (longer, name) if extra_in_file else (name, longer)
    series = {"ComicID": "main", "ComicName": in_library, "ComicYear": "2021"}
    with patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize:
        result = importinbox._match_group(
            "file:1", {"group_name": in_file, "files": ["/import/%s 005 (2021).cbz" % in_file]}, [series]
        )
    assert result == {"auto_imported": 0, "queued_for_review": 1}
    finalize.assert_not_called()
    # Review still suggests the closest series.
    assert _mock_globals["db"].upsert.call_args.args[1]["SuggestedComicID"] == "main"


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("Example City Stories", "Example City Stories Annual", True),
        ("Example City Stories Unlimited", "Example City Stories", True),
        ("Example City Stories Annual", "Example City Stories Special", True),
        ("The Amazing Spider-Man", "Amazing Spider Man", False),
        ("Amazing Spiderman", "Amazing Spider Man", False),
        ("Flash, The", "The Flash", False),
        ("Example City Storys", "Example City Stories", False),
        ("Cloak & Dagger", "Cloak and Dagger", False),
        ("Stories of Example City", "Example City Stories of", False),
        ("Absolut Batman", "Absolute Batman", False),
    ],
)
def test_a_word_more_is_told_from_a_spelling(first, second, expected):
    from comicarr.app.imports.scanutil import differs_by_a_word

    assert differs_by_a_word(first, second) is expected
    assert differs_by_a_word(second, first) is expected


class TestIssueYears:
    """A file name usually carries the year of the issue, not the year the series started."""

    RUNS = [
        {"ComicID": "old", "ComicName": "Batman", "ComicYear": "2011"},
        {"ComicID": "new", "ComicName": "Batman", "ComicYear": "2016"},
    ]
    YEARS = {
        ("old", "1"): {"2011"},
        ("old", "50"): {"2016"},
        ("new", "1"): {"2016"},
        ("new", "2"): {"2016", "2017"},
        ("new", "50"): {"2018"},
        ("new", "51"): {"2018"},
        ("new", "90"): None,
    }

    def _match(self, importinbox, group, names, series=None, key="file:1"):
        """The files that were imported, by series."""
        files = ["/import/%s.cbz" % name for name in names]
        with (
            patch("comicarr.app.imports.queries.issue_years", lambda cid, n: self.YEARS.get((cid, n), set())),
            patch("comicarr.app.imports.folder_memory.recall", return_value=None),
            patch("comicarr.app.imports.finalization.finalize_manual_match") as finalize,
        ):
            result = importinbox._match_group(key, {"group_name": group, "files": files}, series or self.RUNS)
        assert sum(result.values()) == len(files)
        if not finalize.called:
            return None
        by_id = {importinbox._filepath_to_impid(path): name for path, name in zip(files, names)}
        return finalize.call_args.args[2], [by_id[imp_id] for imp_id in finalize.call_args.args[1]]

    @pytest.mark.parametrize(
        "name, series",
        [
            ("Batman 050 (2018)", "new"),
            ("Batman #51 (2018) (Digital) (Group)", "new"),
            # The new run started that year, but its issue 50 came two years later.
            ("Batman 050 (2016)", "old"),
        ],
    )
    def test_a_file_goes_to_the_series_with_that_issue_in_that_year(self, importinbox, name, series):
        assert self._match(importinbox, "Batman", [name]) == (series, [name])

    @pytest.mark.parametrize(
        "name",
        [
            "Batman 050 (2023)",  # a run the library does not have
            "Batman 052 (2018)",  # no such issue
            "Batman 090 (2018)",  # an issue without a date
            "Batman 050 (2018) (2023)",
            "Batman v50 (2018)",
            "Batman 050 (2018) (TPB)",
            "Batman 050 (2018) (Trade Paperback)",
            "Batman 050 (2018) (Annual)",
        ],
    )
    def test_any_other_file_waits_for_a_pick(self, importinbox, name):
        assert self._match(importinbox, "Batman", [name]) is None

    @pytest.mark.parametrize(
        "name",
        [
            "Batman.050.2018.Digital.Group",
            "Batman.050.(2018).(Digital)",
            "batman.050.2018.Hybrid.Comic.eBook-Group",
            "Batman_050_(2018)_(Digital)_(Group)",
            "Batman_050_2018",
            "Batman_#50_2018",
            "Batman_50_(2018)",
            "Batman 050 - The Wedding (2018) (Digital)",
            "Batman 050 (Jul 2018)",
            "Batman 050 (September 2018)",
            "Batman 050 (2018-07)",
            "Batman 050 (2018-07-04)",
        ],
    )
    def test_other_ways_to_write_a_name_are_read(self, importinbox, name):
        group = next(iter(self._groups(importinbox, name).values()))["group_name"]
        assert group.lower() == "batman"
        assert self._match(importinbox, group, [name]) == ("new", [name])
        assert self._match(importinbox, "Batman (2016)", [name], key="folder:1") == ("new", [name])

    @staticmethod
    def _groups(importinbox, name):
        with (
            patch.object(importinbox.os, "walk", return_value=[("/import", [], [name + ".cbz"])]),
            patch.object(importinbox, "is_arriving", return_value=False),
        ):
            return importinbox._collect_file_groups("/import")

    @pytest.mark.parametrize(
        "name",
        [
            "Batman.050.2023.Digital.Group",
            "Batman.052.2018.Digital.Group",
            "Batman.050.2018.TPB",
            "Batman.050.2018.GERMAN.COMIC.eBook-Group",
            "Batman.v50.2018.Digital",
            "Batman.050-052.2018",
            "Batman.050.1.2018",
            "Batman.Annual.050.2018",
            "Batman_Beyond_050_(2018)",
            "Batman 050 - Wedding Special (2018)",
            "Batman 050 - Annual (2018)",
            "Batman 050 - The Wedding (2023)",
            "Batman 001 (Feb 1940)",
            "Batman 001 (1940-02)",
            # A book of collected issues, a month, and a place in a reading order.
            "Batman 50 - The Wedding (2018)",
            "Batman.50.2018.Digital",
            "Batman 050 - Superman 012 The Wedding (2018)",
            "Batman 050 - Preview (2018)",
            "Batman.050.2018.TRUEFRENCH",
            "Batman.050.2018.iTA",
        ],
    )
    def test_such_a_name_of_something_else_waits_for_a_pick(self, importinbox, name):
        group = next(iter(self._groups(importinbox, name).values()))["group_name"]
        assert self._match(importinbox, group, [name]) is None
        assert self._match(importinbox, "Batman", [name], [self.RUNS[1]]) is None

    def test_only_a_month_can_stand_before_the_year(self, importinbox):
        for folder in ("Batman (Annual 2016)", "Batman (Marvel 2016)", "Batman (Special 2016)"):
            assert importinbox.match_terms(folder, []) == (folder, set())
        assert importinbox.match_terms("Batman (Sept. 2016)", []) == ("Batman", {"2016"})
        assert importinbox.match_terms("Batman", ["Batman 001 (1940) (Scan 2005).cbz"]) == ("Batman", {"1940"})

    def test_a_manga_named_so_waits(self, importinbox):
        """ "One.Piece.01.2003" can be a chapter or a volume. It was filed with no number."""
        manga = [{"ComicID": "m", "ComicName": "One Piece", "ComicYear": "2003", "ContentType": "manga"}]
        for name in ("One.Piece.001.2003", "One_Piece_01_(2003)", "One Piece 001 - Romance Dawn (2003)"):
            assert self._match(importinbox, "One Piece", [name], manga) is None

    def test_a_number_in_a_title_stays_in_it(self, importinbox):
        for name, read in {
            "Blade.Runner.2049.005.2020": ("Blade Runner 2049", 5),
            "Batman.66.001.2016": ("Batman 66", 1),
            "100 Bullets 007 - One (2000)": ("100 Bullets", 7),
        }.items():
            parsed = importinbox._read_name(name + ".cbz")
            assert (parsed["series_name"], parsed["chapter_number"]) == read

    def test_an_annual_does_not_go_to_the_main_series(self, importinbox):
        assert self._match(importinbox, "Batman Annual", ["Batman Annual 050 (2018)"]) is None

    def test_two_runs_with_the_issue_in_one_year_wait_for_a_pick(self, importinbox):
        twin = {"ComicID": "twin", "ComicName": "Batman", "ComicYear": "2017"}
        with patch.dict(self.YEARS, {("twin", "50"): {"2018"}}):
            assert self._match(importinbox, "Batman", ["Batman 050 (2018)"], [*self.RUNS, twin]) is None

    def test_a_run_whose_issue_has_no_date_could_be_the_one(self, importinbox):
        twin = {"ComicID": "twin", "ComicName": "Batman", "ComicYear": "2017"}
        with patch.dict(self.YEARS, {("twin", "50"): None}):
            assert self._match(importinbox, "Batman", ["Batman 050 (2018)"], [*self.RUNS, twin]) is None

    @pytest.mark.parametrize("kind", [{"ComicID": "md-1"}, {"ComicID": "9", "ContentType": "manga"}])
    def test_a_manga_of_that_title_leaves_it_to_the_person(self, importinbox, kind):
        manga = {"ComicName": "Batman", "ComicYear": "1966", **kind}
        assert self._match(importinbox, "Batman", ["Batman 050 (2018)"], [*self.RUNS, manga]) is None

    def test_a_folder_with_the_start_year_keeps_back_only_what_does_not_fit(self, importinbox, _mock_globals):
        fits = ["Batman 001", "Batman 002 (2017)", "Batman 050 (2018)"]
        others = ["Batman 090 (2018)", "Batman 099 (2025)", "Batman Annual 001 (2017)", "Batman v01 (2016)"]
        assert self._match(importinbox, "Batman (2016)", fits + others, key="folder:1") == ("new", fits)
        waiting = [
            call.args[1]
            for call in _mock_globals["db"].upsert.call_args_list
            if call.args[1].get("MatchSource") == "inbox"
        ]
        assert [(row["SuggestedComicID"], row["MatchConfidence"]) for row in waiting] == [("new", 0)] * 4

    @pytest.mark.parametrize(
        "folder, names",
        [
            ("Batman (2018)", ["Batman 050 (2018)"]),
            ("Batman (2011)", ["Batman 050 (2018)"]),
            ("Batman (2016)", ["Batman 050 (2018)", "Batman 051 (2023)"]),
            ("Batman", ["Batman 050 (2018)", "Batman 051 (2023)"]),
            ("Batman", ["Batman 050 (2016)", "Batman 050 (2018)"]),
            ("Batman", ["Batman 001", "Batman 050 (2018)"]),
        ],
    )
    def test_a_folder_that_could_be_another_run_waits_for_a_pick(self, importinbox, folder, names):
        assert self._match(importinbox, folder, names, key="folder:1") is None

    def test_with_automatic_import_off_nothing_changes(self, importinbox, _mock_globals):
        _mock_globals["config"].AUTO_IMPORT_ENABLED = False
        assert self._match(importinbox, "Batman", ["Batman 050 (2018)"]) is None
        assert _mock_globals["db"].upsert.call_args.args[1]["SuggestedComicID"] is None


class TestFoldersThatAreNotASeries:
    """#1657 has "$Publisher/$Series ($Year)": such a folder, a week or a pack is read file by file."""

    RUNS = TestIssueYears.RUNS
    YEARS = TestIssueYears.YEARS

    def _scan(self, importinbox, paths, *, remembered=None, series=None, fail=()):
        """``{path: ComicID}`` of what was imported from the folder the paths share, and the counts."""
        files = ["/import/%s.cbz" % path for path in paths]
        by_id = {importinbox._filepath_to_impid(file): path for file, path in zip(files, paths)}
        imported = {}

        def finalize(ctx, imp_ids, comic_id, **kwargs):
            if comic_id in fail:
                raise RuntimeError("the share is gone")
            imported.update({by_id[imp_id]: comic_id for imp_id in imp_ids})

        with (
            patch("comicarr.app.imports.queries.issue_years", lambda cid, n: self.YEARS.get((cid, n), set())),
            patch("comicarr.app.imports.folder_memory.recall", return_value=remembered),
            patch("comicarr.app.imports.finalization.finalize_manual_match", side_effect=finalize),
        ):
            group = {"group_name": paths[0].split("/")[0], "files": files}
            result = importinbox._match_group("folder:1", group, series or self.RUNS)
        assert sum(result.values()) == len(files)
        assert result["auto_imported"] == len(imported)
        return imported

    @pytest.mark.parametrize(
        "folder",
        [
            "DC Comics",
            "DC Comics/Batman",
            "DC Comics/Batman (2016)",
            "2024.10.09 Week",
            "Batman 050 (2018) (Digital) (Group)",
            "Batman 041-052 (2018) (Digital)",
            "Batman (2016-2019)",
            "Batman v2016",
            "DC Comics/Batman 2016",
            "DC Comics/Batman (2016-Present)",
            "DC Comics/Batman Vol. 3 (2016)",
        ],
    )
    def test_a_file_is_imported_by_its_own_name(self, importinbox, folder):
        path = folder + "/Batman 050 (2018) (Digital) (Group)"
        assert self._scan(importinbox, [path]) == {path: "new"}

    def test_each_file_goes_to_its_own_run_and_the_rest_waits(self, importinbox, _mock_globals):
        paths = [
            "DC/Batman 050 (2018)",
            "DC/Batman 050 (2016)",
            "DC/Batman 052 (2018)",
            "DC/Batman 001",
            "DC/Flash 001 (2016)",
        ]
        assert self._scan(importinbox, paths) == {paths[0]: "new", paths[1]: "old"}
        waiting = [
            call.args[1]["ComicFilename"]
            for call in _mock_globals["db"].upsert.call_args_list
            if call.args[1].get("DynamicName") == "folder:1"
        ]
        assert waiting == ["Batman 052 (2018).cbz", "Batman 001.cbz", "Flash 001 (2016).cbz"]

    @pytest.mark.parametrize(
        "folder",
        [
            "Batman Annual (2018)",
            "Batman Beyond",
            "Batman.Beyond.001-012",
            "DC Comics/Batman (2011)",
            "DC Comics/Batman v2011",
            "Batman (2011-2013)",
            "DC Comics/Trades",
            "DC Comics (TPB)",
            "Manga",
            "DC Comics/Batman 2011",
            "DC Comics/2011 - Batman",
            "DC Comics/Batman {1940}",
            "DC Comics/Batman (1940 series)",
            "DC Comics/Batman (2011-2018)",
            "#recycle",
            "#recycle/DC Comics",
            "@Recycle",
            "$RECYCLE.BIN/S-1-5-21",
            ".Trash-1000/files",
            "DC Comics/.stversions",
            "_FAILED_",
            "Duplicates",
            "To Delete",
            "Previews",
            "DC Comics/Batman (German)",
        ],
    )
    def test_a_folder_that_says_something_else_leaves_it_to_the_person(self, importinbox, folder):
        assert self._scan(importinbox, [folder + "/Batman 050 (2018)"]) == {}

    @pytest.mark.parametrize("folder", ["Marvel/Wolverine (2014)", "Marvel/Wolverine 2014", "Marvel/Wolverine v2014"])
    def test_a_folder_of_one_run_does_not_fill_another(self, importinbox, folder):
        """Issue 12 of the run of 2013 is from 2014, which is also how a file of the run of 2014 can be named."""
        runs = [{"ComicID": "old", "ComicName": "Wolverine", "ComicYear": "2013"}]
        with patch.dict(self.YEARS, {("old", "12"): {"2014"}}):
            assert self._scan(importinbox, [folder + "/Wolverine 012 (2014)"], series=runs) == {}
            other = "Marvel/Wolverine (2013)/Wolverine 012 (2014)"
            assert self._scan(importinbox, [other], series=runs) == {other: "old"}

    def test_a_word_for_a_set_aside_folder_can_be_part_of_the_title(self, importinbox):
        series = [{"ComicID": "new", "ComicName": "Broken Archive", "ComicYear": "2016"}]
        path = "DC Comics/Broken Archive (2016)/Broken Archive 050 (2018)"
        assert self._scan(importinbox, [path], series=series) == {path: "new"}
        assert self._scan(importinbox, ["Broken/Broken Archive 050 (2018)"], series=series) == {}

    def test_a_title_with_dots_is_found_in_the_folder_name(self, importinbox):
        joe = [{"ComicID": "new", "ComicName": "G.I. Joe", "ComicYear": "2016"}]
        assert self._scan(importinbox, ["G.I. Joe 041-052/G.I. Joe 050 (2018)"], series=joe)
        assert not self._scan(importinbox, ["G.I. Joe Special Missions/G.I. Joe 050 (2018)"], series=joe)
        assert not self._scan(importinbox, ["G.I. Joe Origins/G.I. Joe 050 (2018)"], series=joe)

    def test_a_series_folder_is_still_matched_as_one(self, importinbox):
        paths = ["Batman (2011)/Batman 050 (2018)", "Batman (2011)/Batman 050 (2016)"]
        assert self._scan(importinbox, paths[:1]) == {}
        assert self._scan(importinbox, paths) == {}

    def test_a_folder_a_person_picked_a_series_for_keeps_that_pick(self, importinbox):
        pick = {"comic_id": "gone", "comic_name": "Batman", "folder_name": "DC", "chosen_at": None}
        assert self._scan(importinbox, ["DC/Batman 050 (2018)"], remembered=pick) == {}

    def test_one_series_that_fails_does_not_stop_the_others(self, importinbox, _mock_globals):
        paths = ["DC/Batman 050 (2018)", "DC/Batman 050 (2016)"]
        assert self._scan(importinbox, paths, fail=("new",)) == {paths[1]: "old"}
        row = next(
            call.args[1]
            for call in _mock_globals["db"].upsert.call_args_list
            if call.args[1]["ComicFilename"] == "Batman 050 (2018).cbz"
        )
        assert (row["SuggestedComicID"], row["Status"]) == ("new", "Not Imported")

    def test_a_file_that_may_still_grow_waits(self, importinbox):
        with patch.object(importinbox, "may_still_grow", return_value=True):
            assert self._scan(importinbox, ["DC/Batman 050 (2018)"]) == {}

    def test_with_automatic_import_off_every_file_waits(self, importinbox, _mock_globals):
        _mock_globals["config"].AUTO_IMPORT_ENABLED = False
        assert self._scan(importinbox, ["DC/Batman 050 (2018)"]) == {}
