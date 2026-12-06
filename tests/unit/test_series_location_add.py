#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import queue
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from sqlalchemy import create_engine, select

import comicarr
from comicarr.app.core import runtime
from comicarr.app.core.tables import comics, metadata
from comicarr.app.manga import add as manga_add
from comicarr.app.metadata import service as metadata_service
from comicarr.app.search import service as search_service
from comicarr.app.series import add_workers
from comicarr.app.series import service as series_service


def _config(tmp_path):
    return SimpleNamespace(
        DESTINATION_DIR=str(tmp_path / "Comics"),
        MANGA_DESTINATION_DIR=str(tmp_path / "Manga"),
        COMIC_DIR=None,
        MANGA_DIR=None,
        MULTIPLE_DEST_DIRS=None,
        NEWCOM_DIR=None,
        ADDITIONAL_LIBRARY_ROOTS=str(tmp_path / "Magazines"),
        MANGADEX_ENABLED=True,
        CREATE_FOLDERS=False,
        FOLDER_FORMAT="$Series ($Year)",
    )


@pytest.fixture
def empty_library(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    monkeypatch.setattr(comicarr.app.core.db, "get_engine", lambda: engine)
    config = _config(tmp_path)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    return SimpleNamespace(engine=engine, ctx=SimpleNamespace(config=config), tmp_path=tmp_path)


def test_the_mass_add_queue_carries_a_chosen_folder_to_the_importer():
    series_queue = queue.Queue()
    series_queue.put({"comicid": "18692", "comicname": None, "location": "/srv/Magazines/Wizard"})
    series_queue.put("exit")

    with patch("comicarr.app.series.comic_add.add_comic") as add, patch("comicarr.app.series.add_workers.time.sleep"):
        add_workers.run_mass_add_queue(series_queue, queue.Queue())

    add.assert_called_once_with("18692", location="/srv/Magazines/Wizard")


@pytest.mark.parametrize(
    "add",
    [
        lambda ctx, folder: series_service.add_comic(ctx, "4050-18692", folder=folder),
        lambda ctx, folder: search_service.add_comic(ctx, "18692", folder=folder),
        lambda ctx, folder: search_service.add_manga(ctx, "abc-uuid", folder=folder),
    ],
    ids=["series", "search", "search-manga"],
)
def test_every_add_command_validates_the_folder_before_queueing(empty_library, add):
    chosen = str(empty_library.tmp_path / "Magazines" / "Wizard")

    with (
        patch("comicarr.app.series.add_workers.queue_series_adds") as thread,
        patch(
            "comicarr.app.manga.mangadex.requests.get",
            side_effect=requests.exceptions.ConnectionError("no network in unit tests"),
        ),
    ):
        accepted = add(empty_library.ctx, chosen)
        refused = add(empty_library.ctx, str(empty_library.tmp_path / "Elsewhere" / "Wizard"))

    assert accepted["success"] is True
    assert thread.call_args_list[0].args[0][0]["location"] == chosen
    assert refused["success"] is False
    assert refused["status"] == 400
    assert "library root" in refused["error"]
    assert thread.call_count == 1


def test_an_omitted_folder_keeps_todays_add(empty_library):
    with patch("comicarr.app.series.add_workers.queue_series_adds") as thread:
        series_service.add_comic(empty_library.ctx, "18692")

    assert thread.call_args.args[0] == [{"comicid": "18692", "comicname": None, "seriesyear": None}]


def test_a_folder_for_a_series_already_in_the_library_points_at_the_series_page(empty_library):
    with empty_library.engine.begin() as conn:
        conn.execute(comics.insert(), {"ComicID": "18692", "ComicName": "Wizard"})

    with patch("comicarr.app.series.add_workers.queue_series_adds") as thread:
        result = series_service.add_comic(
            empty_library.ctx, "18692", folder=str(empty_library.tmp_path / "Magazines" / "Wizard")
        )

    assert result["success"] is False
    assert result["status"] == 409
    thread.assert_not_called()


def test_a_failed_queue_keeps_the_reason_out_of_the_response(empty_library):
    with patch(
        "comicarr.app.series.add_workers.queue_series_adds", side_effect=RuntimeError("secret /srv/path failure")
    ):
        result = series_service.add_comic(empty_library.ctx, "18692")

    assert result["success"] is False
    assert result["error"] == "Could not queue this series. The log has the reason."
    assert "secret /srv/path failure" not in result["error"]


def _mal_details():
    return {
        "name": "One Piece",
        "alt_titles": [],
        "description": "Pirates",
        "year": "1997",
        "status": "ongoing",
        "last_chapter": None,
        "author": "Oda",
        "cover_url": None,
        "url": "https://myanimelist.net/manga/13",
    }


def test_a_manga_added_to_a_chosen_folder_keeps_it_through_refresh(empty_library, monkeypatch):
    chosen = str(empty_library.tmp_path / "Magazines" / "One Piece")
    monkeypatch.setattr(runtime.current(), "comic_sort", None, raising=False)
    monkeypatch.setattr("comicarr.app.manga.myanimelist.get_manga_details", lambda _id: _mal_details())
    monkeypatch.setattr("comicarr.app.manga.mangadex.find_by_mal_id", lambda *a, **k: None)
    monkeypatch.setattr("comicarr.app.config.ini.get_manga_destination", lambda: str(empty_library.tmp_path / "Manga"))
    monkeypatch.setattr(metadata_service, "getImage", lambda *a, **k: {"status": "failed"})
    monkeypatch.setattr(manga_add, "_populate_manga_chapters", lambda *a, **k: None)
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)

    manga_add.add_myanimelist("mal-13", location=chosen)
    manga_add.add_myanimelist("mal-13")

    with empty_library.engine.connect() as conn:
        row = conn.execute(select(comics).where(comics.c.ComicID == "mal-13")).mappings().one()
    assert row["ComicLocation"] == chosen
    assert row["dirlocked"] == 1
