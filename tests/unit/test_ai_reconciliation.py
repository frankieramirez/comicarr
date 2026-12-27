#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tests for comicarr.app.ai.reconciliation — metadata conflict reconciliation."""

import os
import zipfile
from unittest.mock import MagicMock, patch

from comicarr.app.ai.enrichment import _read_comicinfo
from comicarr.app.ai.reconciliation import (
    RECONCILABLE_FIELDS,
    _store_reconciliation_history,
    reconcile_metadata,
)
from comicarr.app.ai.schemas import ReconciliationChoice

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_COMICINFO_TEMPLATE = """\
<?xml version="1.0" encoding="utf-8"?>
<ComicInfo>
  <Title>{title}</Title>
  <Series>{series}</Series>
  <Number>{number}</Number>
  <Publisher>{publisher}</Publisher>
  <Year>{year}</Year>
  <Writer>{writer}</Writer>
  <Penciller>{penciller}</Penciller>
  <Genre>{genre}</Genre>
  <AgeRating>{age_rating}</AgeRating>
  <Summary>{summary}</Summary>
</ComicInfo>
"""


def _make_cbz(
    tmp_path,
    title="Batman #1",
    series="Batman",
    number="1",
    publisher="DC Comics",
    year="2020",
    writer="Tom King",
    penciller="David Finch",
    genre="Superhero",
    age_rating="T+",
    summary="The Dark Knight.",
    filename="test.cbz",
):
    """Create a minimal CBZ with a ComicInfo.xml for testing."""
    cbz_path = os.path.join(str(tmp_path), filename)
    xml = _COMICINFO_TEMPLATE.format(
        title=title,
        series=series,
        number=number,
        publisher=publisher,
        year=year,
        writer=writer,
        penciller=penciller,
        genre=genre,
        age_rating=age_rating,
        summary=summary,
    )
    with zipfile.ZipFile(cbz_path, "w") as zf:
        zf.writestr("ComicInfo.xml", xml.encode("utf-8"))
        zf.writestr("page_001.png", b"\x89PNG\r\n\x1a\n")
    return cbz_path


def _make_mock_config():
    cfg = MagicMock()
    cfg.AI_MODEL = "gpt-4o-mini"
    cfg.AI_TIMEOUT = 30
    return cfg


def _make_mock_circuit_breaker(allow=True):
    cb = MagicMock()
    cb.allow_request.return_value = allow
    return cb


def _make_mock_rate_limiter(can=True):
    rl = MagicMock()
    rl.can_request.return_value = can
    return rl


def _configure_available_ai(mock_get_ai_runtime, *, allow=True, can=True):
    mock_ctx = mock_get_ai_runtime.return_value
    mock_ctx.ai_client = MagicMock()
    mock_ctx.ai_circuit_breaker = _make_mock_circuit_breaker(allow=allow)
    mock_ctx.ai_rate_limiter = _make_mock_rate_limiter(can=can)
    mock_ctx.config = _make_mock_config()
    return mock_ctx


# ---------------------------------------------------------------------------
# No conflicts
# ---------------------------------------------------------------------------


class TestNoConflicts:
    def test_returns_zero_when_no_conflicts(self, tmp_path):
        """Identical values across sources means nothing to reconcile."""
        pre = {"Title": "Batman #1", "Publisher": "DC Comics", "Writer": "Tom King"}
        post = {"Title": "Batman #1", "Publisher": "DC Comics", "Writer": "Tom King"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, post) == 0

    def test_returns_zero_when_pre_is_none(self, tmp_path):
        """No pre-cmtag info means no comparison possible."""
        post = {"Title": "Batman #1", "Publisher": "DC Comics"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", None, post) == 0

    def test_returns_zero_when_post_is_none(self, tmp_path):
        """No post-cmtag info means no comparison possible."""
        pre = {"Title": "Batman #1", "Publisher": "DC Comics"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, None) == 0

    def test_returns_zero_when_pre_field_blank(self, tmp_path):
        """Blank pre-cmtag value is not a conflict."""
        pre = {"Title": "", "Publisher": ""}
        post = {"Title": "Batman #1", "Publisher": "DC Comics"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, post) == 0

    def test_returns_zero_when_post_field_blank(self, tmp_path):
        """Blank post-cmtag value is not a conflict."""
        pre = {"Title": "Batman #1", "Publisher": "DC Comics"}
        post = {"Title": "", "Publisher": ""}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, post) == 0


# ---------------------------------------------------------------------------
# AI not configured
# ---------------------------------------------------------------------------


class TestAINotConfigured:
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_returns_zero_when_ai_client_none(self, mock_get_ai_runtime, tmp_path):
        """CV wins by default when AI is not configured."""
        mock_ctx = mock_get_ai_runtime.return_value
        mock_ctx.ai_client = None
        pre = {"Title": "Dark Knight", "Publisher": "DC"}
        post = {"Title": "Batman #1", "Publisher": "DC Comics"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, post) == 0

    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_returns_zero_when_circuit_breaker_open(self, mock_get_ai_runtime, tmp_path):
        _configure_available_ai(mock_get_ai_runtime, allow=False)
        pre = {"Title": "Dark Knight", "Publisher": "DC"}
        post = {"Title": "Batman #1", "Publisher": "DC Comics"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, post) == 0

    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_returns_zero_when_rate_limiter_at_cap(self, mock_get_ai_runtime, tmp_path):
        _configure_available_ai(mock_get_ai_runtime, can=False)
        pre = {"Title": "Dark Knight", "Publisher": "DC"}
        post = {"Title": "Batman #1", "Publisher": "DC Comics"}
        cbz_path = _make_cbz(tmp_path)
        assert reconcile_metadata(cbz_path, "12345", pre, post) == 0


# ---------------------------------------------------------------------------
# Conflicts detected and resolved
# ---------------------------------------------------------------------------


class TestConflictsResolved:
    @patch("comicarr.app.ai.reconciliation._store_reconciliation_history")
    @patch("comicarr.app.ai.reconciliation.ai_service")
    @patch("comicarr.app.ai.reconciliation.request_structured")
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_happy_path_single_conflict(self, mock_get_ai_runtime, mock_req, mock_svc, mock_store, tmp_path):
        """One conflicting field is resolved and written back."""
        mock_ctx = _configure_available_ai(mock_get_ai_runtime)

        cbz_path = _make_cbz(tmp_path, publisher="DC")
        pre = {"Publisher": "DC"}
        post = {"Publisher": "DC Comics"}

        # AI picks the CV value
        mock_req.return_value = ReconciliationChoice(choices={"Publisher": "DC Comics"})

        result = reconcile_metadata(cbz_path, "12345", pre, post)
        assert result == 1

        updated = _read_comicinfo(cbz_path)
        assert updated["Publisher"] == "DC Comics"

        mock_store.assert_called_once()

        mock_ctx.ai_circuit_breaker.record_success.assert_called_once()

        mock_svc.log_activity.assert_called_once()
        assert mock_svc.log_activity.call_args[1]["success"] is True
        assert mock_svc.log_activity.call_args[1]["feature_type"] == "reconciliation"

    @patch("comicarr.app.ai.reconciliation._store_reconciliation_history")
    @patch("comicarr.app.ai.reconciliation.ai_service")
    @patch("comicarr.app.ai.reconciliation.request_structured")
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_happy_path_multiple_conflicts(self, mock_get_ai_runtime, mock_req, mock_svc, mock_store, tmp_path):
        """Multiple conflicting fields are resolved."""
        _configure_available_ai(mock_get_ai_runtime)

        cbz_path = _make_cbz(tmp_path, publisher="DC", writer="Scott Snyder", genre="Action")
        pre = {"Publisher": "DC", "Writer": "Tom King", "Genre": "Action"}
        post = {"Publisher": "DC Comics", "Writer": "Scott Snyder", "Genre": "Superhero"}

        # AI picks: CV publisher, pre writer, CV genre
        mock_req.return_value = ReconciliationChoice(
            choices={
                "Publisher": "DC Comics",
                "Writer": "Tom King",
                "Genre": "Superhero",
            }
        )

        result = reconcile_metadata(cbz_path, "12345", pre, post)
        assert result == 3

        updated = _read_comicinfo(cbz_path)
        assert updated["Publisher"] == "DC Comics"
        assert updated["Writer"] == "Tom King"
        assert updated["Genre"] == "Superhero"

    @patch("comicarr.app.ai.reconciliation._store_reconciliation_history")
    @patch("comicarr.app.ai.reconciliation.ai_service")
    @patch("comicarr.app.ai.reconciliation.request_structured")
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_ai_picks_comicinfo_value(self, mock_get_ai_runtime, mock_req, mock_svc, mock_store, tmp_path):
        """AI selects the ComicInfo.xml value over CV."""
        _configure_available_ai(mock_get_ai_runtime)

        cbz_path = _make_cbz(tmp_path, writer="Scott A. Snyder")
        pre = {"Writer": "Scott Snyder"}
        post = {"Writer": "Scott A. Snyder"}

        mock_req.return_value = ReconciliationChoice(choices={"Writer": "Scott Snyder"})

        result = reconcile_metadata(cbz_path, "12345", pre, post)
        assert result == 1

        updated = _read_comicinfo(cbz_path)
        assert updated["Writer"] == "Scott Snyder"


# ---------------------------------------------------------------------------
# AI selects value not matching input — falls back to CV
# ---------------------------------------------------------------------------


class TestSynthesisRejection:
    @patch("comicarr.app.ai.reconciliation._store_reconciliation_history")
    @patch("comicarr.app.ai.reconciliation.ai_service")
    @patch("comicarr.app.ai.reconciliation.request_structured")
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_synthesised_value_falls_back_to_cv(self, mock_get_ai_runtime, mock_req, mock_svc, mock_store, tmp_path):
        """When AI returns a value not matching either source, CV wins."""
        _configure_available_ai(mock_get_ai_runtime)

        cbz_path = _make_cbz(tmp_path, publisher="DC")
        pre = {"Publisher": "DC"}
        post = {"Publisher": "DC Comics"}

        # AI synthesises a new value
        mock_req.return_value = ReconciliationChoice(choices={"Publisher": "DC Comics Inc."})

        result = reconcile_metadata(cbz_path, "12345", pre, post)
        assert result == 1

        # CV value should be used as fallback
        updated = _read_comicinfo(cbz_path)
        assert updated["Publisher"] == "DC Comics"


# ---------------------------------------------------------------------------
# LLM timeout
# ---------------------------------------------------------------------------


class TestLLMTimeout:
    @patch("comicarr.app.ai.reconciliation.ai_service")
    @patch("comicarr.app.ai.reconciliation.request_structured")
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_timeout_returns_zero(self, mock_get_ai_runtime, mock_req, mock_svc, tmp_path):
        """LLM timeout means CV wins — returns 0."""
        mock_ctx = _configure_available_ai(mock_get_ai_runtime)

        cbz_path = _make_cbz(tmp_path)
        pre = {"Publisher": "DC"}
        post = {"Publisher": "DC Comics"}

        mock_req.side_effect = TimeoutError("Request timed out")

        result = reconcile_metadata(cbz_path, "12345", pre, post)
        assert result == 0

        mock_ctx.ai_circuit_breaker.record_failure.assert_called_once()

        mock_svc.log_activity.assert_called_once()
        assert mock_svc.log_activity.call_args[1]["success"] is False


# ---------------------------------------------------------------------------
# Single-field conflict still triggers reconciliation
# ---------------------------------------------------------------------------


class TestSingleFieldConflict:
    @patch("comicarr.app.ai.reconciliation._store_reconciliation_history")
    @patch("comicarr.app.ai.reconciliation.ai_service")
    @patch("comicarr.app.ai.reconciliation.request_structured")
    @patch("comicarr.app.ai.reconciliation.get_ai_runtime")
    def test_one_field_conflict_triggers_reconciliation(
        self, mock_get_ai_runtime, mock_req, mock_svc, mock_store, tmp_path
    ):
        """Even a single conflicting field should trigger AI reconciliation."""
        _configure_available_ai(mock_get_ai_runtime)

        cbz_path = _make_cbz(tmp_path, genre="Superhero")
        pre = {"Genre": "Action"}
        post = {"Genre": "Superhero"}

        mock_req.return_value = ReconciliationChoice(choices={"Genre": "Superhero"})

        result = reconcile_metadata(cbz_path, "12345", pre, post)
        assert result == 1
        mock_req.assert_called_once()


# ---------------------------------------------------------------------------
# History entries
# ---------------------------------------------------------------------------


class TestHistoryEntries:
    @patch("comicarr.app.ai.reconciliation.ai_queries")
    def test_stores_both_provider_rows(self, mock_queries):
        """Each conflict should produce two history rows: comicinfo and cv."""

        conflicts = {
            "Publisher": {"comicinfo": "DC", "cv": "DC Comics"},
        }
        resolved = {"Publisher": "DC Comics"}

        _store_reconciliation_history("12345", conflicts, resolved)

        assert mock_queries.insert_metadata_history.call_count == 2

        # First call: comicinfo provider
        first_call = mock_queries.insert_metadata_history.call_args_list[0].args[0]
        assert first_call["entity_type"] == "issue"
        assert first_call["entity_id"] == "12345"
        assert first_call["field_name"] == "Publisher"
        assert first_call["original_value"] == "DC"
        assert first_call["ai_value"] == "DC Comics"
        assert first_call["source"] == "reconciliation"
        assert first_call["provider"] == "comicinfo"

        # Second call: cv provider
        second_call = mock_queries.insert_metadata_history.call_args_list[1].args[0]
        assert second_call["original_value"] == "DC Comics"
        assert second_call["ai_value"] == "DC Comics"
        assert second_call["source"] == "reconciliation"
        assert second_call["provider"] == "cv"

    @patch("comicarr.app.ai.reconciliation.ai_queries")
    def test_multiple_conflicts_multiple_history_rows(self, mock_queries):
        """Two conflicts should produce four history rows."""

        conflicts = {
            "Publisher": {"comicinfo": "DC", "cv": "DC Comics"},
            "Writer": {"comicinfo": "Tom King", "cv": "Scott Snyder"},
        }
        resolved = {"Publisher": "DC Comics", "Writer": "Tom King"}

        _store_reconciliation_history("12345", conflicts, resolved)
        assert mock_queries.insert_metadata_history.call_count == 4

    @patch("comicarr.app.ai.reconciliation.ai_queries")
    def test_skips_unresolved_fields(self, mock_queries):
        """Fields not in resolved dict should not produce history rows."""

        conflicts = {
            "Publisher": {"comicinfo": "DC", "cv": "DC Comics"},
            "Writer": {"comicinfo": "Tom King", "cv": "Scott Snyder"},
        }
        resolved = {"Publisher": "DC Comics"}  # Writer not resolved

        _store_reconciliation_history("12345", conflicts, resolved)
        assert mock_queries.insert_metadata_history.call_count == 2  # Only Publisher rows


# ---------------------------------------------------------------------------
# RECONCILABLE_FIELDS constant
# ---------------------------------------------------------------------------


class TestReconcilableFields:
    def test_expected_fields_present(self):
        expected = {
            "Title",
            "Summary",
            "Publisher",
            "Genre",
            "AgeRating",
            "Writer",
            "Penciller",
            "Inker",
            "Colorist",
            "Letterer",
        }
        assert set(RECONCILABLE_FIELDS) == expected

    def test_does_not_include_series_or_number(self):
        """Series and Number should never be reconciled — they're identity fields."""
        assert "Series" not in RECONCILABLE_FIELDS
        assert "Number" not in RECONCILABLE_FIELDS
