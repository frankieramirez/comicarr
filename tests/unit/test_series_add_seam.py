#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Characterization tests for Series add behind ``app/series/add.py`` (#1209).

They pin what ``comic_add.add_comic``, ``addMangaToDB``, ``addMangaToDB_MAL``
and the worker queues do today when ``comicarr/app/`` calls them through
``comicarr.app.series.add``. ComicVine, MangaDex and MyAnimeList are faked;
nothing touches the network. They describe current behavior, not intended
behavior.
"""

import queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.manga import add as manga_add
from comicarr.app.metadata import service as metadata_service
from comicarr.app.series import add as series_add
from comicarr.app.series import add_workers, comic_add
from comicarr.app.series import service as series_service
from tests.query_count import count_statements

MD_UUID = "aaaaaaaa-bbbb-cccc-dddd-onepiece01"
MAL_ID = "13"


@pytest.fixture
def library(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///%s" % (tmp_path / "library.db"))
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(runtime.current(), "comic_sort", None, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            COMICVINE_API="test-key",
            CV_VERIFY=True,
            AUTOWANT_ALL=True,
            AUTOWANT_UPCOMING=True,
            CHMOD_DIR="0755",
            ENFORCE_PERMS=False,
            CREATE_FOLDERS=False,
            IMP_PATHS=False,
            ANNUALS_ON=False,
            DESTINATION_DIR=str(tmp_path / "library"),
            MANGA_DIR=str(tmp_path / "manga"),
            FOLDER_FORMAT="$Series",
            REPLACE_SPACES=False,
        ),
        raising=False,
    )
    yield engine
    engine.dispose()


def _row(table, column, value):
    return db.select_one(select(table).where(column == value))


def _issue_data(count):
    return [
        {
            "ComicID": "123",
            "ComicName": "Example",
            "IssueID": str(i),
            "IssueName": "Updated",
            "Issue_Number": str(i),
            "Int_IssueNumber": i * 1000,
            "IssueDate": "2025-01-01",
            "ReleaseDate": "2025-01-01",
            "SeriesStatus": "Active",
            "DigitalDate": None,
            "AltIssueNumber": None,
            "ImageURL": None,
            "ImageURL_ALT": None,
        }
        for i in range(count)
    ]


@pytest.mark.parametrize(
    "nostatus, expected",
    [
        ("True", ["Downloaded", None, "None", None]),
        ("False", ["Downloaded", "Skipped", "Skipped", "Wanted"]),
    ],
)
def test_storing_issue_metadata_reads_only_statuses_it_will_use(library, nostatus, expected):
    with library.begin() as conn:
        conn.execute(
            issues.insert(),
            [{"IssueID": str(i), "Status": status} for i, status in enumerate(["Downloaded", None, "None"])],
        )

    rows = _issue_data(4)
    # A repeated ID must see the first insert's status, even when this row is paused.
    rows.append(dict(rows[-1], SeriesStatus="Paused"))
    with count_statements(library) as sql:
        series_add.store_issue_rows(rows, nostatus=nostatus)

    stored = db.select_all(select(issues).order_by(issues.c.IssueID))
    assert [row["Status"] for row in stored] == expected
    assert all(row["IssueName"] == "Updated" for row in stored)
    assert bool(stored[-1]["DateAdded"]) == (nostatus == "False")
    reads = [stmt for stmt in sql.statements if stmt.startswith("SELECT")]
    assert len(reads) == (1 if nostatus == "False" else 0)
    assert all("IssueName" not in stmt for stmt in reads)


def test_storing_a_long_series_does_not_write_each_issue_on_its_own(library):
    with count_statements(library) as sql:
        series_add.store_issue_rows(_issue_data(250), nostatus="False")

    assert len(db.select_all(select(issues.c.IssueID))) == 250
    assert sql.count == 6  # one read and one write per 100 issues


def test_an_issue_marked_wanted_while_its_series_is_stored_stays_wanted(library, monkeypatch):
    with library.begin() as conn:
        conn.execute(issues.insert(), [{"IssueID": str(i), "Status": "Skipped"} for i in range(3)])
    read = db.select_all

    def mark_wanted_after_the_read(stmt):
        rows = read(stmt)
        with library.begin() as conn:
            conn.execute(issues.update().where(issues.c.IssueID == "1").values(Status="Wanted"))
        return rows

    monkeypatch.setattr(db, "select_all", mark_wanted_after_the_read)
    series_add.store_issue_rows(_issue_data(3), nostatus="False")

    with library.connect() as conn:
        stored = conn.execute(select(issues.c.Status, issues.c.IssueName).order_by(issues.c.IssueID)).all()
    assert stored == [("Skipped", "Updated"), ("Wanted", "Updated"), ("Skipped", "Updated")]


def test_an_issue_that_appears_while_a_long_series_is_stored_keeps_its_status(library, monkeypatch):
    write, writes = db.upsert_many_conn, []

    def appear_after_the_first_group(conn, table_name, pairs):
        write(conn, table_name, pairs)
        if not writes:
            conn.execute(issues.insert(), {"IssueID": "150", "Status": "Wanted"})
        writes.append(len(pairs))

    monkeypatch.setattr(db, "upsert_many_conn", appear_after_the_first_group)
    series_add.store_issue_rows(_issue_data(250), nostatus="False")

    assert writes == [100, 100, 50]
    with library.connect() as conn:
        kept = conn.execute(select(issues.c.Status, issues.c.IssueName).where(issues.c.IssueID == "150")).one()
    assert kept == ("Wanted", "Updated")


def test_an_issue_with_an_unreadable_date_leaves_the_issues_before_it_stored(library):
    rows = _issue_data(3)
    rows[2]["ReleaseDate"] = "junk"

    with pytest.raises(ValueError, match="does not match format"):
        series_add.store_issue_rows(rows, nostatus="False")

    assert [row["IssueID"] for row in db.select_all(select(issues.c.IssueID))] == ["0", "1"]


def test_add_series_metadata_only_stores_paused_series_and_skipped_issues(library, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "cv_url", "https://comicvine.gamespot.com/api/")
    monkeypatch.setattr(runtime.current(), "cv_rate_limiter", MagicMock())
    session = MagicMock()
    monkeypatch.setattr(runtime.current(), "cv_session", session)
    volume = {
        "id": 123,
        "name": "Example",
        "start_year": "2020",
        "count_of_issues": 1,
        "publisher": {"name": "Publisher"},
        "site_detail_url": "https://example/123",
    }
    issue = {"id": 456, "volume": {"id": 123}, "issue_number": "1", "cover_date": "2020-01-01"}
    session.get.side_effect = [
        MagicMock(json=lambda: {"status_code": 1, "results": volume}),
        MagicMock(json=lambda: {"status_code": 1, "results": [issue], "number_of_total_results": 1}),
    ]
    monkeypatch.setattr(
        "comicarr.app.library.filers.FileHandlers.folder_create",
        lambda self: {"comlocation": str(tmp_path / "library" / "Example (2020)")},
    )
    monkeypatch.setattr("comicarr.app.library.filers.FileHandlers.series_folder_collision_detection", lambda *a: None)
    search = MagicMock()
    monkeypatch.setattr("comicarr.app.search.engine.searchforissue", search)

    result = series_add.add_series("4050-123", metadata_only=True)

    assert result == {"status": "complete", "comicid": "123", "comicname": "Example", "added": True}
    assert _row(comics, comics.c.ComicID, "123")["Status"] == "Paused"
    assert _row(issues, issues.c.IssueID, "456")["Status"] == "Skipped"
    search.assert_not_called()


def test_add_series_provider_failure_is_reported_as_failed(library, monkeypatch):
    get_comic = MagicMock(return_value=None)
    emit = MagicMock()
    monkeypatch.setattr(comic_add.cv, "getComic", get_comic)
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    monkeypatch.setattr("comicarr.app.activity.producers.emit_series_activity", emit)

    result = series_add.add_series("999")

    # #1292: a failed fetch returns instead of raising and keeps the Active
    # placeholder row (so the next add retries it), and records add.failed.
    assert result == {"status": "incomplete", "reported": True}
    get_comic.assert_called_once_with("999", "comic", series=True)
    row = _row(comics, comics.c.ComicID, "999")
    assert row["ComicName"] == "Fetch failed, try refreshing. (999)"
    assert row["Status"] == "Active"
    emit.assert_called_once()
    assert emit.call_args.args == ("add", "failed", "999")
    assert emit.call_args.kwargs["reason_code"] == "import_failed"
    assert emit.call_args.kwargs["reason_detail"] == "Metadata provider fetch failed"


def test_refresh_provider_failure_of_a_library_series_is_not_a_failed_add(library, monkeypatch):
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert(), {"ComicID": "998", "ComicName": "Saga", "Status": "Active"})
    monkeypatch.setattr(comic_add.cv, "getComic", MagicMock(return_value=None))
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    emit = MagicMock()
    monkeypatch.setattr("comicarr.app.activity.producers.emit_series_activity", emit)

    result = series_add.add_series("998")

    assert result == {"status": "incomplete"}
    row = _row(comics, comics.c.ComicID, "998")
    assert row["Status"] == "Active"
    # #1346: a series with no folder used to be renamed "Comic ID: 998".
    assert row["ComicName"] == "Saga"
    emit.assert_not_called()

    # A second failed refresh must not mistake it for a placeholder add.
    assert series_add.add_series("998") == {"status": "incomplete"}
    row = _row(comics, comics.c.ComicID, "998")
    assert row["ComicName"] == "Saga"
    assert row["Status"] == "Active"
    emit.assert_not_called()


def test_refresh_provider_failure_keeps_a_paused_series_name_and_status(library, monkeypatch):
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert(), {"ComicID": "997", "ComicName": "Paper Girls", "Status": "Paused"})
    monkeypatch.setattr(comic_add.cv, "getComic", MagicMock(return_value=None))
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    emit = MagicMock()
    monkeypatch.setattr("comicarr.app.activity.producers.emit_series_activity", emit)

    assert series_add.add_series("997") == {"status": "incomplete"}

    row = _row(comics, comics.c.ComicID, "997")
    assert row["ComicName"] == "Paper Girls"
    assert row["Status"] == "Paused"
    emit.assert_not_called()


@pytest.mark.parametrize(
    ("comic_id", "name", "provider_ids"),
    [
        ("md-" + MD_UUID, "One Piece (MangaDex)", {"MangaDexID": MD_UUID, "MalID": MAL_ID}),
        ("mal-" + MAL_ID, "One Piece (MyAnimeList)", {"MalID": MAL_ID}),
    ],
)
def test_add_manga_adds_series_from_its_provider(library, tmp_path, monkeypatch, comic_id, name, provider_ids):
    import comicarr.app.manga.mangadex as mangadex
    import comicarr.app.manga.myanimelist as myanimelist
    from comicarr.app.config import ini as comicarr_config

    details = {
        "year": 1997,
        "status": "ongoing",
        "author": "Oda",
        "description": "",
        "cover_url": None,
        "alt_titles": [],
    }
    monkeypatch.setattr(
        mangadex,
        "get_manga_details",
        lambda *a, **k: {
            **details,
            "name": "One Piece (MangaDex)",
            "id": "md-" + MD_UUID,
            "url": "https://mangadex.org/title/x",
            "mal_id": MAL_ID,
        },
    )
    monkeypatch.setattr(
        myanimelist,
        "get_manga_details",
        lambda *a, **k: {
            **details,
            "name": "One Piece (MyAnimeList)",
            "url": "https://myanimelist.net/manga/13",
            "last_chapter": None,
        },
    )
    monkeypatch.setattr(mangadex, "find_by_mal_id", lambda *a, **k: None)
    monkeypatch.setattr(manga_add, "_populate_manga_chapters", lambda *a, **k: 0)
    monkeypatch.setattr(metadata_service, "getImage", lambda *a, **k: None)
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    monkeypatch.setattr(comicarr_config, "get_manga_destination", lambda: str(tmp_path / "manga"))

    result = series_add.add_manga(comic_id)

    assert result["status"] == "complete"
    assert result["comicid"] == comic_id
    row = _row(comics, comics.c.ComicID, comic_id)
    assert row["ComicName"] == name
    for column, value in provider_ids.items():
        assert row[column] == value


@pytest.mark.parametrize("comic_id", ["md-" + MD_UUID, "mal-" + MAL_ID])
@pytest.mark.parametrize("cover", ["success", "retry", "broken"])
def test_an_announced_manga_opens_before_its_cover_and_chapters(library, tmp_path, monkeypatch, comic_id, cover):
    import comicarr.app.manga.mangadex as mangadex
    import comicarr.app.manga.myanimelist as myanimelist
    from comicarr.app.config import ini as comicarr_config

    details = {"name": "One Piece", "year": 1997, "cover_url": "https://covers.example/1.jpg", "alt_titles": []}
    order = []

    def step(name):
        row = _row(comics, comics.c.ComicID, comic_id)
        order.append((name, row["ComicName"], row["ComicImageURL"]))

    def get_image(*_args, **_kwargs):
        step("cover")
        if cover == "broken":
            raise RuntimeError("disk is full")
        return {"status": cover, "coversize": 1}

    monkeypatch.setattr(mangadex, "get_manga_details", lambda *a, **k: details)
    monkeypatch.setattr(myanimelist, "get_manga_details", lambda *a, **k: details)
    monkeypatch.setattr(mangadex, "find_by_mal_id", lambda *a, **k: None)
    monkeypatch.setattr(manga_add, "_populate_manga_chapters", lambda *a, **k: step("chapters"))
    monkeypatch.setattr(manga_add, "emit_add_activity", lambda status, *a, **k: step(status))
    monkeypatch.setattr(metadata_service, "getImage", get_image)
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    monkeypatch.setattr(comicarr_config, "get_manga_destination", lambda: str(tmp_path / "manga"))

    comic_add.add_comic(comic_id, announce=True)

    url = details["cover_url"]
    assert order == [
        ("started", "One Piece", None),
        ("cover", "One Piece", None),
        ("chapters", "One Piece", url),
        ("succeeded", "One Piece", url),
    ], "a page that knows the cover's address downloads it a second time"
    cached = "cache/%s.jpg" % comic_id
    assert _row(comics, comics.c.ComicID, comic_id)["ComicImage"] == (cached if cover == "success" else url)

    order.clear()
    comic_add.add_comic(comic_id, announce=True)
    assert [name for name, *_ in order] == ["cover", "chapters", "succeeded"], "a series that has a page already"


@pytest.fixture
def acquisition_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    yield RunLedger(get_engine())
    shutdown_engine()


def test_refresh_series_records_run_then_hands_it_to_the_refresh_queue(acquisition_ledger, monkeypatch):
    refresh_queue = queue.Queue()
    start_worker = MagicMock()
    monkeypatch.setattr(add_workers, "_mass_add_runtime_context", lambda: None)
    monkeypatch.setattr(runtime.current(), "refresh_queue", refresh_queue)
    monkeypatch.setattr(add_workers, "_start_refresh_worker", start_worker)

    run_id = series_add.refresh_series([{"comicid": 160294, "comicname": "Absolute Batman", "seriesyear": "2024"}])

    assert refresh_queue.get_nowait() == {
        "comicid": "160294",
        "comicname": "Absolute Batman",
        "seriesyear": "2024",
        "run_id": run_id,
    }
    assert refresh_queue.empty()
    assert acquisition_ledger.get_item(run_id, "series", "160294")["state"] == "accepted"
    assert acquisition_ledger.get_run(run_id)["accepted_count"] == 1
    start_worker.assert_called_once_with()
    assert series_add.refresh_series([]) is None


def test_queue_series_adds_and_issue_wants_feed_the_mass_add_worker(monkeypatch):
    add_list = queue.Queue()
    issue_watch_list = queue.Queue()
    running = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(add_workers, "_mass_add_runtime_context", lambda: None)
    monkeypatch.setattr(runtime.current(), "add_list", add_list)
    monkeypatch.setattr(runtime.current(), "issue_watch_list", issue_watch_list)
    monkeypatch.setattr(runtime.current(), "mass_add_pool", running, raising=False)
    watch = {"comicid": "123", "comicname": None, "seriesyear": None, "location": "/library/Example"}

    series_add.queue_series_adds([watch])
    series_add.queue_issue_wants(["456"])

    assert add_list.get_nowait() == watch
    assert issue_watch_list.get_nowait() == "456"
    assert runtime.current().mass_add_pool is running


@pytest.mark.parametrize(
    ("result", "reports"),
    [
        ({"status": "complete"}, 0),
        ({"status": "incomplete"}, 1),
        (None, 1),
        ({"status": "duplicate"}, 0),
        # The metadata fetch failed, which was reported there.
        ({"status": "incomplete", "reported": True}, 0),
    ],
)
def test_the_mass_add_worker_reports_an_add_that_stopped_early(monkeypatch, result, reports):
    emit = MagicMock()
    monkeypatch.setattr(add_workers, "emit_add_activity", emit)
    monkeypatch.setattr(add_workers.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(add_workers.comic_add, "add_comic", MagicMock(return_value=result))
    series_queue = queue.Queue()
    series_queue.put({"comicid": "123", "comicname": "Example", "seriesyear": "2024"})
    series_queue.put("exit")

    add_workers.run_mass_add_queue(series_queue, queue.Queue())

    assert emit.call_count == reports
    if reports:
        assert emit.call_args.args == ("failed", "123")
        assert emit.call_args.kwargs["comicname"] == "Example"


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("comic_id", ["md-" + MD_UUID, "mal-" + MAL_ID])
def test_a_failed_manga_fetch_is_reported_once(library, monkeypatch, comic_id, known):
    import comicarr.app.manga.mangadex as mangadex
    import comicarr.app.manga.myanimelist as myanimelist

    if known:
        db.upsert("comics", {"ComicName": "Example", "Status": "Active"}, {"ComicID": comic_id})
    emit = MagicMock()
    monkeypatch.setattr(add_workers, "emit_add_activity", emit)
    monkeypatch.setattr(manga_add, "emit_add_activity", emit)
    monkeypatch.setattr(add_workers.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(mangadex, "get_manga_details", lambda *a, **k: None)
    monkeypatch.setattr(myanimelist, "get_manga_details", lambda *a, **k: None)
    series_queue = queue.Queue()
    series_queue.put({"comicid": comic_id, "comicname": "Example", "seriesyear": None})
    series_queue.put("exit")

    add_workers.run_mass_add_queue(series_queue, queue.Queue())

    emit.assert_called_once()


def test_a_failed_metron_add_is_reported_once(library, monkeypatch):
    emit = MagicMock()
    monkeypatch.setattr(add_workers, "emit_add_activity", emit)
    monkeypatch.setattr(comic_add, "emit_add_activity", emit)
    monkeypatch.setattr(add_workers.time, "sleep", lambda seconds: None)
    monkeypatch.setattr("comicarr.app.metadata.metron.get_cv_id", lambda _id: "999")
    monkeypatch.setattr(comic_add.cv, "getComic", lambda *a, **k: None)
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)
    series_queue = queue.Queue()
    series_queue.put({"comicid": "metron-7", "comicname": "Example", "seriesyear": None})
    series_queue.put("exit")

    add_workers.run_mass_add_queue(series_queue, queue.Queue())

    emit.assert_called_once()
    assert emit.call_args.args == ("failed", "999")


@pytest.fixture
def activity_log(library, monkeypatch):
    monkeypatch.setattr("comicarr.app.activity.events.get_engine", lambda: library)


@pytest.mark.parametrize("fails", [False, True])
def test_an_add_is_pending_from_the_queue_until_its_end_is_reported(monkeypatch, fails):
    add_list, pending = queue.Queue(), []
    monkeypatch.setattr(add_workers, "_mass_add_runtime_context", lambda: None)
    monkeypatch.setattr(runtime.current(), "add_list", add_list)
    monkeypatch.setattr(add_workers.time, "sleep", lambda seconds: None)

    def note(*args, **kwargs):
        pending.append(add_workers.is_add_pending("999"))

    def add(*args, **kwargs):
        note()
        if fails:
            raise OSError("no folder")

    monkeypatch.setattr(add_workers.logger, "info", note)
    monkeypatch.setattr(add_workers, "emit_add_activity", note)
    monkeypatch.setattr(comic_add, "add_comic", add)
    add_list.put({"comicid": "999", "comicname": None, "seriesyear": None})
    add_list.put("exit")

    add_workers.run_mass_add_queue(add_list, queue.Queue())

    assert pending == [True, True, True]
    assert not add_workers.is_add_pending("999")


def test_the_add_status_tells_two_tries_of_one_series_apart(activity_log, monkeypatch):
    add_list, seen = queue.Queue(), []
    monkeypatch.setattr(add_workers, "_mass_add_runtime_context", lambda: None)
    monkeypatch.setattr(runtime.current(), "add_list", add_list)
    monkeypatch.setattr(add_workers.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(series_service, "ComicSort", lambda **k: None)

    def no_answer(*args, **kwargs):
        seen.append(series_service.get_add_status("999")["status"])

    monkeypatch.setattr(comic_add.cv, "getComic", no_answer)

    def queue_add():
        add_list.put({"comicid": "999", "comicname": None, "seriesyear": None})
        return series_service.get_add_status("999")

    def work():
        add_list.put("exit")
        add_workers.run_mass_add_queue(add_list, queue.Queue())
        return series_service.get_add_status("999")

    assert series_service.get_add_status("999") == {"status": "missing"}
    assert queue_add() == {"status": "adding"}
    first = work()
    # The failure of the first try is no answer about the second.
    assert queue_add() == {"status": "adding"}
    second = work()

    assert seen == ["adding", "adding"]
    assert (first["status"], second["status"]) == ("failed", "failed")
    assert first["event"]["event_id"] < second["event"]["event_id"]


@pytest.mark.parametrize(
    ("row_status", "events", "expected"),
    [
        ("Active", ["started", "succeeded"], "added"),
        ("Active", ["failed", "succeeded"], "added"),
        ("Active", [], "added"),
        # A refresh of a series in the library.
        ("Loading", ["started", "succeeded"], "added"),
        # The server stopped during the add.
        ("Loading", ["started"], "missing"),
        # Deleted.
        (None, ["started", "succeeded"], "missing"),
    ],
)
def test_the_add_status_of_a_series_that_is_not_being_added(activity_log, row_status, events, expected):
    from comicarr.app.series.add_activity import emit_add_activity

    for status in events:
        emit_add_activity(status, "123", comicname="Example")
    if row_status:
        db.upsert("comics", {"ComicName": "Example", "Status": row_status}, {"ComicID": "123"})

    assert series_service.get_add_status("123")["status"] == expected


@pytest.mark.parametrize(
    ("name", "row_status"),
    [
        # A restart interrupted it before the first answer.
        ("Comic ID: 123", "Loading"),
        # It failed so long ago that the log has forgotten.
        ("Fetch failed, try refreshing. (123)", "Active"),
    ],
)
def test_the_add_status_of_a_row_without_a_series(activity_log, name, row_status):
    db.upsert("comics", {"ComicName": name, "Status": row_status}, {"ComicID": "123"})

    assert series_service.get_add_status("123") == {"status": "missing"}
