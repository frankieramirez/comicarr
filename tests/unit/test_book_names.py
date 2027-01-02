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

"""Books that ComicVine lists as "Series: Name" and releases call "Series v02 - Name"."""

import os
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.common.series_names import dynamic_series_key
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.library import book_names
from comicarr.app.search.evaluation import EvaluationSession
from comicarr.app.series.folder_rescan import force_rescan
from tests.fakes import pipeline
from tests.unit.test_release_evaluation_integration import entry, info

BOOK = "Green Lantern Corps: Alpha War"
NAMES = [
    "Green Lantern Corps v02 - Alpha War (2013) (digital) (Zone-Empire)",
    "Green Lantern Corps Vol. 2 - Alpha War (TPB) (2013)",
    "Green Lantern Corps Volume 02 - Alpha War (2013)",
    "Green.Lantern.Corps.v02.Alpha.War.2013.Digital.Zone.Empire",
]
OTHERS = [
    "Green Lantern Corps v02 - Fearsome (2013)",
    "Green Lantern Corps v02 - Alpha War Omnibus (2013)",
    "Green Lantern Corps v02 - Alpha Warriors (2013)",
    "Green Lantern Corps v02 (2013)",
    "Green Lantern Corps 002 (2013)",
    "Sinestro Corps v02 - Alpha War (2013)",
]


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


def _add(tmp_path, title=BOOK, comic_id="1", count=1, **values):
    folder = tmp_path / "library" / comic_id
    folder.mkdir(parents=True)
    named = {"ComicID": comic_id, "ComicName": title, "ComicSortName": title, "ComicYear": "2013"}
    named |= {"DynamicComicName": dynamic_series_key(title), "Type": "TPB", "ComicVersion": None, "Total": count}
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**{**pipeline.comic_series_row(folder), **named, **values}))
        for number in range(1, count + 1):
            issue = {"ComicID": comic_id, "IssueID": f"i{number}-{comic_id}", "ComicName": title}
            issue |= {"Issue_Number": str(number), "Int_IssueNumber": number * 1000, "Status": "Wanted"}
            issue |= {"IssueDate": "2013-05-01", "ReleaseDate": "2013-05-01"}
            conn.execute(issues.insert().values(**{**pipeline.comic_issue_row(), **issue}))
    return folder


def _accepted(name, title=BOOK, **values):
    asked = {"ComicName": title, "ComicID": "1", "IssueID": "i1-1", "booktype": "TPB", "SeriesYear": "2013"}
    asked |= {"ComicYear": "2013", "UseFuzzy": "0", "chktpb": 1, "StoreDate": "2013-05-01", "IssueDate": "2013-05-01"}
    found = EvaluationSession(review=True).evaluate([entry(title=name, filename=name)], info(**{**asked, **values}))
    return found.evaluations[0].verdict["accepted"]


def _held():
    rows = db.select_all(select(issues.c.IssueID, issues.c.Location).where(issues.c.Location.isnot(None)))
    return {row["IssueID"]: row["Location"] for row in rows}


def _imported(tmp_path, name, issue_id="i1-1"):
    """The issue that a download grabbed for the book is filed as."""
    from comicarr.app.downloads import postprocess_match

    path = pipeline.write_download(tmp_path / "downloads" / name)
    found = postprocess_match.match_folder(
        name,
        str(path.parent),
        issueid=issue_id,
        comicid="1",
        apicall=True,
        module="",
        extensions=(".cbz",),
        refresh_series=[].extend,
        rename=lambda _src, dst: dst,
    )
    return [(os.path.basename(match.location), match.issue_id) for match in found.library]


@pytest.mark.parametrize("name", NAMES)
def test_a_release_with_the_volume_number_is_taken_imported_and_linked(library, name):
    folder = _add(library)

    assert _accepted(name)
    assert _imported(library, name + ".cbz") == [(name + ".cbz", "i1-1")]
    pipeline.write_download(folder / (name + ".cbz"))
    force_rescan("1")
    force_rescan("1")
    assert _held() == {"i1-1": name + ".cbz"}


@pytest.mark.parametrize("name", OTHERS)
def test_another_book_or_issue_is_left_alone(library, name):
    folder = _add(library)

    assert not _accepted(name)
    pipeline.write_download(folder / (name + ".cbz"))
    force_rescan("1")
    assert _held() == {}


@pytest.mark.parametrize("year, accepted", [("2013", True), ("2018", False), ("2005", False)])
def test_the_year_tells_two_editions_of_one_book_apart(library, year, accepted):
    _add(library)

    assert _accepted(f"Green Lantern Corps v02 - Alpha War ({year})") is accepted


@pytest.mark.parametrize(
    "title, name, values, read",
    [
        (BOOK, NAMES[0], {}, "Green Lantern Corps - Alpha War (2013) (digital) (Zone-Empire)"),
        (BOOK, NAMES[3], {}, "Green.Lantern.Corps.Alpha.War.2013.Digital.Zone.Empire"),
        ("X: Tom's War & Peace", "X v1 - Toms War and Peace.cbz", {}, "X - Toms War and Peace.cbz"),
        ("X: Truth, Justice!", "X Vol. 1 - Truth, Justice! (2013)", {}, "X - Truth, Justice! (2013)"),
        ("X: Who Is Y?", "X.v1.Who.Is.Y.2013", {}, "X.Who.Is.Y.2013"),
        ("X: Y - Final War", "X - Y v03 - Final War (HC)", {"Type": "HC"}, "X - Y - Final War (HC)"),
        (BOOK, NAMES[0], {"Type": "Print", "Corrected_Type": "GN"}, NAMES[0].replace(" v02", "")),
        (BOOK, NAMES[0], {"ComicVersion": "v2"}, NAMES[0].replace(" v02", "")),
        # ComicVine says that it is another volume.
        (BOOK, NAMES[0], {"ComicVersion": "v3"}, None),
        # The number is all that tells these apart.
        ("X: Omnibus", "X v02 - Omnibus (2013)", {}, None),
        ("X: The Deluxe Edition Book One", "X v02 - The Deluxe Edition Book One (2013)", {}, None),
        # Not one book.
        (BOOK, NAMES[0], {"count": 2}, None),
        (BOOK, NAMES[0], {"Type": "Print"}, None),
        (BOOK, NAMES[0], {"Type": "One-Shot"}, None),
        (BOOK, NAMES[0], {"ContentType": "manga"}, None),
        ("Green Lantern Corps", NAMES[0], {}, None),
    ],
)
def test_the_number_is_left_out_only_for_a_book_with_a_name(library, title, name, values, read):
    _add(library, title, **values)

    assert book_names.without_volume(name, title, "1") == (read or name)


def test_the_run_of_the_same_name_gets_neither_the_book_nor_its_file(library):
    folder = _add(library, "Green Lantern Corps", "2", count=3, Type="Print", ComicYear="2011")
    _add(library)

    assert not _accepted(NAMES[0], "Green Lantern Corps", ComicID="2", IssueID="i2-2", booktype="Print")
    pipeline.write_download(folder / (NAMES[0] + ".cbz"))
    force_rescan("2")
    assert _held() == {}


@pytest.mark.parametrize("name", ["Nightfall.%s.2013.Digital.Zone-Empire", "Nightfall %s (2013) (Digital)"])
@pytest.mark.parametrize("label, accepted", [("v02", True), ("Vol.02", True), ("v03", False)])
def test_a_year_after_the_volume_number_is_not_part_of_it(library, name, label, accepted):
    """ "Nightfall.v02.2013" was read as volume 2.2013 by the search and by the import."""
    _add(library, "Nightfall", count=3)
    wanted = {"IssueID": "i2-1", "IssueNumber": "2", "findcomiciss": "2", "intIss": 2000}
    assert _accepted(name % label, "Nightfall", **wanted) is accepted
    if accepted:
        assert _imported(library, name % label + ".cbz", "i2-1") == [(name % label + ".cbz", "i2-1")]
