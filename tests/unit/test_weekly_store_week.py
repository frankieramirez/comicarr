#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The pull job stores this week again every few hours, while Releases may be open."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import metadata, weekly
from comicarr.app.search import service as search_service
from comicarr.app.weekly import locg
from comicarr.app.weekly import service as weekly_service


def release(number, issue="1", week="42", **other):
    return {
        "series": "Series %s" % number,
        "alias": None,
        "issue": issue,
        "publisher": "Image",
        "shipdate": "2026-10-14",
        "coverdate": None,
        "comicid": "90%s" % number,
        "issueid": "80%s" % number,
        "weeknumber": week,
        "annuallink": None,
        "year": "2026",
        "volume": None,
        "seriesyear": "2026",
        "format": None,
        **other,
    }


@pytest.fixture(autouse=True)
def week_store(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(writeconfig=lambda values: None))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    yield
    db.shutdown_engine()


def stored(week="42"):
    rows = db.select_all(select(weekly).where(weekly.c.weeknumber == week).order_by(weekly.c.rowid))
    return {row["COMIC"]: row for row in rows}


def test_add_on_an_open_page_adds_the_series_it_shows(monkeypatch):
    added = []
    monkeypatch.setattr(
        search_service, "add_comic", lambda _ctx, comicid, **_: added.append(comicid) or {"success": True}
    )
    last_week = [release(n, week="41") for n in (11, 12)]
    locg.store_week(last_week, 41, 2026)
    locg.store_week([release(n) for n in (21, 22, 23)], 42, 2026)

    # With Walksoftly down the job stores only this week again, otherwise last week too.
    for again in (False, True):
        page = stored()
        if again:
            locg.store_week(last_week, 41, 2026)
        locg.store_week([release(n) for n in (20, 23, 22, 21)], 42, 2026)
        added.clear()
        results = [weekly_service.add_from_week(None, row["rowid"]) for row in page.values()]

        assert all(result["success"] for result in results)
        assert added == [row["ComicID"] for row in page.values()]


def test_a_new_release_does_not_get_the_rowid_of_one_that_goes_in_the_same_refresh():
    locg.store_week([release(n) for n in (21, 22, 23)], 42, 2026)
    gone = stored()["Series 23"]["rowid"]

    locg.store_week([release(n) for n in (21, 22, 24)], 42, 2026)

    assert list(stored()) == ["Series 21", "Series 22", "Series 24"]
    assert gone not in {row["rowid"] for row in stored().values()}


def test_a_kept_release_takes_over_what_changed():
    locg.store_week([release(21), release(22)], 42, 2026)
    db.upsert("weekly", {"STATUS": "Downloaded"}, {"ComicID": "9021", "IssueID": "8021"})

    locg.store_week([release(21, issue="#2", shipdate="2026-10-15", series="The Series 21")], 42, 2026)

    [row] = stored().values()
    assert (row["COMIC"], row["ISSUE"], row["SHIPDATE"], row["STATUS"]) == (
        "The Series 21",
        "2",
        "2026-10-15",
        "Skipped",
    )


@pytest.mark.parametrize(
    "ids", [{"issueid": None}, {"comicid": None}, {"comicid": None, "issueid": None}, {"comicid": ""}]
)
def test_releases_without_ids_are_replaced_and_not_doubled(ids):
    for _ in range(2):
        locg.store_week([release(21, **ids), release(22, **ids)], 42, 2026)

    assert len(db.select_all(select(weekly))) == 2


def test_a_list_that_cannot_be_stored_whole_leaves_the_old_one(monkeypatch):
    locg.store_week([release(n) for n in (21, 22, 23)], 42, 2026)
    before = stored()
    build, calls = db._build_upsert_stmt, []

    def stop_at_the_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError("stopped")
        return build(*args)

    def stop_half_way(conn, table, rows):
        for row in rows:
            db.upsert_conn(conn, table, *row)

    monkeypatch.setattr(db, "_build_upsert_stmt", stop_at_the_second)
    monkeypatch.setattr(db, "upsert_many_conn", stop_half_way)
    with pytest.raises(RuntimeError, match="stopped"):
        locg.store_week([release(n) for n in (24, 25, 26)], 42, 2026)

    assert stored() == before
