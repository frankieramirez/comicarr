#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Evaluation contracts with the real filename parser and library database."""

from types import SimpleNamespace

import pytest
from feedparser import FeedParserDict as FeedEntry
from sqlalchemy import create_engine

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.search import interactive
from comicarr.app.search.evaluation import EvaluationSession
from comicarr.app.search.evaluation_handoff import handoff_matches
from comicarr.app.search.interactive_sessions import provider_item_digest


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///%s" % (tmp_path / "library.db"))
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "pack_issueids_dont_queue", {})
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            USE_MINSIZE=False,
            MINSIZE="10",
            USE_MAXSIZE=False,
            MAXSIZE="1000",
            IGNORE_COVERS=False,
            ANNUALS_ON=False,
            READ2FILENAME=False,
            ENABLE_TORRENTS=False,
        ),
    )
    with engine.begin() as conn:
        conn.execute(
            issues.insert(),
            [
                {
                    "IssueID": f"i{number}",
                    "ComicID": "series-1",
                    "Issue_Number": str(number),
                    "Int_IssueNumber": number * 1000,
                    "Status": "Downloaded" if number == 3 else "Wanted",
                }
                for number in (1, 2, 3)
            ],
        )
    yield engine
    engine.dispose()


def info(**overrides):
    values = {
        "ComicName": "Example Series",
        "nzbprov": "DDL(GetComics)",
        "RSS": "no",
        "UseFuzzy": "1",
        "StoreDate": "2024-01-01",
        "IssueDate": "2024-01-01",
        "digitaldate": "0000-00-00",
        "booktype": "Print",
        "ignore_booktype": False,
        "SeriesYear": "2024",
        "ComicVersion": None,
        "IssDateFix": "no",
        "ComicYear": "2024",
        "IssueID": "i1",
        "ComicID": "series-1",
        "IssueNumber": "1",
        "manual": True,
        "newznab_host": None,
        "torznab_host": None,
        "oneoff": False,
        "tmpprov": "DDL(GetComics)",
        "SARC": None,
        "IssueArcID": None,
        "cmloopit": 3,
        "findcomiciss": "1",
        "intIss": 1000,
        "chktpb": 0,
        "allow_packs": True,
        "provider_stat": {"type": "DDL", "id": 200, "active": True, "hits": 0},
    }
    values.update(overrides)
    return values


def entry(identity="11", **overrides):
    values = {
        "title": "Example Series 001 (2024)",
        "filename": "Example Series 001 (2024)",
        "link": f"https://provider.invalid/{identity}?apikey=private-key",
        "pubdate": "Wed, 10 Jan 2024 12:00:00 +0000",
        "length": "104857600",
        "site": "DDL(GetComics)",
        "id": identity,
        "pack": False,
        "size": "100M",
    }
    values.update(overrides)
    return values


def pack(identity="pack-1"):
    return entry(
        identity,
        title="Example Series 001-003 (2024)",
        pack=True,
        issues="1-3",
        series="Example Series",
        gc_booktype="issue",
        year="2024",
    )


def test_automatic_and_review_share_real_parser_verdicts():
    automatic = EvaluationSession().evaluate([entry()], info(manual=False))
    review = EvaluationSession(review=True).evaluate([entry()], info(manual=True))
    assert automatic.evaluations[0].verdict["accepted"] is True
    assert automatic.evaluations[0].as_dict() == review.evaluations[0].as_dict()
    assert "private-key" not in repr(review.evaluations[0])
    assert handoff_matches(automatic.selected)[0]["downloadit"] is True
    assert handoff_matches(review.selected)[0]["downloadit"] is False


def test_a_pack_that_is_downloading_keeps_its_claims(monkeypatch):
    """A slower provider can still list its own pack after another one was grabbed."""
    claims = runtime.current().pack_issueids_dont_queue
    monkeypatch.setattr(runtime.current(), "ddl_queued", {"grabbed"})
    claims.update({"i1": "grabbed", "i2": "finished"})
    EvaluationSession(review=True).evaluate([pack()], info())
    assert claims == {"i1": "grabbed", "i2": "pack-1"}


def test_pack_satisfaction_and_claim_timing_use_library_rows():
    target = {"entity_type": "issue", "entity_id": "i1", "issue_number": "1"}
    eligible = {
        ("issue", f"i{n}"): {"entity_type": "issue", "entity_id": f"i{n}", "issue_number": str(n)} for n in (1, 2)
    }
    session = EvaluationSession(review=True, searched_item=target, eligible=eligible)
    result = session.evaluate([pack()], info()).selected[0]
    assert result.verdict["reason_code"] == "accepted.pack"
    assert result.satisfies == list(eligible.values())
    # These claims historically happen during evaluation, before any handoff.
    assert runtime.current().pack_issueids_dont_queue == {"i1": "pack-1", "i2": "pack-1"}
    assert session.evaluations == [result]
    assert handoff_matches([result])[0]["pack_issuelist"]["valid"] is True


def test_duplicate_history_is_local_and_reset_per_batch():
    session = EvaluationSession(review=True)
    first = session.evaluate([entry(), entry()], info())
    assert [e.verdict["reason_code"] for e in first.evaluations] == ["accepted.issue", "blocked.duplicate"]
    # Preferred GetComics selection retains the preceding batch's history.
    assert session.evaluate([entry()], info(), prefer_pack=False).selected == []
    assert len(EvaluationSession().evaluate([entry()], info(), prefer_pack=False).selected) == 1
    assert len(session.evaluate([entry()], info()).selected) == 1
    session.start_search()
    assert len(session.evaluate([entry()], info(), prefer_pack=False).selected) == 1


def test_getcomics_stops_consuming_after_first_preferred_match():
    def entries():
        yield pack()
        yield entry()
        raise AssertionError("Automatic selection consumed past the preferred release")

    selected = EvaluationSession().evaluate(entries(), info(), prefer_pack=False).selected
    assert selected[0].verdict["reason_code"] == "accepted.issue"


def test_review_materializes_and_evaluates_every_getcomics_entry():
    consumed = []

    def entries():
        for candidate in [pack(), entry("12"), entry("13")]:
            consumed.append(candidate["id"])
            yield candidate

    session = EvaluationSession(review=True)
    selected = session.evaluate(entries(), info(), prefer_pack=False).selected
    assert consumed == ["pack-1", "12", "13"]
    assert len(session.evaluations) == 3
    assert handoff_matches(selected)[0]["nzbid"] == "12"


def test_getcomics_automatic_uses_last_fallback_review_uses_first():
    automatic = EvaluationSession().evaluate([entry("12"), entry("13")], info(), prefer_pack=True)
    review = EvaluationSession(review=True).evaluate([entry("12"), entry("13")], info(), prefer_pack=True)
    assert handoff_matches(automatic.selected)[0]["nzbid"] == "13"
    assert handoff_matches(review.selected)[0]["nzbid"] == "12"


def test_reported_grab_overrides_accept_the_issue_and_keep_later_rejections():
    smallville = entry(title="Smallville - Alien 002 (2013) (Digital) (JK-Empire)")
    smallville_info = info(
        ComicName="Smallville: Alien",
        booktype="Digital",
        SeriesYear="2013",
        ComicYear="2013",
        IssueNumber="2",
        findcomiciss="2",
        intIss=2000,
        cmloopit=2,
        StoreDate="2013-01-01",
        IssueDate="2013-01-01",
    )
    rejected_format = EvaluationSession().evaluate([smallville], smallville_info).evaluations[0]
    accepted_format = (
        EvaluationSession(override_reason="rejected.book_type").evaluate([smallville], smallville_info).evaluations[0]
    )
    assert rejected_format.verdict["reason_code"] == "rejected.book_type"
    assert accepted_format.verdict["reason_code"] == "accepted.issue"
    assert handoff_matches([accepted_format])[0]["IssueNumber"] == "2"

    saga = entry(title="Saga 01 (2012) (Image Firsts Variant Cover) (Chairmen-Novus-HD)")
    saga_info = info(
        ComicName="Image Firsts: Saga",
        SeriesYear="2012",
        ComicYear="2012",
        IssueNumber="1",
        findcomiciss="1",
        intIss=1000,
        StoreDate="2012-01-01",
        IssueDate="2012-01-01",
    )
    rejected_series = EvaluationSession().evaluate([saga], saga_info).evaluations[0]
    accepted_series = (
        EvaluationSession(override_reason="rejected.series_mismatch").evaluate([saga], saga_info).evaluations[0]
    )
    assert rejected_series.verdict["reason_code"] == "rejected.series_mismatch"
    assert accepted_series.verdict["reason_code"] == "accepted.issue"
    assert handoff_matches([accepted_series])[0]["IssueNumber"] == "1"

    wrong_issue = dict(saga_info, IssueNumber="9", findcomiciss="9", intIss=9000, cmloopit=1)
    still_wrong = (
        EvaluationSession(override_reason="rejected.series_mismatch").evaluate([saga], wrong_issue).evaluations[0]
    )
    assert still_wrong.verdict["reason_code"] == "rejected.issue_mismatch"
    assert handoff_matches([still_wrong]) == []


def test_override_stays_local_and_bypasses_only_the_requested_reason():
    runtime.current().config.IGNORE_SEARCH_WORDS = ["REPACK"]
    runtime.current().config.USE_MAXSIZE = True
    runtime.current().config.MAXSIZE = "1"
    candidate = entry(title="Example Series 001 REPACK (2024)")
    normal = EvaluationSession().evaluate([candidate], info()).evaluations[0]
    overridden = EvaluationSession(override_reason="ignored.search_word").evaluate([candidate], info()).evaluations[0]
    assert normal.verdict["reason_code"] == "ignored.search_word"
    assert overridden.verdict["reason_code"] == "rejected.size_above_max"
    assert not overridden.verdict["accepted"]


@pytest.mark.parametrize("review", [False, True])
def test_failed_batch_stops_at_error_and_does_not_publish_partial_review(review):
    def entries():
        yield entry()
        yield {"title": "Malformed"}
        raise AssertionError("Batch continued after an evaluator exception")

    session = EvaluationSession(review=review)
    batch = session.evaluate(entries(), info())
    assert batch.evaluations[-1].exception is not None
    with pytest.raises(type(batch.evaluations[-1].exception)):
        _ = batch.selected
    assert session.evaluations == []


def test_review_preferred_selection_retains_structured_errors():
    session = EvaluationSession(review=True)
    result = session.evaluate([{"title": "Malformed"}, entry()], info(), prefer_pack=False)
    assert len(result.selected) == 1
    assert session.evaluations[0].exception is not None


@pytest.mark.parametrize("volume,accepted", [("7", True), ("8", False), ("107", False)])
def test_manga_volume_query_uses_series_name_and_book_number(volume, accepted):
    result = (
        EvaluationSession()
        .evaluate(
            [entry(title=f"One Piece v{int(volume):02d} (2014) (Digital)")],
            info(
                ComicName="One Piece v07",
                manga_match_name="One Piece",
                ComicVersion="v1",
                booktype="manga",
                IssueNumber="7",
                findcomiciss="7",
                intIss=7000,
                SeriesYear="1997",
                ComicYear="1997",
                StoreDate="2026-01-01",
                IssueDate="2026-01-01",
            ),
        )
        .evaluations[0]
    )
    assert result.verdict["accepted"] is accepted, result.verdict


@pytest.mark.parametrize("review,expected_count", [(False, 2), (True, 3)])
@pytest.mark.parametrize("priority", [False, None])
def test_getcomics_caller_uses_the_supplied_evaluation_session(monkeypatch, review, expected_count, priority):
    from comicarr.app.downloads.getcomics import GC

    runtime.current().config.PACK_PRIORITY = priority
    source = object.__new__(GC)
    source.search_format = ["%s %s"]
    source.query = {"comicname": "Example Series", "issue": "1", "year": "2024"}
    monkeypatch.setattr(source, "cookie_receipt", lambda: None)
    consumed = []

    def query(_queryline):
        for candidate in [pack(), entry("12"), entry("13")]:
            consumed.append(candidate["id"])
            yield candidate

    monkeypatch.setattr(source, "perform_search_queries", query)
    evaluator = EvaluationSession(review=review)
    selected = source.search(info(), evaluator=evaluator)
    assert handoff_matches(selected)[0]["nzbid"] == "12"
    assert len(consumed) == expected_count
    assert len(evaluator.evaluations) == (3 if review else 0)


def test_provider_search_collects_real_evaluations_without_handoff(monkeypatch):
    from comicarr.app.search import engine as search

    monkeypatch.setattr(search.rsscheck, "ddl_dbsearch", lambda *_args: {"entries": [entry()]})
    monkeypatch.setattr(search.rsscheck, "ddlrss_pack_detect", lambda *_args: None)
    monkeypatch.setattr(search, "searcher", lambda *_args, **_kwargs: pytest.fail("Review attempted handoff"))
    evaluator = EvaluationSession(review=True)
    result = search.NZB_SEARCH(
        "Example Series",
        "1",
        "2024",
        "2024",
        None,
        "2024-01-01",
        "2024-01-01",
        {"DDL(GetComics)": {"type": "DDL", "id": 200, "active": True, "hits": 0, "lastrun": 0}},
        0,
        "no",
        "i1",
        "1",
        RSS="yes",
        ComicID="series-1",
        cmloopit=3,
        manual=True,
        digitaldate="0000-00-00",
        booktype="Print",
        evaluator=evaluator,
    )
    assert result["status"] is False
    assert len(evaluator.evaluations) == 1
    assert evaluator.evaluations[0].verdict["accepted"] is True


def _scarlet_witch(title, **overrides):
    values = {
        "ComicName": "Scarlet Witch",
        "ComicVersion": "v4",
        "UseFuzzy": None,
        "IssueNumber": "2",
        "findcomiciss": "2",
        "intIss": 2000,
        "IssueID": "i2",
        "manual": False,
    }
    values.update(overrides)
    return EvaluationSession().evaluate([entry(title=title, filename=title)], info(**values)).evaluations[0].verdict


@pytest.mark.parametrize(
    "title,expected",
    [
        # #1643: scene names for modern runs carry no vN. The parser's default
        # v1 used to fail "Versions wrong" against the v4 series.
        ("Scarlet Witch 002 (2024) (Digital) (Shan-Empire)", "accepted.issue"),
        ("Scarlet Witch v4 002 (2024) (Digital)", "accepted.issue"),
        # Without a volume the year tells the runs apart.
        ("Scarlet Witch 002 (2016) (Digital)", "rejected.year_mismatch"),
        # A volume the name really states is still checked.
        ("Scarlet Witch v1 002 (2024) (Digital)", "rejected.volume_mismatch"),
        # No volume and no year: nothing ties it to the v4 run. (The "ch" in
        # "Witch 002" once read as a manga chapter, which reported a volume
        # mismatch; #1655 stopped that, and the missing year now decides.)
        ("Scarlet Witch 002 (Digital)", "rejected.year_mismatch"),
    ],
)
def test_release_without_a_volume_matches_a_later_run_by_year(title, expected):
    verdict = _scarlet_witch(title)
    assert verdict["reasons"][0]["code"] == expected, verdict


@pytest.mark.parametrize(
    "title,accepted",
    [
        ("Scarlet Witch 002 (2024) (Digital)", True),
        ("Scarlet Witch 002 (Digital)", True),
        ("Scarlet Witch v4 002 (2024) (Digital)", False),
    ],
)
def test_first_run_series_keeps_the_default_volume(title, accepted):
    verdict = _scarlet_witch(title, ComicVersion=None)
    assert verdict["accepted"] is accepted, verdict


def test_parser_marks_a_default_volume_as_implied():
    from comicarr.app.library import filechecker

    # The parser fills in v1 only for a non-issue book such as a manga
    # chapter. A plain issue name states no volume at all: "Witch 002" once
    # read as chapter 002 and got the filled-in v1 (#1643, #1655).
    implied = filechecker.FileChecker(
        file="Scarlet Witch ch 002 (2024) (Digital)", watchcomic="Scarlet Witch"
    ).listFiles()
    stated = filechecker.FileChecker(
        file="Scarlet Witch v1 002 (2024) (Digital)", watchcomic="Scarlet Witch"
    ).listFiles()
    plain = filechecker.FileChecker(file="Scarlet Witch 002 (2024) (Digital)", watchcomic="Scarlet Witch").listFiles()
    assert (implied["series_volume"], implied["series_volume_implied"]) == ("v1", True)
    assert (stated["series_volume"], stated["series_volume_implied"]) == ("v1", False)
    assert (plain["series_volume"], plain["series_volume_implied"], plain["booktype"]) == (None, False, "issue")


def _reason(title, name, number, year, series_year, version):
    values = {
        "ComicName": name,
        "ComicVersion": version,
        "UseFuzzy": None,
        "IssueNumber": number,
        "findcomiciss": number,
        "intIss": int(number) * 1000,
        "ComicYear": year,
        "SeriesYear": series_year,
        "manual": False,
    }
    candidate = entry(title=title, filename=title, pubdate="Wed, 10 Jan 2026 12:00:00 +0000")
    return EvaluationSession().evaluate([candidate], info(**values)).evaluations[0].verdict["reason_code"]


@pytest.mark.parametrize(
    "title",
    [
        "Marvel-Scarlet.Witch.2024.No.08.2025.HYBRID.COMIC",
        "Scarlet Witch 008 (c2c) (2025)",
        "Scarlet Witch 008 (2025) (c2c)",
        "Scarlet Witch 008 (2025) - c2c",
        "059 - Scarlet Witch 008 (2025)",
        "199603 Scarlet Witch 008 (2025)",
        "Scarlet Witch 008.NOW (2025)",
        "Scarlet Witch 008 [2025]",
        # The parser also reads what stands before a dash as another name.
        "Scarlet Witch - 008 (2025)",
        "Scarlet Witch - #8 (2025)",
        "Scarlet Witch 08 (of 10) (2025) (Digital)",
        "Scarlet.Witch.08.of.10.2025.Digital",
        "Scarlet_Witch_008_of_010_2025_Digital",
    ],
)
def test_common_release_name_shapes_match_the_plain_form(title):
    """#1691"""
    assert _reason(title, "Scarlet Witch", "8", "2025", "2024", "v4") == "accepted.issue"


@pytest.mark.parametrize(
    "title",
    [
        "Deadpool &amp; Wolverine 001 (2024)",
        "Deadpool &amp;amp; Wolverine 001 (2024)",
        "Deadpool amp; Wolverine 001 (2024)",
        "Deadpool.amp;.Wolverine.001.2024",
    ],
)
def test_html_entity_in_a_release_name_is_decoded(title):
    """#1901: some indexers lose the "&" of the entity."""
    assert _reason(title, "Deadpool & Wolverine", "1", "2024", "2024", None) == "accepted.issue"


@pytest.mark.parametrize(
    "title,name,expected",
    [
        ("1602 Witch Hunter Angela 008 (2025)", "Witch Hunter Angela", "rejected.series_mismatch"),
        ("Marvel Two-in-One 008 (2025)", "Two-in-One", "rejected.series_mismatch"),
        ("Marvel-Scarlet.Witch.2016.No.08.2025.COMIC", "Scarlet Witch", "rejected.series_mismatch"),
        ("059 - Scarlet Witch 009 (2025)", "Scarlet Witch", "rejected.issue_mismatch"),
        ("Scarlet Witch 009.NOW (2025)", "Scarlet Witch", "rejected.issue_mismatch"),
        ("Scarlet Witch 008 [1999]", "Scarlet Witch", "rejected.year_mismatch"),
        ("Scarlet.Witch.09.of.10.2025.Digital", "Scarlet Witch", "rejected.issue_mismatch"),
        ("Scarlet.Witch.08.of.10.1999.Digital", "Scarlet Witch", "rejected.year_mismatch"),
        ("Scarlet.Witch.Vision.08.of.10.2025.Digital", "Scarlet Witch", "rejected.series_mismatch"),
        ("Scarlet Witch - 009 (2025)", "Scarlet Witch", "rejected.issue_mismatch"),
        ("Scarlet Witch - 008 (1999)", "Scarlet Witch", "rejected.year_mismatch"),
        ("Scarlet Witch - Annual 008 (2025)", "Scarlet Witch", "rejected.alternate_series"),
        ("Scarlet Witch - Vision 008 (2025)", "Scarlet Witch", "rejected.alternate_series"),
        ("Scarlet Witch - Vision 008 (2025)", "Vision", "rejected.series_mismatch"),
    ],
)
def test_reading_more_name_shapes_does_not_match_the_wrong_release(title, name, expected):
    assert _reason(title, name, "8", "2025", "2024", None) == expected


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Daredevil v1 012 (1965)", "rejected.year_mismatch"),
        ("Daredevil v01 012 (1965)", "rejected.year_mismatch"),
        ("Daredevil v1 012 (2024)", "accepted.issue"),
        # Some releases carry the year the run started.
        ("Daredevil v1 012 (2023)", "accepted.issue"),
        ("Daredevil v1 012", "accepted.issue"),
        ("Daredevil v2023 012 (2023)", "accepted.issue"),
    ],
)
@pytest.mark.parametrize("version", [None, "v1"])
def test_a_stated_v1_does_not_skip_the_year_check(title, expected, version):
    """#1692"""
    assert _reason(title, "Daredevil", "12", "2024", "2023", version) == expected


def test_a_collected_edition_v1_is_a_book_number_and_keeps_its_year_free():
    values = {
        "booktype": "TPB",
        "UseFuzzy": None,
        "chktpb": 2,
        "cmloopit": 1,
        "SeriesYear": "2020",
        "ComicYear": "2020",
    }
    title = "Example Series v01 (2022) (Digital) (TPB)"
    verdict = EvaluationSession().evaluate([entry(title=title, filename=title)], info(**values)).evaluations[0].verdict
    assert verdict["reason_code"] != "rejected.year_mismatch"


@pytest.mark.parametrize("version", [None, "v1", "v2"])
@pytest.mark.parametrize(
    "title,accepted",
    [
        ("Example Tales (2024)", True),
        ("Example Tales (1994)", False),
        ("Example Tales v1 (2024)", True),
        ("Example Tales v1 (1994)", False),
        ("Example Tales TPB (2024)", True),
        ("Example Tales TPB (1994)", False),
        # A digital edition can come out later.
        ("Example Tales v01 (2025) (Digital)", True),
    ],
)
def test_a_collected_edition_from_before_the_series_is_another_book(title, accepted, version):
    """#1812"""
    values = {
        "ComicName": "Example Tales",
        "ComicVersion": version,
        "booktype": "TPB",
        "UseFuzzy": None,
        "chktpb": 1,
        "cmloopit": 1,
        "IssueNumber": "1",
        "findcomiciss": "1",
        "intIss": 1000,
        "ComicYear": "2024",
        "SeriesYear": "2024",
    }
    verdict = EvaluationSession().evaluate([entry(title=title, filename=title)], info(**values)).evaluations[0].verdict
    assert verdict["accepted"] is accepted, verdict


@pytest.mark.parametrize("version", [None, "v1"])
@pytest.mark.parametrize(
    "title,accepted",
    [
        ("Example City Stories Vol. 2 (2009)", False),
        ("Example City Stories v02 (2009) (Digital)", False),
        ("Example City Stories v02 (1998-2001) (Digital)", False),
        ("Example City Stories Vol. 2 (2016)", True),
        ("Example City Stories v02 (2015) (Digital)", True),
        ("Example City Stories v02 (2018) (Digital)", True),
        ("Example City Stories v02 (Digital)", True),
    ],
)
def test_a_later_book_from_before_the_series_is_another_book_too(title, accepted, version):
    """#1978"""
    values = {
        "ComicName": "Example City Stories",
        "ComicVersion": version,
        "booktype": "TPB",
        "UseFuzzy": None,
        "chktpb": 1,
        "cmloopit": 1,
        "IssueNumber": "2",
        "findcomiciss": "2",
        "intIss": 2000,
        "ComicYear": "2016",
        "SeriesYear": "2015",
    }
    verdict = EvaluationSession().evaluate([entry(title=title, filename=title)], info(**values)).evaluations[0].verdict
    assert verdict["accepted"] is accepted, verdict


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Example Heroes 005 (1998-2001)", "rejected.year_mismatch"),
        ("Example Heroes 005 (1998 - 2001) (Digital)", "rejected.year_mismatch"),
        # These years do not say that it is another series.
        ("Example Heroes 005 (2021-2023)", "accepted.issue"),
        ("Example Heroes 005 (2019-2022)", "accepted.issue"),
        ("Example Heroes 005", "accepted.issue"),
    ],
)
def test_years_that_ended_before_the_series_began_are_another_series(title, expected):
    """#1978"""
    assert _reason(title, "Example Heroes", "5", "2021", "2021", None) == expected


@pytest.mark.parametrize(
    "title,expected",
    [
        ("X-Men 035 (2024 SD Webrip)", "ignored.video_release"),
        ("X-Men 035 2024 1080p WEB-DL x264", "ignored.video_release"),
        ("X-Men.035.2024.BluRay.H.265", "ignored.video_release"),
        ("X-Men 035 2024 HDTV", "ignored.video_release"),
        # Comic scans are labelled "(Webrip)" too.
        ("X-Men 035 (2024) (Webrip)", "accepted.issue"),
        ("X-Men 035 (2024) (webrip) (Example-DCP)", "accepted.issue"),
        ("X-Men 035 (2024) (Digital-HD)", "accepted.issue"),
    ],
)
def test_video_releases_are_ignored(title, expected):
    """#1693"""
    assert _reason(title, "X-Men", "35", "2024", "2024", None) == expected


def _annual_one(title, booktype, version, series_year="2023"):
    values = {
        "ComicName": "Example Tales Annual",
        "ComicVersion": version,
        "booktype": booktype,
        "UseFuzzy": None,
        # The pass that asks for the name alone.
        "cmloopit": 4,
        "IssueNumber": None,
        "findcomiciss": None,
        "intIss": None,
        "ComicYear": "2023",
        "SeriesYear": series_year,
    }
    return EvaluationSession().evaluate([entry(title=title, filename=title)], info(**values)).evaluations[0].verdict


@pytest.mark.parametrize(
    "title, accepted",
    [
        ("Example Tales Annual 001 (2023) (Digital)", True),
        ("Example Tales Annual 2023 (2023) (Digital)", True),
        ("Example Tales Annual 23 (2023) (Digital)", True),
        ("Example Tales Annual v1 001 (2023)", True),
        ("Example Tales Annual v1 001 (1987)", False),
        ("Example Tales Annual v1 021 (1987)", False),
        ("Example Tales v1 Annual 21 (1987)", False),
        ("Example Tales Annual 002 (2023) (Digital)", False),
    ],
)
@pytest.mark.parametrize("booktype, series_year", [("Print", "2023"), ("Print", "2022"), ("One-Shot", "2023")])
def test_an_older_or_other_annual_is_not_the_new_annual_1(title, accepted, booktype, series_year):
    verdict = _annual_one(title, booktype, None, series_year)

    assert verdict["accepted"] is accepted, verdict


@pytest.mark.parametrize(
    "title, accepted",
    [
        ("Example Tales (2023) (Digital)", True),
        ("Example Tales 001 (2023) (Digital)", True),
        ("Example Tales v1 (2023)", True),
        # Digital editions carry the year they came out.
        ("Example Tales (2025) (Digital)", True),
        ("Example Tales (2001) (Digital)", False),
        ("Example Tales v01 (1990)", False),
    ],
)
def test_a_one_shot_from_before_the_series_is_another_one(title, accepted):
    values = {
        "ComicName": "Example Tales",
        "booktype": "One-Shot",
        "UseFuzzy": None,
        "cmloopit": 4,
        "IssueNumber": None,
        "findcomiciss": None,
        "intIss": None,
        "ComicYear": "2023",
        "SeriesYear": "2023",
    }
    verdict = EvaluationSession().evaluate([entry(title=title, filename=title)], info(**values)).evaluations[0].verdict

    assert verdict["accepted"] is accepted, verdict


@pytest.mark.parametrize(
    "title, pack",
    [
        ("Example Comics #-1 (1997)", False),
        ("Example Comics #-1 Hollow (1997)", False),
        ("Example Comics Plan-B (1997)", False),
        ("Example Comics -", False),
        ("Example Comics #1 - 25 (1997)", True),
    ],
)
def test_a_getcomics_title_with_a_dash_near_its_end_is_read(title, pack):
    """One such post ended the whole search."""
    from comicarr.app.downloads.getcomics import GC

    source = GC.__new__(GC)
    source.pack_receipts = []
    source.query = {"comicname": "Example Comics", "issue": "-1", "year": "1997"}
    read = source.check_for_pack(title)

    assert read["pack"] is pack
    if pack:
        assert read["issues"] == "#1 - 25"


@pytest.mark.parametrize(
    "title, year",
    [
        ("Example Comics #1000", None),
        ("Example 3000 #5", None),
        ("Example Comics #2000", None),
        ("Example Comics #1000 (2018)", "2018"),
        ("Example Comics #12", None),
    ],
)
def test_a_getcomics_title_with_a_long_number_and_no_year_is_read(title, year):
    """#1790: one such post ended the whole search."""
    from comicarr.app.downloads.getcomics import GC

    source = GC.__new__(GC)
    source.pack_receipts = []

    assert source.check_for_pack(title)["year"] == year


def _search_feed(monkeypatch, entries):
    from comicarr.app.search import engine as search

    monkeypatch.setattr(search.rsscheck, "ddl_dbsearch", lambda *_args: {"entries": entries})
    evaluator = EvaluationSession(review=True)
    search.NZB_SEARCH(
        "Example Series",
        "1",
        "2024",
        "2024",
        None,
        "2024-01-01",
        "2024-01-01",
        {"DDL(GetComics)": {"type": "DDL", "id": 200, "active": True, "hits": 0, "lastrun": 0}},
        0,
        "no",
        "i1",
        "1",
        RSS="yes",
        ComicID="series-1",
        cmloopit=3,
        manual=True,
        digitaldate="0000-00-00",
        booktype="Print",
        evaluator=evaluator,
    )
    return evaluator.evaluations


def _feed_entry(title, link):
    return {
        "title": title,
        "link": link,
        "pubdate": "Wed, 10 Jan 2024 12:00:00 +0000",
        "site": "DDL(GetComics)",
        "length": "104857600",
    }


@pytest.mark.parametrize("pack_first", [True, False])
def test_a_pack_in_the_getcomics_feed_does_not_stop_the_search(monkeypatch, pack_first):
    """#1791: a pack without its series name raised, and the matching single issue was never used."""
    entries = [
        _feed_entry("Example Series #1 - 3 (2024)", "https://provider.invalid/pack"),
        _feed_entry("Example Series #1 (2024)", "https://provider.invalid/single"),
        _feed_entry("Example Series #4 - 6 (2024)", "https://provider.invalid/pack-2"),
    ]
    evaluations = _search_feed(monkeypatch, entries if pack_first else entries[::-1])

    assert len(evaluations) == 3
    assert {item.candidate["title"]: item.verdict["reason_code"] for item in evaluations} == {
        "Example Series #1 - 3 (2024)": "accepted.pack",
        "Example Series #1 (2024)": "accepted.issue",
        "Example Series #4 - 6 (2024)": "rejected.pack_issue_absent",
    }


def _run_of(library, first_sale, first_cover, count=52):
    """Put a monthly run into the library; return the dates of each issue."""

    def month(first, later):
        if first is None:
            return "0000-00-00"
        months = int(first[:4]) * 12 + int(first[5:]) - 1 + later
        return "%04d-%02d-08" % (months // 12, months % 12 + 1)

    dates = {number: (month(first_sale, number - 1), month(first_cover, number - 1)) for number in range(1, count + 1)}
    with library.begin() as conn:
        conn.execute(
            issues.insert(),
            [
                {
                    "IssueID": f"run-{number}",
                    "ComicID": "run",
                    "Issue_Number": str(number),
                    "Int_IssueNumber": number * 1000,
                    "Status": "Wanted",
                    "ReleaseDate": sale,
                    "IssueDate": cover,
                }
                for number, (sale, cover) in dates.items()
            ],
        )
    return dates


def _pack_verdict(
    dates, number, title, *, series_year="2011", post_year=None, pack_booktype="issue", override=None, **overrides
):
    sale, cover = dates[number]
    values = {
        "ComicID": "run",
        "SeriesYear": series_year,
        "StoreDate": sale,
        "IssueDate": cover,
        "ComicYear": (cover if sale.startswith("0000") else sale)[:4],
        "IssueID": f"run-{number}",
        "IssueNumber": str(number),
        "findcomiciss": str(number),
        "intIss": number * 1000,
        "UseFuzzy": "0",
        "manual": False,
    }
    values.update(overrides)
    candidate = entry(
        title=title,
        filename=title,
        pubdate="Wed, 19 Jun 2019 12:00:00 +0000",
        pack=True,
        issues="1-52",
        series="Example Series",
        gc_booktype=pack_booktype,
        year=post_year,
    )
    [evaluation] = EvaluationSession(override_reason=override).evaluate([candidate], info(**values)).evaluations
    return evaluation.verdict["reason_code"]


@pytest.mark.parametrize(
    "title, number, expected",
    [
        ("Example Series Vol. 5 #1 - 52 (2011-2015)", 5, "accepted.pack"),
        # The last issue was sold in December 2015 and has a 2016 cover.
        ("Example Series #1 - 52 (2011-2015)", 52, "accepted.pack"),
        ("Example Series #1 - 52 (2011-2016)", 52, "accepted.pack"),
        ("Example Series #26 - 52 (2013-2015)", 30, "accepted.pack"),
        ("Example Series #1 - 52 (2011-Present)", 30, "accepted.pack"),
        ("Example Series #1 - 52 (2011)", 30, "accepted.pack"),
        ("Example Series #1 - 52", 5, "accepted.pack"),
        ("Example Series Vol. 1 #1 - 52 (1972-1976) (Digital Version)", 5, "rejected.year_mismatch"),
        ("Example Series Vol. 4 #1 - 52 (2010-2015)", 5, "rejected.year_mismatch"),
        ("Example Series Vol. 6 #1 - 52 (2016-2019)", 5, "rejected.year_mismatch"),
        ("Example Series #1 - 52 (1972)", 5, "rejected.year_mismatch"),
        ("Example Series #1 - 52 (2020)", 5, "rejected.year_mismatch"),
    ],
)
def test_a_pack_must_have_the_years_of_the_wanted_run(library, title, number, expected):
    dates = _run_of(library, "2011-09", "2011-11")

    assert _pack_verdict(dates, number, title) == expected
    assert bool(runtime.current().pack_issueids_dont_queue) is (expected == "accepted.pack")


@pytest.mark.parametrize("series_year", ["2010", "2011", "2012"])
def test_the_run_starts_with_its_first_issue_or_start_year(library, series_year):
    dates = _run_of(library, "2011-09", "2011-11")

    assert _pack_verdict(dates, 1, "Example Series #1 - 52 (2011-2015)", series_year=series_year) == "accepted.pack"
    assert _pack_verdict(dates, 1, "Example Series #1 - 52 (2009-2015)", series_year=series_year) == (
        "rejected.year_mismatch"
    )


@pytest.mark.parametrize(
    "first_sale, first_cover, start",
    [
        ("2015-11", "2016-01", "2015"),
        ("2015-11", "2016-01", "2016"),
        # Only one date is known, and it is next to new year.
        ("2015-12", None, "2016"),
        (None, "2016-01", "2015"),
    ],
)
def test_a_pack_may_use_the_sale_year_or_the_cover_year(library, first_sale, first_cover, start):
    dates = _run_of(library, first_sale, first_cover)

    assert _pack_verdict(dates, 1, f"Example Series #1 - 52 ({start}-2019)", series_year="2016") == "accepted.pack"
    assert _pack_verdict(dates, 1, "Example Series #1 - 52 (2014-2016)", series_year="2016") == "rejected.year_mismatch"


@pytest.mark.parametrize(
    "title, post_year, expected",
    [
        ("Example Series #1 - 52", "1972-1976", "rejected.year_mismatch"),
        ("Example Series #1 - 52", "2011-2015", "accepted.pack"),
        # A Year field can be the year of the post. The title wins.
        ("Example Series #1 - 52 (2011-2015)", "2019", "accepted.pack"),
        ("Example Series #1 - 52 (1972-1976)", "2012", "rejected.year_mismatch"),
        ("Example Series #1 - 52 (1972-1976)", "2011-2015", "rejected.year_mismatch"),
        ("Example Series #1 - 52", "1972\u20131976", "rejected.year_mismatch"),
        ("Example Series #1 - 52", "2019", "accepted.pack"),
        # A year outside brackets can be part of the name.
        ("Example Series 1985 #1 - 52", None, "accepted.pack"),
        ("Example Series #1 - 52", "Various", "accepted.pack"),
    ],
)
def test_the_year_field_of_a_post_counts_only_as_a_span_without_a_year_in_the_title(
    library, title, post_year, expected
):
    dates = _run_of(library, "2011-09", "2011-11")

    assert _pack_verdict(dates, 5, title, post_year=post_year) == expected


@pytest.mark.parametrize(
    "years, number, expected",
    [
        ("(2011-2012, 2013-2015)", 40, "accepted.pack"),
        ("(2009, 2011-2015)", 5, "accepted.pack"),
        ("(Digital) (2048px)", 5, "accepted.pack"),
        ("[Sep 1972 - 1976]", 5, "rejected.year_mismatch"),
    ],
)
def test_every_year_in_brackets_is_read(library, years, number, expected):
    dates = _run_of(library, "2011-09", "2011-11")

    assert _pack_verdict(dates, number, f"Example Series #1 - 52 {years}") == expected


@pytest.mark.parametrize(
    "first_sale, first_cover, start, expected",
    [
        ("2015-10", None, "2016", "accepted.pack"),
        ("2015-09", None, "2016", "rejected.year_mismatch"),
        (None, "2016-03", "2015", "accepted.pack"),
        (None, "2016-04", "2015", "rejected.year_mismatch"),
        ("2015-10", "2015-12", "2016", "rejected.year_mismatch"),
        ("2016-01", "2016-03", "2015", "rejected.year_mismatch"),
    ],
)
def test_the_other_year_is_allowed_only_for_one_known_date_near_new_year(
    library, first_sale, first_cover, start, expected
):
    dates = _run_of(library, first_sale, first_cover)

    assert _pack_verdict(dates, 1, f"Example Series #1 - 52 ({start}-2019)", series_year="2016") == expected


def test_a_pack_may_start_in_the_start_year_of_the_series(library):
    dates = _run_of(library, "2011-09", "2011-11")

    assert _pack_verdict(dates, 5, "Example Series #1 - 52 (2010-2015)", series_year="2010") == "accepted.pack"


@pytest.mark.parametrize(
    "digital, pack_years, expected",
    [
        # Digital first: the pack starts with the digital release.
        ("2011-11-02", "2011-2016", "accepted.pack"),
        # A later digital release of an old issue is not a year of the run.
        ("2019-05-01", "2018-2020", "rejected.year_mismatch"),
    ],
)
def test_only_an_earlier_digital_release_adds_a_year(library, digital, pack_years, expected):
    dates = _run_of(library, "2012-02", "2012-04")
    with library.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "run-1").values(DigitalDate=digital))

    verdict = _pack_verdict(dates, 1, f"Example Series #1 - 52 ({pack_years})", series_year="2012", digitaldate=digital)

    assert verdict == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"UseFuzzy": "1"},
        {"UseFuzzy": "2"},
        {"booktype": "TPB", "ignore_booktype": True},
        {"booktype": "HC", "ignore_booktype": True},
        {"booktype": "GN", "ignore_booktype": True},
        {"booktype": "One-Shot", "ignore_booktype": True},
        {"pack_booktype": "TPB", "ignore_booktype": True},
    ],
)
def test_pack_years_are_not_checked_for_collected_editions_or_loose_year_matching(library, overrides):
    dates = _run_of(library, "2011-09", "2011-11")

    assert _pack_verdict(dates, 5, "Example Series #1 - 52 (1972-1976)", **overrides) == "accepted.pack"


def test_a_digital_first_run_starts_with_its_digital_release(library):
    dates = _run_of(library, "2012-02", "2012-04")
    with library.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "run-1").values(DigitalDate="2011-11-02"))

    assert _pack_verdict(dates, 30, "Example Series #1 - 52 (2011-2016)", series_year="2012") == "accepted.pack"


@pytest.mark.parametrize("series_year", [None, "0000"])
def test_a_series_without_a_known_start_year_does_not_refuse_an_earlier_start(library, series_year):
    dates = _run_of(library, "2011-09", "2011-11")
    with library.begin() as conn:
        conn.execute(
            issues.update().where(issues.c.Int_IssueNumber < 5000).values(ReleaseDate="0000-00-00", IssueDate=None)
        )

    # The first dated issue is a later one, from 2012.
    assert _pack_verdict(dates, 6, "Example Series #1 - 52 (2011-2015)", series_year=series_year) == "accepted.pack"
    assert _pack_verdict(dates, 6, "Example Series #1 - 52 (1972-1976)", series_year=series_year) == (
        "rejected.year_mismatch"
    )


@pytest.mark.parametrize("content_type, expected", [("manga", "accepted.pack"), ("comic", "rejected.year_mismatch")])
def test_pack_years_are_not_checked_for_manga(library, content_type, expected):
    dates = _run_of(library, "2011-09", "2011-11")
    with library.begin() as conn:
        conn.execute(comics.insert().values(ComicID="run", ComicName="Example Series", ContentType=content_type))

    assert _pack_verdict(dates, 5, "Example Series #1 - 52 (1972-1976)") == expected


@pytest.mark.parametrize(
    "shown, issue_in_pack",
    [
        ("rejected.year_mismatch", True),
        ("rejected.pack_issue_absent", False),
        ("ignored.search_word", True),
    ],
)
def test_a_pack_of_another_run_can_still_be_chosen_by_hand(library, shown, issue_in_pack):
    dates = _run_of(library, "2011-09", "2011-11")
    if shown == "ignored.search_word":
        runtime.current().config.IGNORE_SEARCH_WORDS = ["digital version"]
    if not issue_in_pack:
        with library.begin() as conn:
            conn.execute(issues.update().where(issues.c.IssueID == "run-5").values(Status="Downloaded"))
    title = "Example Series #1 - 52 (1972-1976) (Digital Version)"

    assert _pack_verdict(dates, 5, title) == shown
    assert not runtime.current().pack_issueids_dont_queue
    assert _pack_verdict(dates, 5, title, override=shown) == "accepted.pack"


def test_choosing_a_pack_despite_its_years_does_not_accept_a_missing_issue(library):
    dates = _run_of(library, "2011-09", "2011-11")
    with library.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "run-5").values(Status="Downloaded"))

    verdict = _pack_verdict(dates, 5, "Example Series #1 - 52 (1972-1976)", override="rejected.year_mismatch")

    assert verdict == "rejected.pack_issue_absent"
    assert not runtime.current().pack_issueids_dont_queue


def test_an_override_does_not_accept_a_pack_of_another_run_in_place_of_the_chosen_release(library, monkeypatch):
    # GetComics stops at the first release that passes, so the pack must not pass.
    dates = _run_of(library, "2011-09", "2011-11")
    runtime.current().config.IGNORE_SEARCH_WORDS = ["webrip"]
    sale, cover = dates[5]
    pubdate = "Wed, 19 Jun 2019 12:00:00 +0000"
    wrong_pack = pack()
    wrong_pack.update(id="pack", title="Example Series #1 - 52 (1972-1976)", issues="1-52", year=None, pubdate=pubdate)
    wrong_pack["filename"] = wrong_pack["title"]
    title = f"Example Series 005 ({sale[:4]}) (webrip)"
    chosen = entry(id="chosen", title=title, filename=title, pubdate=pubdate)
    wanted = info(
        ComicID="run",
        SeriesYear="2011",
        StoreDate=sale,
        IssueDate=cover,
        ComicYear=sale[:4],
        IssueID="run-5",
        IssueNumber="5",
        findcomiciss="5",
        intIss=5000,
        UseFuzzy="0",
    )
    selected = []

    def search_again(*, evaluator, **_kwargs):
        for page in ([wrong_pack], [chosen]):
            selected.extend(evaluator.evaluate(page, wanted, prefer_pack=False).selected)
            if selected:
                break

    monkeypatch.setattr(interactive.search, "searchforissue", search_again)

    interactive._revalidate_candidate(
        {"entity_type": "issue", "entity_id": "run-5"},
        override_reason="ignored.search_word",
        item_digest=provider_item_digest("chosen"),
    )

    assert [evaluation.candidate["title"] for evaluation in selected] == [title]
    assert not runtime.current().pack_issueids_dont_queue


@pytest.mark.parametrize("years, expected", [("2011-2015", "accepted.pack"), ("1972-1976", "rejected.year_mismatch")])
def test_a_pack_from_an_indexer_must_have_the_years_of_the_wanted_run(library, monkeypatch, years, expected):
    dates = _run_of(library, "2011-09", "2011-11")
    monkeypatch.setattr("comicarr.app.search.evaluation.generate_id", lambda _provider, link, _name, **_: str(link))
    sale, cover = dates[5]
    candidate = FeedEntry(
        title=f"Example Series 001-052 ({years}) (Digital)",
        link="https://provider.invalid/1",
        id="1",
        pubdate="Wed, 19 Jun 2019 12:00:00 +0000",
        links=[{"rel": "enclosure", "length": "655000000"}],
    )
    wanted = info(
        ComicID="run",
        SeriesYear="2011",
        StoreDate=sale,
        IssueDate=cover,
        ComicYear=sale[:4],
        IssueID="run-5",
        IssueNumber="5",
        findcomiciss="5",
        intIss=5000,
        UseFuzzy="0",
        nzbprov="torznab",
        tmpprov="torznab",
        provider_stat={"type": "torznab", "id": 1},
    )

    [evaluation] = EvaluationSession().evaluate([candidate], wanted).evaluations

    assert evaluation.verdict["reason_code"] == expected
    assert (evaluation.reconstruction_hint.get("pack") is True) is (expected != "accepted.pack")
