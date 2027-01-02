#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A refresh keeps what MangaDex said before about a chapter that it lists no more.

MangaDex takes chapters down, and one of its requests can go unanswered. A
refresh then wrote rows without a name, date or volume over the stored ones.
"""

import re
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select, update

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, manga_volumes, metadata
from comicarr.app.manga import mangadex, myanimelist
from comicarr.app.metadata import service as metadata_service
from comicarr.app.search import rss_feeds
from comicarr.app.series import add as series_add
from comicarr.app.series import rescan, watchlist_refresh
from comicarr.app.series import service as series_service

UUID = "aaaaaaaa-0000-4000-8000-000000000000"
SERIES = "md-" + UUID
MAL_SERIES = "mal-13"
NAMES = ("IssueName", "ReleaseDate", "IssueDate", "VolumeNumber")


def _chapter(number, **changes):
    attributes = {
        "chapter": str(number),
        "volume": str((int(float(number)) - 1) // 10 + 1),
        "title": "Title %s" % number,
        "translatedLanguage": "en",
        "publishAt": "2021-01-%02dT00:00:00+00:00" % (int(float(number)) % 28 + 1),
    }
    return {"id": "c%s" % number, "attributes": {**attributes, **changes}, "relationships": []}


class _MangaDex:
    """What MangaDex has of one title. A request whose name is in ``silent`` gets no answer."""

    def __init__(self, chapters=30, last_chapter=None):
        self.chapters = [_chapter(number) for number in range(1, chapters + 1)]
        self.last_chapter = last_chapter
        self.silent = set()

    def keep(self, wanted):
        self.chapters = [chapter for chapter in self.chapters if wanted(float(chapter["attributes"]["chapter"]))]

    def answer(self, endpoint, params=None, method="GET"):
        if endpoint == "/chapter":
            offset = params["offset"]
            if "page %d" % (offset // 100 + 1) in self.silent:
                return None
            wanted = params["translatedLanguage[]"]
            found = [c for c in self.chapters if c["attributes"]["translatedLanguage"] in wanted]
            return {"result": "ok", "total": len(found), "data": found[offset : offset + 100]}
        if endpoint.endswith("/aggregate"):
            if "aggregate" in self.silent:
                return None
            numbers = [c["attributes"]["chapter"] for c in self.chapters]
            return {"result": "ok", "volumes": {"none": {"chapters": {n: {"chapter": n} for n in numbers}}}}
        attributes = {"title": {"en": "Example"}, "links": {"mal": "13"}, "lastChapter": self.last_chapter}
        title = {"id": UUID, "attributes": attributes, "relationships": []}
        if endpoint == "/manga":
            return None if "search" in self.silent else {"result": "ok", "data": [title]}
        assert re.fullmatch("/manga/" + UUID, endpoint)
        return None if "details" in self.silent else {"result": "ok", "data": title}


class _Library:
    def __init__(self, engine, mangadex_, events):
        self.engine, self.mangadex, self.events = engine, mangadex_, events

    def add(self, comic_id=SERIES):
        self.comic_id = comic_id
        return series_add.add_manga(comic_id)

    def refresh(self):
        """Press Refresh, an hour or more later. Returns how the refresh says that it went."""
        mangadex.clear_cache()
        return self.refresh_again()

    def refresh_again(self):
        self.events.clear()
        try:
            watchlist_refresh.refresh_series_list([self.comic_id], calledfrom="refresh")
        except watchlist_refresh.RefreshFailed as e:
            return "failed", e.detail
        assert self.events[-1] == ("refresh", "succeeded")
        return "succeeded", None

    def rows(self):
        """Every chapter by its number, without the time it was added."""
        with self.engine.connect() as conn:
            found = conn.execute(select(issues).order_by(issues.c.Int_IssueNumber)).mappings().all()
        return {row["ChapterNumber"]: {k: v for k, v in row.items() if k != "DateAdded"} for row in found}

    def series(self):
        with self.engine.connect() as conn:
            return dict(conn.execute(select(comics)).mappings().one())

    def mark(self, number, status, intent=None):
        with self.engine.begin() as conn:
            change = update(issues).where(issues.c.ChapterNumber == str(number))
            conn.execute(change.values(Status=status, AcquisitionIntent=intent))


@pytest.fixture
def library(monkeypatch):
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    config = SimpleNamespace(
        AUTOWANT_ALL=False,
        MANGADEX_LANGUAGES="en",
        MANGADEX_CONTENT_RATING="safe",
        CREATE_FOLDERS=False,
        FOLDER_FORMAT="$Series ($Year)",
        CV_ONLY=True,
        CV_ONETIMER=1,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(runtime.current(), "comic_sort", None, raising=False)
    monkeypatch.setattr(runtime.current(), "import_lock", False, raising=False)
    monkeypatch.setattr("comicarr.app.config.ini.get_manga_destination", lambda: None)
    monkeypatch.setattr(metadata_service, "getImage", lambda *a, **k: {"status": "failed"})
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    monkeypatch.setattr(rescan, "rescan_series", MagicMock())
    events = []
    monkeypatch.setattr(
        "comicarr.app.activity.producers.emit_series_activity", lambda *a, **k: events.append((a[0], a[1]))
    )
    mal = {"name": "Example", "status": "finished", "last_chapter": "30", "url": "u", "cover_url": None}
    monkeypatch.setattr(myanimelist, "get_manga_details", lambda _id: mal)
    fake = _MangaDex()
    monkeypatch.setattr(mangadex, "_make_request", fake.answer)
    mangadex.clear_cache()
    yield _Library(engine, fake, events)
    mangadex.clear_cache()


@pytest.mark.parametrize("comic_id", [SERIES, MAL_SERIES])
@pytest.mark.parametrize("last_chapter", [None, "30"])
@pytest.mark.parametrize("left", [0, 1, 3, 14])
def test_chapters_that_were_taken_down_stay_as_they_were(library, comic_id, last_chapter, left):
    library.mangadex.last_chapter = last_chapter
    library.add(comic_id)
    with library.engine.begin() as conn:
        volume = {
            "VolumeID": "v1",
            "ComicID": comic_id,
            "VolumeNumber": "1",
            "Status": "Downloaded",
            "updated_at": "2026",
        }
        conn.execute(manga_volumes.insert(), volume)
    library.mark(15, "Wanted", "wanted")
    library.mark(16, "Skipped", "skipped")
    library.mark(17, "Wanted")
    assert library.refresh()[0] == "succeeded"
    before, have = library.rows(), library.series()["Have"]
    assert have == 10

    library.mangadex.keep(lambda number: number <= left)

    assert library.refresh() == ("succeeded", None)
    assert library.rows() == before
    assert library.series()["Have"] == have


def test_what_mangadex_changes_still_arrives(library):
    library.mangadex.last_chapter = "30"
    library.add()
    everything = library.mangadex.chapters
    library.mangadex.chapters = []
    library.refresh()
    library.mangadex.chapters = [
        _chapter(number, title="New %d" % number, volume="7", publishAt="2024-05-06T00:00:00+00:00")
        for number in range(1, len(everything) + 2)
    ]

    library.refresh()

    rows = library.rows()
    assert len(rows) == 31
    for number, row in rows.items():
        assert [row[name] for name in NAMES] == ["New " + number, "2024-05-06", "2024-05-06", "7"]


@pytest.mark.parametrize("comic_id", [SERIES, MAL_SERIES])
@pytest.mark.parametrize("left", [15, 29])
def test_the_last_chapters_go_while_most_others_are_listed(library, comic_id, left):
    """They were numbered wrong, more likely than taken down."""
    library.add(comic_id)
    library.mangadex.keep(lambda number: number <= left)

    library.refresh()

    assert list(library.rows()) == [str(number) for number in range(1, left + 1)]


@pytest.mark.parametrize("comic_id", [SERIES, MAL_SERIES])
def test_the_last_chapter_of_a_finished_series_stays_as_it_was(library, comic_id):
    library.mangadex.last_chapter = "30"
    library.add(comic_id)
    before = library.rows()
    library.mangadex.keep(lambda number: number <= 29)

    library.refresh()

    assert library.rows() == before


def _own_volume_1(library):
    with library.engine.begin() as conn:
        volume = {"VolumeID": "v1", "ComicID": SERIES, "VolumeNumber": "1", "Status": "Downloaded"}
        conn.execute(manga_volumes.insert(), {**volume, "updated_at": "2026"})


def test_other_uploads_without_names_and_volumes_bring_their_dates_alone(library):
    library.add()
    library.mangadex.chapters = [
        _chapter(number, title="", volume=None, publishAt="2024-05-06T00:00:00+00:00") for number in range(1, 31)
    ]

    library.refresh()

    rows = library.rows()
    assert [rows["5"][name] for name in NAMES] == ["Title 5", "2024-05-06", "2024-05-06", "1"]
    assert [rows["30"][name] for name in NAMES] == ["Title 30", "2024-05-06", "2024-05-06", "3"]


@pytest.mark.parametrize("last_chapter", [None, "30"])
@pytest.mark.parametrize(
    "volume_ends, owned", [((10, 20, 30), 10), ((10, 20), 10), ((10,), 10), ((), 0)], ids=["all", "two", "one", "none"]
)
@pytest.mark.parametrize("mistaken", [(25,), (25, 26), (11,)])
def test_a_wrong_volume_goes_when_mangadex_takes_it_back(library, last_chapter, volume_ends, owned, mistaken):
    """One wrong volume number makes every chapter before it count as owned, and no search asks for those."""

    def chapters(wrong):
        volume = {n: next((str(v) for v, end in enumerate(volume_ends, 1) if n <= end), None) for n in range(1, 31)}
        volume.update(dict.fromkeys(mistaken, wrong))
        return [_chapter(number, volume=volume[number]) for number in volume]

    library.mangadex.last_chapter = last_chapter
    library.mangadex.chapters = chapters("1")
    library.add()
    _own_volume_1(library)
    library.refresh()
    assert library.series()["Have"] == max(mistaken)

    library.mangadex.chapters = chapters(None)
    library.refresh()

    assert library.series()["Have"] == owned
    assert all(library.rows()[str(number)]["VolumeNumber"] is None for number in mistaken)


@pytest.mark.parametrize("last_chapter", [None, "30"])
@pytest.mark.parametrize("want_all", [False, True])
def test_chapters_that_became_parts_of_one_go_under_their_old_numbers(library, last_chapter, want_all):
    """31 and 32 were really 30.1 and 30.2. The old numbers would be searched at every turn."""
    runtime.current().config.AUTOWANT_ALL = want_all
    library.mangadex.last_chapter = last_chapter
    library.mangadex.chapters += [_chapter(31), _chapter(32)]
    library.add()
    library.mangadex.chapters[30:] = [_chapter("30.1"), _chapter("30.2")]

    library.refresh()

    assert sorted(library.rows(), key=float) == [str(n) for n in range(1, 31)] + ["30.1", "30.2"]


def test_a_second_season_goes_from_its_old_numbers(library):
    """Chapters 31 to 60 were listed as 101 to 130, with 31 to 100 made up."""
    runtime.current().config.AUTOWANT_ALL = True
    library.mangadex.chapters += [_chapter(number) for number in range(101, 131)]
    library.add()
    assert len(library.rows()) == 130
    library.mangadex.chapters[30:] = [_chapter(number) for number in range(31, 61)]

    library.refresh()

    assert list(library.rows()) == [str(number) for number in range(1, 61)]


@pytest.mark.parametrize("comic_id", [SERIES, MAL_SERIES])
@pytest.mark.parametrize("last_chapter", [None, "250"])
@pytest.mark.parametrize("silent", ["page 1", "page 2"])
def test_a_page_without_an_answer_costs_nothing_and_is_told(library, comic_id, last_chapter, silent):
    library.mangadex.__init__(250, last_chapter)
    library.add(comic_id)
    library.mark(249, "Wanted", "wanted")
    before = library.rows()
    library.mangadex.silent = {silent}

    assert library.refresh() == ("failed", "MangaDex did not send the whole chapter list")

    assert library.rows() == before
    rescan.rescan_series.assert_called_with(comic_id)  # The folder is read all the same.
    library.mangadex.silent = set()
    library.mangadex.chapters[248] = _chapter(249, title="New")
    assert library.refresh_again() == ("succeeded", None)  # At once: the short list was not cached.
    assert library.rows()["249"]["IssueName"] == "New"


@pytest.mark.parametrize("last_chapter", [None, "250"])
def test_a_series_added_while_a_page_goes_unanswered_is_filled_by_the_next_refresh(library, last_chapter):
    library.mangadex.__init__(250, last_chapter)
    library.mangadex.silent = {"page 2"}

    assert library.add()["status"] == "complete"

    dated = [number for number, row in library.rows().items() if row["ReleaseDate"]]
    assert (len(library.rows()), len(dated)) == (250, 100)
    library.mangadex.silent = set()
    assert library.refresh_again() == ("succeeded", None)
    assert all(row["ReleaseDate"] and row["IssueName"].startswith("Title") for row in library.rows().values())


def test_other_languages_add_their_chapters_and_take_none(library):
    library.add()
    library.mangadex.chapters += [_chapter(n, title="Titulo %d" % n, translatedLanguage="es") for n in (1, 2)]
    runtime.current().config.MANGADEX_LANGUAGES = "es"

    assert library.refresh() == ("succeeded", None)

    rows = library.rows()
    assert [rows[n]["IssueName"] for n in ("1", "2", "3", "30")] == ["Titulo 1", "Titulo 2", "Title 3", "Title 30"]
    assert all(row["ReleaseDate"] for row in rows.values())


@pytest.mark.parametrize("left", [0, 29])
def test_a_mistyped_chapter_number_goes_with_its_placeholders(library, left):
    """Chapter 30 was listed as 300 for a while, so chapters 30 to 299 were made up."""
    library.mangadex.chapters[29] = _chapter(300)
    library.add()
    assert len(library.rows()) == 300
    library.mangadex.chapters[29] = _chapter(30)
    library.mangadex.keep(lambda number: number <= left or number == 30)

    library.refresh()

    assert list(library.rows()) == [str(number) for number in range(1, 31)]


def test_a_list_that_was_cut_short_takes_no_chapter(library):
    library.mangadex.__init__(250)
    library.add()
    library.mangadex.keep(lambda number: number <= 240)
    library.mangadex.silent = {"page 3"}
    assert library.refresh()[0] == "failed"
    assert len(library.rows()) == 250

    library.mangadex.silent = set()
    assert library.refresh_again()[0] == "succeeded"
    assert len(library.rows()) == 240


def test_placeholders_with_the_date_of_the_daily_check_still_go(library):
    """That check writes zeros for a chapter without a date."""
    library.add()
    with library.engine.begin() as conn:
        for number in ("31", "32"):
            row = {"IssueID": "%s-ch%s" % (SERIES, number), "ComicID": SERIES, "ChapterNumber": number}
            conn.execute(issues.insert(), {**row, "Status": "Wanted", "ReleaseDate": "0000-00-00"})
    library.mangadex.keep(lambda number: number <= 3)

    library.refresh()

    assert len(library.rows()) == 30


def test_a_lone_chapter_that_a_person_marked_stays(library):
    library.mangadex.chapters[29] = _chapter(40)
    library.add()
    library.mark(40, "Wanted", "wanted")
    library.mark(35, "Wanted", "wanted")  # A placeholder: MangaDex never listed it.
    library.mangadex.keep(lambda number: number <= 29)

    library.refresh()

    assert list(library.rows()) == [str(number) for number in range(1, 30)] + ["40"]


@pytest.mark.parametrize("silent", [{"search"}, {"details"}, {"search", "page 1", "details"}])
def test_a_myanimelist_series_keeps_its_mangadex_id(library, silent):
    """Without the id the daily check for new chapters passes the series over."""
    library.add(MAL_SERIES)
    before = library.rows()
    library.mangadex.silent = silent

    assert library.refresh()[0] == ("succeeded" if silent == {"search"} else "failed")

    assert library.series()["MangaDexID"] == UUID
    assert library.rows() == before


def test_the_daily_check_adds_nothing_from_a_list_that_was_cut_short(library):
    """It would add the chapters of the missing page as Wanted, without a name or a date."""
    library.add()
    library.mangadex.__init__(250, "250")
    library.mangadex.silent = {"page 2"}
    mangadex.clear_cache()

    rss_feeds.mangadexNewChapterCheck()
    assert len(library.rows()) == 30

    library.mangadex.silent = set()
    rss_feeds.mangadexNewChapterCheck()
    rows = library.rows()
    assert len(rows) == 250
    assert rows["249"]["IssueName"] == "Title 249"


def _days_ago(days):
    return (date.today() - timedelta(days=days)).isoformat()


def _release(library, number, days=0, **changes):
    """MangaDex lists the chapter in English, as it came out ``days`` ago."""
    library.mangadex.keep(lambda other: other != float(number))
    library.mangadex.chapters.append(_chapter(number, publishAt=_days_ago(days) + "T10:00:00+00:00", **changes))


def _follow(library, comic_id=SERIES, days=20, ahead=33):
    """A series added ``days`` ago: 30 chapters in English, and more up to ``ahead`` in another language."""
    for number in range(31, ahead + 1):
        library.mangadex.chapters.append(_chapter(number, translatedLanguage="fr"))
    library.add(comic_id)
    with library.engine.begin() as conn:
        conn.execute(update(comics).values(DateAdded=_days_ago(days)))
    assert {row["Status"] for row in library.rows().values()} == {"Skipped"}


def _daily_check(library):
    mangadex.clear_cache()
    rss_feeds.mangadexNewChapterCheck()


def _wanted(library):
    """The wanted chapters, each with the day it came out."""
    return {number: row["ReleaseDate"] for number, row in library.rows().items() if row["Status"] == "Wanted"}


LOOKS = pytest.mark.parametrize("look", [_daily_check, _Library.refresh], ids=["daily check", "refresh"])


@LOOKS
@pytest.mark.parametrize("comic_id", [SERIES, MAL_SERIES])
def test_the_next_chapter_is_wanted_when_another_language_had_it_first(library, comic_id, look):
    """Its placeholder made the daily check pass it over, so it stayed Skipped for good."""
    _follow(library, comic_id)
    _release(library, 31)
    _release(library, 32, title=None)

    look(library)

    assert _wanted(library) == {"31": _days_ago(0), "32": _days_ago(0)}
    assert library.rows()["31"]["IssueName"] == "Title 31"
    assert library.rows()["33"]["ReleaseDate"] is None
    before = library.rows()
    _daily_check(library)
    library.refresh()
    assert library.rows() == before


def test_a_refresh_before_the_daily_check_wants_the_new_chapter(library):
    """It stored the chapter as Skipped, and the daily check then knew it already."""
    _follow(library, ahead=30)
    _release(library, 31, days=1)
    _release(library, "31.5")

    library.refresh()
    _daily_check(library)

    assert _wanted(library) == {"31": _days_ago(1), "31.5": _days_ago(0)}


@LOOKS
def test_a_placeholder_that_somebody_wanted_gets_its_date(library, look):
    """Without a date no search ever asked for it."""
    _follow(library)
    library.mark(31, "Wanted", "wanted")
    library.mark(32, "Wanted", "wanted")
    _release(library, 31, days=400)

    look(library)

    assert _wanted(library) == {"31": _days_ago(400), "32": None}


@LOOKS
@pytest.mark.parametrize("status,intent", [("Skipped", "skipped"), ("Ignored", None), ("Archived", None)])
def test_a_chapter_that_somebody_put_aside_stays_so(library, look, status, intent):
    _follow(library)
    library.mark(31, status, intent)
    _release(library, 31)

    look(library)

    assert library.rows()["31"]["Status"] == status
    assert _wanted(library) == {}


@LOOKS
@pytest.mark.parametrize("days_followed,days_old", [(20, 21), (400, 61)])
def test_an_older_chapter_is_not_wanted(library, look, days_followed, days_old):
    _follow(library, days=days_followed)
    _release(library, 31, days=days_old)

    look(library)

    assert _wanted(library) == {}


@LOOKS
def test_a_gap_that_is_filled_is_not_wanted(library, look):
    """The reader may own it in a volume, and somebody can upload a hundred of them in a day."""
    library.mangadex.keep(lambda number: number not in (11, 12, 13))
    _follow(library)
    _release(library, 12)

    look(library)

    assert _wanted(library) == {}


@LOOKS
def test_a_chapter_with_a_file_is_not_wanted(library, look):
    _follow(library)
    with library.engine.begin() as conn:
        conn.execute(update(issues).where(issues.c.ChapterNumber == "32").values(Location="32.cbz"))
    _release(library, 31)
    _release(library, 32)
    _release(library, 33)

    look(library)

    assert _wanted(library) == {"33": _days_ago(0)}


@LOOKS
def test_a_series_without_any_chapter_in_the_language_is_left_alone(library, look):
    library.mangadex.chapters = []
    _follow(library)
    for number in range(1, 20):
        _release(library, number)

    look(library)

    assert _wanted(library) == {}


@LOOKS
def test_a_paused_series_wants_nothing(library, look):
    _follow(library)
    with library.engine.begin() as conn:
        conn.execute(update(comics).values(Status="Paused"))
    _release(library, 31)
    _release(library, 34)

    look(library)

    assert _wanted(library) == {}


@LOOKS
def test_a_chapter_that_somebody_skips_meanwhile_stays_skipped(library, look, monkeypatch):
    _follow(library)
    _release(library, 31)
    whole_list = mangadex.get_all_chapters

    def slow(*args, **kwargs):
        library.mark(31, "Skipped", "skipped")
        return whole_list(*args, **kwargs)

    monkeypatch.setattr(mangadex, "get_all_chapters", slow)

    look(library)

    assert library.rows()["31"]["Status"] == "Skipped"
    assert _wanted(library) == {}


def test_a_refresh_that_is_cut_short_loses_no_chapter(library, monkeypatch):
    _follow(library)
    _release(library, 31)
    whole_batch = db.UpsertBatch
    monkeypatch.setattr(db, "UpsertBatch", MagicMock(side_effect=OSError("stopped")))
    with pytest.raises(OSError):
        library.refresh()
    monkeypatch.setattr(db, "UpsertBatch", whole_batch)

    _daily_check(library)

    assert _wanted(library) == {"31": _days_ago(0)}


def test_adding_a_series_wants_nothing(library):
    _release(library, 31)
    library.add()

    assert _wanted(library) == {}
