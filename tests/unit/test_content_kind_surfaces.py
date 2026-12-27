#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Operator content kind must agree across sync, dashboard, and post-processing."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import insert, select

from comicarr.app.common import series_kind
from comicarr.app.common.series_kind import manga_sql_clause
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import comics, metadata
from comicarr.app.dashboard import queries as dashboard_queries
from comicarr.app.manga.sync import list_active_manga_series
from comicarr.app.series import service as series_service
from tests.fakes import folder_request


@pytest.fixture
def query_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()


def _ctx():
    return AppContext(
        config=SimpleNamespace(
            COMIC_DIR=None,
            MANGA_DIR=None,
            DESTINATION_DIR=None,
            MANGA_DESTINATION_DIR=None,
            MULTIPLE_DEST_DIRS=None,
            NEWCOM_DIR=None,
        )
    )


def _seed_row(**overrides):
    row = {
        "ComicName": "Example",
        "Status": "Active",
        "Have": 1,
        "Total": 1,
    }
    row.update(overrides)
    return row


def _config():
    mock_config = MagicMock()
    mock_config.FILE_OPTS = "move"
    mock_config.IGNORE_SEARCH_WORDS = []
    mock_config.PRE_SCRIPTS = None
    return mock_config


def _postprocess_uses_manga_branch(row):
    mock_apilock = MagicMock()
    mock_apilock.locked.return_value = False
    with (
        patch.object(runtime.current(), "api_lock", mock_apilock),
        patch.object(runtime.current(), "config", _config()),
        patch("comicarr.app.downloads.postprocess_pipeline.process_manga_download", return_value=None) as process_manga,
        patch("comicarr.app.downloads.postprocess_match.filechecker") as filechecker,
        patch("comicarr.app.downloads.postprocess_pipeline.db") as mock_db,
    ):
        mock_db.select_one.return_value = row
        filechecker.FileChecker.return_value.listFiles.return_value = {"comiccount": 0, "comiclist": []}
        try:
            folder_request.process("Example 001.cbz", "/tmp/downloads", "issue-1", comicid=row["ComicID"], apicall=True)
        except Exception:
            pass
    return process_manga.called


def test_operator_content_kind_agrees_across_surfaces(query_db):
    with query_db.begin() as conn:
        conn.execute(
            insert(comics),
            [
                _seed_row(ComicID="md-a", ComicName="Reclassified", ContentType="manga"),
                _seed_row(ComicID="md-b", ComicName="Kept manga", ContentType="manga"),
                _seed_row(ComicID="4050-1", ComicName="A Comic", ContentType="comic"),
                _seed_row(ComicID="md-c", ComicName="Legacy prefix", ContentType=None),
                _seed_row(ComicID="md-legacy", ComicName="Legacy restamp", ContentType="comic"),
            ],
        )

    result = series_service.update_content_kind(_ctx(), "md-a", "comic")
    assert result["success"] is True
    assert result["content_type"] == "comic"

    rows = {row["ComicID"]: dict(row) for row in db.select_all(select(comics))}
    expected_manga = {
        "md-a": False,
        "md-b": True,
        "4050-1": False,
        "md-c": True,
        "md-legacy": True,
    }

    active_ids = {row["ComicID"] for row in list_active_manga_series()}
    clause_ids = {
        row["ComicID"]
        for row in db.select_all(
            select(comics.c.ComicID).where(
                manga_sql_clause(comics.c.ComicID, comics.c.ContentType, comics.c.ContentKindSetBy)
            )
        )
    }
    stats = dashboard_queries.get_library_stats()

    for comic_id, want_manga in expected_manga.items():
        row = rows[comic_id]
        assert series_kind.is_manga(row) is want_manga
        assert (comic_id in active_ids) is want_manga
        assert (comic_id in clause_ids) is want_manga
        assert _postprocess_uses_manga_branch(row) is want_manga

    assert rows["md-a"]["ContentKindSetBy"] == series_kind.OPERATOR_KIND_SET_BY
    assert rows["md-legacy"].get("ContentKindSetBy") in (None, "")
    assert stats["manga_series"] == 3
    assert stats["comic_series"] == 2
    assert active_ids == {"md-b", "md-c", "md-legacy"}


def test_magazines_are_counted_apart_from_comics_and_are_never_manga(query_db):
    with query_db.begin() as conn:
        conn.execute(
            insert(comics),
            [
                _seed_row(ComicID="4050-1", ComicName="Batman", ContentType="comic", Have=3, Total=4),
                _seed_row(
                    ComicID="4050-3",
                    ComicName="Nintendo Power",
                    ContentType="magazine",
                    Have=5,
                    Total=10,
                ),
                _seed_row(ComicID="md-a", ComicName="Berserk", ContentType="manga"),
            ],
        )
        conn.execute(insert(comics), [_seed_row(ComicID="4050-2", ComicName="Untyped")])

    stats = dashboard_queries.get_library_stats()

    assert stats["comic_series"] == 2
    assert stats["magazine_series"] == 1
    assert stats["magazine_have"] == 5
    assert stats["magazine_total"] == 10
    assert stats["manga_series"] == 1
    assert stats["total_series"] == stats["comic_series"] + stats["magazine_series"] + 1
    magazine = db.select_one(select(comics).where(comics.c.ComicID == "4050-3"))
    assert not series_kind.is_manga(magazine)
    assert not _postprocess_uses_manga_branch(dict(magazine))


def test_dashboard_counts_unclassified_series_only_in_totals(query_db):
    assert set(dashboard_queries.get_library_stats().values()) == {0}
    with query_db.begin() as conn:
        conn.execute(
            insert(comics),
            [
                _seed_row(ComicID="md-1", ContentType=None, ContentKindSetBy="operator", Have=3, Total=7),
                _seed_row(ComicID="4050-2", ContentType=None, ContentKindSetBy=None, Have=None, Total=None),
                _seed_row(ComicID="md-3", ContentType="manga", ContentKindSetBy=None, Status="Paused"),
                _seed_row(ComicID="4050-4", ContentType="comic", ContentKindSetBy=None, Status=None),
            ],
        )

    stats = dashboard_queries.get_library_stats()
    assert stats["total_series"] == 2
    assert stats["total_issues"] == 3
    assert stats["total_expected"] == 7
    assert stats["comic_series"] == 1
    assert stats["comic_have"] == stats["comic_total"] == 0
    assert stats["manga_series"] == stats["magazine_series"] == 0
