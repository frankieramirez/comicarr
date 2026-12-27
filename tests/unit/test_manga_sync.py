#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Prefix-safe manga sync selection and empty-ledger healing."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import insert

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.manga.sync import empty_ledger_series, heal_empty_ledgers, list_active_manga_series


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


def test_list_active_manga_keeps_unmarked_legacy_prefix_rows(query_db):
    with query_db.begin() as conn:
        conn.execute(
            insert(comics),
            [
                {
                    "ComicID": "md-onepiece",
                    "ComicName": "One Piece",
                    "Status": "Active",
                    "ContentType": "comic",
                    "ContentKindSetBy": None,
                },
                {
                    "ComicID": "mal-13",
                    "ComicName": "One Piece MAL",
                    "Status": "Active",
                    "ContentType": "comic",
                    "ContentKindSetBy": "operator",
                },
                {
                    "ComicID": "md-wanted",
                    "ComicName": "Wanted",
                    "Status": "Active",
                    "ContentType": "manga",
                    "ContentKindSetBy": None,
                },
                {
                    "ComicID": "4050-1",
                    "ComicName": "A Comic",
                    "Status": "Active",
                    "ContentType": "comic",
                    "ContentKindSetBy": None,
                },
                {
                    "ComicID": "md-paused",
                    "ComicName": "Paused",
                    "Status": "Paused",
                    "ContentType": "manga",
                    "ContentKindSetBy": None,
                },
            ],
        )
    ids = {row["ComicID"] for row in list_active_manga_series()}
    assert ids == {"md-onepiece", "md-wanted"}


def test_empty_ledger_series_are_those_with_zero_issues(query_db):
    with query_db.begin() as conn:
        conn.execute(
            insert(comics),
            [
                {"ComicID": "md-empty", "ComicName": "Empty", "Status": "Active", "ContentType": "manga"},
                {"ComicID": "md-full", "ComicName": "Full", "Status": "Active", "ContentType": "manga"},
                {"ComicID": "md-paused", "ComicName": "Paused", "Status": "Paused", "ContentType": "manga"},
                {"ComicID": "4050-1", "ComicName": "Comic", "Status": "Active", "ContentType": "comic"},
                {"ComicID": None, "ComicName": "Legacy", "Status": "Active", "ContentType": "manga"},
            ],
        )
        conn.execute(
            insert(issues),
            [
                {"IssueID": "md-full-ch1", "ComicID": "md-full", "Issue_Number": "1"},
                {"IssueID": "md-full-ch2", "ComicID": "md-full", "Issue_Number": "2"},
                {"IssueID": "orphan", "ComicID": None, "Issue_Number": "1"},
            ],
        )
    ids = {row["ComicID"] for row in empty_ledger_series()}
    assert ids == {"md-empty", None}


def test_heal_empty_ledgers_reruns_add_for_md_and_mal():
    series = [
        {"ComicID": "md-empty"},
        {"ComicID": "mal-664"},
    ]
    with (
        patch("comicarr.app.manga.sync.empty_ledger_series", return_value=series),
        patch("comicarr.app.manga.add.add_mangadex") as add_md,
        patch("comicarr.app.manga.add.add_myanimelist") as add_mal,
    ):
        assert heal_empty_ledgers() == 2
    add_md.assert_called_once_with("md-empty")
    add_mal.assert_called_once_with("mal-664")
