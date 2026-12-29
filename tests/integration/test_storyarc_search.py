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

"""Want all on a story arc searches the indexers and files what it finds."""

import pytest
from sqlalchemy import select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import nzblog, storyarcs
from comicarr.app.downloads import journal
from comicarr.app.search import service as search_service
from comicarr.app.search.commands import SearchCommand
from comicarr.app.search.queue import FairSearchQueue
from comicarr.app.storyarcs import service
from tests.fakes import pipeline
from tests.fakes.newznab import FakeNewznab
from tests.integration.test_acquisition_pipeline import _isolated_db, sab  # noqa: F401

FILE = "Night Harbor 003 (2024) (Digital)"


@pytest.fixture
def arc(sab, tmp_path, monkeypatch):  # noqa: F811
    """An arc with one issue of a series that the library does not have, and an indexer that offers it."""
    indexer = FakeNewznab().install(monkeypatch)
    indexer.publish("nh-3", "Night.Harbor.003.(2024).(Digital)", FILE + ".cbz")
    config = runtime.current().config
    config.NEWZNAB = True
    config.EXTRA_NEWZNABS = [indexer.config_entry()]
    config.NZB_DOWNLOADER = 0
    config.CACHE_DIR = str(tmp_path / "cache")
    config.DESTINATION_DIR = str(tmp_path / "library")
    monkeypatch.setattr(runtime.current(), "search_queue", FairSearchQueue())
    with db.get_engine().begin() as conn:
        conn.execute(
            storyarcs.insert().values(
                StoryArcID="77",
                StoryArc="Tides",
                IssueArcID="77_900001",
                IssueID="900001",
                ComicID="555",
                ComicName="Night Harbor",
                IssueNumber="3",
                SeriesYear="2024",
                IssueYEAR="2024",
                IssueDate="2024-05-01",
                ReleaseDate="2024-03-06",
                DigitalDate="0000-00-00",
                Status="Skipped",
                Type="Print",
                ReadingOrder=1,
                IssuePublisher="Example Press",
            )
        )
    sab.indexer = indexer
    return sab


def _arc_row():
    return db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == "77_900001"))


def _want_all_and_search():
    service._read_get_wanted("77", "operator")
    command = SearchCommand.from_mapping(runtime.current().search_queue.get_nowait())
    assert runtime.current().search_queue.empty()
    return search_service._process_search_command(command)


@pytest.mark.parametrize(
    ("arc_folders", "tag", "folder"),
    [
        (False, "", "Grabbag"),
        (False, "[__77_900001__]", "Grabbag"),
        (True, "", "StoryArcs/Tides (2024)"),
    ],
    ids=["no-arc-folder", "file-with-an-id", "arc-folder"],
)
def test_want_all_brings_in_an_issue_whose_series_is_not_in_the_library(arc, tmp_path, arc_folders, tag, folder):
    runtime.current().config.STORYARCDIR = arc_folders

    assert _want_all_and_search()["status"] is True

    assert [call["t"] for call in arc.indexer.calls] == ["search", "get"]
    assert _arc_row()["Status"] == "Snatched"
    [nzo_id] = arc.jobs
    item = runtime.current().nzb_queue.get_nowait()
    archive = pipeline.write_download(
        arc.local_complete / arc.category / arc.jobs[nzo_id]["name"] / ("%s%s.cbz" % (FILE, tag))
    )
    arc.complete(nzo_id, str(archive))
    assert pipeline.monitor_sab(item)["status"] is True

    assert pipeline.post_process_next().status == "processed"

    placed = tmp_path / "library" / folder / (FILE + ".cbz")
    assert placed.is_file()
    row = _arc_row()
    assert (row["Status"], row["Location"]) == ("Downloaded", str(placed))
    assert journal.read_one(item["journal_release_key"])["stage"] == journal.POST_PROCESSED
    assert db.select_all(select(nzblog)) == []


def test_want_all_leaves_an_issue_wanted_that_nobody_offers(arc):
    arc.indexer.releases.clear()

    assert _want_all_and_search()["status"] is False

    assert arc.indexer.calls and not arc.jobs
    assert _arc_row()["Status"] == "Wanted"


@pytest.mark.parametrize("dates", [None, "0000-00-00"])
def test_an_arc_issue_without_dates_is_not_searched(arc, dates):
    with db.get_engine().begin() as conn:
        conn.execute(storyarcs.update().values(ReleaseDate=dates, IssueDate=dates, DigitalDate=dates))

    assert _want_all_and_search()["status"] == "BLOCKED"
    assert arc.indexer.calls == []
