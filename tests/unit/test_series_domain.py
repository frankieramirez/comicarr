#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tests for the series domain service."""

import datetime
import os
import queue
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, select

from comicarr.app.core import runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import annuals, issues, manga_volumes, storyarcs
from comicarr.app.search import commands as search_commands
from comicarr.app.series import add_workers
from comicarr.app.series import queries as series_queries
from comicarr.app.series import service as series_service


def _state_row(**overrides):
    row = {
        "id": "issue-1",
        "status": None,
        "acquisitionIntent": None,
        "location": None,
        "releaseDate": "2026-01-01",
        "digitalDate": None,
        "issueDate": None,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("row", "series_status", "expected"),
    [
        (
            _state_row(status=None),
            "Active",
            {"fulfillment": "unknown", "displayState": "Unknown", "owned": False, "eligible": True},
        ),
        (
            _state_row(status="Archived"),
            "Active",
            {"fulfillment": "archived", "displayState": "Archived", "owned": True, "eligible": False},
        ),
        (
            _state_row(status="Reserved"),
            "Active",
            {"fulfillment": "reserved", "displayState": "Reserved", "inFlight": True, "eligible": False},
        ),
        (
            _state_row(status="Snatched"),
            "Active",
            {"fulfillment": "snatched", "displayState": "Snatched", "inFlight": True, "eligible": False},
        ),
        (
            _state_row(status="Failed"),
            "Active",
            {"fulfillment": "failed", "displayState": "Failed", "missing": True, "eligible": True},
        ),
        (
            _state_row(status="Skipped", acquisitionIntent="skipped", location="/comics/missing.cbz"),
            "Active",
            {
                "acquisitionIntent": "skipped",
                "fulfillment": "missing",
                "displayState": "Skipped",
                "owned": False,
                "physicalOwned": False,
                "monitored": False,
            },
        ),
        (
            _state_row(status="Skipped", releaseDate="2027-01-01"),
            "Active",
            # A legacy Skipped status is not wanted, so its date is never consulted.
            {
                "displayState": "Skipped",
                "acquisitionIntent": "policy",
                "intentExplicit": False,
                "eligibilityReason": "intent_skipped",
                "monitored": False,
                "eligible": False,
            },
        ),
        (
            _state_row(status="Wanted", releaseDate="2027-01-01"),
            "Active",
            # Wanted before it is out: the ledger shows "Missing" as Wanted, and so do the counts.
            {
                "displayState": "Missing",
                "acquisitionIntent": "policy",
                "eligibilityReason": "future",
                "monitored": True,
                "eligible": False,
            },
        ),
        (
            _state_row(status="Wanted"),
            "Paused",
            {"displayState": "Missing", "eligibilityReason": "paused", "eligible": False},
        ),
        (
            _state_row(status="Wanted"),
            "Ended",
            {"displayState": "Missing", "eligibilityReason": "series_inactive", "eligible": False},
        ),
    ],
)
def test_project_issue_state_is_canonical_and_evidence_backed(row, series_status, expected):
    projected = series_service.project_issue_state(
        row,
        series_status=series_status,
        today=datetime.date(2026, 7, 10),
    )

    for key, value in expected.items():
        assert projected[key] == value
    assert projected["legacyStatus"] == row["status"]


@pytest.mark.parametrize("location", [None, ""])
def test_issues_without_a_path_skip_library_root_resolution(tmp_path, location):
    from comicarr.app.acquisition import evidence

    with patch.object(evidence, "resolve_library_root", wraps=evidence.resolve_library_root) as resolve:
        assert evidence.has_verified_library_file(str(tmp_path), location) is False
    resolve.assert_not_called()


def test_explicit_skip_with_verified_file_keeps_intent_and_reports_owned(tmp_path):
    series_root = tmp_path / "Absolute Batman"
    series_root.mkdir()
    issue_file = series_root / "Absolute Batman 001.cbz"
    issue_file.write_text("comic")

    projected = series_service.project_issue_state(
        _state_row(status="Skipped", acquisitionIntent="skipped", location=issue_file.name),
        series_status="Active",
        series_location=str(series_root),
        today=datetime.date(2026, 7, 10),
    )

    assert projected["acquisitionIntent"] == "skipped"
    assert projected["fulfillment"] == "downloaded"
    assert projected["displayState"] == "Downloaded"
    assert projected["owned"] is True
    assert projected["physicalOwned"] is True


def test_files_left_in_a_retained_folder_stay_owned_after_the_series_moves(tmp_path):
    old_root = tmp_path / "Comics" / "Wizard"
    old_root.mkdir(parents=True)
    left_behind = old_root / "Wizard 001.cbz"
    left_behind.write_text("comic")
    new_root = tmp_path / "Magazines" / "Wizard"
    new_root.mkdir(parents=True)
    today = datetime.date(2026, 7, 10)

    kept = series_service.project_issue_state(
        _state_row(status="Downloaded", location=str(left_behind)),
        series_status="Active",
        series_location=str(new_root),
        retained_locations=[str(old_root)],
        today=today,
    )
    unretained = series_service.project_issue_state(
        _state_row(status="Downloaded", location=str(left_behind)),
        series_status="Active",
        series_location=str(new_root),
        today=today,
    )
    relative = series_service.project_issue_state(
        _state_row(status="Downloaded", location=left_behind.name),
        series_status="Active",
        series_location=str(new_root),
        retained_locations=[str(old_root)],
        today=today,
    )

    assert kept["fulfillment"] == "downloaded"
    assert kept["physicalOwned"] is True
    assert unretained["physicalOwned"] is False
    assert relative["physicalOwned"] is False


def test_absolute_batman_projection_reconciles_18_owned_2_released_2_future(tmp_path):
    series_root = tmp_path / "Absolute Batman"
    series_root.mkdir()
    for index in range(18):
        (series_root / ("absolute-%s.cbz" % index)).write_text("comic")
    rows = [
        _state_row(id="file-%s" % index, status="Skipped", location="absolute-%s.cbz" % index) for index in range(18)
    ]
    rows.extend(_state_row(id="released-%s" % index, status=None, releaseDate="2026-06-01") for index in range(2))
    rows.extend(_state_row(id="future-%s" % index, status="Skipped", releaseDate="2027-01-01") for index in range(2))

    projected, summary = series_service.project_issue_collection(
        rows,
        series_status="Active",
        today=datetime.date(2026, 7, 10),
        series_location=str(series_root),
    )

    assert len(projected) == 22
    assert summary == {
        "total": 22,
        "issues": 22,
        "annuals": 0,
        "owned": 18,
        "covered": 0,
        "physicalOwned": 18,
        "archived": 0,
        "inFlight": 0,
        "missing": 4,
        # Legacy Skipped rows are not wanted: 18 owned files and 2 future
        # issues leave only the 2 released, never-marked rows monitored.
        "monitored": 2,
        "wantedMissing": 2,
        "notWanted": 2,
        "wanted": 0,
        "skipped": 0,
        "ignored": 0,
        "failed": 0,
        "unknown": 2,
        "future": 0,
        "eligible": 2,
        "deferred": 2,
        "completionPercent": 82,
    }


def test_get_comic_detail_returns_backend_summary_for_issues_and_null_deleted_annuals(monkeypatch, tmp_path):
    series_root = tmp_path / "Absolute Batman"
    series_root.mkdir()
    (series_root / "001.cbz").write_text("comic")
    monkeypatch.setattr(
        series_service.series_queries,
        "get_comic_with_override",
        lambda _comic_id: ([{"ComicID": "160294", "Status": "Active", "ComicLocation": str(series_root)}], None),
    )
    monkeypatch.setattr(
        series_service.series_queries,
        "get_issues",
        lambda _comic_id: [_state_row(id="owned", status="Downloaded", location="001.cbz")],
    )
    monkeypatch.setattr(
        series_service.series_queries,
        "get_annuals",
        lambda _comic_id: [_state_row(id="annual", status="Archived")],
    )

    result = series_service.get_comic_detail(_make_ctx(ANNUALS_ON=True), "160294")

    assert result["summary"]["total"] == 2
    assert result["summary"]["owned"] == 2
    assert result["summary"]["issues"] == 1
    assert result["summary"]["annuals"] == 1
    assert result["annuals"][0]["annual"] is True
    assert result["providerLinks"] == [
        {
            "provider": "comicvine",
            "label": "ComicVine",
            "url": "https://comicvine.gamespot.com/volume/4050-160294/",
        }
    ]


def test_get_annuals_keeps_legacy_null_deleted_rows(monkeypatch):
    select_all = MagicMock(return_value=[])
    monkeypatch.setattr(series_queries.db, "select_all", select_all)

    series_queries.get_annuals("160294")

    sql = str(select_all.call_args.args[0].compile(compile_kwargs={"literal_binds": True}))
    assert 'annuals."Deleted" IS NULL' in sql
    assert 'annuals."Deleted" != 1' in sql


def _make_ctx(**config_overrides):
    config_values = {
        "COMIC_DIR": None,
        "MANGA_DIR": None,
        "DESTINATION_DIR": None,
        "MANGA_DESTINATION_DIR": None,
        "MULTIPLE_DEST_DIRS": None,
        "NEWCOM_DIR": None,
    }
    config_values.update(config_overrides)
    return AppContext(config=SimpleNamespace(**config_values))


def _comic(location):
    return {
        "ComicName": "Example Series",
        "ComicYear": "2026",
        "ComicLocation": str(location),
    }


def _delete(ctx, location, delete_side_effect=None):
    with (
        patch.object(series_service.series_queries, "get_comic_for_delete", return_value=_comic(location)),
        patch.object(series_service.series_queries, "delete_comic") as delete_from_db,
    ):
        delete_from_db.side_effect = delete_side_effect
        result = series_service.delete_comic(ctx, "123", delete_directory=True)
    return result, delete_from_db


def test_refresh_comic_includes_canonical_series_year(monkeypatch):
    refresh_thread = MagicMock()
    monkeypatch.setattr(runtime.current(), "refresh_queue", queue.Queue())
    monkeypatch.setattr(add_workers, "queue_refreshes", refresh_thread)
    monkeypatch.setattr(
        series_service.series_queries,
        "get_comic_for_refresh",
        lambda _comic_id: {"ComicName": "Absolute Batman", "ComicYear": "2024"},
    )

    result = series_service.refresh_comic(_make_ctx(), "160294")

    assert result["success"] is True
    refresh_thread.assert_called_once_with(
        [{"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"}]
    )


def test_refresh_comic_coalesces_existing_mapping_command(monkeypatch):
    refresh_thread = MagicMock()
    refresh_queue = queue.Queue()
    refresh_queue.put({"comicid": "160294", "comicname": "Absolute Batman", "seriesyear": "2024"})
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    monkeypatch.setattr(add_workers, "queue_refreshes", refresh_thread)
    monkeypatch.setattr(
        series_service.series_queries,
        "get_comic_for_refresh",
        lambda _comic_id: {"ComicName": "Absolute Batman", "ComicYear": "2024"},
    )

    result = series_service.refresh_comic(_make_ctx(), "160294")

    assert result == {"success": True, "message": "Already queued for refresh"}
    refresh_thread.assert_not_called()


def test_queue_issue_persists_search_before_async_handoff(monkeypatch):
    mark_wanted = MagicMock(return_value=True)
    enqueue = MagicMock(return_value=SimpleNamespace(run_id="search-run"))
    monkeypatch.setattr(series_service.series_queries, "queue_issue", mark_wanted)
    monkeypatch.setattr(search_commands, "enqueue_search_command", enqueue)

    result = series_service.queue_issue(_make_ctx(), "issue-1", audit_identity="frankie")

    mark_wanted.assert_called_once_with("issue-1", "frankie")
    enqueue.assert_called_once_with({"issueid": "issue-1"}, trigger="issue_wanted")
    assert result == {"success": True, "run_id": "search-run"}


def test_queue_issue_skips_search_when_row_is_missing(monkeypatch):
    enqueue = MagicMock()
    monkeypatch.setattr(series_service.series_queries, "queue_issue", lambda *_a, **_k: False)
    monkeypatch.setattr(search_commands, "enqueue_search_command", enqueue)

    result = series_service.queue_issue(_make_ctx(), "missing", audit_identity="frankie")

    enqueue.assert_not_called()
    assert result == {"success": False, "status_code": 404, "error": "Issue not found: missing"}


def test_explicit_issue_actions_dual_write_canonical_intent(monkeypatch):
    engine = create_engine("sqlite://")
    issues.create(engine)
    monkeypatch.setattr(series_queries.db, "get_engine", lambda: engine)
    with engine.begin() as conn:
        conn.execute(issues.insert().values(IssueID="issue-1", Status="Old", ComicID="c1"))
        conn.execute(issues.insert().values(IssueID="issue-2", Status="Old", ComicID="c1"))

    assert series_queries.queue_issue("issue-1", "frankie") is True
    assert series_queries.unqueue_issue("issue-2", "frankie") is True
    with engine.connect() as conn:
        rows = {
            row.IssueID: (row.Status, row.AcquisitionIntent)
            for row in conn.execute(select(issues.c.IssueID, issues.c.Status, issues.c.AcquisitionIntent))
        }
    assert rows == {
        "issue-1": ("Wanted", "wanted"),
        "issue-2": ("Skipped", "skipped"),
    }


def test_queue_unqueue_dispatch_to_annuals(monkeypatch):
    engine = create_engine("sqlite://")
    issues.create(engine)
    annuals.create(engine)
    monkeypatch.setattr(series_queries.db, "get_engine", lambda: engine)
    with engine.begin() as conn:
        conn.execute(annuals.insert().values(IssueID="ann-1", Status="Skipped", ComicID="c1"))

    assert series_queries.queue_issue("ann-1", "frankie") is True
    with engine.connect() as conn:
        row = conn.execute(select(annuals.c.Status, annuals.c.AcquisitionIntent)).one()
    assert tuple(row) == ("Wanted", "wanted")
    assert series_queries.unqueue_issue("ann-1", "frankie") is True
    with engine.connect() as conn:
        row = conn.execute(select(annuals.c.Status, annuals.c.AcquisitionIntent)).one()
        assert tuple(row) == ("Skipped", "skipped")
        assert conn.execute(select(issues.c.IssueID)).first() is None


def test_bulk_skip_without_a_kind_writes_the_rows_the_single_skip_writes(monkeypatch):
    """Releases sends ids alone, as it did one by one. Ids can be shared, and old rows can lack a series."""
    series_issue = (issues, {"ComicID": "c1"})
    leftover = (issues, {"ComicID": None})
    annual = (annuals, {"ComicID": "c1"})
    deleted = (annuals, {"ComicID": "c1", "Deleted": 1})
    rows = {
        "issue": [series_issue],
        "annual": [annual],
        "issue-and-annual": [series_issue, annual],
        "leftover-and-annual": [leftover, annual],
        "leftover-and-deleted": [leftover, deleted],
        "leftover": [leftover],
        "deleted": [deleted],
        "only-in-an-arc": [(storyarcs, {"IssueArcID": "A1_only-in-an-arc"})],
        "unknown": [],
    }

    def after(skip):
        engine = create_engine("sqlite://")
        for table in (issues, annuals, storyarcs, manga_volumes):
            table.create(engine)
        monkeypatch.setattr(series_queries.db, "get_engine", lambda: engine)
        with engine.begin() as conn:
            for issue_id, stored in rows.items():
                for table, values in stored:
                    conn.execute(table.insert().values(IssueID=issue_id, Status="Wanted", **values))
        skipped = skip()
        with engine.connect() as conn:
            stored = [
                sorted(conn.execute(select(table.c.IssueID, table.c.Status)).all())
                for table in (issues, annuals, storyarcs)
            ]
        return skipped, stored

    def one_by_one():
        return {issue_id for issue_id in rows if series_queries.unqueue_issue(issue_id, "frankie")}

    def at_once():
        result = series_service.bulk_set_issue_status(_make_ctx(), list(rows), "Skipped", "frankie")
        return {row["id"] for row in result["results"] if row["success"]}

    assert after(at_once) == after(one_by_one)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("Wanted", {"AcquisitionIntent": "wanted", "Status": "Wanted"}),
        ("skipped", {"AcquisitionIntent": "skipped", "Status": "Skipped"}),
        ("IGNORED", {"AcquisitionIntent": "ignored", "Status": "Ignored"}),
    ],
)
def test_set_issue_status_dual_writes_explicit_intent(monkeypatch, status, expected):
    engine = create_engine("sqlite://")
    issues.create(engine)
    monkeypatch.setattr(series_queries.db, "get_engine", lambda: engine)
    with engine.begin() as conn:
        conn.execute(issues.insert().values(IssueID="issue-1", Status="Old"))

    assert series_queries.set_issue_status("issue-1", status, "frankie", table="issues") is True
    with engine.connect() as conn:
        row = conn.execute(select(issues.c.Status, issues.c.AcquisitionIntent)).one()._mapping
    assert dict(row) == expected

    with engine.begin() as conn:
        conn.execute(issues.delete().where(issues.c.IssueID == "issue-1"))
    assert series_queries.set_issue_status("issue-1", status, "frankie", table="issues") is False
    with engine.connect() as conn:
        assert conn.execute(select(issues.c.IssueID)).first() is None


def test_set_issue_status_archived_writes_fulfillment_only(monkeypatch):
    """Archived is evidence, not intent: updater.py's own archival writes only Status."""
    engine = create_engine("sqlite://")
    annuals.create(engine)
    monkeypatch.setattr(series_queries.db, "get_engine", lambda: engine)
    with engine.begin() as conn:
        conn.execute(annuals.insert().values(IssueID="annual-1", Status="Wanted", AcquisitionIntent="wanted"))
        conn.execute(annuals.insert().values(IssueID="deleted-1", Status="Wanted", Deleted=1))

    assert series_queries.set_issue_status("annual-1", "Archived", "frankie", table="annuals") is True
    assert series_queries.set_issue_status("deleted-1", "Archived", "frankie", table="annuals") is False
    assert series_queries.set_issue_status("missing-1", "Archived", "frankie", table="annuals") is False
    with engine.connect() as conn:
        rows = conn.execute(select(annuals.c.IssueID, annuals.c.Status, annuals.c.AcquisitionIntent)).all()
    assert [tuple(row) for row in rows] == [
        ("annual-1", "Archived", "wanted"),
        ("deleted-1", "Wanted", None),
    ]


def test_find_issue_status_target_prefers_issues_then_undeleted_annuals(monkeypatch):
    select_one = MagicMock(side_effect=[{"IssueID": "a-1"}, None, {"IssueID": "a-2"}, None, None])
    monkeypatch.setattr(series_queries.db, "select_one", select_one)

    assert series_queries.find_issue_status_target("a-1") == "issues"
    assert series_queries.find_issue_status_target("a-2") == "annuals"
    assert series_queries.find_issue_status_target("a-3") is None

    select_one = MagicMock(side_effect=[{"IssueID": "a-1"}])
    monkeypatch.setattr(series_queries.db, "select_one", select_one)
    assert series_queries.find_issue_status_target("a-1", entity_type="annual") == "annuals"


def test_set_issue_status_service_validates_and_resolves(monkeypatch):
    write = MagicMock()
    monkeypatch.setattr(series_queries, "set_issue_status", write)
    monkeypatch.setattr(series_queries, "find_issue_status_target", lambda *_a, **_k: "issues")

    bad = series_service.set_issue_status(_make_ctx(), "issue-1", "Downloaded", audit_identity="frankie")
    assert bad["success"] is False
    assert bad["status_code"] == 400
    bad_type = series_service.set_issue_status(
        _make_ctx(), "issue-1", "Wanted", audit_identity="frankie", entity_type="banana"
    )
    assert bad_type["success"] is False
    assert bad_type["status_code"] == 400
    write.assert_not_called()

    result = series_service.set_issue_status(_make_ctx(), "issue-1", "wanted", audit_identity="frankie")
    assert result["success"] is True
    write.assert_called_once_with("issue-1", "Wanted", "frankie", table="issues")


def test_set_issue_status_service_reports_unknown_issue(monkeypatch):
    write = MagicMock()
    monkeypatch.setattr(series_queries, "set_issue_status", write)
    monkeypatch.setattr(series_queries, "find_issue_status_target", lambda *_a, **_k: None)

    result = series_service.set_issue_status(_make_ctx(), "missing", "Wanted", audit_identity="frankie")

    assert result["success"] is False
    assert result["status_code"] == 404
    write.assert_not_called()


def test_set_issue_status_service_reports_row_deleted_after_lookup(monkeypatch):
    monkeypatch.setattr(series_queries, "find_issue_status_target", lambda *_a, **_k: "issues")
    monkeypatch.setattr(series_queries, "set_issue_status", lambda *_a, **_k: False)

    result = series_service.set_issue_status(_make_ctx(), "issue-1", "Wanted", audit_identity="frankie")

    assert result == {"success": False, "status_code": 404, "error": "Issue not found: issue-1"}


def test_update_search_settings_stores_flag_columns_in_search_readable_form(monkeypatch):
    """AllowPacks is read as == 1 / == "1" by search.py; IgnoreType via bool()."""
    upsert = MagicMock()
    rows = iter(
        [
            {"ComicID": "160294", "AllowPacks": None, "IgnoreType": None},
            {"ComicID": "160294", "AllowPacks": "1", "IgnoreType": 0},
        ]
    )
    monkeypatch.setattr(series_service.series_queries, "get_comic_search_settings", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_search_settings", upsert)

    result = series_service.update_search_settings(_make_ctx(), "160294", allow_packs=True, ignore_type=False)

    upsert.assert_called_once_with("160294", {"AllowPacks": "1", "IgnoreType": 0})
    assert result == {
        "success": True,
        "settings": {
            "allow_packs": True,
            "ignore_type": False,
            "bare_number_mode": "auto",
            "monitor_mode": "blended",
        },
    }


def test_update_search_settings_is_partial_and_rejects_unknown_series(monkeypatch):
    upsert = MagicMock()
    monkeypatch.setattr(
        series_service.series_queries,
        "get_comic_search_settings",
        lambda comic_id: {"ComicID": "160294", "AllowPacks": "0", "IgnoreType": 1} if comic_id == "160294" else None,
    )
    monkeypatch.setattr(series_service.series_queries, "update_comic_search_settings", upsert)

    missing = series_service.update_search_settings(_make_ctx(), "999999", allow_packs=True)
    assert missing["success"] is False
    upsert.assert_not_called()

    empty = series_service.update_search_settings(_make_ctx(), "160294")
    assert empty["success"] is False
    upsert.assert_not_called()

    partial = series_service.update_search_settings(_make_ctx(), "160294", ignore_type=False)
    assert partial["success"] is True
    upsert.assert_called_once_with("160294", {"IgnoreType": 0})


def test_update_search_settings_persists_manga_modes(monkeypatch):
    upsert = MagicMock()
    rows = iter(
        [
            {"ComicID": "md-x", "AllowPacks": "0", "IgnoreType": 0, "BareNumberMode": "auto", "MonitorMode": "blended"},
            {
                "ComicID": "md-x",
                "AllowPacks": "0",
                "IgnoreType": 0,
                "BareNumberMode": "volumes",
                "MonitorMode": "chapters",
            },
        ]
    )
    monkeypatch.setattr(series_service.series_queries, "get_comic_search_settings", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_search_settings", upsert)

    result = series_service.update_search_settings(
        _make_ctx(),
        "md-x",
        bare_number_mode="volumes",
        monitor_mode="chapters",
    )

    upsert.assert_called_once_with("md-x", {"BareNumberMode": "volumes", "MonitorMode": "chapters"})
    assert result["settings"]["bare_number_mode"] == "volumes"
    assert result["settings"]["monitor_mode"] == "chapters"


def test_search_settings_query_upserts_lowercase_comics_table(monkeypatch):
    upsert = MagicMock()
    monkeypatch.setattr(series_queries.db, "upsert", upsert)

    series_queries.update_comic_search_settings("160294", {"AllowPacks": "1", "IgnoreType": 1})

    upsert.assert_called_once_with("comics", {"AllowPacks": "1", "IgnoreType": 1}, {"ComicID": "160294"})


@pytest.mark.parametrize("content_type", ["comic", "manga"])
def test_update_content_kind_persists_and_returns_canonical_value(monkeypatch, content_type):
    update = MagicMock()
    existing = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/manga/Berserk",
        "ContentType": "comic",
    }
    updated = dict(existing, ContentType=content_type)
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: "/manga")
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)

    result = series_service.update_content_kind(_make_ctx(), "160294", content_type)

    update.assert_called_once_with("160294", content_type, set_by="operator")
    assert result == {
        "success": True,
        "content_type": content_type,
        "location_repointed": False,
        "comic_location": "/manga/Berserk",
    }


def test_update_content_kind_rejects_unknown_series_without_writing(monkeypatch):
    update = MagicMock()
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: None)
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)

    result = series_service.update_content_kind(_make_ctx(), "missing", "manga")

    assert result == {"success": False, "error": "ComicID missing not found in watchlist"}
    update.assert_not_called()


def test_content_kind_query_updates_only_content_type(monkeypatch):
    upsert = MagicMock()
    monkeypatch.setattr(series_queries.db, "upsert", upsert)

    series_queries.update_comic_content_kind("160294", "manga")

    upsert.assert_called_once_with("comics", {"ContentType": "manga"}, {"ComicID": "160294"})


def test_content_kind_query_updates_content_type_and_location(monkeypatch):
    upsert = MagicMock()
    monkeypatch.setattr(series_queries.db, "upsert", upsert)

    series_queries.update_comic_content_kind("160294", "manga", comic_location="/manga/Berserk")

    upsert.assert_called_once_with(
        "comics",
        {"ContentType": "manga", "ComicLocation": "/manga/Berserk"},
        {"ComicID": "160294"},
    )


def test_content_kind_query_records_operator_marker(monkeypatch):
    upsert = MagicMock()
    monkeypatch.setattr(series_queries.db, "upsert", upsert)

    series_queries.update_comic_content_kind("md-a", "comic", set_by="operator")

    upsert.assert_called_once_with(
        "comics",
        {"ContentType": "comic", "ContentKindSetBy": "operator"},
        {"ComicID": "md-a"},
    )


def test_update_content_kind_repoints_comicvine_series_to_manga_dest(monkeypatch):
    update = MagicMock()
    warn = MagicMock()
    existing = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/comics/Berserk (2003)",
        "ContentType": "comic",
    }
    updated = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/manga/Berserk",
        "ContentType": "manga",
    }
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: "/manga")
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)
    monkeypatch.setattr(series_service.logger, "warn", warn)

    result = series_service.update_content_kind(_make_ctx(), "160294", "manga")

    update.assert_called_once_with("160294", "manga", comic_location="/manga/Berserk", set_by="operator")
    assert result == {
        "success": True,
        "content_type": "manga",
        "location_repointed": True,
        "comic_location": "/manga/Berserk",
        "previous_location": "/comics/Berserk (2003)",
    }
    warn.assert_called_once()
    message = warn.call_args.args[0]
    assert "ComicLocation is now /manga/Berserk" in message
    assert "Files already at /comics/Berserk (2003) were not moved" in message


def test_update_content_kind_leaves_location_when_already_under_manga_dest(monkeypatch):
    update = MagicMock()
    warn = MagicMock()
    existing = {
        "ComicID": "md-1",
        "ComicName": "Berserk",
        "ComicLocation": "/manga/Berserk (2003)",
        "ContentType": "comic",
    }
    updated = dict(existing, ContentType="manga")
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: "/manga")
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)
    monkeypatch.setattr(series_service.logger, "warn", warn)

    result = series_service.update_content_kind(_make_ctx(), "md-1", "manga")

    update.assert_called_once_with("md-1", "manga", set_by="operator")
    assert result["location_repointed"] is False
    assert result["comic_location"] == "/manga/Berserk (2003)"
    warn.assert_not_called()


def test_update_content_kind_heals_manga_series_still_under_comics_dest(monkeypatch):
    update = MagicMock()
    existing = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/comics/Berserk (2003)",
        "ContentType": "manga",
    }
    updated = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/manga/Berserk",
        "ContentType": "manga",
    }
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: "/manga")
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)

    result = series_service.update_content_kind(_make_ctx(), "160294", "manga")

    update.assert_called_once_with("160294", "manga", comic_location="/manga/Berserk", set_by="operator")
    assert result["location_repointed"] is True
    assert result["comic_location"] == "/manga/Berserk"


def test_update_content_kind_to_comic_does_not_repoint_location(monkeypatch):
    update = MagicMock()
    existing = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/manga/Berserk",
        "ContentType": "manga",
    }
    updated = dict(existing, ContentType="comic")
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: "/manga")
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)

    result = series_service.update_content_kind(_make_ctx(), "160294", "comic")

    update.assert_called_once_with("160294", "comic", set_by="operator")
    assert result["location_repointed"] is False
    assert result["comic_location"] == "/manga/Berserk"


def test_update_content_kind_sets_manga_location_when_unset_without_orphan_warning(monkeypatch):
    update = MagicMock()
    warn = MagicMock()
    existing = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": None,
        "ContentType": "comic",
    }
    updated = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/manga/Berserk",
        "ContentType": "manga",
    }
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: "/manga")
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)
    monkeypatch.setattr(series_service.logger, "warn", warn)

    result = series_service.update_content_kind(_make_ctx(), "160294", "manga")

    update.assert_called_once_with("160294", "manga", comic_location="/manga/Berserk", set_by="operator")
    assert result["location_repointed"] is True
    assert "previous_location" not in result
    warn.assert_not_called()


def test_update_content_kind_leaves_location_when_manga_dest_missing(monkeypatch):
    update = MagicMock()
    warn = MagicMock()
    existing = {
        "ComicID": "160294",
        "ComicName": "Berserk",
        "ComicLocation": "/comics/Berserk (2003)",
        "ContentType": "comic",
    }
    updated = dict(existing, ContentType="manga")
    rows = iter([existing, updated])
    monkeypatch.setattr(series_service, "_manga_destination", lambda: None)
    monkeypatch.setattr(series_service.series_queries, "get_comic_content_kind", lambda _comic_id: next(rows))
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)
    monkeypatch.setattr(series_service.logger, "warn", warn)

    result = series_service.update_content_kind(_make_ctx(), "160294", "manga")

    update.assert_called_once_with("160294", "manga", set_by="operator")
    assert result["location_repointed"] is False
    warn.assert_called_once()
    assert "no manga destination configured" in warn.call_args.args[0]


@pytest.mark.parametrize(
    ("name", "expected_folder"),
    [
        ("Berserk", "Berserk"),
        ("Batman: The Dark Knight", "Batman The Dark Knight"),
        ("Solo Leveling", "Solo Leveling"),
        ("鬼滅の刃", "鬼滅の刃"),
    ],
)
def test_manga_series_location_uses_filesafe_name(name, expected_folder):
    assert series_service.manga_series_location(name, "/manga") == os.path.join("/manga", expected_folder)


def test_manga_location_for_reclassify_ignores_dest_prefix_lookalikes():
    new_location, warning = series_service.manga_location_for_reclassify(
        {
            "ComicID": "1",
            "ComicName": "Berserk",
            "ComicLocation": "/manga-extra/Berserk",
        },
        "/manga",
    )

    assert new_location == "/manga/Berserk"
    assert "were not moved" in warning


def test_persist_manga_location_if_needed_writes_when_outside_dest(monkeypatch):
    update = MagicMock()
    warn = MagicMock()
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)
    monkeypatch.setattr(series_service.logger, "warn", warn)

    location, did_repoint = series_service.persist_manga_location_if_needed(
        {
            "ComicID": "160294",
            "ComicName": "Berserk",
            "ComicLocation": "/comics/Berserk (2003)",
            "ContentType": "manga",
        },
        "/manga",
    )

    assert location == "/manga/Berserk"
    assert did_repoint is True
    update.assert_called_once_with("160294", "manga", comic_location="/manga/Berserk")
    warn.assert_called_once()


def test_persist_manga_location_if_needed_skips_when_already_under_dest(monkeypatch):
    update = MagicMock()
    monkeypatch.setattr(series_service.series_queries, "update_comic_content_kind", update)

    location, did_repoint = series_service.persist_manga_location_if_needed(
        {
            "ComicID": "md-1",
            "ComicName": "Berserk",
            "ComicLocation": "/manga/Berserk (2003)",
            "ContentType": "manga",
        },
        "/manga",
    )

    assert location == "/manga/Berserk (2003)"
    assert did_repoint is False
    update.assert_not_called()


def test_preview_search_all_missing_excludes_owned_future_and_skipped(monkeypatch):
    projected = [
        series_service.project_issue_state(row, series_status="Active")
        for row in (
            _state_row(id="owned", status="Downloaded", location="/library/1.cbz"),
            _state_row(id="released", status=None, releaseDate="2026-01-01"),
            _state_row(id="future", status=None, releaseDate="2099-01-01"),
            _state_row(id="skipped", status="Skipped", acquisitionIntent="skipped", releaseDate="2026-01-01"),
        )
    ]
    projected[0].update(
        {
            "fulfillment": "downloaded",
            "displayState": "Downloaded",
            "owned": True,
            "physicalOwned": True,
            "missing": False,
            "eligible": False,
            "eligibilityReason": "owned",
        }
    )
    monkeypatch.setattr(
        series_service,
        "get_comic_detail",
        lambda _ctx, _comic_id: {
            "comic": [{"ComicID": "160294", "Status": "Active"}],
            "issues": projected,
            "annuals": [],
            "summary": {"total": 4},
        },
    )

    import comicarr.app.search.health as search_health

    monkeypatch.setattr(
        search_health,
        "get_search_health",
        lambda *_args, **_kwargs: {
            "viable_route": True,
            "routes": {
                "ddl": {"ready": True, "reason": "ready"},
                "nzb": {"ready": False, "reason": "disabled"},
                "torrent": {"ready": False, "reason": "disabled"},
            },
        },
    )

    preview = series_service.preview_search_all_missing(_make_ctx(), "160294")

    assert preview["success"] is True
    assert preview["eligibleCount"] == 1
    assert preview["eligible"][0]["issueId"] == "released"
    reasons = {item["issueId"]: item["reason"] for item in preview["excluded"]}
    assert reasons["owned"] == "owned"
    assert reasons["future"] == "future"
    assert reasons["skipped"] == "explicit_skip"
    assert preview["canSearch"] is True


def test_search_all_missing_reports_one_durable_confirmed_run(monkeypatch):
    selection = [{"entity_type": "issue", "entity_id": "a", "source": {}}]
    preview = {
        "success": True,
        "eligible": [{"issueId": "a"}],
        "excludedCount": 3,
        "route": {"viable": True},
    }
    monkeypatch.setattr(series_service, "_search_missing_preview_state", lambda *_args: (selection, preview))
    import comicarr.app.search.bulk as bulk

    confirm = MagicMock(
        return_value={"run_id": "search-run", "accepted": 1, "idempotent": True, "dispatch_error": None}
    )
    monkeypatch.setattr(bulk, "confirm_preview", confirm)
    monkeypatch.setattr(
        bulk,
        "read_preview",
        lambda *_args, **_kwargs: {"series_id": "160294", "state": "previewed", "run_id": None},
    )
    monkeypatch.setattr(series_service.db, "get_engine", MagicMock(return_value=object()))

    result = series_service.search_all_missing(
        _make_ctx(),
        "160294",
        "frankie",
        confirm=True,
        preview_token="token",
        fingerprint="fingerprint",
        session_id="session",
    )

    assert result["success"] is True
    assert result["accepted"] == 1
    assert result["run_id"] == "search-run"
    assert result["idempotent"] is True
    confirm.assert_called_once()


def test_search_all_missing_requires_confirm_and_reports_blocked_route(monkeypatch):
    monkeypatch.setattr(
        series_service,
        "_search_missing_preview_state",
        lambda *_args, **_kwargs: (
            [{"entity_id": "a"}],
            {
                "success": True,
                "eligible": [{"issueId": "a"}],
                "excludedCount": 0,
                "route": {"viable": False, "reason": "no_viable_acquisition_route"},
            },
        ),
    )
    import comicarr.app.search.bulk as bulk

    monkeypatch.setattr(
        bulk,
        "read_preview",
        lambda *_args, **_kwargs: {"series_id": "160294", "state": "previewed", "run_id": None},
    )
    monkeypatch.setattr(series_service.db, "get_engine", MagicMock(return_value=object()))

    denied = series_service.search_all_missing(_make_ctx(), "160294", "frankie", confirm=False)
    blocked = series_service.search_all_missing(
        _make_ctx(),
        "160294",
        "frankie",
        confirm=True,
        preview_token="token",
        fingerprint="fingerprint",
        session_id="session",
    )

    assert denied["success"] is False
    assert blocked["status"] == "blocked"
    assert blocked["error"] == "no_viable_acquisition_route"


class TestDeleteComicDirectory:
    def test_rejects_directory_when_no_library_root_is_configured(self, tmp_path):
        series_directory = tmp_path / "series"
        series_directory.mkdir()

        result, delete_from_db = _delete(_make_ctx(), series_directory)

        assert result["success"] is False
        assert series_directory.is_dir()
        delete_from_db.assert_not_called()

    def test_rejects_directory_outside_configured_library_roots(self, tmp_path):
        library_root = tmp_path / "library"
        outside_series = tmp_path / "outside" / "series"
        library_root.mkdir()
        outside_series.mkdir(parents=True)

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            outside_series,
        )

        assert result["success"] is False
        assert outside_series.is_dir()
        delete_from_db.assert_not_called()

    def test_rejects_path_prefix_sibling_of_library_root(self, tmp_path):
        """A path that shares a string prefix with the root must not authorize deletion."""
        library_root = tmp_path / "library"
        evil_series = tmp_path / "library-evil" / "series"
        library_root.mkdir()
        evil_series.mkdir(parents=True)

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            evil_series,
        )

        assert result["success"] is False
        assert evil_series.is_dir()
        delete_from_db.assert_not_called()

    @pytest.mark.parametrize(
        "root_value",
        ["None", "none", "  ", 42],
    )
    def test_rejects_when_configured_roots_are_empty_or_invalid(self, tmp_path, root_value):
        series_directory = tmp_path / "series"
        series_directory.mkdir()

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=root_value),
            series_directory,
        )

        assert result["success"] is False
        assert series_directory.is_dir()
        delete_from_db.assert_not_called()

    def test_rejects_configured_library_root_itself(self, tmp_path):
        library_root = tmp_path / "library"
        library_root.mkdir()

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            library_root,
        )

        assert result["success"] is False
        assert library_root.is_dir()
        delete_from_db.assert_not_called()

    def test_rejects_symlink_that_escapes_library_root(self, tmp_path):
        library_root = tmp_path / "library"
        outside_series = tmp_path / "outside" / "series"
        library_root.mkdir()
        outside_series.mkdir(parents=True)
        linked_series = library_root / "linked-series"
        linked_series.symlink_to(outside_series, target_is_directory=True)

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            linked_series,
        )

        assert result["success"] is False
        assert linked_series.is_symlink()
        assert outside_series.is_dir()
        delete_from_db.assert_not_called()

    def test_unlinks_in_library_symlink_without_removing_target(self, tmp_path):
        library_root = tmp_path / "library"
        real_series = library_root / "real-series"
        real_series.mkdir(parents=True)
        (real_series / "issue.cbz").write_text("x")
        linked_series = library_root / "linked-series"
        linked_series.symlink_to(real_series, target_is_directory=True)

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            linked_series,
        )

        assert result["success"] is True
        assert not linked_series.exists()
        assert real_series.is_dir()
        assert (real_series / "issue.cbz").is_file()
        delete_from_db.assert_called_once_with("123")

    def test_unlinks_regular_file_comic_location(self, tmp_path):
        library_root = tmp_path / "library"
        library_root.mkdir()
        series_file = library_root / "series.cbz"
        series_file.write_text("comic-data")

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            series_file,
        )

        assert result["success"] is True
        assert not series_file.exists()
        delete_from_db.assert_called_once_with("123")

    def test_rejects_filesystem_root_as_configured_library_root(self, tmp_path):
        series_directory = tmp_path / "series"
        series_directory.mkdir()

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=os.sep),
            series_directory,
        )

        assert result["success"] is False
        assert series_directory.is_dir()
        delete_from_db.assert_not_called()

    def test_filesystem_failure_does_not_delete_database_rows(self, tmp_path):
        library_root = tmp_path / "library"
        series_directory = library_root / "series"
        series_directory.mkdir(parents=True)

        with (
            patch.object(
                series_service.series_queries,
                "get_comic_for_delete",
                return_value=_comic(series_directory),
            ),
            patch.object(series_service.shutil, "rmtree", side_effect=OSError("permission denied")),
            patch.object(series_service.series_queries, "delete_comic") as delete_from_db,
        ):
            result = series_service.delete_comic(
                _make_ctx(DESTINATION_DIR=str(library_root)),
                "123",
                delete_directory=True,
            )

        assert result["success"] is False
        assert series_directory.is_dir()
        delete_from_db.assert_not_called()

    @pytest.mark.parametrize(
        "root_key",
        [
            "DESTINATION_DIR",
            "MANGA_DESTINATION_DIR",
            "COMIC_DIR",
            "MANGA_DIR",
            "MULTIPLE_DEST_DIRS",
            "NEWCOM_DIR",
        ],
    )
    def test_valid_strict_descendant_is_removed_before_database_rows(self, tmp_path, root_key):
        library_root = tmp_path / "library"
        series_directory = library_root / "series"
        series_directory.mkdir(parents=True)

        def assert_directory_was_removed(_comic_id):
            assert not series_directory.exists()

        result, delete_from_db = _delete(
            _make_ctx(**{root_key: str(library_root)}),
            series_directory,
            delete_side_effect=assert_directory_was_removed,
        )

        assert result["success"] is True
        assert not series_directory.exists()
        delete_from_db.assert_called_once_with("123")

    def test_missing_valid_directory_still_deletes_database_rows(self, tmp_path):
        library_root = tmp_path / "library"
        missing_series = library_root / "missing-series"
        library_root.mkdir()

        result, delete_from_db = _delete(
            _make_ctx(DESTINATION_DIR=str(library_root)),
            missing_series,
        )

        assert result["success"] is True
        delete_from_db.assert_called_once_with("123")

    def test_database_only_deletion_does_not_validate_or_remove_directory(self, tmp_path):
        outside_series = tmp_path / "outside" / "series"
        outside_series.mkdir(parents=True)
        ctx = _make_ctx()

        with (
            patch.object(
                series_service.series_queries,
                "get_comic_for_delete",
                return_value=_comic(outside_series),
            ),
            patch.object(series_service.series_queries, "delete_comic") as delete_from_db,
        ):
            result = series_service.delete_comic(ctx, "123", delete_directory=False)

        assert result["success"] is True
        assert outside_series.is_dir()
        delete_from_db.assert_called_once_with("123")


class TestHaveitForSeriesId:
    """Add Series must key 'already added' on ComicID, not title+year (#867)."""

    def _library_with_absolute_superman(self):
        added = {"comicid": "160860", "status": "Active"}
        return {
            "160860": added,
            "name:absolute superman:2025": added,
        }

    def test_added_comicvine_id_is_in_library(self):
        library = self._library_with_absolute_superman()
        assert series_service.haveit_for_series_id(library, "160860") == library["160860"]

    def test_same_title_different_comicvine_id_is_not_added(self):
        library = self._library_with_absolute_superman()
        for other_id in ("168589", "166388", "168339", "169086"):
            assert series_service.haveit_for_series_id(library, other_id) == "No"

    def test_missing_or_empty_id_is_not_added(self):
        library = self._library_with_absolute_superman()
        assert series_service.haveit_for_series_id(library, None) == "No"
        assert series_service.haveit_for_series_id(library, "") == "No"

    @pytest.mark.parametrize("limit", [None, 5], ids=["all-results", "paginated"])
    def test_comicvine_search_does_not_fallback_to_name_year(self, limit):
        from comicarr.app.search import mb

        library = self._library_with_absolute_superman()
        series_ids = ("160860", "168589", "166388", "168339", "169086")
        volumes = "".join(
            f"""<volume>
                <id>{series_id}</id>
                <name>Absolute Superman</name>
                <start_year>2025</start_year>
                <count_of_issues>2</count_of_issues>
                <site_detail_url>https://comicvine.gamespot.com/absolute-superman/4050-{series_id}/</site_detail_url>
                <publisher><name>DC Comics</name></publisher>
            </volume>"""
            for series_id in series_ids
        )
        response = SimpleNamespace(
            content=(
                f"<response><number_of_total_results>5</number_of_total_results><results>{volumes}</results></response>"
            ).encode()
        )
        config = SimpleNamespace(
            USE_METRON_SEARCH=False,
            COMICVINE_API="test-key",
            CV_VERIFY=True,
            CV_PARALLEL_PAGINATION=False,
            CV_SKIP_IMPRINT_VALIDATION=True,
        )
        with (
            patch.object(runtime.current(), "config", config),
            patch.object(runtime.current(), "cv_url", "https://comicvine.gamespot.com/api/"),
            patch.object(runtime.current(), "cv_session") as session,
            patch.object(runtime.current(), "cv_rate_limiter"),
            patch.object(mb, "listLibrary", return_value=library),
            patch.object(mb, "ignored_publisher_check", return_value=False),
        ):
            session.get.return_value = response
            result = mb.findComic("Absolute Superman", "series", issue=None, limit=limit)

        results = result["results"] if limit is not None else result
        assert len(results) == len(series_ids)
        assert {comic["comicid"]: comic["haveit"] for comic in results} == {
            "160860": library["160860"],
            "168589": "No",
            "166388": "No",
            "168339": "No",
            "169086": "No",
        }
