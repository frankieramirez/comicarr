#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Releases > Mine: publisher, kind, attention, and week selection."""

from types import SimpleNamespace

import pytest
from sqlalchemy import insert

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata, weekly
from comicarr.app.storyarcs import router as arc_router
from comicarr.app.storyarcs import service as arc_service


@pytest.fixture
def upcoming_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()


def _seed(engine):
    with engine.begin() as conn:
        conn.execute(
            insert(comics),
            [
                {
                    "ComicID": "c-dc",
                    "ComicName": "Absolute Batman",
                    "ComicSortName": "Absolute Batman",
                    "ComicPublisher": "DC Comics",
                    "ContentType": "comic",
                },
                {
                    "ComicID": "c-manga",
                    "ComicName": "Dandadan",
                    "ComicSortName": "Dandadan",
                    "ComicPublisher": "Shueisha",
                    "ContentType": "manga",
                },
            ],
        )
        conn.execute(
            insert(issues),
            [
                {"IssueID": "i-dc", "ComicID": "c-dc", "Status": "Wanted"},
                {"IssueID": "i-manga", "ComicID": "c-manga", "Status": "Wanted"},
            ],
        )
        conn.execute(
            insert(weekly),
            [
                {
                    "COMIC": "Absolute Batman",
                    "ISSUE": "23",
                    "ComicID": "c-dc",
                    "IssueID": "i-dc",
                    "STATUS": "Wanted",
                    "PUBLISHER": "DC Comics",
                    "weeknumber": "5",
                    "year": "2026",
                    "SHIPDATE": "2026-02-04",
                },
                {
                    "COMIC": "Dandadan",
                    "ISSUE": "213",
                    "ComicID": "c-manga",
                    "IssueID": "i-manga",
                    "STATUS": "Wanted",
                    "PUBLISHER": None,
                    "weeknumber": "5",
                    "year": "2026",
                    "SHIPDATE": "2026-02-05",
                },
            ],
        )


def _view(*members):
    groups = tuple(
        SimpleNamespace(
            reason_phrase=phrase, base_reason="postprocess_failed", members=(SimpleNamespace(issue_id=issue_id),)
        )
        for issue_id, phrase in members
    )
    return SimpleNamespace(groups=groups)


def test_rows_carry_publisher_kind_and_attention(upcoming_db, monkeypatch):
    _seed(upcoming_db)
    from comicarr.app import attention

    monkeypatch.setattr(attention, "read", lambda: _view(("i-dc", "Import failed")))

    rows = {row["IssueID"]: row for row in arc_service.get_upcoming(week="05", year="2026")}

    assert rows["i-dc"]["Publisher"] == "DC Comics"
    assert rows["i-dc"]["ContentType"] == "comic"
    assert rows["i-dc"]["attention"] == "Import failed"
    assert rows["i-dc"]["attention_reason"] == "postprocess_failed"
    # No pull-list publisher falls back to the series' own publisher.
    assert rows["i-manga"]["Publisher"] == "Shueisha"
    assert rows["i-manga"]["ContentType"] == "manga"
    assert rows["i-manga"]["attention"] is None


def test_attention_failure_leaves_rows_unannotated(upcoming_db, monkeypatch):
    _seed(upcoming_db)
    from comicarr.app import attention

    def boom():
        raise RuntimeError("journal locked")

    monkeypatch.setattr(attention, "read", boom)

    rows = arc_service.get_upcoming(week="05", year="2026")
    assert len(rows) == 2
    assert all(row["attention"] is None for row in rows)


def test_router_pads_the_week_it_asks_for(monkeypatch):
    from comicarr.app.weekly import service as weekly_service

    seen = {}
    monkeypatch.setattr(weekly_service, "week_window", lambda week, year, today=None: {"week": "5", "year": "2026"})
    monkeypatch.setattr(arc_service, "get_upcoming", lambda **kwargs: seen.update(kwargs) or [])

    assert arc_router.get_upcoming(include_downloaded=True, week=5, year=2026) == []
    assert seen == {"include_downloaded": True, "week": "05", "year": "2026"}


def test_router_needs_both_week_and_year():
    response = arc_router.get_upcoming(include_downloaded=False, week=5, year=None)
    assert response.status_code == 400


def test_router_rejects_weeks_outside_the_window(monkeypatch):
    from comicarr.app.weekly import service as weekly_service

    def out_of_range(week, year, today=None):
        raise weekly_service.WeekError("nope")

    monkeypatch.setattr(weekly_service, "week_window", out_of_range)
    response = arc_router.get_upcoming(include_downloaded=False, week=40, year=2030)
    assert response.status_code == 400


def _seed_library_only(engine):
    """No pull list for the week: only the series' own store dates know it."""
    with engine.begin() as conn:
        conn.execute(
            insert(comics),
            [
                {
                    "ComicID": "c-dc",
                    "ComicName": "Absolute Batman",
                    "ComicSortName": "Absolute Batman",
                    "ComicPublisher": "DC Comics",
                    "ContentType": "comic",
                },
                {
                    "ComicID": "c-manga",
                    "ComicName": "Dandadan",
                    "ComicSortName": "Dandadan",
                    "ComicPublisher": "Shueisha",
                    "ContentType": "manga",
                },
            ],
        )
        conn.execute(
            insert(issues),
            [
                {
                    "IssueID": "i-dc",
                    "ComicID": "c-dc",
                    "Issue_Number": "23",
                    "Status": "Wanted",
                    "ReleaseDate": "2026-02-04",
                },
                {
                    "IssueID": "i-manga",
                    "ComicID": "c-manga",
                    "Issue_Number": "213",
                    "Status": "Downloaded",
                    "ReleaseDate": "2026-02-07",
                },
                # Outside the week, skipped, or undated: never shown.
                {
                    "IssueID": "i-next",
                    "ComicID": "c-dc",
                    "Issue_Number": "24",
                    "Status": "Wanted",
                    "ReleaseDate": "2026-02-08",
                },
                {
                    "IssueID": "i-skip",
                    "ComicID": "c-dc",
                    "Issue_Number": "22",
                    "Status": "Skipped",
                    "ReleaseDate": "2026-02-04",
                },
                {
                    "IssueID": "i-undated",
                    "ComicID": "c-dc",
                    "Issue_Number": "21",
                    "Status": "Wanted",
                    "ReleaseDate": None,
                },
            ],
        )


def test_library_store_dates_fill_a_week_without_a_pull_list(upcoming_db, monkeypatch):
    _seed_library_only(upcoming_db)
    from comicarr.app import attention

    monkeypatch.setattr(attention, "read", lambda: _view())

    rows = {row["IssueID"]: row for row in arc_service.get_upcoming(include_downloaded=True, week="05", year="2026")}

    assert set(rows) == {"i-dc", "i-manga"}
    assert rows["i-dc"]["ComicName"] == "Absolute Batman"
    assert rows["i-dc"]["IssueNumber"] == "23"
    assert rows["i-dc"]["IssueDate"] == "2026-02-04"
    assert rows["i-dc"]["Publisher"] == "DC Comics"
    assert rows["i-manga"]["ContentType"] == "manga"
    assert rows["i-manga"]["Status"] == "Downloaded"
    # Without downloaded issues only the wanted one is left.
    wanted = arc_service.get_upcoming(include_downloaded=False, week="05", year="2026")
    assert [row["IssueID"] for row in wanted] == ["i-dc"]


def test_pull_list_rows_are_not_repeated_from_store_dates(upcoming_db, monkeypatch):
    _seed(upcoming_db)
    from comicarr.app import attention

    monkeypatch.setattr(attention, "read", lambda: _view())
    with upcoming_db.begin() as conn:
        conn.execute(
            issues.update().where(issues.c.IssueID == "i-dc").values(Issue_Number="23", ReleaseDate="2026-02-04")
        )
        # Same number under another id (a refreshed series): still one row.
        conn.execute(
            insert(issues),
            [
                {
                    "IssueID": "i-dc-dupe",
                    "ComicID": "c-dc",
                    "Issue_Number": "23",
                    "Status": "Wanted",
                    "ReleaseDate": "2026-02-04",
                }
            ],
        )

    rows = arc_service.get_upcoming(include_downloaded=True, week="05", year="2026")
    assert sorted(row["IssueID"] for row in rows) == ["i-dc", "i-manga"]


@pytest.mark.parametrize("pull_size, visible_download", [(8, False), (4, False), (8, True), (4, True)])
def test_preview_matches_full_week_without_fetching_hidden_downloads(monkeypatch, pull_size, visible_download):
    from unittest.mock import MagicMock

    from comicarr.app.downloads import progress

    rows = [{"IssueID": str(i), "ComicID": "c", "IssueNumber": str(i), "Status": "Wanted"} for i in range(10)]
    rows[0]["Status"] = "Downloaded"
    rows[7]["Status"] = "Snatched"
    rows[9]["Status"] = "Snatched"
    if visible_download:
        rows[5]["Status"] = "Snatched"
    # A short pull must skip duplicates before filling the remaining places.
    extra = MagicMock(return_value=[rows[0], dict(rows[1], IssueID="duplicate"), *rows[pull_size:]])
    monkeypatch.setattr(arc_service.arc_queries, "get_upcoming", lambda *a, **kw: rows[:pull_size])
    monkeypatch.setattr(arc_service.arc_queries, "get_library_releases", extra)
    monkeypatch.setattr(arc_service, "_attention_reasons", lambda: {"1": ("Import failed", "postprocess_failed")})
    monkeypatch.setattr(arc_service, "_finished_at", lambda ids: {"0": "2026-02-04"})
    lookup = MagicMock(side_effect=lambda ids: {i: {"percent": 33} for i in ids})
    monkeypatch.setattr(progress, "progress_by_issue", lookup)

    full = arc_service.get_upcoming(include_downloaded=True, week="05", year="2026")
    assert len(full) == 10
    extra.reset_mock()
    lookup.reset_mock()
    preview = arc_service.get_upcoming(include_downloaded=True, week="05", year="2026", preview_limit=6)

    assert preview == full[:6]
    assert preview[0]["downloaded_at"] == "2026-02-04"
    assert preview[1]["attention"] == "Import failed"
    if visible_download:
        lookup.assert_called_once_with(["5", "7", "9"])
        assert preview[5]["download"]["percent"] == 33
    else:
        lookup.assert_not_called()
        assert extra.call_count == int(pull_size < 6)
