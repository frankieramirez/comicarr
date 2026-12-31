#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""Releases and files that write a series title without its accents: "Asterix" for "Astérix"."""

import re
import time
import unicodedata
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.common.series_names import dynamic_series_key
from comicarr.app.common.strings import filesafe
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata, storyarcs
from comicarr.app.library.title_spelling import LibrarySpelling
from comicarr.app.search import engine as search
from comicarr.app.search import interactive
from comicarr.app.series.folder_rescan import force_rescan
from tests.fakes import pipeline
from tests.fakes.indexers import FakeIndexers
from tests.unit.test_interactive_parallel import OWNER, _read, _start, build  # noqa: F401


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    config = pipeline.default_config(
        MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
        CHECK_FOLDER=None,
        ANNUALS_ON=False,
        CACHE_DIR=str(tmp_path / "cache"),
        DESTINATION_DIR=str(tmp_path / "library"),
        STORYARCDIR=False,
        COPY2ARCDIR=False,
        MULTIPLE_DEST_DIRS=None,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _s: None),
    )
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    yield tmp_path
    db.shutdown_engine()


def _add(tmp_path, *titles, **values):
    """Series with the ID of their place in ``titles``, and issue 1 of each."""
    for number, title in enumerate(titles, start=1):
        folder = tmp_path / "library" / str(number)
        folder.mkdir(parents=True)
        named = {"ComicID": str(number), "ComicName": title, "ComicSortName": title}
        series = {**pipeline.comic_series_row(folder), **named, "DynamicComicName": dynamic_series_key(title), **values}
        issue = {**pipeline.comic_issue_row(), "ComicID": str(number), "IssueID": "i%s" % number, "ComicName": title}
        with db.get_engine().begin() as conn:
            conn.execute(comics.insert().values(**series))
            conn.execute(issues.insert().values(**issue))


def _matches(tmp_path, *names):
    """The series that a scan of the download folder gives each file, and the reading list entries."""
    from comicarr.app.downloads import postprocess_match

    for name in names:
        path = pipeline.write_download(tmp_path / "downloads" / name)
    found = postprocess_match.match_folder(
        "Manual Run", str(path.parent), refresh_series=[].extend, rename=lambda _src, dst: dst
    )
    library = {match.location.rsplit("/", 1)[1]: match.comic_id for match in found.library}
    return library, [match.issue_arc_id for match in found.arc_only]


@pytest.mark.parametrize(
    "title, name",
    [
        ("Astérix", "Asterix 001 (2024).cbz"),
        ("Astérix", "Asterix.001.2024.Digital.Zone-Empire.cbz"),
        ("Asterix", "Astérix 001 (2024).cbz"),
        ("Astérix", unicodedata.normalize("NFD", "Astérix 001 (2024).cbz")),
        ("Araña: Heart of the Spider", "Arana - Heart of the Spider 001 (2024).cbz"),
        ("Bjørn und die Straße", "Bjorn und die Strasse 001 (2024).cbz"),
        ("Œuvres de Łukasz", "Oeuvres de Lukasz 001 (2024).cbz"),
        ("What If…? Dark: Moon Knight", "What If... Dark - Moon Knight 001 (2024).cbz"),
        ("What If…? Dark: Moon Knight", "What If Dark - Moon Knight 001 (2024).cbz"),
    ],
)
def test_a_download_in_plain_letters_goes_to_its_series(library, title, name):
    _add(library, title)

    assert _matches(library, name) == ({name: "1"}, [])


def test_each_spelling_keeps_to_its_own_series(library):
    _add(library, "Pokémon", "Pokemon")

    assert _matches(library, "Pokemon 001 (2024).cbz", "Pokémon 001 (2024).cbz") == (
        {"Pokemon 001 (2024).cbz": "2", "Pokémon 001 (2024).cbz": "1"},
        [],
    )


def test_two_titles_that_fit_as_well_get_nothing(library):
    _add(library, "Pokémon", "Pökemon")

    assert _matches(library, "Pokemon 001 (2024).cbz") == ({}, [])


def test_japanese_titles_are_not_mixed_up(library):
    _add(library, "カラス")

    assert _matches(library, "ガラス 001 (2024).cbz") == ({}, [])


def test_a_reading_list_that_writes_the_title_like_the_file_still_gets_it(library):
    _add(library, "Astérix", ComicYear="1961", LatestDate="1962-01-01", LatestIssue="0", intLatestIssue=0)
    arc = dict(StoryArcID="a", IssueArcID="a_1", StoryArc="Gaul", ComicName="Asterix", DynamicComicName="asterix")
    arc |= dict(ComicID="x", IssueID="y", IssueNumber="24", Int_IssueNumber=24000, ReadingOrder=1, Status="Wanted")
    arc |= dict(IssueDate="2013-10-01", ReleaseDate="2013-09-11", SeriesYear="2011", IssueYEAR="2013", TotalIssues=12)
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(**arc, Type="Print", Volume="v2", Publisher="P", IssuePublisher="P"))

    assert _matches(library, "Asterix 024 (2013).cbz") == ({}, ["a_1"])


@pytest.mark.parametrize(
    "titles, name, spelled",
    [
        (["Astérix"], "Asterix", "Astérix"),
        (["Astérix"], "Asterix Annual", "Astérix Annual"),
        (["Astérix", "Asterix Annual"], "Asterix Annual", "Asterix Annual"),
        (["Astérix", "Asterix"], "Asterix Annual", "Asterix Annual"),
        (["Asterios"], "Asterix", "Asterix"),
    ],
)
def test_the_spelling_of_the_library(library, titles, name, spelled):
    _add(library, *titles)

    assert LibrarySpelling().of({"series_name": name, "alt_series": None})["series_name"] == spelled


def test_an_alternate_name_counts_as_a_title(library):
    _add(library, "Obelix", AlternateSearch="Astérix le Gaulois##Asterix!!123")

    of = LibrarySpelling().of
    assert of({"series_name": "Asterix le Gaulois"})["series_name"] == "Astérix le Gaulois"
    assert of({"series_name": "Asterix"})["series_name"] == "Asterix"


@pytest.mark.parametrize("both, linked", [(False, True), (True, False)])
def test_a_rescan_links_files_in_plain_letters(library, both, linked):
    """After the import a file keeps the name of its release."""
    name = "Asterix.001.2024.Digital.Zone-Empire.cbz"
    _add(library, "Astérix", *(["Asterix"] if both else []))
    pipeline.write_download(library / "library" / "1" / name)

    force_rescan("1")

    row = db.select_one(select(issues.c.Location).where(issues.c.IssueID == "i1"))
    assert row["Location"] == (name if linked else None)


USUAL, PLAIN = "astérix 001", "asterix 001"


def _words(text):
    return set(re.findall(r"\w+", text.lower()))


def _name(fake, title, **values):
    with fake.engine.begin() as conn:
        conn.execute(comics.update().values(ComicName=title, ComicName_Filesafe=filesafe(title), **values))
        conn.execute(issues.update().values(ComicName=title))


@pytest.fixture
def indexers(monkeypatch, tmp_path):
    """Two indexers that list the releases with every word asked for; each find is taken."""
    fake = FakeIndexers(monkeypatch, tmp_path, {"Alpha": "alpha.test", "Beta": "beta.test"})
    fake.config.SNATCHED_HAVETOTAL = False
    fake.releases = []
    fake.taken = []
    fake.titles = lambda _host, query: [title for title in fake.releases if _words(query) <= _words(title)]

    def verification(matches, info):
        if isinstance(matches, (list, tuple)) and matches:
            info["foundc"]["status"] = True
            fake.taken.append((matches[0].candidate["title"], info["ComicName"]))
        return info

    monkeypatch.setattr(search, "verification", verification)
    monkeypatch.setattr(search, "_honour_search_delay", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(search.series_service, "incr_snatched", lambda *_args: None)
    _name(fake, "Astérix")
    yield fake
    fake.engine.dispose()


def _search(**kwargs):
    return search.searchforissue("i1", entity_type="issue", **kwargs)


def _asked(fake, host="alpha.test"):
    return [query for asked, query in fake.requests if asked == host]


@pytest.mark.parametrize("title", ["Asterix 001 (2024) (Digital) (two)", "Asterix.001.2024.Digital.Two"])
def test_a_release_in_plain_letters_is_found_and_taken_for_the_series(indexers, title):
    indexers.releases = [title]

    _search()

    assert indexers.taken == [(title, "Astérix")]
    assert indexers.requests == [("alpha.test", USUAL), ("alpha.test", PLAIN)]


def test_an_indexer_that_ignores_accents_is_asked_once(indexers):
    release = "Asterix 001 (2024) (Digital) (two)"
    indexers.titles = lambda _host, _query: [release]

    _search()

    assert indexers.taken == [(release, "Astérix")]
    assert indexers.requests == [("alpha.test", USUAL)]


def test_nothing_found_costs_one_request_more_for_each_indexer(indexers):
    _search()

    for host in ("alpha.test", "beta.test"):
        assert _asked(indexers, host) == [USUAL, PLAIN, "astérix 01", "astérix 1"]


@pytest.mark.parametrize("title, queries", [("Asterix", 3), ("ワンピース", 3)])
def test_a_title_without_accents_costs_no_request(indexers, title, queries):
    _name(indexers, title)

    _search()

    assert len(_asked(indexers)) == queries


def test_with_a_series_of_each_spelling_the_release_is_left_to_the_other(indexers):
    with indexers.engine.begin() as conn:
        conn.execute(comics.insert().values(ComicID="s2", ComicName="Asterix", ComicYear="2024"))
    indexers.titles = lambda _host, _query: ["Asterix 001 (2024) (Digital) (two)"]

    _search()

    assert indexers.taken == []
    assert PLAIN not in _asked(indexers)


RELEASES = ["Astérix 001 (2024) (Digital) (one)", "Asterix 001 (2024) (Digital) (two)"]


@pytest.mark.parametrize("ignores_accents", [False, True])
def test_interactive_search_lists_both_spellings_once_and_either_can_be_grabbed(
    build,  # noqa: F811
    monkeypatch,
    ignores_accents,
):
    fake = build({"Alpha": "alpha.test"})
    _name(fake, "Astérix")
    fake.titles = lambda _host, query: [name for name in RELEASES if ignores_accents or _words(query) <= _words(name)]
    monkeypatch.setattr(
        search,
        "verification",
        lambda matches, info: {**info, "foundc": {"status": bool(matches), "info": {}}} if info.get("smode") else info,
    )

    session_id = _start(fake)
    fake.finish()
    listed = _read(session_id)["candidates"]

    assert [query for _host, query in fake.requests] == [USUAL, PLAIN]
    assert [item["candidate"]["title"] for item in listed] == RELEASES
    for item in listed:
        fake.forget()
        outcome = interactive.grab_candidate(
            fake.ctx, session_id=session_id, candidate_id=item["candidate_id"], **OWNER
        )
        assert outcome["status"] == "submitted", outcome
