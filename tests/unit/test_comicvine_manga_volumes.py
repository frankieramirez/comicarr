#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A ComicVine manga series lists its English volumes as issues.

The volume is in Issue_Number and VolumeNumber/ChapterNumber are empty, so
these rows have to be searched, matched, imported and rescanned as volumes.
"""

import errno
import os
import re
import threading
import time
import types
import zipfile
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import insert, select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.common import placement
from comicarr.app.common.placement import place
from comicarr.app.core import runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, comics, issues, manga_volumes, metadata, rssdb, snatched
from comicarr.app.downloads import postprocess_pipeline
from comicarr.app.downloads.postprocess_pipeline import (
    PostProcessItemDeps,
    PostProcessRequest,
    _manga_library_name,
    _same_book,
    _says_only,
    process_download,
)
from comicarr.app.manga.acquisition import comicvine_volume_number
from comicarr.app.manga.manga_parser import parse_manga_filename
from comicarr.app.manga.rescan import rescan_manga_series
from comicarr.app.manga.volumes import record_volume
from comicarr.app.metadata import tagging
from comicarr.app.search import engine as search
from comicarr.app.search import interactive, rss_feeds
from comicarr.app.search.evaluation import _VOLUME_THEN_YEAR, EvaluationSession
from tests.fakes.pipeline import comic_archive

VOLUME_FIVE = "Example v05 (2004) (Digital) (Group)"
# Posted before the street date ComicVine records for the volume.
POSTED = "Tue, 01 Jan 2002 00:00:00 +0000"
# The ways release names write volume 5.
RELEASES = [
    "VIZ.Media.-.Example.Vol.05.2026.HYBRID.MANGA.eBook-GRP",
    "VIZ.Media.Example.Vol.05.2026.HYBRiD.MANGA.eBook-GRP",
    "VIZ.Media.Example.Vol.05.2025.HYBRiD.MANGA",
    "Example v05 [2025] [Digital] [Group]",
    "Example.v05.2025.Digital.Group",
    "Kodansha.-.Example.Vol.05.2026.HYBRID.MANGA.eBook-21A1",
    "TOKYOPOP.-.Example.Vol.05.Manga.2026.Retail.Comic.eBook-Group",
    "Example.v05.(2025).(Digital).(Group)",
    "VIZ.Media-Example.Vol.05.2025.HYBRID.MANGA",
    "Kodansha-Example.Vol.05.2025.HYBRID.MANGA",
]


class Config:
    """Real values for what these paths branch on; False for everything else."""

    def __init__(self, **values):
        self.__dict__.update(
            NEWZNAB=True,
            EXTRA_NEWZNABS=[("indexer", "https://indexer.example", "0", "key", "1#7030", "1", 1)],
            EXTRA_TORZNABS=[],
            PROVIDER_ORDER={"0": "indexer"},
            IGNORE_SEARCH_WORDS=[],
            ENABLE_RSS=True,
            RSS_CHECKINTERVAL=20,
            USENET_RETENTION=None,
            SEARCH_DELAY=None,
            SAB_PRIORITY=None,
            PREFERRED_QUALITY=0,
            FILE_OPTS="move",
            **values,
        )

    def __getattr__(self, name):
        return False


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    monkeypatch.setattr(runtime.current(), "config", Config(), raising=False)
    monkeypatch.setattr(runtime.current(), "search_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_blackhole", False, raising=False)
    monkeypatch.setattr(runtime.current(), "provider_blocklist", [], raising=False)
    monkeypatch.setattr(search, "_indexer_cooldowns", {})
    _add_series()
    yield
    shutdown_engine()


def _add_series(comic_id="900", rows=(("i5", "5"),), **values):
    series = {
        "ComicID": comic_id,
        "ComicName": "Example",
        "ComicName_Filesafe": "Example",
        "ComicYear": "2003",
        "ComicPublisher": "Publisher",
        "ComicVersion": "v1",
        "Type": "Print",
        "ContentType": "manga",
        "MonitorMode": "volumes",
        "UseFuzzy": "0",
        "Status": "Active",
    }
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(**{**series, **values}))
        for issue_id, number in rows:
            conn.execute(
                insert(issues).values(
                    IssueID=issue_id,
                    ComicID=comic_id,
                    ComicName="Example",
                    Issue_Number=number,
                    Int_IssueNumber=int(number) * 1000,
                    IssueDate="2004-10-31",
                    ReleaseDate="2004-10-06",
                    DigitalDate="0000-00-00",
                    DateAdded="2010-01-01",
                    Status="Wanted",
                )
            )


def _set(table, **values):
    with get_engine().begin() as conn:
        conn.execute(update(table).values(**values))


def _rows(table):
    with get_engine().connect() as conn:
        return [dict(row) for row in conn.execute(select(table)).mappings()]


@pytest.fixture
def indexer(monkeypatch):
    """An indexer that answers with ``titles``, or those ``answers(query, title)`` picks; records the queries."""
    state = types.SimpleNamespace(titles=[VOLUME_FIVE], queries=[], answers=None, posted=POSTED)

    def get(url, **_kwargs):
        state.queries.append(parse_qs(urlparse(url).query)["q"][0])
        items = "".join(
            "<item><title>%s</title><guid>https://indexer.example/details/%d</guid>"
            "<link>https://indexer.example/get/%d</link><pubDate>%s</pubDate>"
            '<enclosure url="https://indexer.example/get/%d" length="1000" type="application/x-nzb"/></item>'
            % (title, n, n, state.posted, n)
            for n, title in enumerate(state.titles)
            if state.answers is None or state.answers(state.queries[-1], title)
        )
        content = ('<?xml version="1.0"?><rss version="2.0"><channel>%s</channel></rss>' % items).encode()
        return types.SimpleNamespace(status_code=200, content=content, headers={}, raise_for_status=lambda: None)

    monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=get))
    return state


@pytest.fixture
def client(monkeypatch):
    """A download client that accepts every release; records them."""
    sent = []

    def searcher(_nzbprov, nzbname, comicinfo, *_args, **_kwargs):
        sent.append((comicinfo[0]["IssueID"], comicinfo[0]["nzbtitle"]))
        return {
            "nzbid": comicinfo[0]["nzbid"],
            "nzbname": nzbname,
            "sent_to": "client",
            "alt_nzbname": None,
            "SARC": None,
        }

    monkeypatch.setattr(search, "searcher", searcher)
    monkeypatch.setattr(search, "notify_snatch", lambda *_args: None)
    return sent


def _review(issue_id="i5", unfiltered=False, **kwargs):
    """Run an Interactive Search; return {title: verdict}."""
    evaluator = EvaluationSession(review=True)
    if unfiltered:
        with search.unfiltered_series_pass():
            search.searchforissue(issue_id, manual=True, evaluator=evaluator, **kwargs)
    else:
        search.searchforissue(issue_id, manual=True, evaluator=evaluator, **kwargs)
    return {e.candidate["title"]: e.verdict["reason_code"] for e in evaluator.evaluations}


def test_interactive_search_asks_for_the_volume_and_accepts_only_that_one(indexer):
    accepted = [VOLUME_FIVE, "Example v05 (Digital)", "Example Vol. 05 (2004)", "Example Vol 5"]
    indexer.titles = [*accepted, "Example v06 (2004) (Digital)"]

    verdicts = _review()

    assert indexer.queries == ["example v05", "example vol 05"]
    assert {title: verdicts[title] for title in accepted} == dict.fromkeys(accepted, "accepted.issue")
    assert verdicts["Example v06 (2004) (Digital)"] == "rejected.volume_mismatch"


def test_a_chapter_release_is_not_taken_for_the_volume(indexer):
    chapters = ["Example 005 (2004)", "Example c005 (2004)", "Example v05 c005 (2004)", "Example v05 005 (2004)"]
    indexer.titles = [*chapters, VOLUME_FIVE]

    verdicts = _review()

    assert verdicts[VOLUME_FIVE] == "accepted.issue"
    assert {verdicts[title] for title in chapters} == {"rejected.issue_mismatch"}


def test_unfiltered_series_search_keeps_the_bare_title_and_matches_volumes(indexer):
    indexer.titles = [VOLUME_FIVE, "Example v06 (2004)"]

    verdicts = _review(unfiltered=True)

    assert indexer.queries == ["example"]
    assert verdicts == {VOLUME_FIVE: "accepted.issue", "Example v06 (2004)": "rejected.volume_mismatch"}


def _by_words(query, title):
    """Answer the way an indexer does: with titles that hold every word of the query."""
    return set(query.split()) <= set(re.findall("[a-z0-9]+", title.lower()))


@pytest.mark.parametrize("publisher", ["Viz", "Kodansha Comics USA", "Tokyopop"])
def test_interactive_search_accepts_the_names_releases_use(indexer, publisher):
    _set(comics, ComicPublisher=publisher)
    others = {"viz", "kodansha", "tokyopop"} - {publisher.split()[0].lower()}
    indexer.titles = [name for name in RELEASES if re.split("[.-]", name)[0].lower() not in others]

    assert _review() == dict.fromkeys(indexer.titles, "accepted.issue")


def test_an_automatic_search_also_asks_for_vol(indexer, client):
    indexer.titles = [RELEASES[0]]
    indexer.answers = _by_words
    _set(comics, ComicPublisher="Viz")

    assert search.searchforissue("i5")["status"] is True

    assert indexer.queries == ["example v05", "example vol 05"]
    assert client == [("i5", RELEASES[0])]


def test_an_automatic_search_that_finds_nothing_sends_each_query_once(indexer, client):
    indexer.titles = []

    search.searchforissue("i5")

    assert indexer.queries == ["example v05", "example vol 05"]


@pytest.mark.parametrize("volume, parts", [("v19.2025", ("v19", "2025")), ("v01.5", None), ("v01.25", None)])
def test_only_a_year_is_split_off_the_volume(volume, parts):
    found = _VOLUME_THEN_YEAR.fullmatch(volume)
    assert (found and found.groups()) == parts


@pytest.mark.parametrize(
    "publisher, accepted, rejected",
    [
        (
            "Viz",
            [
                "VIZ Example v05",
                "VIZ - Example v05",
                "VIZ.Media.Example.Vol.05.2026.MANGA",
                "VIZ.Media.-.Example.Vol.05.2026.MANGA",
                "VIZ-Example.Vol.05.2026.MANGA",
            ],
            [
                "Viz Super Example v05",
                "Vertical Example v05",
                "Vertical - Example v05",
                "Other Example v05",
                "Vizard Example v05",
                "VizExample v05",
                "VIZ.Media-Super.Example.Vol.05.2026.MANGA",
            ],
        ),
        (
            "Kodansha Comics USA",
            [
                "Kodansha.-.Example.Vol.05.2026.MANGA",
                "Kodansha.Comics.Example.Vol.05.2026.MANGA",
                "Kodansha Comics USA Example v05",
            ],
            ["VIZ.Media.Example.Vol.05.2026.MANGA", "Kodansha.Super.Example.Vol.05.2026.MANGA"],
        ),
        (
            "Square Enix Manga & Books",
            ["Square.Enix.Example.Vol.05.2026.MANGA", "Square.Enix.Manga.Example.Vol.05.2026.MANGA"],
            ["Square.Enix.Super.Example.Vol.05.2026.MANGA", "Enix.Example.Vol.05.2026.MANGA"],
        ),
        (
            "Seven Seas Entertainment",
            ["Seven Seas Example v05", "Seven Seas Entertainment - Example v05"],
            ["Seven Example v05", "Seven Deadly Example v05"],
        ),
        ("Dark Horse Comics", ["Dark Horse Manga Example v05"], ["Dark Example v05"]),
        ("Yen Press", ["Yen Press - Example v05"], ["VIZ Media Example v05"]),
        (None, ["Example v05"], ["VIZ Media Example v05"]),
    ],
)
def test_only_the_series_own_publisher_may_stand_before_the_title(indexer, publisher, accepted, rejected):
    _set(comics, ComicPublisher=publisher)
    indexer.titles = accepted + rejected

    assert _review() == {
        **dict.fromkeys(accepted, "accepted.issue"),
        **dict.fromkeys(rejected, "rejected.series_mismatch"),
    }


def test_a_hyphen_after_the_publisher_and_one_in_the_title_are_told_apart(indexer):
    _set(comics, ComicName="One-Punch Man", ComicName_Filesafe="One-Punch Man", ComicPublisher="Viz")
    _set(issues, ComicName="One-Punch Man")
    indexer.titles = [
        "VIZ.Media-One-Punch.Man.Vol.05.2016.HYBRID.MANGA",
        "VIZ.Media.One-Punch.Man.Vol.05.2016.HYBRID.MANGA",
        "One-Punch.Man.v05.2016.Digital",
    ]

    assert _review() == dict.fromkeys(indexer.titles, "accepted.issue")


@pytest.mark.parametrize(
    "series, publisher, accepted, rejected",
    [
        (
            "Media-Example",
            "Viz",
            ["VIZ.Media-Example.Vol.05.2025.HYBRID.MANGA", "VIZ.Media.Media-Example.Vol.05.2025.MANGA"],
            ["VIZ.Media.-.Example.Vol.05.2025.MANGA", "VIZ.Media-Super.Example.Vol.05.2025.MANGA"],
        ),
        (
            "Media Example",
            "Viz",
            ["VIZ.Media-Example.Vol.05.2025.HYBRID.MANGA", "VIZ Media Example v05"],
            ["VIZ Media - Example v05", "VIZ Example v05"],
        ),
        ("Press Example", "Viz", ["VIZ.Press.Example.Vol.05.2025.MANGA"], ["VIZ.Example.Vol.05.2025.MANGA"]),
        ("Manga Example", "Dark Horse Comics", ["Dark Horse Manga Example v05"], ["Dark Horse Example v05"]),
        ("Example", "Viz", ["VIZ.Media-Example.Vol.05.2025.MANGA"], ["VIZ Media Media Example v05"]),
    ],
)
def test_a_word_publishers_use_may_start_the_title(indexer, series, publisher, accepted, rejected):
    _set(comics, ComicName=series, ComicName_Filesafe=series, ComicPublisher=publisher)
    _set(issues, ComicName=series)
    indexer.titles = accepted + rejected

    assert _review() == {
        **dict.fromkeys(accepted, "accepted.issue"),
        **dict.fromkeys(rejected, "rejected.series_mismatch"),
    }


def test_a_series_named_like_its_publisher_is_still_found(indexer):
    _set(comics, ComicName="Vertical Example", ComicName_Filesafe="Vertical Example", ComicPublisher="Vertical")
    accepted = ["Vertical Example v05 (2004)", "Vertical.-.Vertical.Example.Vol.05.2026.MANGA"]
    indexer.titles = [*accepted, "Example v05 (2004)"]

    assert _review() == {**dict.fromkeys(accepted, "accepted.issue"), "Example v05 (2004)": "rejected.series_mismatch"}


def test_a_publisher_before_the_title_is_ignored_for_volumes_only(indexer):
    _set(comics, ContentType="comic", ComicPublisher="Viz")
    indexer.titles = ["VIZ Media Example 005 (2004)"]
    _set(issues, IssueDate="2001-10-31", ReleaseDate="2001-10-06")

    assert _review() == {"VIZ Media Example 005 (2004)": "rejected.series_mismatch"}


def test_the_operators_ignored_words_still_apply(indexer):
    runtime.current().config.IGNORE_SEARCH_WORDS = ["ebook"]
    indexer.titles = [RELEASES[0], RELEASES[4]]

    assert _review() == {RELEASES[0]: "ignored.search_word", RELEASES[4]: "accepted.issue"}


@pytest.fixture(params=["ComicVine", "MangaDex"])
def volume_series(request):
    """Volume 5 of a ComicVine series, and of a MangaDex one."""
    if request.param == "MangaDex":
        _set(comics, ComicID="md-900", Type="Manga")
        _set(issues, ComicID="md-900", VolumeNumber="5")


def test_a_release_both_queries_find_is_listed_once(indexer, volume_series):
    indexer.titles = [VOLUME_FIVE, "Example v06 (2004)"]
    evaluator = EvaluationSession(review=True)

    search.searchforissue("i5", manual=True, evaluator=evaluator)

    assert indexer.queries == ["example v05", "example vol 05"]
    assert [e.candidate["title"] for e in evaluator.evaluations] == indexer.titles


def test_a_release_only_an_alternate_title_matches_is_listed_as_accepted(indexer):
    _set(comics, AlternateSearch="Sample")
    indexer.titles = ["Sample v05 (2004)"]

    assert _review() == {"Sample v05 (2004)": "accepted.issue"}


@pytest.fixture
def interactive_search(monkeypatch):
    """Run an Interactive Search for volume 5; return its candidates by title and a function that grabs one."""
    monkeypatch.setattr(interactive.search_routes, "route_health", lambda _ctx: {"success": True})
    monkeypatch.setattr(interactive, "start_background_thread", lambda run, kwargs, **_options: run(**kwargs))
    owner = {"actor": "operator", "browser_session": "browser"}

    def run():
        ctx = AppContext(config=runtime.current().config)
        session = interactive.start_search(ctx, entity_type="issue", entity_id="i5", **owner)["session_id"]
        candidates = interactive.get_search(session_id=session, **owner)["candidates"]

        def grab(candidate, **options):
            return interactive.grab_candidate(
                ctx, session_id=session, candidate_id=candidate["candidate_id"], **owner, **options
            )

        return {candidate["candidate"]["title"]: candidate for candidate in candidates}, grab

    return run


def test_a_release_both_queries_find_can_be_grabbed(indexer, client, volume_series, interactive_search):
    offered, grab = interactive_search()

    assert grab(offered[VOLUME_FIVE])["status"] == "submitted"
    assert client == [("i5", VOLUME_FIVE)]


def test_an_ignored_release_is_grabbed_only_with_the_override(indexer, client, volume_series, interactive_search):
    runtime.current().config.IGNORE_SEARCH_WORDS = ["ebook"]
    title = "Example.v05.2004.eBook"
    indexer.titles = [title]

    offered, grab = interactive_search()
    verdict = offered[title]["verdict"]
    assert (verdict["reason_code"], verdict["overrideable"]) == ("ignored.search_word", True)

    assert grab(offered[title])["code"] == "override_required"
    assert client == []

    assert grab(offered[title], override=True)["status"] == "submitted"
    assert client == [("i5", title)]


def test_a_publishers_ignored_release_is_grabbed_with_the_override(indexer, client, interactive_search):
    runtime.current().config.IGNORE_SEARCH_WORDS = ["ebook"]
    _set(comics, ComicPublisher="Viz")
    indexer.titles = RELEASES[:3]

    offered, grab = interactive_search()

    assert grab(offered[RELEASES[1]], override=True)["status"] == "submitted"
    assert client == [("i5", RELEASES[1])]


OTHER_EDITIONS = [
    "Example v05 (Colossal Edition)",
    "Example v05 (Omnibus)",
    "Example v05 (3-in-1 Edition)",
    "Example v05 (2 in 1)",
]


@pytest.mark.parametrize("unfiltered", [False, True])
def test_another_edition_is_not_the_volume(indexer, unfiltered):
    indexer.titles = [*OTHER_EDITIONS, "Example v05 (Digital Edition)"]

    assert _review(unfiltered=unfiltered) == {
        **dict.fromkeys(OTHER_EDITIONS, "rejected.book_type"),
        "Example v05 (Digital Edition)": "accepted.issue",
    }


def test_another_edition_can_be_grabbed_with_the_override(indexer, client, interactive_search):
    indexer.titles = OTHER_EDITIONS[:1]

    offered, grab = interactive_search()

    assert grab(offered[OTHER_EDITIONS[0]], override=True)["status"] == "submitted"
    assert client == [("i5", OTHER_EDITIONS[0])]


def test_a_series_that_is_the_edition_accepts_it(indexer):
    name = "Example Colossal Edition"
    _set(comics, ComicName=name, ComicName_Filesafe=name, AlternateSearch="Example")
    indexer.titles = ["Example Colossal Edition v05 (2004)", "Example v05 (Colossal Edition)"]

    assert _review() == dict.fromkeys(indexer.titles, "accepted.issue")


@pytest.mark.parametrize("unfiltered", [False, True])
def test_an_alternate_title_may_name_the_edition(indexer, unfiltered):
    _set(comics, AlternateSearch="Example Omnibus")
    indexer.titles = ["Example v05 (Omnibus)"]

    assert _review(unfiltered=unfiltered) == {"Example v05 (Omnibus)": "accepted.issue"}


def test_an_ordinary_comic_accepts_any_edition(indexer):
    _set(comics, ContentType="comic")
    _set(issues, IssueDate="2001-10-31", ReleaseDate="2001-10-06")
    indexer.titles = ["Example 005 (2001) (Omnibus)"]

    assert _review() == {"Example 005 (2001) (Omnibus)": "accepted.issue"}


def test_a_mangadex_volume_accepts_any_edition(indexer):
    _set(comics, ComicID="md-900", Type="Manga")
    _set(issues, ComicID="md-900", VolumeNumber="5")
    indexer.titles = OTHER_EDITIONS[:3]

    assert _review() == dict.fromkeys(OTHER_EDITIONS[:3], "accepted.issue")


def test_an_automatic_search_is_snatched_and_imported_as_the_issue(indexer, client, tmp_path):
    # A post of 2004 is taken last unless the server is known to reach back that far.
    runtime.current().config.USENET_RETENTION = 20000
    indexer.titles = ["Example v06 (2004)", VOLUME_FIVE]

    found = search.searchforissue("i5")

    assert found["status"] is True
    assert client == [("i5", VOLUME_FIVE)]
    # The first query found it, so the second is not sent.
    assert indexer.queries == ["example v05"]
    assert _rows(issues)[0]["Status"] == "Snatched"
    assert [(row["IssueID"], row["Status"]) for row in _rows(snatched)] == [("i5", "Snatched")]

    download = tmp_path / "download"
    download.mkdir()
    (download / "Example v05 (2004) (Digital).cbz").write_bytes(comic_archive())
    tagged = _import(download, tmp_path)

    issue = _rows(issues)[0]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", "Example v05 (2004) (Digital).cbz")
    assert [(row["VolumeNumber"], row["Status"]) for row in _rows(manga_volumes)] == [("5", "Downloaded")]
    assert tagged == ["i5"]
    assert _rows(comics)[0]["Have"] == 1


def _import(
    download, tmp_path, tag_file=None, issue_id="i5", comic_id="900", nzb_name="Example.v05.2004.Digital.Group"
):
    """Import the ``download`` folder for one volume; return the issue ids that were tagged."""
    manga_root = tmp_path / "manga"
    tagged = []

    def record_tag(_folder, issueid=None, filename=None):
        tagged.append(issueid)
        return filename

    runtime.current().config.ENABLE_META = True
    process_download(
        PostProcessRequest(
            nzb_name=nzb_name,
            nzb_folder=str(download),
            issue_id=issue_id,
            comic_id=comic_id,
            api_call=True,
        ),
        match=MagicMock(side_effect=AssertionError("manga has its own import")),
        deps=PostProcessItemDeps(
            place=place,
            tag_file=tag_file or record_tag,
            validate_directory=lambda *_a, **_k: True,
            set_permissions=lambda _path: True,
            weekly_check=lambda *_a, **_k: None,
            totals=lambda *_a, **_k: None,
            foundsearch=lambda *_a, **_k: None,
            read_cover=lambda _path: None,
            manga_destination=lambda: str(manga_root),
        ),
    )
    return tagged


@pytest.mark.parametrize("name", [*RELEASES, "Example Vol. 05 (2004)", "Example Vol.05"])
@pytest.mark.parametrize("how", ["import", "rescan"])
def test_a_file_named_like_its_release_is_the_volume(tmp_path, name, how):
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / (name + ".cbz")).write_bytes(comic_archive())

    if how == "import":
        assert _import(folder, tmp_path) == ["i5"]
    else:
        _set(comics, ComicLocation=str(folder))
        rescan_manga_series(_rows(comics)[0])

    issue = _rows(issues)[0]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", name + ".cbz")
    assert [(row["VolumeNumber"], row["Status"]) for row in _rows(manga_volumes)] == [("5", "Downloaded")]


def _download(tmp_path, *names):
    folder = tmp_path / RELEASES[1]
    folder.mkdir()
    for name in names:
        (folder / name).write_bytes(b"%PDF-1.4")
    return folder


@pytest.mark.parametrize(
    "name, placed",
    [
        ("viz.media.example.vol.05.2026.hybrid.manga.ebook-grp.pdf", None),
        ("grp-example05.pdf", "Example v05.pdf"),
        ("abc123.pdf", "Example v05.pdf"),
    ],
)
def test_a_pdf_is_imported_untagged_and_found_again(tmp_path, name, placed):
    """An obfuscated file is the volume it was grabbed for, and is named so."""
    config = runtime.current().config
    config.IGNORE_SEARCH_WORDS = [".exe", ".iso", "pdf-xpost", "pdf"]
    config.CACHE_DIR = str(tmp_path)
    config.CT_TAG_CR = True

    _import(_download(tmp_path, name), tmp_path, tag_file=tagging.run)

    issue = _rows(issues)[0]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", placed or name)
    _set(issues, Status="Wanted", Location=None)
    rescan_manga_series(_rows(comics)[0])
    assert _rows(issues)[0]["Status"] == "Downloaded"


@pytest.mark.parametrize(
    "names",
    [
        ["abc123.pdf", "def456.pdf"],
        ["Example_v06.pdf"],
        ["Example.v05.c012.2025.Digital.pdf"],
        ["Example v06.pdf"],
        ["Example 012.pdf"],
        ["sample.pdf"],
        ["Sample_006.pdf"],
        ["Example Vols 05-06 (2004).cbz"],
        ["Example 01-05 (2004).cbz"],
        ["Example v05a.cbz"],
        ["Example.cbz"],
        ["Vols 05-06.cbz"],
        ["abc6q1 (2004).pdf"],
    ],
)
def test_a_file_that_may_be_something_else_is_not_the_volume(tmp_path, names):
    _import(_download(tmp_path, *names), tmp_path)

    assert _rows(issues)[0]["Status"] == "Wanted"


SAMPLE_RELEASE = "VIZ.Media.-.Sample.Vol.21.2026.HYBRID.MANGA.eBook-21A1"


def _import_sample(tmp_path, *names, issue_id="i21", nzb_name=SAMPLE_RELEASE):
    """Import ``names`` for volume 21 of a series that also has volumes 1, 6 and 20; return each issue's state."""
    _add_series(
        "901",
        rows=(("i1", "1"), ("i6", "6"), ("i20", "20"), ("i21", "21")),
        ComicName="Sample",
        ComicName_Filesafe="Sample",
    )
    folder = _download(tmp_path, *names)
    (folder / "sample.nfo").write_bytes(b"nfo")
    _import(folder, tmp_path, issue_id=issue_id, comic_id="901", nzb_name=nzb_name)
    return _sample_issues()


def _sample_issues():
    return {row["IssueID"]: (row["Status"], row["Location"]) for row in _rows(issues) if row["ComicID"] == "901"}


WANTED = ("Wanted", None)


ALL_WANTED = dict.fromkeys(["i1", "i6", "i20", "i21"], WANTED)


@pytest.mark.parametrize(
    "name, volume, nzb_name",
    [
        ("daace6q1.pdf", "21", SAMPLE_RELEASE),
        ("daffa0q1.pdf", "20", SAMPLE_RELEASE.replace("21.2026", "20.2026")),
        ("c61q8a.pdf", "21", SAMPLE_RELEASE),
        ("daace6q1.pdf", "21", "a0b1c2"),
        ("daace6q1.pdf", "21", SAMPLE_RELEASE + ".1"),
        ("daace6q1.pdf", "21", "Sample v21.0 (2026)"),
        ("daace6q1.pdf", "21", "Sample v21.00 (2026)"),
        ("daace6q1.pdf", "21", "Sample v21 .0 (2026)"),
        ("daace6q1.pdf", "21", "Sample v21 - (2026) (Digital)"),
        ("daace6q1.pdf", "21", "Sample.v21.-.2026.Digital"),
        ("daace6q1.pdf", "21", "Sample v21 (2 of 3) (2026)"),
        ("daace6q1.pdf", "21", "Sample.v21.5th.Anniversary"),
        ("daace6q1.pdf", "21", "Other Title v21 (2026)"),
    ],
)
def test_digits_in_an_obfuscated_name_mean_nothing(tmp_path, name, volume, nzb_name):
    expected = {**ALL_WANTED, "i" + volume: ("Downloaded", "Sample v%s.pdf" % volume)}

    assert _import_sample(tmp_path, name, issue_id="i" + volume, nzb_name=nzb_name) == expected
    assert [(row["VolumeNumber"], row["Status"]) for row in _rows(manga_volumes)] == [(volume, "Downloaded")]

    [series] = [row for row in _rows(comics) if row["ComicID"] == "901"]
    rescan_manga_series(series)
    assert _sample_issues() == expected


@pytest.mark.parametrize(
    "names, options",
    [
        (["daace6q1.pdf", "daace6q2.pdf"], {}),
        (["daace6q1.pdf"], {"issue_id": None, "nzb_name": "Manual Run"}),
        (["daace6q1.pdf"], {"nzb_name": "VIZ.Media.-.Sample.Vol.06.2026.HYBRID.MANGA.eBook-21A1"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample 021"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21 c005"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.v21.c005.2026.Digital"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.c021.2026.Digital"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.Vol.06.Digital.2026"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample #21"}),
        (["daace6q1.pdf"], {"nzb_name": "021"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.v21.2026.Digital.Sample"}),
        (["#12.pdf"], {"nzb_name": "Sample v21 (2026) (Digital)"}),
        (["abc#12.pdf"], {}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.v21.2026.Digital#12"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample #12 v21"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21.5 (2026) (Digital)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.v21.5.2026.Digital"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21-22 (2026)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21_5"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21 -22 (2026)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21 &22"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.v21.-.22.2026.Digital"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample_v21_-_22"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample.v21.20265"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21.1899"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample Vols 21-22 (2026)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21v22 (2026)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample T21.5 (2026)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample v21a"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample 01-21 (2026)"}),
        (["daace6q1.pdf"], {"nzb_name": "Sample"}),
        (["daace6q1.pdf"], {"nzb_name": "Vols 21-22"}),
        (["daace6q1.pdf"], {"nzb_name": "a0b1c2 (2026)"}),
    ],
)
def test_an_obfuscated_file_is_not_guessed(tmp_path, names, options):
    assert _import_sample(tmp_path, *names, **options) == ALL_WANTED


def test_a_volume_in_the_file_name_wins_over_the_grab(tmp_path):
    expected = {**ALL_WANTED, "i6": ("Downloaded", "Sample v06.pdf")}
    assert _import_sample(tmp_path, "Sample v06.pdf") == expected


def test_a_number_sign_in_the_series_name_is_no_issue_number(tmp_path):
    _set(comics, ComicName="Example #1", ComicName_Filesafe="Example #1")

    _import(_download(tmp_path, "abc6q1.pdf"), tmp_path, nzb_name="VIZ.Media.Example.#1.Vol.05.2026.MANGA")

    assert _rows(issues)[0]["Status"] == "Downloaded"


@pytest.mark.parametrize("mode, number", [("chapters", "5"), ("volumes", "5.5")])
def test_an_obfuscated_file_of_a_chapter_or_half_volume_is_left_unmatched(tmp_path, mode, number):
    _set(comics, MonitorMode=mode)
    _set(issues, Issue_Number=number)

    _import(_download(tmp_path, "abc123.pdf"), tmp_path, nzb_name="a0b1c2")

    assert _rows(issues)[0]["Status"] == "Wanted"


@pytest.mark.parametrize(
    "name, volume, chapter",
    [
        ("Example.v05.c012.2025.Digital", None, None),
        ("Example.c012.v05.2025.Digital", None, None),
        ("Example v05 c012 (2025) (Digital)", 5, 12),
        ("Example v05 2004 012", None, 12),
        ("Example V 5", None, 5),
        ("Example.v01.5.2025.Digital", None, None),
    ],
)
def test_other_file_names_are_read_as_before(name, volume, chapter):
    parsed = parse_manga_filename(name + ".cbz", bare_number_mode="chapters", release_names=True) or {}
    assert (parsed.get("volume_number"), parsed.get("chapter_number")) == (volume, chapter)


def _cache(*titles):
    rss_feeds.rssdbupdate(
        [
            {"Site": "indexer", "Title": title, "Link": "https://indexer.example/%d" % n, "Pubdate": POSTED, "Size": 1}
            for n, title in enumerate(titles)
        ],
        len(titles),
        "usenet",
    )


def test_an_old_wanted_volume_is_found_in_the_rss_cache(client):
    """The Wanted scan queues only recent rows, and the RSS scan reads no volumes."""
    _cache("Example v06 (2004) (Digital)", VOLUME_FIVE)
    assert {row["Issue_Number"] for row in _rows(rssdb)} == {None}

    search.searchforissue(rsschecker="yes")
    assert client == []

    rss_feeds.mangaCheck()
    assert client == [("i5", VOLUME_FIVE)]
    assert _rows(issues)[0]["Status"] == "Snatched"

    rss_feeds.mangaCheck()
    assert len(client) == 1


@pytest.mark.parametrize("status", ["Skipped", "Snatched", "Downloaded"])
def test_the_rss_cache_is_searched_for_wanted_volumes_only(client, status):
    _cache(VOLUME_FIVE)
    _set(issues, Status=status)

    rss_feeds.mangaCheck()

    assert client == []


def test_a_volume_whose_file_is_recorded_is_not_searched(client):
    _cache(VOLUME_FIVE)
    record_volume("900", "5", "Downloaded")

    rss_feeds.mangaCheck()

    assert client == []


def test_a_rescan_marks_the_volume_it_finds(tmp_path):
    (tmp_path / "Example v05 (2004).cbz").write_bytes(b"volume five")
    _set(comics, ComicLocation=str(tmp_path))

    rescan_manga_series(_rows(comics)[0])

    issue = _rows(issues)[0]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", "Example v05 (2004).cbz")


# --- everything else is searched as before ---------------------------------


def test_the_rss_cache_prefers_the_volume_over_a_chapter_with_its_number(client):
    _cache("Example 005 (2004)", VOLUME_FIVE)

    rss_feeds.mangaCheck()

    assert client == [("i5", VOLUME_FIVE)]


CHAPTER_NAMES = [
    "Example.c012.Vol.05",
    "Example Ch.12 Vol.05",
    "Example c012 Vol 5",
    "Example #12 Vol 5",
    "Example Chapter 12 Volume 5 (2025)",
    "Example.Vol.05.2025.Ch.12.Digital",
    "Example c012 v05",
]


@pytest.mark.parametrize("name", CHAPTER_NAMES)
@pytest.mark.parametrize("how", ["import", "rescan"])
def test_a_file_that_also_names_a_chapter_is_not_the_volume(tmp_path, name, how):
    folder = _download(tmp_path, name + ".cbz")
    if how == "import":
        _import(folder, tmp_path)
    else:
        rescan_manga_series({**_rows(comics)[0], "ComicLocation": str(folder)})

    assert _rows(issues)[0]["Status"] == "Wanted"
    assert _rows(manga_volumes) == []


@pytest.mark.parametrize(
    "name", ["Example v05", "Example Vol. 5", "Example.v05.2025.c2c", "Example 012 v05", "Example Arc 2 v05"]
)
def test_a_volume_file_keeps_its_volume(tmp_path, name):
    folder = _download(tmp_path, name + ".cbz")

    rescan_manga_series({**_rows(comics)[0], "ComicLocation": str(folder)})

    assert (_rows(issues)[0]["Status"], _rows(issues)[0]["Location"]) == ("Downloaded", name + ".cbz")


@pytest.mark.parametrize("name", ["Example C 5 v05.pdf", "Example.C.5.Vol.05.2026.pdf", "abc6q1.pdf"])
def test_a_number_in_the_series_name_is_not_a_chapter(tmp_path, name):
    _set(comics, ComicName="Example C 5", ComicName_Filesafe="Example C 5")

    _import(_download(tmp_path, name), tmp_path, nzb_name="VIZ.Media.Example.C.5.Vol.05.2026.MANGA")

    assert _rows(issues)[0]["Status"] == "Downloaded"


def test_only_the_whole_series_name_is_left_out():
    assert parse_manga_filename("Group c012 Vol.05.cbz", series_name="C", release_names=True) is None


def test_a_series_name_written_without_its_punctuation_is_left_out_too():
    parsed = parse_manga_filename("Examples C 5 v05.cbz", series_name="Example's C 5", release_names=True)

    assert parsed["volume_number"] == 5
    assert parse_manga_filename("Example c5 v05.cbz", series_name="Example C 5", release_names=True) is None


def test_other_series_still_read_a_volume_beside_a_chapter():
    assert parse_manga_filename("Example c012 v05.cbz")["volume_number"] == 5


@pytest.mark.parametrize("mode", ["move", "copy"])
def test_an_obfuscated_file_is_moved_or_copied(tmp_path, mode):
    runtime.current().config.FILE_OPTS = mode
    folder = _download(tmp_path, "abc6q1.pdf")

    _import(folder, tmp_path)

    assert _rows(issues)[0]["Location"] == "Example v05.pdf"
    assert (tmp_path / "manga" / "Example" / "Example v05.pdf").is_file()
    assert (folder / "abc6q1.pdf").exists() is (mode == "copy")


@pytest.mark.parametrize(
    "stored, files, location",
    [
        ("Example v05.cbz", ["Example Vol. 05 (2004).cbz"], "Example Vol. 05 (2004).cbz"),
        (None, ["Example v05.cbz"], "Example v05.cbz"),
        ("Example v05.cbz", ["Example Vol. 05 (2004).cbz", "Example v05.cbz"], "Example v05.cbz"),
        ("Example v05.cbz", ["Example v05.cbr", "Example v05.cbz"], "Example v05.cbz"),
        ("Example v05.cbr", ["Example v05.cbz"], "Example v05.cbz"),
        ("Example v05.cbz", ["a/Example Vol. 05.cbz", "b Example v05.cbz"], "b Example v05.cbz"),
        ("Example v05.cbz", ["a/Example Vol. 05.cbz"], "Example v05.cbz"),
        ("Example v05.cbz", ["Example v06.cbz"], "Example v05.cbz"),
        ("Example v05.cbz", [], "Example v05.cbz"),
    ],
)
def test_a_downloaded_volume_follows_its_renamed_file(tmp_path, stored, files, location):
    folder = tmp_path / "library"
    (folder / "a").mkdir(parents=True)
    for name in files:
        (folder / name).write_bytes(b"volume")
    _set(issues, Status="Downloaded", Location=stored)

    rescan_manga_series({**_rows(comics)[0], "ComicLocation": str(folder)})

    issue = _rows(issues)[0]
    assert (issue["Status"], issue["Location"]) == ("Downloaded", location)


def test_a_rescan_keeps_an_archived_volume(tmp_path):
    (tmp_path / "Example v05 (2004) (Digital).cbz").write_bytes(b"volume")
    _set(comics, ComicLocation=str(tmp_path))
    _set(issues, Status="Archived", Location="Example v05.cbz")

    rescan_manga_series(_rows(comics)[0])

    assert (_rows(issues)[0]["Status"], _rows(issues)[0]["Location"]) == ("Archived", "Example v05.cbz")


def test_an_ordinary_comic_is_still_searched_by_issue(indexer):
    _set(comics, ContentType="comic")

    verdicts = _review()

    assert indexer.queries == ["example 005"]
    assert verdicts == {VOLUME_FIVE: "rejected.before_reference_date"}


@pytest.mark.parametrize("mode", [None, "blended", "chapters"])
def test_a_series_not_monitored_by_volumes_is_searched_as_before(indexer, client, mode):
    _set(comics, MonitorMode=mode)
    _cache(VOLUME_FIVE)

    verdicts = _review()
    rss_feeds.mangaCheck()

    assert indexer.queries == ["example 005"]
    assert verdicts == {VOLUME_FIVE: "rejected.before_reference_date"}
    assert client == []


def test_a_half_volume_is_still_searched_by_issue(indexer, client):
    _set(issues, Issue_Number="5.5", Int_IssueNumber=5500)
    indexer.posted = "Tue, 02 Nov 2004 00:00:00 +0000"
    issue = ["Example 005.5 (2004)", "Example 5.5 (2004) (Digital)"]
    volume = ["Example v05.5 (2004) (Digital)", "Example.v05.5.2004.Digital.Group"]
    indexer.titles = issue + volume
    _cache(*indexer.titles)

    verdicts = _review()
    rss_feeds.mangaCheck()

    assert indexer.queries == ["example 005.5"]
    assert verdicts == {**dict.fromkeys(issue, "accepted.issue"), **dict.fromkeys(volume, "rejected.issue_mismatch")}
    assert client == []


def test_a_mangadex_chapter_is_still_searched_as_a_chapter(indexer):
    _set(comics, ComicID="md-900", Type="Manga")
    _set(issues, ComicID="md-900", ChapterNumber="5", VolumeNumber="1")

    verdicts = _review()

    assert indexer.queries == ["example 005", "example c005", "example chapter 005"]
    assert verdicts[VOLUME_FIVE] == "rejected.before_reference_date"


def test_an_annual_of_a_comicvine_manga_is_still_an_annual(indexer):
    with get_engine().begin() as conn:
        conn.execute(
            insert(annuals).values(
                IssueID="a5",
                ComicID="900",
                ComicName="Example",
                ReleaseComicName="Example Annual",
                Issue_Number="5",
                IssueDate="2004-10-31",
                ReleaseDate="2004-10-06",
                DigitalDate="0000-00-00",
                Status="Wanted",
                Deleted=0,
            )
        )

    _review("a5", entity_type="annual")

    assert indexer.queries == ["example annual 005"]


ROW = {"Issue_Number": "5", "ChapterNumber": None, "VolumeNumber": None}
SERIES = {"ComicID": "900", "ContentType": "manga", "Type": "Print", "MonitorMode": "volumes"}


@pytest.mark.parametrize(
    "series, issue, volume",
    [
        ({}, {}, "5"),
        ({}, {"Issue_Number": "05"}, "5"),
        ({"MonitorMode": None}, {}, None),
        ({"MonitorMode": "blended"}, {}, None),
        ({}, {"Issue_Number": "1.5"}, None),
        ({"MonitorMode": "chapters"}, {}, None),
        ({"ContentType": "comic"}, {}, None),
        ({"ComicID": "md-900"}, {}, None),
        ({"ComicID": "mal-900"}, {}, None),
        ({"Type": "One-Shot"}, {}, None),
        ({"Corrected_Type": "One-Shot"}, {}, None),
        ({}, {"ChapterNumber": "5"}, None),
        ({}, {"VolumeNumber": "2"}, None),
        ({}, {"Issue_Number": "nan"}, None),
        ({}, {"Issue_Number": "5.AU"}, None),
        ({}, {"Issue_Number": None}, None),
    ],
)
def test_which_rows_are_volumes(series, issue, volume):
    assert comicvine_volume_number({**SERIES, **series}, {**ROW, **issue}) == volume


CHAPTER_FILES = {
    "19": "Example Vol. 19 (2026).cbz",
    "3": "Example Vol 3 (2020).cbz",
    "2": "Example Volume 2.cbz",
    "9": "Example - Vol. 9.cbz",
}


@pytest.mark.parametrize("before", ["Wanted", "Downloaded"])
@pytest.mark.parametrize(
    "comic_id, how, wanted_becomes",
    [
        ("md-901", "import", "Downloaded"),
        ("md-901", "rescan", "Downloaded"),
        ("901", "import", "Downloaded"),
        ("901", "rescan", "Wanted"),
    ],
)
def test_a_series_of_chapters_keeps_its_file_names(tmp_path, comic_id, how, wanted_becomes, before):
    """MangaDex and Blended ComicVine series read "Vol 19" as the number 19, as they always did."""
    _add_series(comic_id, rows=[("x" + number, number) for number in CHAPTER_FILES], MonitorMode="blended")
    with get_engine().begin() as conn:
        for number, name in CHAPTER_FILES.items():
            values = {"Status": before, "Location": name if before == "Downloaded" else None}
            if comic_id.startswith("md-"):
                values["ChapterNumber"] = number
            conn.execute(update(issues).where(issues.c.IssueID == "x" + number).values(**values))
    folder = _download(tmp_path, *CHAPTER_FILES.values())

    if how == "import":
        _import(folder, tmp_path, issue_id="x19", comic_id=comic_id, nzb_name="Example Vol. 19 (2026)")
    else:
        [series] = [row for row in _rows(comics) if row["ComicID"] == comic_id]
        rescan_manga_series({**series, "ComicLocation": str(folder)})

    after = "Downloaded" if before == "Downloaded" else wanted_becomes
    rows = {row["Issue_Number"]: row for row in _rows(issues) if row["ComicID"] == comic_id}
    assert {number: row["Status"] for number, row in rows.items()} == dict.fromkeys(CHAPTER_FILES, after)
    if after == "Downloaded":
        assert {number: row["Location"] for number, row in rows.items()} == CHAPTER_FILES
    assert _rows(manga_volumes) == []


@pytest.mark.parametrize("name", ["Example Vol. 2 (2019).cbz", "Example - Volume 02.cbz"])
def test_a_rescan_keeps_an_imported_volume_apart_from_the_chapter(tmp_path, name):
    """The file of volume 2 also marked chapter 2 as here."""
    _add_series("md-901", rows=[("x2", "2")], MonitorMode="blended")
    _set(issues, ChapterNumber="2")
    record_volume("md-901", "2", "Downloaded", location=name)
    [series] = [row for row in _rows(comics) if row["ComicID"] == "md-901"]

    rescan_manga_series({**series, "ComicLocation": str(_download(tmp_path, name))})

    assert [row["Status"] for row in _rows(issues) if row["IssueID"] == "x2"] == ["Wanted"]
    assert [(row["VolumeNumber"], row["Status"]) for row in _rows(manga_volumes)] == [("2", "Downloaded")]


def test_a_bare_number_becomes_a_chapter_when_the_series_is_set_to_chapters(tmp_path):
    _add_series("md-901", rows=[("x2", "2")], MonitorMode="blended", BareNumberMode="chapters")
    _set(issues, ChapterNumber="2")
    record_volume("md-901", "2", "Downloaded", location="Example 2.cbz")
    [series] = [row for row in _rows(comics) if row["ComicID"] == "md-901"]

    rescan_manga_series({**series, "ComicLocation": str(_download(tmp_path, "Example 2.cbz"))})

    assert [row["Status"] for row in _rows(issues) if row["IssueID"] == "x2"] == ["Downloaded"]


# --- renaming ---------------------------------------------------------------


def _library_files(tmp_path):
    return sorted(path.name for path in (tmp_path / "manga").rglob("*") if path.is_file())


def _chapter_series():
    """A MangaDex series whose issue i5 is chapter 12."""
    _set(comics, ComicID="md-900", MonitorMode="chapters")
    _set(issues, ComicID="md-900", ChapterNumber="12", Issue_Number="12")


def _import_chapter(folder, tmp_path):
    _import(folder, tmp_path, comic_id="md-900", nzb_name="Example.c012.2004.Digital.Group")


@pytest.fixture
def renaming():
    runtime.current().config.RENAME_FILES = True
    _set(comics, ComicPublisher="Viz")


SAYS_MORE = """omnibus Colossal Deluxe Collectors Collection Collected Edition Special Limited Boxset Artbook Guidebook
Colored Colour Uncensored Censored Unofficial Fanmade Raw Gaiden Season Part Half Side Volume Vol Chapter Book Extras
Bonus Omake Preview Sample Incomplete French German Spanish Italian Portuguese Japanese Chinese Korean Russian Arabic
Polish""".split()


def _published_by(release):
    """Give the series the publisher that ``release`` begins with."""
    first = re.split("[.-]", release)[0].lower()
    publishers = {"viz": "Viz", "kodansha": "Kodansha Comics USA", "tokyopop": "Tokyopop"}
    _set(comics, ComicPublisher=publishers.get(first, "Publisher"))


@pytest.mark.parametrize("mode", [None, "volumes", "chapters"])
@pytest.mark.parametrize("name", RELEASES)
def test_a_renamed_volume_is_found_again_in_every_bare_number_mode(tmp_path, renaming, name, mode):
    _set(comics, BareNumberMode=mode)
    _published_by(name)

    _import(_download(tmp_path, name + ".pdf"), tmp_path)

    assert _library_files(tmp_path) == ["Example v05.pdf"]
    assert _rows(issues)[0]["Location"] == "Example v05.pdf"
    assert _rows(manga_volumes)[0]["Location"] == "Example v05.pdf"
    _set(issues, Status="Wanted", Location=None)
    rescan_manga_series(_rows(comics)[0])
    assert (_rows(issues)[0]["Status"], _rows(issues)[0]["Location"]) == ("Downloaded", "Example v05.pdf")


@pytest.mark.parametrize("mode", [None, "volumes", "chapters"])
@pytest.mark.parametrize(
    "number, name, renamed",
    [
        ("12", "Example c012 (2004) (Digital) (Group).cbz", "Example c012.cbz"),
        ("5.5", "Example c005.5 (2004) (Digital).cbz", "Example c005.5.cbz"),
        ("1161", "Example - Chapter 1161 [Group].cbz", "Example c1161.cbz"),
    ],
)
def test_a_renamed_chapter_is_found_again(tmp_path, renaming, number, name, renamed, mode):
    _chapter_series()
    _set(comics, BareNumberMode=mode)
    _set(issues, ChapterNumber=number, Issue_Number=number)

    _import_chapter(_download(tmp_path, name), tmp_path)

    assert _library_files(tmp_path) == [renamed]
    _set(issues, Status="Wanted", Location=None)
    rescan_manga_series(_rows(comics)[0])
    assert (_rows(issues)[0]["Status"], _rows(issues)[0]["Location"]) == ("Downloaded", renamed)


def test_names_are_kept_when_renaming_is_off(tmp_path):
    _import(_download(tmp_path, RELEASES[0] + ".pdf"), tmp_path)

    assert _library_files(tmp_path) == [RELEASES[0] + ".pdf"]


@pytest.mark.parametrize("mode", [None, "volumes"])
def test_a_bare_number_keeps_its_name(tmp_path, renaming, mode):
    _set(comics, BareNumberMode=mode)

    _import(_download(tmp_path, "Example 005 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == ["Example 005 (2004).cbz"]


@pytest.mark.parametrize(
    "name",
    [
        "Example c012-014.cbz",
        "Example c012-c014.cbz",
        "Example c012 - 014 (2004).cbz",
        "Example v02 c012.cbz",
        "Example c012 (part 1).cbz",
        "Example c012 pt.2.cbz",
        "Example v02c012.cbz",
        "Example c012+013.cbz",
        "Example c012 & 013.cbz",
        "Example c012~014.cbz",
        "Example c012 (v02).cbz",
        "Example c012 (v2).cbz",
        "Example c012 (2004) (v02).cbz",
        "Example c012 (1 of 2).cbz",
        "Example c012 (2025) (Team-V8).cbz",
        "Example Gaiden c012.cbz",
        "Example Season 2 c012.cbz",
        "Example 2 c012.cbz",
        "Super Example c012.cbz",
    ],
)
def test_a_chapter_file_that_states_more_keeps_its_name(tmp_path, renaming, name):
    _chapter_series()

    _import_chapter(_download(tmp_path, name), tmp_path)

    assert _library_files(tmp_path) == [name]


@pytest.mark.parametrize(
    "name",
    [
        "Example v05 + v06 (2025).cbz",
        "Example v05-06 (2025).cbz",
        "Example Vol.5-6 (2025).cbz",
        "Example v05+06 (2025).cbz",
        "Example v05 & 06.cbz",
        "Example Vol. 5~6.cbz",
        "Example v05 (v05-06).cbz",
        "Example v05 - The Name Part 2.cbz",
        "Example v05 (v05-v06).cbz",
        "Example v05 (Part One).cbz",
        "Example v05 (2004) (Part 1).cbz",
        "Example v05 (1 of 2).cbz",
        "Example v05 (Omnibus) (2004).cbz",
        "Example v05 (2004) (Omnibus).cbz",
        "Example v05 (2004) (3-in-1).cbz",
        "Example Omnibus v05 (2004).cbz",
        "Example Gaiden v05.cbz",
        "Example Season 2 v05.cbz",
        "Example 2 v05.cbz",
        "Super Example v05.cbz",
        "Vertical.-.Example.Vol.05.2026.cbz",
        "[Omnibus] Example v05.cbz",
        "Example v05 - Deluxe Edition (2004) (Digital).cbz",
        "Example v05 - Volume Six.cbz",
        "Example v05 [Deluxe].cbz",
        "Example v05 (2004) (2in1).cbz",
        "Example v05 (2004) (a).cbz",
        "Example v5 (v2).cbz",
        *("Example v05 (2004) (%s).cbz" % word for word in SAYS_MORE),
    ],
)
def test_a_volume_file_that_states_more_keeps_its_name(tmp_path, renaming, name):
    _import(_download(tmp_path, name), tmp_path)

    assert _library_files(tmp_path) == [name]


@pytest.mark.parametrize("series", ["\u546a\u8853\u5efb\u6226 0", "20\u4e16\u7d00\u5c11\u5e74", "Example \u00bd"])
def test_a_series_name_a_file_name_cannot_hold_keeps_the_release_name(tmp_path, renaming, series):
    _set(comics, ComicName=series, ComicName_Filesafe=series)

    _import(_download(tmp_path, series + " v05 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == [series + " v05 (2004).cbz"]


@pytest.mark.parametrize("series, safe", [("Pok\u00e9mon", "Pokemon"), ("Vol. 2 Area C 5", "Vol. 2 Area C 5")])
def test_accents_and_numbers_in_the_series_name_do_not_stop_the_rename(tmp_path, renaming, series, safe):
    _set(comics, ComicName=series, ComicName_Filesafe=safe)

    _import(_download(tmp_path, series + " v05 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == [safe + " v05.cbz"]


def test_a_series_name_the_rescan_cannot_read_keeps_the_release_name(tmp_path, renaming):
    _set(comics, ComicName="\u4f8b", ComicName_Filesafe="\u4f8b")

    _import(_download(tmp_path, "\u4f8b v05 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == ["\u4f8b v05 (2004).cbz"]


def test_a_number_the_rescan_reads_differently_keeps_the_release_name():
    series = _rows(comics)[0]

    assert _manga_library_name(series, [], "Example v05.5 (2004).cbz", volume="5.5") == "Example v05.5 (2004).cbz"
    assert _manga_library_name(series, [], "Example c10000.25.cbz", chapter=10000.25) == "Example c10000.25.cbz"


def test_two_files_of_one_download_never_share_a_name(tmp_path, renaming):
    folder = _download(tmp_path, "Example v05 (2004) (Aa).pdf", "Example v05 (2004) (Bb).pdf")
    (folder / "Example v05 (2004) (Bb).pdf").write_bytes(b"another scan")

    _import(folder, tmp_path)

    assert _library_files(tmp_path) == ["Example v05 (2004) (Bb).pdf", "Example v05.pdf"]


@pytest.mark.parametrize("name", ["Example v05 (2004) (Better).pdf", "Example Omnibus v05 (2004).pdf"])
def test_a_new_name_never_replaces_another_file(tmp_path, renaming, name):
    _import(_download(tmp_path, RELEASES[0] + ".pdf"), tmp_path)
    [kept] = (tmp_path / "manga").rglob("*.pdf")
    kept.write_bytes(b"the volume the library has")
    if (tmp_path / RELEASES[1]).exists():
        (tmp_path / RELEASES[1]).rename(tmp_path / "first")

    _import(_download(tmp_path, name), tmp_path)

    assert kept.read_bytes() == b"the volume the library has"
    assert _library_files(tmp_path) == sorted(["Example v05.pdf", name])


@pytest.mark.parametrize("rename_files", [False, True])
def test_a_scrambled_download_keeps_the_volume_that_is_there(tmp_path, rename_files):
    runtime.current().config.RENAME_FILES = rename_files
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    (folder / "Example v05.pdf").write_bytes(b"the old copy")

    _import(_download(tmp_path, "abc123.pdf"), tmp_path)

    # The old copy may be a volume that came with another name.
    placed = "Example v05 (another file).pdf"
    assert _library_files(tmp_path) == sorted([placed, "Example v05.pdf"])
    assert (folder / "Example v05.pdf").read_bytes() == b"the old copy"
    assert (folder / placed).read_bytes() != b"the old copy"
    assert _rows(issues)[0]["Location"] == placed


@pytest.mark.parametrize(
    "settings", [{"LOWERCASE_FILENAMES": True}, {"RENAME_FILES": True, "LOWERCASE_FILENAMES": True}]
)
@pytest.mark.parametrize("series, placed", [("Example", "Example v05.pdf"), ("\u546a\u8853 0", "0 v05.pdf")])
def test_a_scrambled_download_is_named_as_before(tmp_path, settings, series, placed):
    vars(runtime.current().config).update(settings)
    _set(comics, ComicName=series, ComicName_Filesafe=series)

    _import(_download(tmp_path, "abc123.pdf"), tmp_path)

    assert _library_files(tmp_path) == [placed]


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
@pytest.mark.parametrize("number", ["v05", "c012"])
@pytest.mark.parametrize("downloads", [1, 2])
def test_a_release_called_like_the_new_name_replaces_nothing(tmp_path, renaming, how, number, downloads):
    runtime.current().config.FILE_OPTS = how
    if number == "c012":
        _chapter_series()
    books = {"Example %s (2004).cbz" % number: b"one book", "Example %s.cbz" % number: b"another book"}
    folder = tmp_path / "download"
    for n, (name, content) in enumerate(books.items()):
        folder = tmp_path / ("download%d" % (n % downloads))
        folder.mkdir(exist_ok=True)
        (folder / name).write_bytes(b"%PDF" + content)
        if n or downloads == 2:
            _import(folder, tmp_path, comic_id=_rows(comics)[0]["ComicID"], nzb_name="Example.%s.2004" % number)

    placed = {path.name: path.read_bytes() for path in (tmp_path / "manga").rglob("*.cbz")}
    assert placed == {
        "Example %s.cbz" % number: b"%PDFone book",
        "Example %s (another file).cbz" % number: b"%PDFanother book",
    }
    _set(issues, Status="Wanted", Location=None)
    rescan_manga_series(_rows(comics)[0])
    assert _rows(issues)[0]["Status"] == "Downloaded"


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
def test_a_volume_that_came_along_does_not_replace_the_one_in_the_library(tmp_path, how):
    runtime.current().config.FILE_OPTS = how
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    (folder / "Example v05.cbz").write_bytes(b"%PDFthe bigger book of the library")
    download = tmp_path / "Example v04"
    download.mkdir()
    (download / "Example v04.cbz").write_bytes(b"%PDFvolume 4")
    (download / "Example v05.cbz").write_bytes(b"%PDFsmaller")

    _import(download, tmp_path)
    _import(download, tmp_path)

    assert {path.name: path.read_bytes() for path in folder.iterdir()} == {
        "Example v04.cbz": b"%PDFvolume 4",
        "Example v05.cbz": b"%PDFthe bigger book of the library",
        "Example v05 (another file).cbz": b"%PDFsmaller",
    }


@pytest.mark.parametrize("how", ["copy", "hardlink", "softlink"])
def test_a_second_pass_over_the_same_pdf_leaves_one_file(tmp_path, renaming, how):
    runtime.current().config.FILE_OPTS = how
    folder = _download(tmp_path, RELEASES[0] + ".pdf")

    _import(folder, tmp_path)
    _import(folder, tmp_path)

    assert _library_files(tmp_path) == ["Example v05.pdf"]


def test_another_pdf_of_the_same_size_and_time_is_not_taken_for_the_one_before(tmp_path, renaming):
    runtime.current().config.FILE_OPTS = "move"
    for content in (b"%PDF-1.4", b"%PDF-1.4", b"%PDF-1.7"):
        folder = _download(tmp_path, RELEASES[0] + ".pdf")
        download = folder / (RELEASES[0] + ".pdf")
        download.write_bytes(content)
        os.utime(download, (1, 1))
        _import(folder, tmp_path)

    assert sorted(path.read_bytes() for path in (tmp_path / "manga").rglob("*.pdf")) == [b"%PDF-1.4", b"%PDF-1.7"]


@pytest.mark.parametrize("content", [b"%PDF-1.4", b"a better scan"])
def test_a_book_the_library_has_under_its_release_name_is_not_added_twice(tmp_path, content):
    runtime.current().config.FILE_OPTS = "copy"
    _set(comics, ComicPublisher="Viz")
    folder = _download(tmp_path, RELEASES[0] + ".pdf")
    _import(folder, tmp_path)

    runtime.current().config.RENAME_FILES = True
    (folder / (RELEASES[0] + ".pdf")).write_bytes(content)
    _import(folder, tmp_path)

    # A better scan can't be told from another book, so it is added.
    placed = {path.name: path.read_bytes() for path in (tmp_path / "manga").rglob("*.pdf")}
    assert placed == {RELEASES[0] + ".pdf": b"%PDF-1.4"} | (
        {} if content == b"%PDF-1.4" else {"Example v05.pdf": content}
    )


@pytest.mark.parametrize(
    "name",
    [
        "Example v05 (2004) (Digital) (c2c).cbz",
        "Example v05 (2004) (Digital) (v2).cbz",
        "Example v05 (v2).cbz",
        "Example.Vol.05.2026.HYBRID.MANGA.eBook-V1Z.cbz",
        "Example v05 - The Name (2004) (Digital) (Two-Words).cbz",
        "[Group] Example v05 (2004).cbz",
        "Example v05.cbz",
        "Example v05 (2004) (Comic) (Scans) (WebRip) (HQ) (HD) (English) (Fixed) (F) (two-words).cbz",
    ],
)
def test_a_tag_that_looks_like_a_number_does_not_stop_the_rename(tmp_path, renaming, name):
    _import(_download(tmp_path, name), tmp_path)

    assert _library_files(tmp_path) == ["Example v05.cbz"]


@pytest.mark.parametrize("name", ["Chapter 012 - The Name (2025).cbz", "Example c012 - 2025 (Digital).cbz"])
def test_a_tag_or_year_does_not_stop_the_rename_of_a_chapter(tmp_path, renaming, name):
    _chapter_series()

    _import_chapter(_download(tmp_path, name), tmp_path)

    assert _library_files(tmp_path) == ["Example c012.cbz"]


class _Stopped(BaseException):
    """The process ends here."""


def _to_cbz(tmp_path, tags):
    """A tagger that writes a new archive on every attempt, as a CBR becomes a CBZ."""

    def tag(_folder, issueid=None, filename=None):
        target = tmp_path / "cache" / (os.path.splitext(os.path.basename(filename))[0] + ".cbz")
        target.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(target, "w") as book:
            book.writestr("001.jpg", b"page" * 500)
            book.writestr("ComicInfo.xml", tags)
        return str(target)

    return tag


@pytest.mark.parametrize("how", ["copy", "move"])
@pytest.mark.parametrize("missing", [2000, 5])
@pytest.mark.parametrize("name", ["Example v05 (2004).cbr", "Example v05.cbr"])
def test_a_copy_that_was_cut_off_is_replaced_by_the_whole_file(tmp_path, renaming, monkeypatch, how, missing, name):
    runtime.current().config.FILE_OPTS = how
    download = _download(tmp_path, name)

    def cut_off(source, target):
        with open(source, "rb") as book, open(target, "wb") as copy:
            copy.write(book.read()[:-missing])
        raise _Stopped

    with monkeypatch.context() as patch:
        patch.setattr(placement, "_copy2", cut_off)
        patch.setattr(os, "link", MagicMock(side_effect=OSError(errno.EXDEV, "another disk")))
        with pytest.raises(_Stopped):
            _import(download, tmp_path, tag_file=_to_cbz(tmp_path, "first"))
    assert not [name for name in _library_files(tmp_path) if not name.startswith(".")]

    _import(download, tmp_path, tag_file=_to_cbz(tmp_path, "the second time"))

    assert _library_files(tmp_path) == ["Example v05.cbz"]
    [book] = (tmp_path / "manga").rglob("*.cbz")
    assert zipfile.is_zipfile(book)


def test_hardlink_copies_to_another_disk_without_hard_links(tmp_path, renaming, monkeypatch):
    runtime.current().config.FILE_OPTS = "hardlink"
    download = _download(tmp_path, "Example v05 (2004).pdf")

    def link(source, _target):
        raise OSError(errno.EXDEV if str(source).startswith(str(download)) else errno.EPERM, "no link")

    monkeypatch.setattr(os, "link", link)
    _import(download, tmp_path)

    assert _library_files(tmp_path) == ["Example v05.pdf"]
    assert os.listdir(download) == ["Example v05 (2004).pdf"]


def _place(tmp_path, how, *names):
    config = types.SimpleNamespace(FILE_OPTS=how)
    path, _placed = placement.place_under_free_name(
        str(tmp_path / "book"), str(tmp_path / "library"), names, same_book=_same_book, config=config
    )
    return os.path.basename(path)


@pytest.fixture
def book(tmp_path):
    (tmp_path / "library").mkdir()
    (tmp_path / "book").write_bytes(b"book")
    return tmp_path / "book"


def test_a_name_taken_during_the_copy_is_left_alone(tmp_path, book, monkeypatch):
    copy, library = placement._copy2, tmp_path / "library"

    def slow_copy(source, target):
        copy(source, target)
        (library / "a").write_bytes(b"another book")

    monkeypatch.setattr(os, "link", MagicMock(side_effect=OSError(errno.EPERM, "no hard links")))
    monkeypatch.setattr(placement, "_copy2", slow_copy)

    assert _place(tmp_path, "move", "a", "b") == "b"
    assert (library / "a").read_bytes() == b"another book" and (library / "b").read_bytes() == b"book"


@pytest.mark.parametrize("has", [None, b"book"])
@pytest.mark.parametrize("worked", [False, True])
def test_a_download_that_cannot_be_removed(tmp_path, book, monkeypatch, has, worked):
    """The library has the book, so the import is done. A network disk can report an error although it worked."""
    library, remove = tmp_path / "library", os.remove
    if has:
        (library / "a").write_bytes(has)

    def refuse(path):
        if path != str(book) or worked:
            remove(path)
        if path == str(book):
            raise PermissionError(errno.EACCES, "no")

    monkeypatch.setattr(os, "remove", refuse)
    for _attempt in range(1 if worked else 2):
        assert _place(tmp_path, "move", "a", "b") == "a"
        assert os.listdir(library) == ["a"] and (library / "a").read_bytes() == b"book"
        assert book.exists() is not worked


@pytest.mark.parametrize("change", ["replaced", "removed"])
@pytest.mark.parametrize("how, has", [("move", None), ("move", b"book"), ("softlink", None)])
def test_another_program_changes_the_library_file(tmp_path, book, monkeypatch, how, change, has):
    """The download is not given up for a file that is no longer there, and the other program's file stays."""
    placed, other = tmp_path / "library" / "a", tmp_path / "other"
    other.write_bytes(b"another book")

    def interfere():
        if change == "replaced":
            os.replace(other, placed)
        else:
            placed.unlink()

    if has:
        placed.write_bytes(has)

        def same_book(_source, _path):
            interfere()
            return True
    else:
        same_book, publish = _same_book, placement._publish_if_free

        def publish_and_interfere(fresh, path):
            published = publish(fresh, path)
            interfere()
            return published

        monkeypatch.setattr(placement, "_publish_if_free", publish_and_interfere)

    def run():
        config = types.SimpleNamespace(FILE_OPTS=how)
        placement.place_under_free_name(str(book), str(placed.parent), ["a", "b"], same_book=same_book, config=config)

    if change == "removed":
        with pytest.raises(placement.PlacementError):
            run()
        assert os.listdir(placed.parent) == []
    else:
        run()
        assert placed.read_bytes() == b"another book"
    assert book.read_bytes() == b"book" and not book.is_symlink()


@pytest.mark.parametrize("replaced", [True, False])
def test_a_library_file_changed_during_the_comparison_keeps_the_download(tmp_path, book, replaced):
    placed = tmp_path / "library" / "a"
    placed.write_bytes(b"book")

    def compare(source, path):
        before = os.stat(path)
        time.sleep(0.05)
        changed = tmp_path / "library" / "new" if replaced else placed
        changed.write_bytes(b"cook")
        os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(changed, placed)
        return True

    config = types.SimpleNamespace(FILE_OPTS="move")
    placement.place_under_free_name(str(book), str(placed.parent), ["a"], same_book=compare, config=config)
    assert book.read_bytes() == b"book"
    assert placed.read_bytes() == b"cook"


@pytest.mark.parametrize("how", ["move", "softlink"])
def test_a_disk_that_numbers_files_by_name_finishes_the_download(tmp_path, book, monkeypatch, how):
    stat = os.stat

    def by_name(path, **options):
        found = list(stat(path, **options))
        found[1] = hash(str(path))
        return os.stat_result(found)

    monkeypatch.setattr(os, "stat", by_name)
    assert _place(tmp_path, how, "a") == "a"
    monkeypatch.undo()
    assert (tmp_path / "library" / "a").read_bytes() == b"book"
    assert book.is_symlink() if how == "softlink" else not book.exists()


def test_a_library_file_that_cannot_be_checked_keeps_the_download(tmp_path, book, monkeypatch):
    stat = os.stat

    def unreadable(path, **options):
        if path == str(tmp_path / "library" / "a"):
            raise OSError(errno.EIO, "I/O error")
        return stat(path, **options)

    monkeypatch.setattr(os, "stat", unreadable)
    assert _place(tmp_path, "move", "a") == "a"
    monkeypatch.undo()
    assert book.read_bytes() == (tmp_path / "library" / "a").read_bytes() == b"book"


def test_a_download_that_has_gone_during_the_move_is_imported(tmp_path, book, monkeypatch):
    remove = os.remove

    def gone(path):
        remove(path)
        if path == str(book):
            raise FileNotFoundError(errno.ENOENT, "gone")

    monkeypatch.setattr(os, "remove", gone)
    assert _place(tmp_path, "move", "a") == "a"
    assert (tmp_path / "library" / "a").read_bytes() == b"book"


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
def test_the_next_attempt_finishes_the_download(tmp_path, book, how):
    """The attempt before was stopped when the library had the file already."""
    placed = tmp_path / "library" / "a"
    os.link(book, placed)

    assert _place(tmp_path, how, "a", "b") == "a"

    assert os.listdir(tmp_path / "library") == ["a"] and placed.read_bytes() == b"book" and not placed.is_symlink()
    assert os.path.lexists(book) is (how != "move") and book.is_symlink() is (how == "softlink")


@pytest.mark.parametrize("how", ["move", "softlink"])
def test_a_library_file_imported_from_its_own_folder_stays(tmp_path, book, how):
    placed = tmp_path / "library" / "a"
    book.rename(placed)
    (tmp_path / "also").symlink_to(tmp_path / "library")
    config = types.SimpleNamespace(FILE_OPTS=how)
    for folder in ("library", "also"):
        placement.place_under_free_name(
            str(tmp_path / folder / "a"), str(tmp_path / "library"), ["a"], same_book=_same_book, config=config
        )
        assert placed.read_bytes() == b"book" and not placed.is_symlink()


def test_a_library_file_seen_as_two_files_is_not_removed(tmp_path, book, monkeypatch):
    """Two mounts of one folder can hide that both paths are the same file."""
    placed = tmp_path / "library" / "a"
    book.rename(placed)
    (tmp_path / "also").symlink_to(tmp_path / "library")
    monkeypatch.setattr(placement, "is_same_file", lambda *_paths: False)
    config = types.SimpleNamespace(FILE_OPTS="move")
    placement.place_under_free_name(
        str(tmp_path / "also" / "a"), str(tmp_path / "library"), ["a"], same_book=_same_book, config=config
    )
    assert os.listdir(tmp_path / "library") == ["a"] and placed.read_bytes() == b"book"


def _tagged(path, tags, pages=b"page" * 500):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("001.jpg", pages)
        archive.writestr("ComicInfo.xml", tags)
    return path.read_bytes()


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
@pytest.mark.parametrize("name", ["Example v05.cbz", "Example v05 (2004).cbz"])
def test_the_same_book_with_other_tags_changes_neither_the_library_nor_a_download(tmp_path, renaming, how, name):
    runtime.current().config.FILE_OPTS = how
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    library_has = _tagged(first / "Example v05.cbz", "first")
    download_has = _tagged(second / name, "second")

    _import(first, tmp_path)
    _import(second, tmp_path)

    books = {path.name: path.read_bytes() for path in (tmp_path / "manga").rglob("*.cbz")}
    assert books == {"Example v05.cbz": library_has}
    if how == "move":
        assert not (second / name).exists()
    else:
        assert (first / "Example v05.cbz").read_bytes() == library_has
        assert (second / name).read_bytes() == download_has


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
@pytest.mark.parametrize("where", ["", "sub"])
def test_new_tags_reach_a_file_imported_from_its_own_place(tmp_path, renaming, how, where):
    """Only from that very place: the same name in a subfolder can be another book."""
    runtime.current().config.FILE_OPTS = how
    folder = tmp_path / "manga" / "Example"
    (folder / where).mkdir(parents=True, exist_ok=True)
    _set(comics, ComicLocation=str(folder))
    _tagged(folder / where / "Example v05.cbz", "none")
    if where:
        other = _tagged(folder / "Example v05.cbz", "none", b"another book" * 50)

    _import(folder / where, tmp_path, tag_file=_to_cbz(tmp_path, "new tags"))

    if where:
        assert (folder / "Example v05.cbz").read_bytes() == other
    else:
        with zipfile.ZipFile(folder / "Example v05.cbz") as archive:
            assert archive.read("ComicInfo.xml") == b"new tags"
        assert _library_files(tmp_path) == ["Example v05.cbz"]


def test_a_damaged_library_file_does_not_count_as_the_book(tmp_path, renaming):
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    damaged = bytearray(_tagged(folder / "Example v05.cbz", "tags"))
    damaged[200] ^= 255
    (folder / "Example v05.cbz").write_bytes(damaged)
    download = tmp_path / "download"
    download.mkdir()
    good = _tagged(download / "Example v05 (2004).cbz", "tags")

    _import(download, tmp_path)

    assert {path.name: path.read_bytes() for path in folder.iterdir()} == {
        "Example v05.cbz": bytes(damaged),
        "Example v05 (2004).cbz": good,
    }


def test_a_copy_that_cannot_be_cleaned_up_is_not_placed_twice(tmp_path, book, monkeypatch):
    monkeypatch.setattr(os, "remove", MagicMock(side_effect=PermissionError(errno.EACCES, "no")))

    assert _place(tmp_path, "copy", "a", "b") == "a"
    assert not (tmp_path / "library" / "b").exists()


def test_a_name_that_cannot_be_checked_is_not_taken(tmp_path, book, monkeypatch):
    placed, lstat = tmp_path / "library" / "a", os.lstat
    placed.write_bytes(b"another book")

    def unreadable(path, **options):
        if str(path) == str(placed):
            raise OSError(errno.EIO, "I/O error")
        return lstat(path, **options)

    monkeypatch.setattr(os, "link", MagicMock(side_effect=OSError(errno.EPERM, "no hard links")))
    monkeypatch.setattr(os, "lstat", unreadable)
    with pytest.raises(OSError):
        _place(tmp_path, "move", "a")
    assert placed.read_bytes() == b"another book" and book.read_bytes() == b"book"


def test_a_hardlink_the_disk_refuses_does_not_become_a_copy(tmp_path, book, monkeypatch):
    monkeypatch.setattr(os, "link", MagicMock(side_effect=PermissionError(errno.EPERM, "no hard links")))
    with pytest.raises(PermissionError):
        _place(tmp_path, "hardlink", "a")
    assert os.listdir(tmp_path / "library") == []


def test_an_unknown_file_operation_places_nothing(tmp_path, book):
    with pytest.raises(placement.PlacementError):
        _place(tmp_path, "hardlnk", "a")
    assert os.listdir(tmp_path / "library") == []


@pytest.mark.parametrize("letter", ["x", "\u4e00"])
@pytest.mark.parametrize(
    "rest",
    [
        " v15",
        ".Vol.15",
        "_015",
        " v15 (2004) [Grp]",
        " v05-06 (Digital)",
        " c012 - c015",
        " v02 c012.5 (2004)",
        " v15 - 100 Ways",
        " v05 - The Rest of Ch 3 Story",
    ],
)
def test_a_shortened_name_reads_like_the_whole_one(letter, rest):
    series = letter * ((250 - len(rest)) // len(letter.encode()))
    name = postprocess_pipeline._another_name(series + rest + ".pdf", 12)

    start = name.removesuffix(rest + " (another file 12).pdf")
    assert start and series.startswith(start) and 250 < len(name.encode()) <= 255
    whole = parse_manga_filename(series + rest + ".pdf", series_name=series) or {}
    short = parse_manga_filename(name, series_name=start) or {}
    for key in ("volume_number", "chapter_number"):
        assert short.get(key) == whole.get(key)


@pytest.mark.parametrize(
    "stem", ["Example v15 - " + "Title " * 39, "Example v1" + "-2" * 118, "v15 " + "x" * 240, "x" * 250]
)
def test_a_long_name_without_a_long_series_loses_its_end(stem):
    name = postprocess_pipeline._another_name(stem + ".pdf", 1)
    assert name == stem[: 255 - len(" (another file).pdf")] + " (another file).pdf"


def test_a_library_file_that_cannot_be_read_is_left_alone(tmp_path, book):
    (tmp_path / "library" / "a").write_bytes(b"?")
    config = types.SimpleNamespace(FILE_OPTS="copy")
    same_book = MagicMock(side_effect=PermissionError(errno.EACCES, "no"))

    path, _placed = placement.place_under_free_name(
        str(book), str(tmp_path / "library"), ["a", "b"], same_book=same_book, config=config
    )

    assert os.path.basename(path) == "b" and (tmp_path / "library" / "a").read_bytes() == b"?"


def test_a_link_that_reports_an_error_is_not_made_twice(tmp_path, book, monkeypatch):
    link = os.link

    def link_and_fail(source, target):
        link(source, target)
        raise FileExistsError(errno.EEXIST, "repeated by the network")

    monkeypatch.setattr(os, "link", link_and_fail)
    assert _place(tmp_path, "copy", "a", "b") == "a"
    assert os.listdir(tmp_path / "library") == ["a"]


def test_a_book_removed_from_the_first_name_costs_no_other(tmp_path, renaming):
    for number, name in enumerate(("Example v05 (2004)", "Example v05", "Example v05", "Example v05 (another file)")):
        download = tmp_path / ("download%d" % number)
        download.mkdir()
        (download / (name + ".pdf")).write_bytes(b"book %d" % number)
        if number == 2:
            (tmp_path / "manga" / "Example" / "Example v05.pdf").unlink()
        _import(download, tmp_path)

    books = {path.name: path.read_bytes() for path in (tmp_path / "manga").rglob("*.pdf")}
    assert books == {
        "Example v05.pdf": b"book 2",
        "Example v05 (another file).pdf": b"book 1",
        "Example v05 (another file) (another file).pdf": b"book 3",
    }


def test_only_an_old_unfinished_copy_is_removed(tmp_path, renaming, monkeypatch):
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    unfinished, a_book = ".comicarr-import-" + "0a" * 16, ".comicarr-import-.pdf"
    (folder / unfinished).write_bytes(b"%PD")
    (folder / a_book).write_bytes(b"%PDF")
    _import(_download(tmp_path, "Example v05 (2004).pdf"), tmp_path)
    assert _library_files(tmp_path) == sorted([a_book, unfinished, "Example v05.pdf"])

    later = time.time() + 2 * 86400
    monkeypatch.setattr(time, "time", lambda: later)
    placement._remove_unfinished_copies(str(folder))
    assert _library_files(tmp_path) == [a_book, "Example v05.pdf"]


def test_a_folder_that_cannot_be_listed_still_gets_the_book(tmp_path, book, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", MagicMock(side_effect=PermissionError(errno.EACCES, "no")))
        assert _place(tmp_path, "move", "a") == "a"
    assert os.listdir(tmp_path / "library") == ["a"]


@pytest.mark.parametrize("how", ["move", "copy", "softlink"])
def test_a_file_system_without_hard_links_gets_the_new_name(tmp_path, renaming, monkeypatch, how):
    runtime.current().config.FILE_OPTS = how
    monkeypatch.setattr(os, "link", MagicMock(side_effect=PermissionError(errno.EPERM, "no hard links")))

    _import(_download(tmp_path, "Example v05 (2004).pdf"), tmp_path)

    assert _library_files(tmp_path) == ["Example v05.pdf"]


@pytest.mark.parametrize("title", ["", " - " + "N" * 230])
def test_a_softlinked_download_points_to_the_renamed_file(tmp_path, renaming, title):
    runtime.current().config.FILE_OPTS = "softlink"
    name = "Example v05%s (2004).pdf" % title
    download = _download(tmp_path, name)

    _import(download, tmp_path)

    assert os.listdir(download) == [name]
    assert os.readlink(download / name) == str(tmp_path / "manga" / "Example" / "Example v05.pdf")


@pytest.mark.parametrize("name", [".hack v05 (2004).pdf", "hack v05 (2004).pdf"])
def test_a_new_name_that_would_be_hidden_is_not_used(tmp_path, renaming, name):
    (tmp_path / "manga" / "Series").mkdir(parents=True)
    _set(comics, ComicName=".hack", ComicLocation=str(tmp_path / "manga" / "Series"))

    _import(_download(tmp_path, name), tmp_path)

    assert _library_files(tmp_path) == [name]


def test_a_new_name_that_is_too_long_is_not_used(tmp_path, renaming):
    _chapter_series()
    (tmp_path / "manga" / "Series").mkdir(parents=True)
    _set(comics, ComicName="Example" + "x" * 250, ComicLocation=str(tmp_path / "manga" / "Series"))

    _import_chapter(_download(tmp_path, "Chapter 12 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == ["Chapter 12 (2004).cbz"]
    assert _rows(issues)[0]["Status"] == "Downloaded"


def test_long_releases_called_like_the_new_name_are_all_kept(tmp_path, renaming):
    series = "Example " + "x" * 236
    folder = tmp_path / "manga" / "Series"
    folder.mkdir(parents=True)
    _set(comics, ComicName=series, ComicLocation=str(folder))

    for number in range(3):
        download = tmp_path / ("download%d" % number)
        download.mkdir()
        (download / (series + " v05.pdf")).write_bytes(b"book %d" % number)
        _import(download, tmp_path)

    names = _library_files(tmp_path)
    assert sorted((folder / name).read_bytes() for name in names) == [b"book 0", b"book 1", b"book 2"]
    assert (folder / (series + " v05.pdf")).read_bytes() == b"book 0"
    assert all(" v05" in name and len(os.fsencode(name)) <= 255 for name in names)


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
@pytest.mark.parametrize("name", ["Example v05", "Example v05 (2004)", "Example v05 Deluxe", "scrambled"])
def test_different_books_with_one_file_name_are_all_kept(tmp_path, renaming, how, name):
    runtime.current().config.FILE_OPTS = how
    folders = [tmp_path / ("download%d" % number) for number in range(4)]
    for number, folder in enumerate(folders):
        folder.mkdir()
        (folder / (name + ".pdf")).write_bytes(b"book %d" % number)
        _import(folder, tmp_path)
    for folder in folders if how in ("copy", "hardlink") else []:
        _import(folder, tmp_path)

    books = {path.name: path.read_bytes() for path in (tmp_path / "manga").rglob("*.pdf")}
    assert sorted(books.values()) == [b"book 0", b"book 1", b"book 2", b"book 3"]
    base = "Example v05" if name == "scrambled" else name
    assert books[base + ".pdf" if "Deluxe" in name else "Example v05.pdf"] == b"book 0"
    assert {base + " (another file).pdf", base + " (another file 2).pdf"} < set(books)


def test_a_number_other_than_the_matched_one_keeps_the_name():
    series = dict(_rows(comics)[0])

    assert _says_only("Example v05", series, volume="5") and _says_only("Example c012", series, chapter=12.0)
    assert not _says_only("Example v05", series, volume="6")
    assert not _says_only("Example c012", series, chapter=13.0)


def test_a_chapter_that_matches_no_issue_keeps_its_name(tmp_path, renaming):
    _chapter_series()

    _import_chapter(_download(tmp_path, "Example c013 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == ["Example c013 (2004).cbz"]


def test_a_series_name_in_its_file_name_spelling_is_renamed(tmp_path, renaming):
    _set(comics, ComicName="Pok\u00e9mon", ComicName_Filesafe="Pokemon")

    _import(_download(tmp_path, "Pokemon v05 (2004).cbz"), tmp_path)

    assert _library_files(tmp_path) == ["Pokemon v05.cbz"]


def test_a_file_that_vanishes_does_not_stop_the_others(tmp_path, renaming):
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    (folder / "Example v04.pdf").write_bytes(b"the volume the library has")
    download = _download(tmp_path, "Example v04 (2004).pdf", "Example v05 (2004).pdf")

    def tag(_folder, issueid=None, filename=None):
        (download / "Example v04 (2004).pdf").unlink(missing_ok=True)
        return filename

    _set(issues, Status="Wanted")
    with get_engine().begin() as conn:
        conn.execute(
            issues.insert().values(**dict(_rows(issues)[0], IssueID="i4", Issue_Number="4", Int_IssueNumber=4000))
        )

    _import(download, tmp_path, tag_file=tag)

    assert _library_files(tmp_path) == ["Example v04.pdf", "Example v05.pdf"]


def _zip(path, *entries):
    with zipfile.ZipFile(path, "w") as book:
        for name in entries:
            book.writestr(name, b"" if name.endswith("/") else b"page")


def test_the_same_pages_packed_differently_are_one_book(tmp_path):
    _zip(tmp_path / "a.cbz", "pages/", "pages/1.jpg", "ComicInfo.xml")
    _zip(tmp_path / "b.cbz", "pages/1.jpg")
    _zip(tmp_path / "c.cbz", "ComicInfo.xml")
    _zip(tmp_path / "d.cbz", "ComicInfo.xml", "pages/")

    assert _same_book(tmp_path / "a.cbz", tmp_path / "b.cbz")
    # Without pages only identical files are one book.
    assert _same_book(tmp_path / "c.cbz", tmp_path / "c.cbz")
    assert not _same_book(tmp_path / "c.cbz", tmp_path / "d.cbz")


@pytest.mark.parametrize("how", ["move", "copy", "hardlink", "softlink"])
@pytest.mark.parametrize("has", [b"%PDF-1.4", b"another book", None])
def test_a_failed_import_changes_nothing_and_can_be_repeated(tmp_path, renaming, monkeypatch, how, has):
    runtime.current().config.FILE_OPTS = how
    download = _download(tmp_path, "Example v05 (2004).pdf")
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    if has:
        (folder / "Example v05.pdf").write_bytes(has)
    before = _library_files(tmp_path)

    with monkeypatch.context() as patch:
        for step in ("link", "rename", "replace"):
            patch.setattr(os, step, MagicMock(side_effect=OSError(errno.EIO, "I/O error")))
        patch.setattr(placement, "_renamed_if_free", MagicMock(return_value=False))
        _import(download, tmp_path)
    assert _library_files(tmp_path) == before
    if how == "move" and has == b"%PDF-1.4":  # Only the download had to be removed.
        assert not (download / "Example v05 (2004).pdf").exists()
        return
    assert (download / "Example v05 (2004).pdf").read_bytes() == b"%PDF-1.4"

    _import(download, tmp_path)
    placed = {path.name: path.read_bytes() for path in folder.iterdir()}
    kept = {"Example v05.pdf": has, "Example v05 (2004).pdf": b"%PDF-1.4"}
    assert placed == (kept if has == b"another book" else {"Example v05.pdf": b"%PDF-1.4"})


@pytest.mark.parametrize("step", ["symlink", "replace"])
def test_a_softlink_that_cannot_be_made_leaves_the_download(tmp_path, renaming, monkeypatch, step):
    runtime.current().config.FILE_OPTS = "softlink"
    monkeypatch.setattr(os, step, MagicMock(side_effect=OSError(errno.EIO, "I/O error")))
    download = _download(tmp_path, "Example v05 (2004).pdf")

    for _attempt in range(2):
        _import(download, tmp_path)

        assert os.listdir(download) == ["Example v05 (2004).pdf"]
        assert (download / "Example v05 (2004).pdf").read_bytes() == b"%PDF-1.4"
        assert _library_files(tmp_path) == ["Example v05.pdf"]
        assert (_rows(issues)[0]["Status"], _rows(issues)[0]["Location"]) == ("Downloaded", "Example v05.pdf")


def test_an_archive_that_cannot_be_read_is_not_imported(tmp_path, renaming):
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    download = _download(tmp_path, "Example v05 (2004).cbz")
    with zipfile.ZipFile(folder / "Example v05.cbz", "w") as book:
        book.writestr("001.jpg", b"the volume the library has" * 50)
    with zipfile.ZipFile(download / "Example v05 (2004).cbz", "w") as book:
        book.writestr("\u00e9.jpg", b"page")
    broken = (download / "Example v05 (2004).cbz").read_bytes().replace("\u00e9".encode(), b"\xff\xff")
    (download / "Example v05 (2004).cbz").write_bytes(broken)

    _import(download, tmp_path)

    assert _library_files(tmp_path) == ["Example v05.cbz"]
    assert _rows(issues)[0]["Status"] != "Downloaded"


def test_a_download_folder_named_like_the_series_folder_is_renamed(tmp_path, renaming):
    (tmp_path / "manga" / "Example").mkdir(parents=True)
    _set(comics, ComicLocation=str(tmp_path / "manga" / "Example"))
    folder = tmp_path / "manga" / "Example downloads"
    folder.mkdir()
    (folder / "Example v05 (2004).pdf").write_bytes(b"volume")

    _import(folder, tmp_path)

    assert (tmp_path / "manga" / "Example" / "Example v05.pdf").exists()


@pytest.mark.parametrize("how", ["copy", "hardlink"])
@pytest.mark.parametrize("tags", ["same", "new"])
def test_a_second_pass_over_the_same_download_leaves_one_file(tmp_path, renaming, how, tags):
    runtime.current().config.FILE_OPTS = how
    folder = _download(tmp_path)
    download = folder / "Example.v05.2004.Digital.Group.cbz"

    for number in range(2):
        with zipfile.ZipFile(tmp_path / "made.cbz", "w") as book:
            book.writestr("001.jpg", b"page")
            book.writestr("ComicInfo.xml", "tagged %s" % (number if tags == "new" else ""))
        os.replace(tmp_path / "made.cbz", download)
        _import(folder, tmp_path)

    assert _library_files(tmp_path) == ["Example v05.cbz"]


@pytest.mark.parametrize("how", ["copy", "hardlink", "move"])
def test_a_file_in_the_series_folder_keeps_its_name(tmp_path, renaming, how):
    runtime.current().config.FILE_OPTS = how
    folder = tmp_path / "manga" / "Example"
    folder.mkdir(parents=True)
    _set(comics, ComicLocation=str(folder))
    (folder / "Example v05 (2004) (Digital).cbz").write_bytes(b"%PDF-1.4")

    _import(folder, tmp_path)

    assert _library_files(tmp_path) == ["Example v05 (2004) (Digital).cbz"]
    assert _rows(issues)[0]["Status"] == "Downloaded"


def test_the_name_ends_in_the_extension_the_tagger_left(tmp_path, renaming):
    def to_cbz(_folder, issueid=None, filename=None):
        target = tmp_path / "cache" / "Example.v05.2004.Digital.Group.cbz"
        target.parent.mkdir()
        target.write_bytes(b"tagged")
        return str(target)

    _import(_download(tmp_path, "Example.v05.2004.Digital.Group.cbr"), tmp_path, tag_file=to_cbz)

    assert _library_files(tmp_path) == ["Example v05.cbz"]


def test_lowercase_filenames_applies_to_a_renamed_volume(tmp_path, renaming):
    runtime.current().config.LOWERCASE_FILENAMES = True

    _import(_download(tmp_path, RELEASES[0] + ".pdf"), tmp_path)

    assert _library_files(tmp_path) == ["example v05.pdf"]
