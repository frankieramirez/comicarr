#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A manga's placeholder chapters stop at its last chapter (#1607).

The importer sized placeholders by how many chapter numbers MangaDex listed in
any language. A series that splits chapters into parts ("1.1", "1.2", ...)
lists far more numbers than its last chapter, so Comicarr generated chapters
that do not exist: 303 placeholders for a series whose last chapter is 87.
"""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.manga import add as manga_add
from comicarr.app.manga import mangadex

COMIC_ID = "md-series"
ENGLISH_PARTS = ["1", "1.1", "1.2", "2", "2.1"]


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(comics.insert(), {"ComicID": COMIC_ID, "ComicName": "Series", "Type": "Manga"})
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            AUTOWANT_ALL=False,
            MANGADEX_LANGUAGES="en",
            MANGADEX_INCLUDE_UNAVAILABLE=False,
            MANGADEX_ALL_LANGUAGE_DATE_FALLBACK=False,
        ),
        raising=False,
    )
    monkeypatch.setattr(
        "comicarr.app.manga.mangadex.get_all_chapters",
        lambda _id, **_kwargs: [{"chapter": n, "publish_at": "2020-01-01T00:00:00"} for n in ENGLISH_PARTS],
    )
    return engine


def _seed(engine, number, status="Skipped", location=None, **fields):
    with engine.begin() as conn:
        conn.execute(
            issues.insert(),
            {
                "IssueID": "%s-ch%s" % (COMIC_ID, number),
                "ComicID": COMIC_ID,
                "Issue_Number": number,
                "ChapterNumber": number,
                "Status": status,
                "Location": location,
                **fields,
            },
        )


def _populate():
    return manga_add._populate_manga_chapters(
        COMIC_ID, "Series", mangadex_uuid="uuid", mal_num_chapters=None, controlValueDict={"ComicID": COMIC_ID}
    )


def _chapters(engine):
    with engine.connect() as conn:
        rows = conn.execute(select(issues.c.ChapterNumber).where(issues.c.ComicID == COMIC_ID)).scalars()
        return sorted(rows, key=float)


def _total(engine):
    with engine.connect() as conn:
        return conn.execute(select(comics.c.Total).where(comics.c.ComicID == COMIC_ID)).scalar_one()


def test_placeholders_stop_at_the_last_chapter(engine, monkeypatch):
    # Another language has reached chapter 3; English stops at 2.1.
    monkeypatch.setattr("comicarr.app.manga.mangadex.get_highest_chapter_number", lambda _id: 3)

    result = _populate()

    assert _chapters(engine) == ["1", "1.1", "1.2", "2", "2.1", "3"]
    assert result["total"] == 6
    assert _total(engine) == 6


def test_english_chapters_past_the_aggregate_still_count(engine, monkeypatch):
    monkeypatch.setattr("comicarr.app.manga.mangadex.get_highest_chapter_number", lambda _id: 1)

    _populate()

    assert _chapters(engine) == ["1", "1.1", "1.2", "2", "2.1"]


def test_refresh_removes_placeholders_past_the_last_chapter(engine, monkeypatch):
    # Left by the old count-based sizing: untouched placeholders past chapter 3,
    # one marked Wanted, plus one the user already has a file for.
    for number in ("4", "5", "6"):
        _seed(engine, number)
    _seed(engine, "7", status="Wanted")
    _seed(engine, "8", status="Downloaded", location="Series 008.cbz")
    _seed(engine, "9", status="Snatched")
    monkeypatch.setattr("comicarr.app.manga.mangadex.get_highest_chapter_number", lambda _id: 3)

    result = _populate()

    assert _chapters(engine) == ["1", "1.1", "1.2", "2", "2.1", "3", "8", "9"]
    assert result["total"] == 8


def test_refresh_corrects_configured_language_date_with_both_options_off(engine, monkeypatch):
    _seed(engine, "2", ReleaseDate="2037-12-31", IssueDate="2037-12-31")
    monkeypatch.setattr(mangadex, "get_highest_chapter_number", lambda _id: 2)

    _populate()

    with engine.connect() as conn:
        dates = conn.execute(
            select(issues.c.ReleaseDate, issues.c.IssueDate).where(issues.c.IssueID == f"{COMIC_ID}-ch2")
        ).one()
    assert dates == ("2020-01-01", "2020-01-01")


@pytest.mark.parametrize(("unavailable", "all_languages"), [(False, False), (True, False), (False, True)])
def test_refresh_uses_main_cleanup_for_dated_chapters(engine, monkeypatch, unavailable, all_languages):
    runtime.current().config.MANGADEX_INCLUDE_UNAVAILABLE = unavailable
    runtime.current().config.MANGADEX_ALL_LANGUAGE_DATE_FALLBACK = all_languages
    _seed(engine, "7", status="Wanted", ReleaseDate="2020-02-01")
    _seed(engine, "8", status="Wanted", IssueDate="2020-02-02", AcquisitionIntent="wanted")
    _seed(engine, "9", status="Wanted", ReleaseDate="2020-02-03", AcquisitionIntent="wanted")
    monkeypatch.setattr(mangadex, "get_highest_chapter_number", lambda _id: 3)
    monkeypatch.setattr(mangadex, "get_fallback_chapter_dates", lambda _id, _numbers: {})

    _populate()

    assert _chapters(engine) == ["1", "1.1", "1.2", "2", "2.1", "3", "9"]


@pytest.mark.parametrize("unavailable", [False, True])
def test_refresh_retains_a_fallback_dated_chapter_until_it_gets_an_authoritative_date(engine, monkeypatch, unavailable):
    config = runtime.current().config
    config.MANGADEX_INCLUDE_UNAVAILABLE = unavailable
    config.MANGADEX_ALL_LANGUAGE_DATE_FALLBACK = not unavailable
    listed = [{"chapter": n, "publish_at": "2020-01-01T00:00:00"} for n in ("1", "2")]
    if unavailable:
        listed.append({"chapter": "3", "publish_at": "2020-02-03T00:00:00", "unavailable": True})
    monkeypatch.setattr(mangadex, "get_all_chapters", lambda _id, **_kwargs: listed)
    monkeypatch.setattr(mangadex, "get_highest_chapter_number", lambda _id: 3)
    monkeypatch.setattr(mangadex, "get_fallback_chapter_dates", lambda _id, _numbers: {"3": "2020-02-03"})

    _populate()

    config.MANGADEX_INCLUDE_UNAVAILABLE = False
    config.MANGADEX_ALL_LANGUAGE_DATE_FALLBACK = False
    del listed[2:]
    monkeypatch.setattr(mangadex, "get_highest_chapter_number", lambda _id: 2)
    _populate()
    assert _chapters(engine) == ["1", "2", "3"]

    listed.append({"chapter": "3", "publish_at": "2020-02-03T00:00:00"})
    _populate()
    with engine.connect() as conn:
        publication = conn.execute(
            select(issues.c.ReleaseDate).where(issues.c.IssueID == f"{COMIC_ID}-ch3")
        ).scalar_one()
    assert publication == "2020-02-03"

    listed.pop()
    _populate()
    assert _chapters(engine) == ["1", "2"]


def test_failed_aggregate_removes_nothing(engine, monkeypatch):
    _seed(engine, "6")
    monkeypatch.setattr("comicarr.app.manga.mangadex.get_highest_chapter_number", lambda _id: 0)

    _populate()

    assert _chapters(engine) == ["1", "1.1", "1.2", "2", "2.1", "6"]


def test_mal_count_still_sizes_a_series_without_mangadex(engine):
    result = manga_add._populate_manga_chapters(
        COMIC_ID, "Series", mangadex_uuid=None, mal_num_chapters=4, controlValueDict={"ComicID": COMIC_ID}
    )

    assert _chapters(engine) == ["1", "2", "3", "4"]
    assert result["total"] == 4
