#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A direct download is only imported as the issue it was grabbed for when its name allows that.

The download worker writes the grabbed issue's id into the file name, so that
file names nobody can predict still find their issue. A post can link to the
wrong file, though, and then the rest of the name says so (#1924).
"""

import datetime
import queue
import threading

import pytest
from sqlalchemy import select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata, storyarcs
from comicarr.app.downloads import journal, postprocess_match, postprocessing
from tests.fakes import pipeline

TAG = "[__%s__]" % pipeline.ISSUE_ID
RELEASE_KEY = "%s|DDL|g1" % pipeline.ISSUE_ID


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    state = runtime.current()
    monkeypatch.setattr(state, "data_dir", str(tmp_path))
    monkeypatch.setattr(
        state,
        "config",
        pipeline.default_config(
            DDL_LOCATION=str(tmp_path / "downloads"),
            CHECK_FOLDER=str(tmp_path / "downloads"),
            FILE_OPTS="copy",
            ENABLE_META=False,
            ANNUALS_ON=True,
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
        ),
        raising=False,
    )
    monkeypatch.setattr(state, "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(state, "use_nzbget", False, raising=False)
    monkeypatch.setattr(state, "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(state, "pp_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(state, "api_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(postprocess_match, "wait_until_settled", lambda _path: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    series_root = tmp_path / "library" / "Absolute Batman (2024)"
    series_root.mkdir(parents=True)
    just_refreshed = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(**{**pipeline.comic_series_row(series_root), "LastUpdated": just_refreshed})
        )
        conn.execute(issues.insert().values(**{**pipeline.comic_issue_row(), "Status": "Snatched"}))
    yield series_root
    db.shutdown_engine()


def _file(tmp_path, name):
    return pipeline.write_download(tmp_path / "downloads" / name)


def _direct_download(path):
    """The request the direct-download worker queues."""
    return {
        "nzb_name": path.name,
        "nzb_folder": str(path),
        "issueid": pipeline.ISSUE_ID,
        "comicid": pipeline.COMIC_ID,
        "failed": False,
        "apicall": True,
        "ddl": True,
        "download_info": {"provider": "DDL", "id": "g1"},
        "journal_release_key": RELEASE_KEY,
    }


def _statuses():
    return {row["Issue_Number"]: row["Status"] for row in db.select_all(select(issues))}


def _placed(series_root):
    return sorted(path.name for path in series_root.iterdir())


WRONG = [
    "Absolute Batman (1998) (Digital)",
    "Absolute Batman 001 (1998) (Digital)",
    "Lost Shore 009 (2024) (Digital)",
    "Lost Shore 001 (2024)",
    "Absolute Batman 002 (2024)",
    "Absolute Batman Annual 001 (2024)",
]


@pytest.mark.parametrize("name", WRONG)
def test_a_direct_download_of_another_comic_is_not_imported(tmp_path, library, name):
    path = _file(tmp_path, "%s%s.cbz" % (name, TAG))

    result = postprocessing.run(_direct_download(path))

    assert _placed(library) == []
    assert _statuses() == {"1": "Snatched"}
    assert path.is_file()
    assert (result.status, result.fail_reason) == ("failed", "no_matching_issue")
    row = journal.read_one(RELEASE_KEY)
    assert (row["stage"], row["fail_reason"]) == (journal.MANUAL_REVIEW, "no_matching_issue")


def test_a_refused_direct_download_goes_to_needs_you_after_a_restart_too(tmp_path, library):
    item = _direct_download(_file(tmp_path, "%s%s.cbz" % (WRONG[0], TAG)))
    journal.record_transition(
        RELEASE_KEY, journal.POST_PROCESSING, payload=item, issueid=item["issueid"], provider="DDL"
    )

    assert postprocessing.recover(RELEASE_KEY).fail_reason == "no_matching_issue"

    assert _placed(library) == []
    assert journal.read_one(RELEASE_KEY)["stage"] == journal.MANUAL_REVIEW


def test_a_damaged_direct_download_keeps_its_later_attempts(tmp_path, library):
    path = _file(tmp_path, "Absolute Batman 001 (2024)%s.cbz" % TAG)
    path.write_bytes(b"cut off")

    postprocessing.run(_direct_download(path))

    assert _placed(library) == []
    assert journal.read_one(RELEASE_KEY)["stage"] == journal.POST_PROCESSING


def test_a_folder_scan_does_not_bring_the_refused_file_in(tmp_path, library):
    path = _file(tmp_path, "%s%s.cbz" % (WRONG[0], TAG))

    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(path.parent), "source": "monitor"})

    assert _placed(library) == []
    assert path.is_file()


def test_another_issue_of_the_series_is_only_filed_by_a_folder_scan(tmp_path, library):
    second = {
        **pipeline.comic_issue_row(),
        "IssueID": "523815",
        "Issue_Number": "2",
        "Int_IssueNumber": 2000,
        "ReleaseDate": "2024-11-13",
    }
    with db.get_engine().begin() as conn:
        conn.execute(issues.insert().values(**second))
        conn.execute(update(comics).values(LatestIssue="2", intLatestIssue=2, Total=2))
    path = _file(tmp_path, "Absolute Batman 002 (2024)%s.cbz" % TAG)

    assert postprocessing.run(_direct_download(path)).fail_reason == "no_matching_issue"
    assert _placed(library) == []
    assert _statuses() == {"1": "Snatched", "2": "Wanted"}

    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(path.parent), "source": "monitor"})
    assert _placed(library) == ["Absolute Batman 002 (2024).cbz"]
    assert _statuses() == {"1": "Snatched", "2": "Downloaded"}


def test_import_under_needs_you_takes_the_file_anyway(tmp_path, library):
    from comicarr.app.attention._resolution import _RuntimeResolutionEffects

    item = _direct_download(_file(tmp_path, "%s%s.cbz" % (WRONG[0], TAG)))
    postprocessing.run(item)

    chosen = {**item, "provider": "DDL", "attention_release_key": RELEASE_KEY}
    assert _RuntimeResolutionEffects(None).enqueue_import(chosen)["success"]
    postprocessing.run(runtime.current().pp_queue.get_nowait())

    assert _placed(library) == ["Absolute Batman (1998) (Digital).cbz"]
    assert _statuses() == {"1": "Downloaded"}


@pytest.mark.parametrize(
    "name",
    [
        "Absolute Batman 001 (2024) (Digital) (Example-Empire)",
        "Absolute.Batman.001.2024.Digital",
        "Absolute Batman (2024)",
        "Absolute Batman 01 (of 06) (2025)",
        "The Absolute Batmann 001 (2024)",
        "AB 001 (2024)",
        "Batman - Absolute 001 (2024)",
        "download",
        "new download file",
        "8f3a77c1 2207",
    ],
)
def test_a_direct_download_with_an_unusual_name_is_still_imported(tmp_path, library, name):
    postprocessing.run(_direct_download(_file(tmp_path, "%s%s.cbz" % (name, TAG))))

    assert len(_placed(library)) == 1
    assert _statuses() == {"1": "Downloaded"}


def _contradiction(name, issue_id=pipeline.ISSUE_ID, **parsed):
    return postprocess_match.tag_contradiction(
        {"series_name": name, "issue_number": None, "issue_year": None, "booktype": "issue", "issueid": issue_id}
        | parsed
    )


@pytest.mark.parametrize(
    ("title", "number", "name", "parsed", "expected"),
    [
        ("Teenage Mutant Ninja Turtles", "100", "TMNT", {"issue_number": "100"}, None),
        ("JLA", "5", "Justice League of America", {"issue_number": "005"}, None),
        ("Astérix", "1", "Asterix", {"issue_number": "001"}, None),
        ("東京の夜", "1", "Tokyo Nights", {"issue_number": "001"}, None),
        ("Spider-Man 2099", "1", "Spider-Man", {"issue_number": "2099"}, None),
        ("Free Comic Book Day", "1", "Free Comic Book Day", {"issue_number": "2024", "issue_year": "2024"}, None),
        ("Thor", "700.1", "Thor", {"issue_number": "700.1"}, None),
        ("Thor", "½", "Thor", {"issue_number": "001"}, None),
        ("Thor", "700", "Thor", {"issue_number": "701"}, "issue number"),
        ("Thor", "7", "Thor", {"issue_number": "007", "issue_year": "2023"}, None),
        ("Thor", "7", "Thor", {"issue_number": "007", "issue_year": "2022"}, "year"),
        ("Thor", "7", "Iron Man", {"issue_number": "007"}, "series"),
    ],
)
def test_only_a_plain_contradiction_counts(title, number, name, parsed, expected):
    with db.get_engine().begin() as conn:
        conn.execute(update(comics).values(ComicName=title, ComicSortName=title))
        conn.execute(update(issues).values(Issue_Number=number))

    assert _contradiction(name, **parsed) == expected


def test_a_name_from_the_alternate_search_terms_is_not_another_series():
    with db.get_engine().begin() as conn:
        conn.execute(update(comics).values(AlternateSearch="Night Watch##Dark Alley!!99"))

    assert _contradiction("Dark Alley", issue_number="001") is None
    assert _contradiction("Lost Shore", issue_number="001") == "series"


def test_a_series_year_far_from_the_issue_is_accepted():
    with db.get_engine().begin() as conn:
        conn.execute(update(comics).values(ComicYear="2011"))

    assert _contradiction("Absolute Batman", issue_number="001", issue_year="2011") is None
    assert _contradiction("Absolute Batman", issue_number="001", issue_year="2017") == "year"


def test_an_issue_without_dates_accepts_any_year():
    with db.get_engine().begin() as conn:
        conn.execute(update(issues).values(ReleaseDate=None, IssueDate="0000-00-00"))

    assert _contradiction("Absolute Batman", issue_number="001", issue_year="1998") is None


def test_a_collected_edition_keeps_its_file_whatever_number_and_year_it_names():
    with db.get_engine().begin() as conn:
        conn.execute(update(comics).values(Corrected_Type="TPB"))

    assert _contradiction("Absolute Batman", issue_number="003", issue_year="1998") is None
    assert _contradiction("Lost Shore", issue_year="2024") == "series"


def test_an_annual_accepts_a_file_that_calls_itself_one():
    with db.get_engine().begin() as conn:
        conn.execute(
            annuals.insert().values(
                IssueID="77",
                ComicID=pipeline.COMIC_ID,
                Issue_Number="1",
                ReleaseComicName="Absolute Batman Annual",
                IssueDate="2024-06-01",
                Deleted=0,
            )
        )

    assert _contradiction("Absolute Batman Annual", "77", issue_number="2024", issue_year="2024") is None
    assert _contradiction("Absolute Batman Annual", "77", issue_year="1998") == "year"


def test_a_story_arc_issue_without_its_series_is_checked_against_the_arc():
    with db.get_engine().begin() as conn:
        conn.execute(
            storyarcs.insert().values(
                IssueArcID="5_88",
                IssueID="88",
                ComicName="Harbor Lights",
                IssueNumber="3",
                SeriesYear="2019",
                IssueDate="2020-02-01",
            )
        )

    assert _contradiction("Harbor Lights", "88", issue_number="003", issue_year="2020") is None
    assert _contradiction("Harbor Lights", "88", issue_number="004") == "issue number"
    assert _contradiction("Harbor Lights", "88", issue_number="003", issue_year="1998") == "year"


def test_a_tag_nothing_knows_is_left_to_the_matcher():
    assert _contradiction("Lost Shore", "404", issue_number="009") is None
