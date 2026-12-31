#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Which release names count as one manga chapter, through the search itself.

The queries "<series> c023" and "<series> chapter 023" were compared with the
release's series name, so "Example Manga c023 (2026)" was refused as another
series by Automatic and Interactive search.
"""

import types
from xml.sax.saxutils import escape

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from comicarr.app.common import configured
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import issues, metadata
from comicarr.app.manga.parse import parse_in_series_context
from comicarr.app.search import engine as search
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import EvaluationSession
from comicarr.app.series import service as series_service

INDEXER = ("indexer", "https://indexer.test", "0", "key", "0#7030")


@pytest.fixture
def ask(monkeypatch):
    """Search one chapter on an indexer that answers every query with one release."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "pack_issueids_dont_queue", {})
    config = types.SimpleNamespace(
        IGNORE_SEARCH_WORDS=[],
        USE_MINSIZE=False,
        USE_MAXSIZE=False,
        IGNORE_COVERS=False,
        ANNUALS_ON=False,
        READ2FILENAME=False,
        ENABLE_TORRENTS=False,
        ENABLE_RSS=False,
        ENABLE_TORRENT_SEARCH=False,
        SEARCH_DELAY=None,
        USENET_RETENTION=None,
        SNATCHED_HAVETOTAL=False,
    )
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(search, "_indexer_cooldowns", {})
    monkeypatch.setattr(search, "last_run_check", lambda **kwargs: {})
    monkeypatch.setattr(search, "check_the_search_delay", lambda *args: 0)
    monkeypatch.setattr(search, "_honour_search_delay", lambda *args, **kwargs: None)
    monkeypatch.setattr(search_service, "block_provider_check", lambda *args, **kwargs: False)
    monkeypatch.setattr(series_service, "get_issue_title", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        search,
        "provider_order",
        lambda initial_run=False, comic_id=None: {
            "prov_order": ["newznab"],
            "torznab_info": [],
            "newznab_info": [{"provider": "newznab", "info": INDEXER}],
            "totalproviders": 1,
        },
    )
    # The verdict is what counts here; nothing is sent to a download client.
    monkeypatch.setattr(search, "verification", lambda matches, is_info: None)

    def run(
        title, series="Example Manga", number="23", volume=None, chapter=True, packs=False, review=False, book=False
    ):
        config.ENABLE_TORRENT_SEARCH = packs
        with engine.begin() as conn:
            conn.execute(issues.delete())
            conn.execute(
                issues.insert(),
                [
                    {
                        "IssueID": "wanted" if n == number else "i%s" % n,
                        "ComicID": "md-1",
                        "Issue_Number": n,
                        "ChapterNumber": n if chapter else None,
                        "VolumeNumber": volume,
                        "Int_IssueNumber": configured.issuedigits(n),
                        "Status": "Wanted",
                    }
                    for n in {number, "24", "25"}
                ],
            )
        body = (
            '<rss version="2.0"><channel><title>i</title><item><title>%s</title>'
            '<guid isPermaLink="true">https://indexer.test/details/1</guid><link>https://indexer.test/getnzb/1.nzb</link>'
            "<pubDate>Wed, 24 Jun 2026 12:00:00 +0000</pubDate>"
            '<enclosure url="https://indexer.test/getnzb/1.nzb" length="50000000" type="application/x-nzb"/>'
            "</item></channel></rss>"
        ) % escape(title)

        def get(url, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response._content = body.encode()
            return response

        monkeypatch.setattr(search, "get_http_session", lambda **kwargs: types.SimpleNamespace(get=get))
        evaluator = EvaluationSession(review=review)
        verdicts = []
        evaluate = evaluator.evaluate

        def observe(entries, is_info=None, **kwargs):
            batch = evaluate(entries, is_info, **kwargs)
            verdicts.extend((is_info, evaluation.verdict["reason_code"]) for evaluation in batch.evaluations)
            return batch

        monkeypatch.setattr(evaluator, "evaluate", observe)
        search._search_init(
            series,
            number,
            "2026",
            "2020",
            None,
            "2026-06-20",
            "2026-06-20",
            "wanted",
            ComicID="md-1",
            booktype="Manga",
            content_type="manga",
            chapter_number=None if book else number,
            volume_number=number if book else None,
            allow_packs=packs,
            manual=review,
            manualsearch=True,
            evaluator=evaluator,
        )
        # The scheduled RSS pass builds its own description of the item, without the query names.
        rss = dict(verdicts[0][0], ComicName=series, RSS="yes")
        rss.pop("manga_chapter_target", None)
        entry = {
            "title": title,
            "link": "https://indexer.test/getnzb/1.nzb",
            "pubdate": "Wed, 24 Jun 2026 12:00:00 +0000",
            "length": "50000000",
            "site": "indexer",
            "pack": False,
        }
        rss_reason = EvaluationSession().evaluate([entry], rss).evaluations[0].verdict["reason_code"]
        reasons = {reason for _info, reason in verdicts}
        assert reasons == {rss_reason}, "every query and RSS give one verdict"
        return rss_reason, evaluator

    return run


@pytest.mark.parametrize(
    "title",
    [
        "Example Manga c023",
        "Example Manga c023 (2026) (Digital) (Group)",
        "Example Manga c.023 (2026)",
        "Example Manga ch023 (2026)",
        "Example Manga ch 23 (2026)",
        "Example Manga Ch. 23",
        "Example Manga chapter 023 (2026) (Digital)",
        "Example Manga - Chapter 23",
        "Example Manga (c023) (2026)",
        "[Group] Example Manga - c023 [EN]",
        "[Group] Example Manga - Chapter 23 [f]",
        "Example.Manga.c023.2026.Digital.Group",
        "Example_Manga_c023_(2026)",
        "Example Manga c023v2 (2026)",
        "Example Manga (2020) c023 (2026)",
        "Example Manga c023 - The Long Night (2026)",
        "Example Manga c023 - 100 Nights (2026)",
        "Example Manga v01 c023 (2026)",
    ],
)
def test_a_chapter_release_is_accepted_and_imports_as_that_chapter(ask, title):
    assert ask(title)[0] == "accepted.issue"
    assert parse_in_series_context("%s.cbz" % title, series_name="Example Manga")["chapter_number"] == 23


@pytest.mark.parametrize(
    ("title", "reason"),
    [
        ("Example Manga c022 (2026)", "rejected.issue_mismatch"),
        ("Example Manga c023.5 (2026)", "rejected.issue_mismatch"),
        ("Example Manga c230 (2026)", "rejected.issue_mismatch"),
        ("Example Manga 2 c023 (2026)", "rejected.series_mismatch"),
        ("Example Manga Season 2 c023", "rejected.series_mismatch"),
        ("Example Manga Gaiden c023 (2026)", "rejected.series_mismatch"),
        ("Example Manga - Side Story c023 (2026)", "rejected.series_mismatch"),
        ("The Other Example Manga c023 (2026)", "rejected.series_mismatch"),
        ("Example Manga 001 - C23 Boom (2026)", "rejected.series_mismatch"),
        ("Example Manga c023-025 (2026)", "rejected.series_mismatch"),
        ("Example Manga c023 & 025 (2026)", "rejected.series_mismatch"),
        ("Example Manga c023 (1998)", "rejected.year_mismatch"),
        ("Example Manga c023 v2 (2026)", "rejected.volume_mismatch"),
        ("Example Manga v03 c023 (2026)", "rejected.volume_mismatch"),
    ],
)
def test_another_release_is_still_refused(ask, title, reason):
    assert ask(title)[0] == reason


def test_a_volume_in_the_name_has_to_be_the_one_of_the_chapter(ask):
    for title in ("Example Manga v03 c023 (2026)", "Example Manga Vol. 3 Chapter 23", "Example Manga c023 (v03)"):
        assert ask(title, volume="3")[0] == "accepted.issue", title
        assert ask(title, volume="2")[0] == "rejected.volume_mismatch", title


def test_a_wanted_volume_is_not_a_chapter_of_the_same_number(ask):
    assert ask("Example Manga Ch. 23 (2026)", volume="23", chapter=False)[0] == "rejected.volume_mismatch"


def test_a_pack_of_chapters_still_needs_allow_packs(ask):
    assert ask("Example Manga c023-025 (2026)", packs=True)[0] == "accepted.pack"


@pytest.mark.parametrize(
    ("series", "title"),
    [
        ("Example No. 8", "Example No. 8 c023 (2026)"),
        ("Example Psycho 100", "Example Psycho 100 Ch.23"),
        ("Example!!", "Example!! c023 (2026)"),
        ("Example: Beyond Journey's End", "Example Beyond Journeys End c023 (2026)"),
        ("Tom & Jane", "Tom and Jane c023 (2026)"),
        ("Area C", "Area C c023 (2026)"),
    ],
)
def test_numbers_and_punctuation_in_a_series_name(ask, series, title):
    assert ask(title, series=series)[0] == "accepted.issue"


def test_a_lone_c_in_a_series_name_is_not_a_chapter(ask):
    assert ask("Area C 23 (2026)", series="Area C")[0] == "accepted.issue"


def test_interactive_search_lists_a_chapter_release_once(ask):
    """A grab needs one match, and three queries return the same release."""
    _reason, evaluator = ask("Example Manga c023 (2026)", review=True)
    assert [evaluation.verdict["accepted"] for evaluation in evaluator.evaluations] == [True]


def test_chapter_queries_of_a_name_with_exclamation_marks_stay_whole():
    terms = dict.fromkeys(["Example!! c023", "Example!! chapter 023"], "Example!!")
    names = search.gen_altnames("Example!!", "Other Name", None, "want")
    names = search.manga_chapter_altnames(names, "Example!!", terms)
    own = ["Example!!", "Example!! c023", "Example!! chapter 023"]
    assert [name["ComicName"] for name in names] == [*own, "Other Name", "Other Name c023"]


def test_two_alternate_titles_in_latin_letters_are_asked_as_a_chapter_too():
    own = dict.fromkeys(["Example c023", "Example chapter 023"], "Example")
    listed = [{"ComicName": n, "unaltered_ComicName": n} for n in ("Example", "\u4f8b", "First", "Second", "Third")]
    for _search_mode in ("rss", "api"):
        names = [entry["ComicName"] for entry in search.manga_chapter_altnames(listed, "Example", own)]
        assert names == ["Example", *list(own)[:2], "\u4f8b", "First", "First c023", "Second", "Second c023", "Third"]
    assert own["First c023"] == "First"


@pytest.mark.parametrize(
    "filename", ["Example Manga 2 ch023.cbz", "Other Manga ch023.cbz", "Example Manga ch023-025.cbz", "ch023.txt"]
)
def test_an_import_reads_no_chapter_from_another_name(filename):
    assert parse_in_series_context(filename, series_name="Example Manga") is None


def test_a_volume_series_keeps_its_reading():
    series = {"ComicID": "1", "ContentType": "manga", "ContentKindSetBy": "user"}
    context = {"bare_number_mode": "volumes", "release_names": True}
    assert parse_in_series_context("Example ch023.cbz", series=series, series_name="Example", context=context) is None
