#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A search asks the indexers for up to a minute. What changed in that time decides, not what it read at the start."""

import pytest
from sqlalchemy import delete, insert, update

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, manga_volumes, metadata, storyarcs
from comicarr.app.search import engine


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    write(
        insert(comics).values(ComicID="1", ComicName="Glass Orchard", Status="Active"),
        insert(issues).values(IssueID="11", ComicID="1", Status="Wanted", AcquisitionIntent="wanted"),
        insert(annuals).values(IssueID="12", ComicID="1", Status="Wanted"),
        insert(storyarcs).values(IssueArcID="9_13", StoryArcID="9", ComicID="77", Status="Wanted"),
        insert(manga_volumes).values(VolumeID="1-v2", ComicID="1", VolumeNumber="2", Status="", updated_at="x"),
    )
    yield
    db.shutdown_engine()


@pytest.fixture
def sent(monkeypatch):
    names = []

    def searcher(_provider, name, *_args, **_kwargs):
        names.append(name)
        return "downloadchk-fail"

    monkeypatch.setattr(engine, "searcher", searcher)
    monkeypatch.setattr(engine, "nzbname_create", lambda *_args, title, **_kwargs: title)
    return names


def write(*statements):
    with db.get_engine().begin() as conn:
        for statement in statements:
            conn.execute(statement)


def grab(smode="want", item_id="11", match=None, **changes):
    info = {
        "foundc": {"status": False},
        "nzbprov": "Indexer",
        "RSS": "no",
        "ComicName": "Glass Orchard",
        "IssueNumber": "1",
        "IssueID": None if smode == "story_arc" else item_id,
        "IssueArcID": item_id if smode == "story_arc" else None,
        "smode": smode,
        **changes,
    }
    fields = ("nzbprov", "tmpprov", "IssueID", "ComicID", "newznab", "torznab", "provider_stat")
    found = {"downloadit": True, "ComicTitle": "release", "entry": {"id": "1", "link": "x"}, **dict.fromkeys(fields)}
    return engine.verification([{**found, **(match or {})}], info)


SKIPPED = {"Status": "Skipped", "AcquisitionIntent": "skipped"}


@pytest.mark.parametrize(
    "change",
    [
        update(issues).values(**SKIPPED),
        update(issues).values(Status="Ignored", AcquisitionIntent="ignored"),
        update(issues).values(Status="Snatched"),
        update(issues).values(Status="Downloaded"),
        update(issues).values(Status="Archived"),
        update(comics).values(Status="Paused"),
        delete(issues),
    ],
    ids=["skipped", "ignored", "grabbed", "imported", "archived", "paused", "deleted"],
)
def test_an_issue_that_is_no_longer_wanted_is_not_sent(sent, change):
    write(change)
    assert grab()["foundc"]["status"] is False
    assert sent == []


@pytest.mark.parametrize(
    "item",
    [("want", "11"), ("want_ann", "12"), ("story_arc", "9_13"), ("want", "1-v2"), ("pullwant", "99"), ("want", None)],
)
def test_what_is_still_wanted_is_sent(sent, item):
    grab(*item)
    assert sent == ["release"]


@pytest.mark.parametrize(
    "item, change",
    [
        (("want_ann", "12"), update(annuals).values(**SKIPPED)),
        (("story_arc", "9_13"), update(storyarcs).values(Status="Skipped")),
        (("want", "1-v2"), update(manga_volumes).values(Status="Ignored")),
        (("want", "1-v2"), update(comics).values(Status="Paused")),
    ],
)
def test_annuals_arcs_and_volumes_follow_their_own_row(sent, item, change):
    write(change)
    grab(*item)
    assert sent == []


def test_a_failed_issue_gets_its_next_release(sent):
    write(update(issues).values(Status="Failed"))
    grab()
    assert sent == ["release"]


def test_a_release_picked_by_hand_is_sent(sent, monkeypatch):
    monkeypatch.setattr(engine, "handoff_matches", lambda matches: matches)
    write(update(issues).values(**SKIPPED))
    grab(match={"manual_grab": True})
    assert sent == ["release"]


@pytest.mark.parametrize(
    "item, change",
    [
        (("want", "11"), update(issues).values(Status="Snatched")),
        (("want", "11"), update(issues).values(**SKIPPED)),
        (("want", "1-v9"), update(comics).values(Status="Active")),
    ],
    ids=["second-release", "skipped-chapter", "volume-without-a-row"],
)
def test_a_pass_over_the_feeds_sends_what_it_chose(sent, item, change):
    """It does not ask for a Wanted row: manga series are followed by their monitor mode."""
    write(change)
    grab(*item, RSS="yes")
    assert sent == ["release"]
