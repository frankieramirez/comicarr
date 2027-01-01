#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A series refresh must not lose issues when ComicVine stops answering partway.

The refresh deletes a series' stored issues and writes ComicVine's list in
their place, so a list that is missing a page used to delete issues along with
their statuses. Only the HTTP session and the file rescan are faked here; the
client, the add and the refresh are the real ones.
"""

import datetime
import queue
import re
import sqlite3
import threading
from collections import defaultdict
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError

from comicarr.app.common import configured
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, metadata
from comicarr.app.metadata import service as metadata_service
from comicarr.app.metadata.cv_cache import CVCache
from comicarr.app.series import add, comic_add, folder_rescan, same_issue, watchlist_refresh
from comicarr.app.series import queries as series_queries
from comicarr.app.series import service as series_service
from tests.query_count import count_statements

SERIES, ANNUAL = "7001", "7002"
RATE_LIMITED = (
    "<response><error>Rate limit exceeded. Slow down cowboy.</error><limit>0</limit><offset>0</offset>"
    "<number_of_page_results>0</number_of_page_results><number_of_total_results>0</number_of_total_results>"
    "<status_code>107</status_code><results></results></response>"
)

# What a load balancer sends when the site behind it is down. Unlike most error pages it is good XML.
GATEWAY = (502, "<html><head><title>502 Bad Gateway</title></head><body><center><h1>502</h1></center></body></html>")


class _Config(SimpleNamespace):
    """Settings the test does not name read as switched off."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


class _ComicVine:
    """Serves volumes by id; ``fail`` maps a request to the answer it gets instead.

    A request is named ``volume:<id>``, ``issues:<id>:<offset>`` or ``search``. An answer can be ``(status, body)``.
    """

    def __init__(self):
        self.volumes = {SERIES: ("Harbor Lights", 250), ANNUAL: ("Harbor Lights Special", 2)}
        self.fail = {}
        self.dates = {}  # issue number: (cover date, store date), when they are not the usual ones
        self.entries = {}  # place in the list: (issue id, issue number, title), when they are not the usual ones
        self.counted = {}  # volume id: the issues the volume itself counts, when it is behind its list
        self.edited = {}  # volume id: (name, publisher, address, year), when an editor changed them
        self.requests = []

    def get(self, url, **_kwargs):
        if "/volume/" in url:
            volume_id = re.search(r"/volume/(?:4050-)?(\d+)/", url).group(1)
            name, body = "volume:%s" % volume_id, self._volume(volume_id)
        elif "/issues/" in url:
            volume_id = re.search(r"filter=volume:(\d+)", url).group(1)
            offset = int(re.search(r"&offset=(\d+)", url).group(1))
            name, body = "issues:%s:%s" % (volume_id, offset), self._issues(volume_id, offset)
        else:
            name, body = "search", self._answer(0, "")
        self.requests.append(name)
        body = self.fail.get(name, body)
        if isinstance(body, Exception):
            raise body
        status, body = body if isinstance(body, tuple) else (200, body)
        return SimpleNamespace(status_code=status, content=body.encode(), text=body)

    @staticmethod
    def _answer(total, results):
        return (
            "<response><error>OK</error><number_of_total_results>%d</number_of_total_results>"
            "<status_code>1</status_code><results>%s</results></response>" % (total, results)
        )

    def _volume(self, volume_id):
        name, count = self.volumes[volume_id]
        usual = (name, "Harbor", "https://cv.example/%s" % volume_id, "2004")
        name, publisher, address, year = self.edited.get(volume_id, usual)
        listed = "".join(
            "<issue><id>%s%03d</id><name>N</name><issue_number>%d</issue_number><site_detail_url>u</site_detail_url></issue>"
            % (volume_id, n, n)
            for n in range(1, self.counted.get(volume_id, count) + 1)
        )
        return self._answer(
            1,
            "<aliases></aliases><count_of_issues>%d</count_of_issues><deck></deck><description>x</description>"
            "<first_issue><id>%s001</id><name>N</name><issue_number>1</issue_number></first_issue>"
            "<image><super_url>i</super_url><small_url>i</small_url><thumb_url>i</thumb_url></image>"
            "<issues>%s</issues><name>%s</name><publisher><id>1</id><name>%s</name></publisher>"
            "<site_detail_url>%s</site_detail_url><start_year>%s</start_year>"
            % (count, volume_id, listed, name, publisher, address, year),
        )

    def _issues(self, volume_id, offset):
        count = self.volumes[volume_id][1]
        page = "".join(
            "<issue><cover_date>%s</cover_date><store_date>%s</store_date><id>%s</id>"
            "<issue_number>%s</issue_number><name>%s</name></issue>"
            % (
                *self.dates.get(n, ("2004-01-01", "2004-01-01")),
                *self.entries.get(n, ("%s%03d" % (volume_id, n), n, "N")),
            )
            for n in range(offset + 1, min(offset + 100, count) + 1)
        )
        return self._answer(count, page)


def _run_worker(comicid=SERIES):
    """Refresh the series as its queue does."""
    maintenance = SimpleNamespace(
        lease=lambda *_a, **_k: nullcontext(SimpleNamespace()), assert_lease_current=lambda _lease: None
    )
    commands = queue.Queue()
    commands.put({"comicid": comicid, "comicname": "Harbor Lights", "seriesyear": "2004"})
    monitor = threading.Thread(target=lambda: (commands.join(), commands.put("exit")), daemon=True)
    monitor.start()
    watchlist_refresh.run_refresh_queue(commands, maintenance=maintenance)


@pytest.fixture
def library(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///%s" % (tmp_path / "comicarr.db"))
    metadata.create_all(engine)
    comicvine = _ComicVine()
    emit = MagicMock(return_value={"event_id": 1})
    context = runtime.current()
    config = _Config(
        COMICVINE_API="key",
        CV_ONLY=True,
        CV_ONETIMER=1,
        CV_VERIFY=True,
        ANNUALS_ON=True,
        AUTOWANT_ALL=False,
        AUTOWANT_UPCOMING=False,
        BIGGIE_PUB=55,
        INDIE_PUB=75,
        CREATE_FOLDERS=True,
        ALTERNATE_LATEST_SERIES_COVERS=False,
        SETDEFAULTVOLUME=False,
        CACHE_DIR=str(tmp_path / "cache"),
        PROBLEM_DATES=[],
        CV_CACHE_ENABLED=True,
        CV_CACHE_TTL_METADATA=604800,
        CV_CACHE_TTL_SEARCH=86400,
    )
    monkeypatch.setattr(watchlist_refresh, "REFRESH_GAP", 0)
    monkeypatch.setattr(watchlist_refresh, "LIMIT_WAIT", 0)
    monkeypatch.setattr(context, "cv_limit_reached_at", None)
    monkeypatch.setattr(context, "config", config)
    monkeypatch.setattr(context, "import_lock", False)
    monkeypatch.setattr(context, "cv_url", "https://cv.example/api/")
    monkeypatch.setattr(context, "cv_session", comicvine)
    monkeypatch.setattr(context, "cv_rate_limiter", MagicMock())
    monkeypatch.setattr(context, "cv_cache", None)
    monkeypatch.setattr(context, "backend_status_cv", "up")
    monkeypatch.setattr(context, "publisher_imprints", {"publishers": []}, raising=False)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(series_service, "ComicSort", lambda *_a, **_k: None)
    monkeypatch.setattr(metadata_service, "getImage", lambda *_a, **_k: {"coversize": 0, "status": "success"})
    monkeypatch.setattr(folder_rescan, "force_rescan", MagicMock())
    monkeypatch.setattr("comicarr.app.activity.producers.emit_series_activity", emit)
    monkeypatch.setattr(comic_add, "emit_add_activity", emit)

    folder = tmp_path / "Harbor Lights (2004)"
    folder.mkdir()
    series = {
        "ComicID": SERIES,
        "ComicName": "Harbor Lights",
        "ComicYear": "2004",
        "ComicLocation": str(folder),
        "ContentType": "comic",
        "Status": "Active",
        "DetailURL": "https://cv.example/%s" % SERIES,
        "LastUpdated": "2024-01-01 00:00:00",
        "Have": 250,
        "Total": 250,
    }
    stored = {"ComicID": SERIES, "ComicName": "Harbor Lights", "IssueDate": "2004-01-01", "ReleaseDate": "2004-01-01"}
    with engine.begin() as conn:
        conn.execute(comics.insert(), series)
        conn.execute(
            issues.insert(),
            [
                {**stored, "IssueID": "%s%03d" % (SERIES, n), "Issue_Number": str(n), "Status": "Archived"}
                for n in range(1, 251)
            ],
        )

    def statuses(table=issues):
        counts = defaultdict(int)
        with engine.connect() as conn:
            for (status,) in conn.execute(select(table.c.Status).where(table.c.ComicID == SERIES)):
                counts[status] += 1
        return dict(counts)

    def set_series(**values):
        with engine.begin() as conn:
            conn.execute(comics.update().where(comics.c.ComicID == SERIES).values(**values))

    def series_row():
        with engine.connect() as conn:
            return dict(conn.execute(select(comics).where(comics.c.ComicID == SERIES)).mappings().one())

    def add_annuals():
        with engine.begin() as conn:
            conn.execute(
                annuals.insert(),
                [
                    {
                        **stored,
                        "IssueID": "%s%03d" % (ANNUAL, n),
                        "Issue_Number": str(n),
                        "Int_IssueNumber": n * 1000,
                        "Status": "Archived",
                        "ReleaseComicID": ANNUAL,
                        "ReleaseComicName": "Harbor Lights Special",
                        "Deleted": 0,
                    }
                    for n in (1, 2)
                ],
            )

    return SimpleNamespace(
        comicvine=comicvine,
        config=config,
        emit=emit,
        engine=engine,
        statuses=statuses,
        set_series=set_series,
        series_row=series_row,
        add_annuals=add_annuals,
        refresh=_run_worker,
        monkeypatch=monkeypatch,
    )


def test_a_complete_refresh_keeps_every_status(library):
    library.add_annuals()

    library.refresh()

    assert library.statuses() == {"Archived": 250}
    assert library.statuses(annuals) == {"Archived": 2}, "an annual ComicVine's search does not list is still known"
    assert library.emit.call_args.args[:2] == ("refresh", "succeeded")


def test_a_refresh_keeps_the_day_an_issue_was_added(library):
    """Without it the next daily search takes every old Wanted issue for a new one."""
    library.add_annuals()
    with library.engine.begin() as conn:
        conn.execute(issues.update().values(Status="Wanted", DateAdded="2020-02-03"))
        conn.execute(annuals.update().values(Status="Wanted", DateAdded="2020-02-03"))

    library.refresh()

    with library.engine.connect() as conn:
        for table, count in ((issues, 250), (annuals, 2)):
            assert conn.execute(select(table.c.Status, table.c.DateAdded)).all() == [("Wanted", "2020-02-03")] * count


def test_a_refresh_does_not_write_each_issue_on_its_own(library):
    with library.engine.begin() as conn:
        skipped = issues.c.IssueID.like("%5")
        conn.execute(issues.update().where(skipped).values(Status="Skipped", AcquisitionIntent="skipped"))
        conn.execute(issues.update().where(~skipped).values(Location="a.cbz", ComicSize="9"))

    with count_statements(library.engine) as sql:
        library.refresh()

    assert library.statuses() == {"Archived": 225, "Skipped": 25}
    with library.engine.connect() as conn:
        kept = conn.execute(select(issues.c.Location, issues.c.AcquisitionIntent).order_by(issues.c.IssueID)).all()
    assert kept == [(None, "skipped") if n % 10 == 5 else ("a.cbz", None) for n in range(1, 251)]
    writes = [stmt for stmt in sql.statements if not stmt.startswith("SELECT")]
    assert len(writes) < 25, "250 issues are written in groups"


class _Killed(BaseException):
    """The process is gone: no handler for an ordinary error may run."""


def _stop_at_write(engine, number, error):
    """Raise ``error`` before the ``number``-th write to the issues or annuals from now on, once."""
    writes = []

    def stop(_conn, _cursor, statement, *_args):
        if statement.startswith(("INSERT INTO issues", "INSERT INTO annuals", "DELETE FROM")):
            writes.append(statement)
            if len(writes) == number:
                raise error

    event.listen(engine, "before_cursor_execute", stop)
    return writes, lambda: event.remove(engine, "before_cursor_execute", stop)


def test_a_refresh_stopped_half_way_leaves_the_issues_as_they_were(library):
    library.add_annuals()
    writes, unhook = _stop_at_write(library.engine, 0, None)
    library.refresh()
    unhook()
    assert sum(stmt.startswith("DELETE") for stmt in writes) == 2

    for number in range(1, len(writes) + 1):
        _, unhook = _stop_at_write(library.engine, number, _Killed())
        with pytest.raises(_Killed):
            library.refresh()
        unhook()

        assert library.statuses() == {"Archived": 250}, "stopped at write %d" % number
        assert library.statuses(annuals) == {"Archived": 2}, "stopped at write %d" % number


@pytest.mark.parametrize("message", ["database is locked", "Deadlock found when trying to get lock"])
def test_a_refresh_the_database_undoes_is_stored_again_from_the_start(library, monkeypatch, message):
    library.add_annuals()
    slept = []
    monkeypatch.setattr(db.time, "sleep", slept.append)
    _stop_at_write(library.engine, 5, OperationalError("INSERT", None, Exception(message)))

    library.refresh()

    assert slept == [1]
    assert library.statuses() == {"Archived": 250}
    assert library.statuses(annuals) == {"Archived": 2}
    assert library.emit.call_args.args[:2] == ("refresh", "succeeded")


@pytest.mark.parametrize(
    "request_name, answer",
    [
        ("issues:%s:0" % SERIES, ConnectionError("dropped")),
        ("issues:%s:100" % SERIES, ConnectionError("dropped")),
        ("issues:%s:200" % SERIES, ConnectionError("dropped")),
        ("issues:%s:0" % SERIES, RATE_LIMITED),
        ("issues:%s:200" % SERIES, RATE_LIMITED),
        ("issues:%s:200" % SERIES, "<html>gateway timeout"),
        ("issues:%s:200" % SERIES, GATEWAY),
        ("issues:%s:200" % SERIES, (200, GATEWAY[1])),
        ("issues:%s:200" % SERIES, _ComicVine._answer(250, "")),
        ("issues:%s:0" % SERIES, _ComicVine._answer(0, "")),
        ("volume:%s" % SERIES, RATE_LIMITED),
        ("volume:%s" % ANNUAL, ConnectionError("dropped")),
        ("issues:%s:0" % ANNUAL, RATE_LIMITED),
    ],
    ids=[
        "first-page-dropped",
        "second-page-dropped",
        "last-page-dropped",
        "first-page-rate-limited",
        "last-page-rate-limited",
        "last-page-unreadable",
        "last-page-gateway-down",
        "last-page-login",
        "last-page-empty",
        "issue-list-empty",
        "series-rate-limited",
        "annual-dropped",
        "annual-issues-rate-limited",
    ],
)
@pytest.mark.parametrize("status", ["Active", "Paused"])
def test_a_refresh_comicvine_cuts_short_changes_no_issue(library, request_name, answer, status):
    library.add_annuals()
    library.set_series(Status=status)
    library.comicvine.fail = {request_name: answer}

    library.refresh()

    assert request_name in library.comicvine.requests
    assert library.statuses() == {"Archived": 250}
    assert library.statuses(annuals) == {"Archived": 2}
    assert library.series_row()["Status"] == status
    assert library.series_row()["LastUpdated"] == "2024-01-01 00:00:00", "the series is still due a refresh"
    assert library.emit.call_args.args[:2] == ("refresh", "failed")

    library.comicvine.fail = {}
    library.refresh()

    assert library.statuses() == {"Archived": 250}
    assert library.statuses(annuals) == {"Archived": 2}
    assert library.series_row()["Status"] == status


def _while_comicvine_answers(library, monkeypatch, asked, change):
    ask = library.comicvine.get

    def get(url, **kwargs):
        answer = ask(url, **kwargs)
        if library.comicvine.requests[-1] == asked:
            monkeypatch.setattr(library.comicvine, "get", ask)
            change()
        return answer

    monkeypatch.setattr(library.comicvine, "get", get)


PRESSED = [("Active", "pause_comic", "Paused"), ("Paused", "resume_comic", "Active")]


@pytest.mark.parametrize("cut_short", [False, True])
@pytest.mark.parametrize("before, press, after", PRESSED)
@pytest.mark.parametrize("asked", ["volume:%s" % SERIES, "issues:%s:0" % SERIES, "issues:%s:100" % SERIES])
def test_a_series_paused_or_resumed_during_a_refresh_stays_so(
    library, monkeypatch, asked, before, press, after, cut_short
):
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 251)
    library.config.AUTOWANT_ALL = True
    library.set_series(Status=before)
    _while_comicvine_answers(library, monkeypatch, asked, lambda: getattr(series_queries, press)(SERIES))
    if cut_short:
        library.comicvine.fail = {"issues:%s:200" % SERIES: ConnectionError("dropped")}

    library.refresh()

    assert library.series_row()["Status"] == after
    if not cut_short:
        new = {"Active": "Wanted", "Paused": "Skipped"}[after]
        assert library.statuses() == {"Archived": 250, new: 1}, "the issue that came with the refresh"


@pytest.mark.parametrize("asked", ["volume:%s" % SERIES, "issues:%s:100" % SERIES])
def test_a_paused_series_stays_so_when_comicarr_is_killed_during_its_refresh(library, monkeypatch, asked):
    library.set_series(Status="Paused")
    monkeypatch.setattr(series_queries, "_before_loading", {})
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 251)
    library.config.AUTOWANT_ALL = True

    def killed():
        raise _Killed

    _while_comicvine_answers(library, monkeypatch, asked, killed)
    with pytest.raises(_Killed):
        library.refresh()
    series_queries._before_loading.clear()
    assert library.series_row()["Status"] == "Paused"

    library.refresh()

    assert library.series_row()["Status"] == "Paused"
    assert library.statuses() == {"Archived": 250, "Skipped": 1}


@pytest.mark.parametrize("status", ["Active", "Paused"])
@pytest.mark.parametrize("ending", ["done", "cut short", "taken off ComicVine"])
def test_the_folder_of_a_series_can_be_changed_when_its_refresh_is_over(library, monkeypatch, status, ending):
    library.set_series(Status=status)
    during = []

    def refreshing():
        stored = library.series_row()["Status"]
        during.append((stored, series_queries.is_refreshing(SERIES, stored)))

    _while_comicvine_answers(library, monkeypatch, "volume:%s" % SERIES, refreshing)
    if ending == "cut short":
        library.comicvine.fail = {"issues:%s:200" % SERIES: ConnectionError("dropped")}
    elif ending == "taken off ComicVine":
        library.set_series(DetailURL="https://cv.example/another")
        monkeypatch.setattr(comic_add.cv, "check_that_biatch", lambda *_args: True)

    library.refresh()

    assert during == [("Loading" if status == "Active" else "Paused", True)]
    assert not series_queries.is_refreshing(SERIES, library.series_row()["Status"])


def _break(library, monkeypatch, what):
    if what == "cover":
        monkeypatch.setattr(metadata_service, "getImage", MagicMock(side_effect=ConnectionError("cut off")))
    elif what == "year":
        broken = library.comicvine._volume(SERIES).replace("2004</start_year>", "</start_year>")
        library.comicvine.fail = {"volume:%s" % SERIES: broken}
        monkeypatch.setattr(comic_add.cv, "getComic", _first_issue_fails(comic_add.cv.getComic))
    else:
        library.comicvine.fail = {what % SERIES: GATEWAY}


def _first_issue_fails(get_comic):
    def asked(comicid, rtype, *args, **kwargs):
        if rtype == "firstissue":
            raise ValueError("unreadable")
        return get_comic(comicid, rtype, *args, **kwargs)

    return asked


@pytest.mark.parametrize("status", ["Active", "Paused"])
@pytest.mark.parametrize("what", ["volume:%s", "issues:%s:0", "issues:%s:200", "cover", "year"])
def test_a_refresh_that_fails_in_any_way_does_not_stay_on_loading(library, monkeypatch, status, what):
    library.set_series(Status=status)
    with monkeypatch.context() as broken:
        _break(library, broken, what)
        library.refresh()

    assert library.emit.call_args.args[:2] == ("refresh", "failed")
    assert library.series_row()["Status"] == status
    assert library.series_row()["ComicName"] == "Harbor Lights"
    assert library.statuses() == {"Archived": 250}

    library.comicvine.fail = {}
    library.refresh()
    assert library.emit.call_args.args[:2] == ("refresh", "succeeded")
    assert library.series_row()["Status"] == status


@pytest.mark.parametrize("what", ["volume:%s", "issues:%s:0", "cover", "year"])
def test_an_add_that_fails_in_any_way_can_be_done_again(library, monkeypatch, what):
    _forget_series(library)
    with monkeypatch.context() as broken:
        _break(library, broken, what)
        try:
            assert comic_add.add_comic(SERIES)["status"] == "incomplete"
        except (ConnectionError, ValueError):
            pass

    assert library.series_row()["Status"] == "Active"
    assert series_queries.is_failed_add_placeholder(SERIES)

    library.comicvine.fail = {}
    assert comic_add.add_comic(SERIES) == {"status": "complete"}
    assert library.series_row()["ComicName"] == "Harbor Lights"
    assert library.statuses() == {"Skipped": 250}


def test_the_folder_and_names_changed_during_a_refresh_stay(library, monkeypatch, tmp_path):
    library.set_series(AlternateSearch="Harbour Lights")
    changed = {"ComicLocation": str(tmp_path / "elsewhere"), "dirlocked": 1, "AlternateSearch": "Harbor Light"}
    _while_comicvine_answers(library, monkeypatch, "volume:%s" % SERIES, lambda: library.set_series(**changed))

    library.refresh()

    row = library.series_row()
    assert {column: row[column] for column in changed} == changed


@pytest.mark.parametrize("before, press, after", PRESSED)
@pytest.mark.parametrize("asked", ["volume:%s" % SERIES, "issues:%s:100" % SERIES])
def test_two_refreshes_at_once_keep_the_series_as_it_was(library, monkeypatch, asked, before, press, after):
    library.set_series(Status=before)

    def again():
        watchlist_refresh.refresh_series_list([SERIES], calledfrom="refresh")

    _while_comicvine_answers(library, monkeypatch, asked, again)
    library.refresh()
    assert library.series_row()["Status"] == before

    _while_comicvine_answers(library, monkeypatch, asked, lambda: (getattr(series_queries, press)(SERIES), again()))
    library.refresh()
    assert library.series_row()["Status"] == after


def test_a_failed_annual_search_keeps_the_known_annuals(library):
    library.add_annuals()
    library.comicvine.fail = {"search": ConnectionError("dropped")}

    library.refresh()

    assert library.statuses(annuals) == {"Archived": 2}
    assert library.statuses() == {"Archived": 250}


def _found_by_the_annual_search(monkeypatch):
    """The search for annuals answers with a series that is not one, as ComicVine's nearly always does."""
    other = {"comicid": "9001", "description": "Another series", "issues": "1", "name": "Harbor Annual"}
    monkeypatch.setattr(comic_add.mb, "findComic", lambda *_args, **_kwargs: [other])


def _rows(library, table):
    with library.engine.connect() as conn:
        return {row["IssueID"]: dict(row) for row in conn.execute(select(table)).mappings()}


STATE = ("Status", "AcquisitionIntent", "Location", "ComicSize")
MEANWHILE = {
    "wanted": ("Wanted", "wanted", None, None),
    "skipped": ("Skipped", "skipped", None, None),
    "archived": ("Archived", None, None, None),
    "grabbed": ("Snatched", "wanted", None, None),
    "imported": ("Downloaded", "wanted", "A name no rescan can read.cbz", "9"),
}


@pytest.mark.parametrize("asked", ["volume:%s" % SERIES, "issues:%s:200" % SERIES, "issues:%s:0" % ANNUAL])
def test_what_happens_to_an_issue_during_a_refresh_outlasts_it(library, monkeypatch, asked):
    """It was read before the refresh waited for ComicVine and written back afterwards."""
    library.add_annuals()
    _found_by_the_annual_search(monkeypatch)
    edited, deleted = "%s250" % SERIES, "%s249" % SERIES
    with library.engine.begin() as conn:
        conn.execute(issues.update().values(Status="Skipped"))
        conn.execute(issues.update().where(issues.c.IssueID.in_(["%s004" % SERIES, deleted])).values(Status="Wanted"))
        date = {"IssueDate": "1999-12-31", "IssueDate_Edit": "1999-12-31c"}
        conn.execute(issues.update().where(issues.c.IssueID == edited).values(date))
    changed = {
        **{(issues, "%s%03d" % (SERIES, n)): state for n, state in enumerate(MEANWHILE.values(), start=1)},
        (issues, edited): MEANWHILE["wanted"],
        (annuals, "%s001" % ANNUAL): MEANWHILE["wanted"],
        (annuals, "%s002" % ANNUAL): MEANWHILE["grabbed"],
    }
    ask = library.comicvine.get

    def get(url, **kwargs):
        answer = ask(url, **kwargs)
        if library.comicvine.requests[-1] == asked:
            with library.engine.begin() as conn:
                for (table, issue_id), state in changed.items():
                    conn.execute(table.update().where(table.c.IssueID == issue_id).values(dict(zip(STATE, state))))
                conn.execute(issues.delete().where(issues.c.IssueID == deleted))
        return answer

    monkeypatch.setattr(library.comicvine, "get", get)

    library.refresh()

    stored = {table: _rows(library, table) for table in (issues, annuals)}
    assert {key: tuple(stored[key[0]][key[1]][name] for name in STATE) for key in changed} == changed
    assert stored[issues][edited]["IssueDate"] == "1999-12-31", "ComicVine's date is not the one the user set"
    assert stored[issues][deleted]["Status"] == "Wanted", "the refresh stores it again, as it was"
    assert library.statuses()["Skipped"] == 244, "every other issue is as it was"


def _reread_for_the_pull_list():
    """What the pull list asks for when a new issue of the series comes out."""
    add.update_issue_data(SERIES, "Harbor Lights", calledfrom="weeklycheck", serieslast_updated="2024-01-01 00:00:00")


def _out_of_step():
    """A refresh of a series that counts more files than ComicVine lists issues."""
    watchlist_refresh.refresh_series_list([SERIES])


def _annual_on_the_pull_list():
    add.add_manual_annual(
        manual_comicid=ANNUAL,
        comicname="Harbor Lights",
        comicyear="2004",
        comicid=SERIES,
        forceadd=True,
        serieslast_updated="2024-01-01 00:00:00",
    )


@pytest.mark.parametrize("want_all", [False, True])
@pytest.mark.parametrize("state", MEANWHILE.values(), ids=MEANWHILE)
@pytest.mark.parametrize(
    "read_again",
    [
        _reread_for_the_pull_list,
        _out_of_step,
        _annual_on_the_pull_list,
        lambda: comic_add.add_comic(SERIES),
        lambda: comic_add.finish_add(SERIES),
    ],
    ids=["new issue", "out of step", "new annual", "added again", "after an add"],
)
def test_an_annual_keeps_its_status_when_it_is_read_again(library, monkeypatch, read_again, state, want_all):
    library.add_annuals()
    library.comicvine.volumes[ANNUAL] = ("Harbor Lights Special", 3)
    library.set_series(Have=999)
    library.config.AUTOWANT_ALL = want_all
    _found_by_the_annual_search(monkeypatch)
    known, new = "%s001" % ANNUAL, "%s003" % ANNUAL
    with library.engine.begin() as conn:
        conn.execute(annuals.update().where(annuals.c.IssueID == known).values(dict(zip(STATE, state))))

    read_again()

    stored = _rows(library, annuals)
    assert tuple(stored[known][name] for name in STATE) == state
    assert stored[known]["IssueName"] == "N", "ComicVine's details are still taken over"
    assert stored[new]["Status"] == ("Wanted" if want_all else "Skipped"), "a new one is judged"


@pytest.mark.parametrize(
    "before", [{"Status": None}, {"Status": "Archived", "Deleted": 1}], ids=["unjudged", "removed"]
)
def test_an_annual_without_a_status_or_that_was_removed_is_judged(library, before):
    library.add_annuals()
    with library.engine.begin() as conn:
        conn.execute(annuals.update().values(before))

    _annual_on_the_pull_list()

    assert library.statuses(annuals) == {"Skipped": 2}


def test_want_all_switched_on_later_still_wants_the_annuals_nobody_touched(library):
    library.add_annuals()
    skipped, untouched = "%s001" % ANNUAL, "%s002" % ANNUAL
    with library.engine.begin() as conn:
        conn.execute(annuals.update().values(Status="Skipped"))
        conn.execute(annuals.update().where(annuals.c.IssueID == skipped).values(AcquisitionIntent="skipped"))
    library.config.AUTOWANT_ALL = True

    _annual_on_the_pull_list()

    stored = _rows(library, annuals)
    assert (stored[skipped]["Status"], stored[untouched]["Status"]) == ("Skipped", "Wanted")


def test_nothing_changes_an_issue_between_the_last_look_and_the_write(library):
    refused = []

    def want(_conn, _cursor, statement, *_args):
        if statement.startswith("DELETE FROM issues"):
            with sqlite3.connect(library.engine.url.database, timeout=0) as other:
                try:
                    other.execute("UPDATE issues SET Status = 'Wanted' WHERE IssueID = '%s001'" % SERIES)
                except sqlite3.OperationalError as e:
                    refused.append(str(e))

    event.listen(library.engine, "before_cursor_execute", want)
    library.refresh()

    assert refused == ["database is locked"], "it waits, and is then written to the new row"


def test_a_refresh_cut_short_after_the_annual_search_leaves_the_annuals(library, monkeypatch):
    library.add_annuals()
    _found_by_the_annual_search(monkeypatch)
    monkeypatch.setattr(comic_add.configured, "stored_issue_number", MagicMock(side_effect=ValueError("250")))

    library.refresh()

    assert library.emit.call_args.args[:2] == ("refresh", "failed")
    assert library.statuses(annuals) == {"Archived": 2}


def test_an_issue_comicvine_removed_is_still_removed(library):
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 249)

    library.refresh()

    assert library.statuses() == {"Archived": 249}


def test_an_out_of_step_series_reports_a_refresh_that_was_cut_short(library):
    library.set_series(Have=300)
    library.comicvine.fail = {"issues:%s:100" % SERIES: ConnectionError("dropped")}

    library.refresh()

    assert library.statuses() == {"Archived": 250}
    assert library.emit.call_args.args[:2] == ("refresh", "failed")


def test_a_new_series_cut_short_can_be_added_again(library):
    with library.engine.begin() as conn:
        conn.execute(issues.delete())
        conn.execute(comics.delete())
    library.config.DESTINATION_DIR = library.config.CACHE_DIR
    library.comicvine.fail = {"issues:%s:200" % SERIES: ConnectionError("dropped")}

    result = comic_add.add_comic(SERIES)

    assert result == {"status": "incomplete", "reported": True}
    assert library.statuses() == {}
    assert library.series_row()["Status"] == "Active", "Add missing series waits for Loading to clear"
    assert library.series_row()["ComicName"].startswith("Fetch failed"), "the marker that lets it be added again"
    assert library.emit.call_args.args[:2] == ("failed", SERIES)


def _forget_series(library):
    with library.engine.begin() as conn:
        conn.execute(issues.delete())
        conn.execute(comics.delete())
    library.config.DESTINATION_DIR = library.config.CACHE_DIR


@pytest.mark.parametrize("meanwhile", ["deleted", "added"])
def test_an_add_that_fails_leaves_a_series_alone_that_was_deleted_or_added_meanwhile(library, monkeypatch, meanwhile):
    _forget_series(library)
    get_image = metadata_service.getImage

    def cut_off(*_args, **_kwargs):
        monkeypatch.setattr(metadata_service, "getImage", get_image)
        if meanwhile == "deleted":
            with library.engine.begin() as conn:
                conn.execute(comics.delete())
        else:
            other = threading.Thread(target=comic_add.add_comic, args=(SERIES,))
            other.start()
            other.join()
        raise ConnectionError("cut off")

    monkeypatch.setattr(metadata_service, "getImage", cut_off)
    with pytest.raises(ConnectionError):
        comic_add.add_comic(SERIES)

    with library.engine.connect() as conn:
        names = conn.execute(select(comics.c.ComicName, comics.c.Status)).all()
    assert names == ([] if meanwhile == "deleted" else [("Harbor Lights", "Active")])


def _adds_narrated(library):
    return [
        ("add", *call.args[:1]) if call.args[0] in ("started", "failed") else call.args[:2]
        for call in library.emit.call_args_list
    ]


def test_an_announced_add_names_the_series_before_its_cover_and_issues(library, monkeypatch):
    _forget_series(library)
    seen = {}

    def narrate(status, *_args, **_kwargs):
        seen[status] = (library.series_row(), list(library.comicvine.requests))

    def cover(*_args, **_kwargs):
        seen["cover"] = (library.series_row(), "started" in seen)
        return {"coversize": 5, "status": "success"}

    monkeypatch.setattr(comic_add, "emit_add_activity", narrate)
    monkeypatch.setattr(metadata_service, "getImage", cover)

    assert comic_add.add_comic(SERIES, announce=True) == {"status": "complete"}

    row, requests = seen["started"]
    assert (row["ComicName"], row["ComicYear"], row["Status"]) == ("Harbor Lights", "2004", "Loading")
    assert requests == ["volume:%s" % SERIES], "one ComicVine answer is enough to open the page"
    row, announced = seen["cover"]
    assert announced
    assert not row["ComicImageURL"], "an open page would download the cover a second time"
    row = library.series_row()
    assert (row["ComicImageURL"], row["FirstImageSize"]) == ("i", 5)
    assert row["ComicImage"].endswith("%s.jpg" % SERIES)
    assert sum(library.statuses().values()) == 250


def test_an_announced_add_that_is_cut_short_still_says_it_failed(library):
    _forget_series(library)
    library.comicvine.fail = {"issues:%s:200" % SERIES: ConnectionError("dropped")}

    assert comic_add.add_comic(SERIES, announce=True) == {"status": "incomplete", "reported": True}

    assert _adds_narrated(library) == [("add", "started"), ("add", "failed")]
    assert library.series_row()["ComicName"].startswith("Fetch failed")


@pytest.mark.parametrize("moment", ["cover", "issues"])
@pytest.mark.parametrize("cut_short", [False, True])
def test_what_is_changed_on_the_open_page_outlasts_the_add(library, monkeypatch, tmp_path, moment, cut_short):
    _forget_series(library)
    changed = {
        "Status": "Paused",
        "AllowPacks": "1",
        "IgnoreType": 1,
        "ProviderOverride": '["newznab"]',
        "ComicLocation": str(tmp_path / "elsewhere"),
        "dirlocked": 1,
    }

    def cover(*_args, **_kwargs):
        if moment == "cover":
            library.set_series(**changed)
        return {"coversize": 5, "status": "success"}

    ask = library.comicvine.get

    def get(url, **kwargs):
        if moment == "issues" and "&offset=100" in url:
            library.set_series(**changed)
        return ask(url, **kwargs)

    monkeypatch.setattr(metadata_service, "getImage", cover)
    monkeypatch.setattr(library.comicvine, "get", get)
    if cut_short:
        library.comicvine.fail = {"issues:%s:200" % SERIES: ConnectionError("dropped")}

    result = comic_add.add_comic(SERIES, announce=True)

    assert result["status"] == ("incomplete" if cut_short else "complete")
    row = library.series_row()
    assert {column: row[column] for column in changed} == changed


@pytest.mark.parametrize("paused", [True, False])
def test_an_add_paused_meanwhile_searches_for_nothing(library, monkeypatch, paused):
    _forget_series(library)
    library.config.AUTOWANT_ALL = library.config.AUTOWANT_UPCOMING = True
    searches = MagicMock()
    monkeypatch.setattr(comic_add, "start_background_thread", searches)
    monkeypatch.setattr(comic_add.pull, "match_new_series", MagicMock())
    monkeypatch.setattr(series_service, "checkthepub", lambda _comicid: 10**6)

    def cover(*_args, **_kwargs):
        if paused:
            library.set_series(Status="Paused")
        return {"coversize": 5, "status": "success"}

    monkeypatch.setattr(metadata_service, "getImage", cover)

    comic_add.add_comic(SERIES, announce=True)

    assert library.series_row()["Status"] == ("Paused" if paused else "Active")
    assert searches.called is not paused


@pytest.mark.parametrize("known", [True, False])
def test_only_a_new_series_that_asked_is_announced(library, known):
    if not known:
        _forget_series(library)

    comic_add.add_comic(SERIES, announce=known)

    assert ("add", "started") not in _adds_narrated(library)


def _series_without_issues(publisher):
    return _ComicVine._answer(
        1,
        "<count_of_issues>0</count_of_issues><description>x</description><first_issue></first_issue>"
        "<image><super_url>i</super_url></image><issues></issues><name>Harbor Lights</name>"
        "<publisher>%s</publisher><site_detail_url>https://cv.example/%s</site_detail_url>"
        "<start_year>2004</start_year>" % (publisher, SERIES),
    )


def _make_stub(library):
    """A series whose add never finished: no folder, no issues, still Loading."""
    with library.engine.begin() as conn:
        conn.execute(issues.delete())
    library.set_series(Status="Loading", ComicLocation=None, LastUpdated=None, Have=None, Total=None)
    library.config.DESTINATION_DIR = library.config.CACHE_DIR
    library.config.FOLDER_FORMAT = "$Series ($Year)"


@pytest.mark.parametrize("publisher", ["", "<id>1</id><name>Harbor</name>"], ids=["no-id-at-all", "publisher-only"])
def test_a_stub_series_comicvine_lists_no_issues_for_finishes(library, publisher):
    """These raised and left the series on Loading for good (#1775)."""
    _make_stub(library)
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 0)
    library.comicvine.fail = {"volume:%s" % SERIES: _series_without_issues(publisher)}

    library.refresh()

    assert library.series_row()["Status"] == "Active"
    assert library.emit.call_args.args[:2] == ("refresh", "succeeded")


def test_a_stub_series_recovers_after_a_rate_limited_refresh(library):
    _make_stub(library)
    library.comicvine.fail = {"volume:%s" % SERIES: RATE_LIMITED}
    library.refresh()
    assert library.series_row()["Status"] == "Active"
    assert library.statuses() == {}

    library.comicvine.fail = {}
    library.refresh()

    assert sum(library.statuses().values()) == 250


def test_the_refresh_worker_reports_an_unexpected_error_with_its_traceback(library, monkeypatch):
    def broken_refresh(*_args, **_kwargs):
        return [][0]

    logged = MagicMock()
    monkeypatch.setattr(watchlist_refresh, "refresh_series_list", broken_refresh)
    monkeypatch.setattr(watchlist_refresh.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(watchlist_refresh.logger, "error", logged)
    maintenance = SimpleNamespace(
        lease=lambda *_a, **_k: nullcontext(SimpleNamespace()), assert_lease_current=lambda _lease: None
    )
    commands = queue.Queue()
    commands.put({"comicid": SERIES, "comicname": "Harbor Lights", "seriesyear": "2004"})
    commands.put("exit")

    watchlist_refresh.run_refresh_queue(commands, maintenance=maintenance)

    message = logged.call_args.args[0]
    assert SERIES in message
    assert "in broken_refresh" in message
    assert library.emit.call_args.args[:3] == ("refresh", "failed", SERIES)


def test_a_refresh_finds_new_issues_while_old_answers_are_cached(library, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.current(), "cv_cache", CVCache(str(tmp_path / "cv_cache.db")))
    library.refresh()
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 253)
    with sqlite3.connect(tmp_path / "cv_cache.db") as cache:
        cache.execute("UPDATE cv_metadata_cache SET cached_at = cached_at - 60")
    library.comicvine.requests.clear()

    library.refresh()

    assert sum(library.statuses().values()) == 253
    assert len(set(library.comicvine.requests)) == len(library.comicvine.requests), "nothing is asked twice"


def _days_ago(days):
    return (datetime.date.today() - datetime.timedelta(days=days)).isoformat()


def _issue(library, number):
    with library.engine.connect() as conn:
        stmt = select(issues).where(issues.c.IssueID == "%s%03d" % (SERIES, number))
        return dict(conn.execute(stmt).mappings().one())


@pytest.mark.parametrize("by", ["refresh", "pull list"])
@pytest.mark.parametrize(
    "released, added, series, autowant, status",
    [
        (25, 400, "Active", True, "Wanted"),
        (25, 26, "Active", True, "Wanted"),
        (25, 20, "Active", True, "Skipped"),
        (25, None, "Active", True, "Skipped"),
        (90, 400, "Active", True, "Skipped"),
        (25, 400, "Paused", True, "Skipped"),
        (25, 400, "Active", False, "Skipped"),
    ],
)
def test_an_issue_comicvine_lists_late_is_new_when_it_came_out_since_the_add(
    library, by, released, added, series, autowant, status
):
    """The series was refreshed after the release, so the issue is older than the last refresh."""
    library.config.AUTOWANT_UPCOMING = autowant
    last_refresh = _days_ago(10) + " 00:00:00"
    library.set_series(LastUpdated=last_refresh, DateAdded=added and _days_ago(added), Status=series)
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 251)
    library.comicvine.dates[251] = (_days_ago(released), _days_ago(released))

    if by == "refresh":
        library.refresh()
    else:
        comic_add.update_issue_data(
            SERIES, "Harbor Lights", calledfrom="weeklycheck", serieslast_updated=last_refresh, find_annuals=False
        )

    assert _issue(library, 251)["Status"] == status
    assert library.statuses()["Archived"] == 250


@pytest.mark.parametrize("released, status", [(25, "Wanted"), (90, "Skipped")])
@pytest.mark.parametrize("intent", [None, "skipped"])
def test_an_issue_that_had_no_date_is_judged_when_it_gets_one(library, released, status, intent):
    library.config.AUTOWANT_UPCOMING = True
    library.set_series(LastUpdated=_days_ago(10) + " 00:00:00", DateAdded=_days_ago(400))
    undated = {"Status": "Skipped", "IssueDate": "0000-00-00", "ReleaseDate": "0000-00-00", "AcquisitionIntent": intent}
    skipped = {"Status": "Skipped", "IssueDate": _days_ago(25), "ReleaseDate": _days_ago(25)}
    with library.engine.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "%s250" % SERIES).values(undated))
        conn.execute(issues.update().where(issues.c.IssueID == "%s249" % SERIES).values(skipped))
    library.comicvine.dates = {n: (_days_ago(day), _days_ago(day)) for n, day in ((249, 25), (250, released))}

    library.refresh()

    assert _issue(library, 250)["Status"] == ("Skipped" if intent else status)
    assert _issue(library, 249)["Status"] == "Skipped", "it had its date when it was judged"


def test_a_refresh_keeps_the_day_the_series_was_added(library):
    library.set_series(DateAdded="2020-02-03")

    library.refresh()

    assert library.series_row()["DateAdded"] == "2020-02-03"


def test_a_reread_by_the_pull_list_uses_recent_answers_only(library, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.current(), "cv_cache", CVCache(str(tmp_path / "cv_cache.db")))
    watchlist_refresh.refresh_series_list([SERIES])
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 253)

    watchlist_refresh.refresh_series_list([SERIES])
    assert sum(library.statuses().values()) == 250

    with sqlite3.connect(tmp_path / "cv_cache.db") as cache:
        cache.execute("UPDATE cv_metadata_cache SET cached_at = cached_at - 3700")
    watchlist_refresh.refresh_series_list([SERIES])
    assert sum(library.statuses().values()) == 253


def _run_with_ledger(answers, library):
    """One queued refresh whose series request gets ``answers`` in turn. Returns the item's states."""
    states = []

    class Ledger:
        def get_item(self, *_key):
            return {"state": "accepted"}

        def claim_item(self, *_key):
            library.comicvine.fail = {"volume:%s" % SERIES: answers.pop(0)} if answers else {}
            return True

        def record_requeue(self, *_key, reason):
            states.append(reason)

        def record_outcome(self, _run, _type, _id, outcome, reason=None):
            states.append(outcome.value)

    maintenance = SimpleNamespace(
        lease=lambda *_a, **_k: nullcontext(SimpleNamespace()), assert_lease_current=lambda _lease: None
    )
    commands = queue.Queue()
    commands.put({"comicid": SERIES, "comicname": "Harbor Lights", "seriesyear": "2004", "run_id": "run"})
    threading.Thread(target=lambda: (commands.join(), commands.put("exit")), daemon=True).start()
    watchlist_refresh.run_refresh_queue(commands, ledger=Ledger(), maintenance=maintenance)
    return states


def test_a_refresh_waits_for_comicvines_hourly_limit(library):
    assert _run_with_ledger([RATE_LIMITED, RATE_LIMITED], library) == ["comicvine_limit"] * 2 + ["succeeded"]
    assert [call.args[:2] for call in library.emit.call_args_list] == [("refresh", "succeeded")]


def test_a_refresh_that_never_gets_an_answer_is_recorded_as_failed(library):
    tries = watchlist_refresh.LIMIT_TRIES
    states = _run_with_ledger([RATE_LIMITED] * tries, library)

    assert states == ["comicvine_limit"] * (tries - 1) + ["failed"]
    assert [call.args[:2] for call in library.emit.call_args_list] == [("refresh", "failed")]


def test_a_refresh_comicvine_drops_is_recorded_as_failed_at_once(library):
    assert _run_with_ledger([ConnectionError("dropped")], library) == ["failed"]


def test_a_new_run_stored_as_a_book_is_corrected_by_its_refresh(library):
    year = str(datetime.date.today().year)
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 1)
    answer = library.comicvine._volume(SERIES)
    library.comicvine.fail["volume:%s" % SERIES] = answer.replace("<description>x<", "<description>Volume 8.<").replace(
        "<start_year>2004<", "<start_year>%s<" % year
    )
    library.set_series(Type="TPB", ComicYear=year, ComicVersion="v8", Total=1)
    with library.engine.begin() as conn:
        conn.execute(issues.delete().where(issues.c.Issue_Number != "1"))

    library.refresh()

    row = library.series_row()
    assert (row["Type"], row["ComicVersion"], row["Total"]) == ("Print", "v8", 1)
    assert library.statuses() == {"Archived": 1}


def _with_numbers(library, monkeypatch, numbers):
    """ComicVine lists these issues, a month apart, and the first ones are stored already."""
    with library.engine.begin() as conn:
        conn.execute(issues.update().values(Status="Skipped"))
    listed = library.comicvine._issues

    def page(volume_id, offset):
        text = listed(volume_id, offset)
        for n, number in enumerate(numbers, 1):
            text = text.replace("<issue_number>%d<" % n, "<issue_number>%s<" % number)
            text = text.replace(
                "2004-01-01</cover_date><store_date>2004-01-01</store_date><id>%s%03d<" % (volume_id, n),
                "2004-%02d-01</cover_date><store_date>2004-%02d-01</store_date><id>%s%03d<" % (n, n, volume_id, n),
            )
        return text

    monkeypatch.setattr(library.comicvine, "_issues", page)
    library.comicvine.volumes[SERIES] = ("Harbor Lights", len(numbers))


def _numbers(library):
    with library.engine.connect() as conn:
        return dict(conn.execute(select(issues.c.Issue_Number, issues.c.Int_IssueNumber)).all())


@pytest.mark.parametrize("odd", ["FCBD", "One-Shot", "Free Comic Book Day", "Special 2", "9.X", "?", "Director's Cut"])
@pytest.mark.parametrize("known", [False, True])
def test_an_issue_without_a_number_does_not_stop_the_others(library, monkeypatch, odd, known):
    with library.engine.begin() as conn:
        conn.execute(issues.delete())
    if not known:
        library.set_series(ComicName=None, Status="Loading", LatestIssue=None)
    _with_numbers(library, monkeypatch, ["1", odd, "2", "3"])

    library.refresh() if known else comic_add.add_comic(SERIES)

    assert _numbers(library) == {"1": 1000, odd: configured.NOT_A_NUMBER, "2": 2000, "3": 3000}
    series = library.series_row()
    assert (series["Status"], series["LatestIssue"], series["intLatestIssue"]) == ("Active", "3", 3000)


def test_the_newest_numbered_issue_is_the_latest_one(library, monkeypatch):
    _with_numbers(library, monkeypatch, ["1", "2", "FCBD"])

    library.refresh()

    series = library.series_row()
    assert (series["LatestIssue"], series["LatestIssueID"]) == ("2", SERIES + "002")
    assert series["LatestDate"] == "2004-03-01"


def test_a_series_with_only_odd_issues_is_stored(library, monkeypatch):
    _with_numbers(library, monkeypatch, ["Ashcan", "FCBD"])

    library.refresh()

    assert set(_numbers(library)) == {"Ashcan", "FCBD"}
    assert library.series_row()["LatestIssue"] == "FCBD"


@pytest.mark.parametrize("number", ["12INH", "9NOW"])
def test_an_issue_is_stored_under_the_number_every_reader_works_out(library, monkeypatch, number):
    _with_numbers(library, monkeypatch, ["1", number])

    library.refresh()

    stored = _numbers(library)
    assert stored.pop("1") == 1000
    ((text, value),) = stored.items()
    assert value == configured.issuedigits(text)


AGAIN = "990007"  # the id of a later entry of an issue


def _change(library, issue_id, table=issues, **values):
    with library.engine.begin() as conn:
        conn.execute(table.update().where(table.c.IssueID == issue_id).values(**values))


def _by_id(library, number="7", table=issues):
    with library.engine.connect() as conn:
        rows = conn.execute(select(table).where(table.c.Issue_Number == number)).mappings().all()
    return {row["IssueID"]: dict(row) for row in rows}


def _made_again(library, title="N", dates=None, stored=None, **state):
    """ComicVine lists #7 under a new id. ``stored`` is what Comicarr already had for that id."""
    library.config.AUTOWANT_UPCOMING = True
    library.set_series(DateAdded=_days_ago(100))
    library.comicvine.entries[7] = (AGAIN, 7, title)
    library.comicvine.dates[7] = dates or (_days_ago(5), _days_ago(5))
    day = {"IssueName": "N", "IssueDate": _days_ago(5), "ReleaseDate": _days_ago(5)}
    _change(library, SERIES + "007", **{**day, "DateAdded": "2020-02-03", **state})
    if stored:
        with library.engine.begin() as conn:
            conn.execute(issues.insert(), {"ComicID": SERIES, "IssueID": AGAIN, "Issue_Number": "7", **day, **stored})


OWNED = {"Status": "Downloaded", "Location": "a file without a number.cbz", "ComicSize": "9"}
STATES = [
    OWNED,
    {"Status": "Archived"},
    {"Status": "Wanted"},
    {"Status": "Wanted", "AcquisitionIntent": "wanted"},
    {"Status": "Snatched"},
    {"Status": "Reserved", "AcquisitionIntent": "wanted"},
    {"Status": "Skipped", "AcquisitionIntent": "skipped"},
    {"Status": "Ignored", "AcquisitionIntent": "ignored"},
    {"Status": "Ignored"},
]


@pytest.mark.parametrize("stored", [None, {"Status": "Skipped"}], ids=["new", "stored as a double"])
@pytest.mark.parametrize("state", STATES, ids=lambda state: "-".join(state.values()))
def test_an_issue_comicvine_made_again_keeps_what_it_was(library, state, stored):
    _made_again(library, stored=stored, **{"Location": None, "ComicSize": None, **state})

    library.refresh()

    rows = _by_id(library)
    # A download on its way is known by the old id. Under the new one it would stay Snatched for ever.
    status = "Wanted" if state["Status"] in ("Snatched", "Reserved") else state["Status"]
    kept = {"Location": None, "ComicSize": None, "AcquisitionIntent": None, **state, "Status": status}
    assert list(rows) == [AGAIN]
    assert {name: rows[AGAIN][name] for name in kept} == kept
    assert library.statuses()["Archived"] == 249 + (status == "Archived"), "the others stay"

    library.refresh()

    assert _by_id(library) == rows


@pytest.mark.parametrize(
    "state, stored, left",
    [
        # Someone skipped the false entry; the true one is still wanted.
        ({"Status": "Skipped", "AcquisitionIntent": "skipped"}, {"Status": "Wanted"}, ("Wanted", None)),
        # The double Comicarr skipped itself is the one that goes.
        ({"Status": "Skipped"}, {"Status": "Wanted"}, ("Wanted", None)),
        ({"Status": "Skipped"}, {"Status": "Archived"}, ("Archived", None)),
        ({"Status": "Wanted"}, {"Status": "Snatched"}, ("Snatched", None)),
        ({"Status": "Archived"}, {"Status": "Downloaded", "Location": "b.cbz"}, ("Downloaded", None)),
        ({"Status": "Archived"}, {"Status": "Ignored", "AcquisitionIntent": "ignored"}, ("Ignored", "ignored")),
        ({"Status": "Archived"}, {"Status": "Wanted", "AcquisitionIntent": "wanted"}, ("Wanted", "wanted")),
        # An issue that is owned is not downloaded again.
        ({"Status": "Archived"}, {"Status": "Wanted"}, ("Archived", None)),
        # A release that failed for the old id is a new chance for the new one.
        ({"Status": "Failed", "AcquisitionIntent": "wanted"}, None, ("Wanted", None)),
        # Also when the new one was skipped as its double.
        ({"Status": "Failed"}, {"Status": "Skipped"}, ("Wanted", None)),
        ({"Status": "Failed", "AcquisitionIntent": "wanted"}, {"Status": "Skipped"}, ("Wanted", "wanted")),
        ({"Status": "Failed"}, {"Status": "Skipped", "AcquisitionIntent": "skipped"}, ("Skipped", "skipped")),
    ],
)
def test_what_the_new_entry_already_is_counts_more(library, state, stored, left):
    _made_again(library, stored=stored, **state)

    library.refresh()

    rows = _by_id(library)
    assert list(rows) == [AGAIN]
    assert (rows[AGAIN]["Status"], rows[AGAIN]["AcquisitionIntent"]) == left


@pytest.mark.parametrize("status", ["Wanted", "Failed", "Archived"])
def test_a_double_that_is_corrected_while_the_first_entry_goes_takes_over(library, status):
    """It was skipped because of the first entry, so what it looked like then counts."""
    day = (_days_ago(2), _days_ago(1))
    _made_again(library, "The End", day, stored={"Status": "Skipped"}, Status=status)

    library.refresh()
    library.refresh()

    rows = _by_id(library)
    assert list(rows) == [AGAIN]
    row = rows[AGAIN]
    assert (row["Status"], row["IssueName"], row["ReleaseDate"]) == (
        "Archived" if status == "Archived" else "Wanted",
        "The End",
        _days_ago(1),
    )


def test_another_stored_issue_that_now_looks_like_the_removed_one_takes_nothing_over(library):
    stored = {"Status": "Skipped", "IssueName": "Another Story"}
    _made_again(library, stored=stored, Status="Ignored", AcquisitionIntent="ignored")

    library.refresh()

    row = _by_id(library)[AGAIN]
    assert (row["Status"], row["AcquisitionIntent"]) == ("Wanted", None), "it is a recent issue now"


def test_a_date_someone_gave_the_new_entry_stays(library):
    _made_again(library, stored={"Status": "Skipped", "IssueDate_Edit": _days_ago(4) + "s"}, Status="Archived")
    _change(library, AGAIN, ReleaseDate=_days_ago(4))

    library.refresh()

    row = _by_id(library)[AGAIN]
    assert (row["Status"], row["ReleaseDate"], row["IssueDate_Edit"]) == ("Archived", _days_ago(4), _days_ago(4) + "s")


@pytest.mark.parametrize(
    "title, released",
    [("Another Story", 5), ("N", 12), ("", 6), ("N", None)],
    ids=["title", "a week apart", "no title and another day", "no date"],
)
def test_another_issue_in_the_place_of_a_removed_one_takes_nothing_over(library, title, released):
    day = _days_ago(released) if released else "0000-00-00"
    _made_again(library, title, (day, day), Status="Ignored", AcquisitionIntent="ignored")

    library.refresh()

    row = _by_id(library)[AGAIN]
    assert (row["Status"], row["AcquisitionIntent"]) == ("Wanted" if released else "Skipped", None)


@pytest.mark.parametrize("where", ["before", "now"])
def test_a_number_that_two_issues_have_takes_nothing_over(library, where):
    _made_again(library, Status="Archived")
    if where == "before":
        _change(library, SERIES + "008", Issue_Number="7")
    else:
        library.comicvine.entries[8] = (SERIES + "008", 7, "N")

    library.refresh()

    assert _by_id(library)[AGAIN]["Status"] == "Wanted"


def test_an_entry_that_had_another_number_keeps_its_own_state(library):
    _made_again(library, Status="Ignored", AcquisitionIntent="ignored")
    library.comicvine.entries[7] = (SERIES + "008", 7, "N")
    library.comicvine.entries[8] = ("990008", 8, "N")
    _change(library, SERIES + "008", Status="Skipped")

    library.refresh()

    row = _by_id(library)[SERIES + "008"]
    assert (row["Status"], row["AcquisitionIntent"]) == ("Wanted", None), "it is a recent issue now"


def test_an_annual_comicvine_made_again_keeps_what_it_was(library):
    library.add_annuals()
    _change(library, ANNUAL + "002", annuals, Status="Ignored", AcquisitionIntent="ignored", IssueName="N")
    library.comicvine.entries[2] = ("990002", 2, "N")
    _change(library, SERIES + "002", IssueName="N")

    library.refresh()

    row = _by_id(library, "2", annuals)["990002"]
    assert (row["Status"], row["AcquisitionIntent"]) == ("Ignored", "ignored")
    assert library.statuses(annuals) == {"Archived": 1, "Ignored": 1}


def _lists_twice(library, number, titles, released, known="Downloaded", intent=None, known_number=None):
    """ComicVine lists #250 and then another entry. Dates are (cover date, store date), or one day for both."""
    library.config.AUTOWANT_ALL = True
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 251)
    days = [day if isinstance(day, tuple) else (day, day) for day in released]
    library.comicvine.dates.update({250: days[0], 251: days[1]})
    library.comicvine.entries[250] = (SERIES + "250", known_number or number, titles[0])
    library.comicvine.entries[251] = (AGAIN, number, titles[1])
    _change(library, SERIES + "250", Status=known, AcquisitionIntent=intent, Location="a.cbz")
    library.refresh()
    with library.engine.connect() as conn:
        rows = conn.execute(select(issues.c.IssueID, issues.c.Status).order_by(issues.c.IssueID)).all()
    statuses = dict(tuple(row) for row in rows)
    assert statuses.pop(SERIES + "250") == known
    new = statuses.pop(AGAIN)
    library.refresh()
    assert _by_id(library, number)[AGAIN]["Status"] == new, "the next refresh decides the same"
    assert set(statuses.values()) == {"Archived"} and len(statuses) == 249
    return new


@pytest.mark.parametrize(
    "titles, released",
    [
        (("The Ferry", "The Ferry"), ("2026-03-04", "2026-03-04")),
        (("The Ferry", "the ferry!"), ("2026-03-04", "2026-03-05")),
        (("", ""), ("2026-03-04", "2026-03-03")),
        (("The Ferry", ""), ("2026-03-04", "2026-03-04")),
        (("", ""), (("2026-05-01", "2026-03-04"), ("2026-05-01", "0000-00-00"))),
        (("", ""), (("2026-05-01", "2026-03-04"), ("2026-03-01", "2026-03-04"))),
    ],
)
def test_a_second_entry_of_an_issue_is_not_wanted_as_well(library, titles, released):
    assert _lists_twice(library, "250", titles, released) == "Skipped"


@pytest.mark.parametrize(
    "known, intent, status",
    [
        ("Archived", None, "Skipped"),
        ("Wanted", None, "Skipped"),
        ("Snatched", None, "Skipped"),
        ("Ignored", "ignored", "Skipped"),
        ("Skipped", "skipped", "Skipped"),
        ("Failed", "wanted", "Wanted"),
    ],
)
def test_a_second_entry_follows_what_the_first_one_is(library, known, intent, status):
    assert _lists_twice(library, "250", ("", ""), ("2026-03-04",) * 2, known, intent) == status


@pytest.mark.parametrize(
    "number, titles, released",
    [
        # Weird Science: the first number of 1950 was 12, and so was the twelfth, of 1952.
        ("12", ("Lost in the Microcosm", "A Gobl is a Knog's Best Friend"), ("1950-05-01", "1952-05-01")),
        ("12", ("", ""), ("1950-05-01", "1952-05-01")),
        # Weekly Shonen Jump starts at 1 each year, which two issues of one year can have.
        ("1", ("", ""), ("2026-01-05", "2026-12-28")),
        # A monthly magazine that printed one number on two issues.
        ("7", ("", ""), ("1939-03-01", "1939-04-01")),
        # A weekly strip that did.
        ("31", ("", ""), ("2026-03-04", "2026-03-11")),
        # Free Comic Book Day: a publisher's books are all #1 and come out on one day.
        ("1", ("Gold Book", "Silver Book"), ("2026-05-02", "2026-05-02")),
        # A mail-away #1/2 and its other edition, a second printing, and a director's cut.
        ("1/2", ("Wizard", "Gold Edition"), ("1997-02-01", "1997-02-01")),
        ("1", ("The Ferry", "The Ferry Second Printing"), ("2026-03-04", "2026-03-04")),
        ("1", ("The Ferry", ""), ("2026-03-04", "2026-03-05")),
        # Nothing to compare.
        ("0", ("", ""), ("2026-03-04", "0000-00-00")),
        ("0", ("", ""), (("2026-05-01", "0000-00-00"), ("0000-00-00", "2026-03-04"))),
    ],
)
def test_two_true_issues_with_one_number_are_both_wanted(library, number, titles, released):
    undated = released[1] == "0000-00-00"  # without a date an issue is never wanted by itself
    assert _lists_twice(library, number, titles, released) == ("Skipped" if undated else "Wanted")


@pytest.mark.parametrize("number", ["250.1", "250.MU", "250A", "250 Variant", "250/2", "-250", "FCBD", "250.0"])
def test_a_number_that_differs_in_anything_is_another_issue(library, number):
    day = ("2026-03-04", "2026-03-04")
    assert _lists_twice(library, number, ("", ""), day, known_number="250") == "Wanted"


def test_three_issues_with_one_number_are_not_doubles(library):
    library.comicvine.entries[249] = (SERIES + "249", 250, "")
    library.comicvine.dates[249] = ("2026-03-04", "2026-03-04")
    assert _lists_twice(library, "250", ("", ""), ("2026-03-04", "2026-03-04")) == "Wanted"


def test_an_annual_with_the_number_of_an_issue_is_not_its_double(library):
    library.config.AUTOWANT_ALL = True
    library.add_annuals()
    library.comicvine.volumes[ANNUAL] = ("Harbor Lights Special", 3)

    library.refresh()

    assert library.statuses(annuals) == {"Archived": 2, "Wanted": 1}


@pytest.mark.parametrize("intent", ["wanted", None])
def test_a_second_entry_someone_wants_stays_wanted(library, intent):
    assert _lists_twice(library, "250", ("", ""), ("2026-03-04",) * 2) == "Skipped"
    _change(library, AGAIN, Status="Wanted", AcquisitionIntent=intent)

    library.refresh()

    assert _by_id(library, "250")[AGAIN]["Status"] == "Wanted"


def test_a_double_is_found_when_the_true_entry_goes(library):
    """The usual course: an entry is made twice, and someone removes the first one later."""
    day = ("2026-03-04", "2026-03-04")
    assert _lists_twice(library, "250", ("", ""), day, "Archived") == "Skipped"
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 250)
    library.comicvine.entries[250] = (AGAIN, 250, "")

    library.refresh()

    assert library.statuses() == {"Archived": 250}


@pytest.mark.parametrize("counted", [0, 30])
def test_a_volume_that_is_behind_its_issue_list_costs_no_issue(library, counted):
    library.comicvine.counted[SERIES] = counted

    library.refresh()

    assert library.statuses() == {"Archived": 250}


NOT_FOUND = RATE_LIMITED.replace("Rate limit exceeded. Slow down cowboy.", "Object Not Found").replace("107", "101")
SIX = {
    1: {"Status": "Downloaded", "Location": "Harbor Lights 001.cbz", "ComicSize": "9"},
    2: {"Status": "Archived"},
    3: {"Status": "Wanted", "AcquisitionIntent": "wanted"},
    4: {"Status": "Skipped", "AcquisitionIntent": "skipped"},
    5: {"Status": "Ignored", "AcquisitionIntent": "ignored"},
    6: {"Status": "Snatched"},
}
KEPT = ("Status", "AcquisitionIntent", "Location", "ComicSize", "DateAdded", "Issue_Number", "ComicID")


def _with_six(library, listed):
    """A series with six issues that a person has or decided about. ComicVine lists the first ``listed`` of them."""
    with library.engine.begin() as conn:
        conn.execute(issues.delete().where(issues.c.IssueID > SERIES + "006"))
    for number, state in SIX.items():
        _change(library, "%s%03d" % (SERIES, number), DateAdded="2020-02-03", **state)
    library.set_series(Have=1, Total=6, ComicPublished="January 2004 - Present", LatestIssue="6", ComicYear="2004")
    library.set_series(ComicPublisher="Harbor")
    library.comicvine.volumes[SERIES] = ("Harbor Lights", listed)
    return _what_a_person_has(library)


def _what_a_person_has(library):
    rows = _rows(library, issues)
    return {issue_id: {name: row[name] for name in KEPT} for issue_id, row in rows.items() if row["ComicID"] == SERIES}


def _told(library):
    call = library.emit.call_args
    return (*call.args[:2], call.kwargs.get("reason_code"), call.kwargs.get("reason_detail"))


@pytest.mark.parametrize("status", ["Active", "Paused"])
@pytest.mark.parametrize("renamed", [False, True])
def test_a_series_comicvine_emptied_stays_as_it_was(library, status, renamed):
    before = _with_six(library, 0)
    library.set_series(Status=status)
    if renamed:
        library.comicvine.edited[SERIES] = ("DELETE", "", "https://cv.example/delete", "")
    series = library.series_row()

    library.refresh()

    assert _what_a_person_has(library) == before
    assert library.series_row() == {**series, "cv_removed": same_issue.ALL_TAKEN_OUT}
    assert _told(library) == ("refresh", "failed", "comicvine_lists_none", None)

    # Said once.
    library.refresh()

    assert _what_a_person_has(library) == before
    assert _told(library) == ("refresh", "succeeded", None, None)

    library.comicvine.edited.clear()
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 7)
    library.refresh()

    assert _told(library)[:2] == ("refresh", "succeeded")
    assert {name: _what_a_person_has(library)[name] for name in before} == before
    healed = library.series_row()
    assert (healed["Status"], healed["ComicName"], healed["Total"]) == (status, "Harbor Lights", 7)
    assert not healed["cv_removed"]

    # Emptied again, which is another change.
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 0)
    library.refresh()

    assert _told(library)[2] == "comicvine_lists_none"


@pytest.mark.parametrize("listed, told", [(5, None), (1, "#2, #3, #6")])
def test_an_emptied_series_that_is_filled_in_part_is_refreshed_as_if_it_was_never_empty(library, listed, told):
    before = _with_six(library, 0)
    library.refresh()

    library.comicvine.volumes[SERIES] = ("Harbor Lights", listed)
    library.refresh()

    assert _what_a_person_has(library) == (before if told else {name: before[name] for name in list(before)[:listed]})
    assert _told(library)[3] == told


@pytest.mark.parametrize("status", ["Skipped", "Ignored"])
@pytest.mark.parametrize("refreshed_before", [True, False])
def test_a_person_can_let_go_of_an_emptied_series(library, status, refreshed_before):
    before = _with_six(library, 0)
    if refreshed_before:
        library.refresh()
    for issue_id in before:
        assert series_service.set_issue_status(None, issue_id, status, "owner")["success"]

    library.refresh()

    assert not _rows(library, issues)
    assert _told(library)[:2] == ("refresh", "succeeded")
    assert not library.series_row()["cv_removed"]


def test_an_emptied_series_still_finds_its_files(library):
    _with_six(library, 0)
    library.refresh()
    scanned = []
    library.monkeypatch.setattr(watchlist_refresh.rescan, "rescan_series", scanned.append)

    library.refresh()

    assert scanned == [SERIES]


def test_a_series_that_lost_most_and_then_all_issues_keeps_what_it_kept(library):
    """Also when it is filled again and has grown, so that they are no longer most."""
    before = _without_turned_down(_with_six(library, 1))
    library.refresh()
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 0)
    library.refresh()
    assert _told(library)[:2] == ("refresh", "succeeded")

    library.comicvine.entries.update({n: ("99%04d" % n, 100 + n, "New") for n in range(2, 30)})
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 29)
    library.refresh()

    after = _what_a_person_has(library)
    assert {name: after.get(name) for name in before} == before


def test_a_series_that_mylar_kept_is_not_reported_and_keeps_its_mark(library):
    """Post-processing reads the 2 of a paused series."""
    before = _with_six(library, 0)
    library.set_series(cv_removed=2, Status="Paused")
    for listed in (0, 1, 1):
        library.comicvine.volumes[SERIES] = ("Harbor Lights", listed)
        library.refresh()

        assert _told(library) == ("refresh", "succeeded", None, None)
        assert library.series_row()["cv_removed"] == 2
        assert set(_without_turned_down(before)) <= set(_what_a_person_has(library))


def test_what_comicvine_answered_is_said_when_its_limit_is_reached_meanwhile(library):
    """Another request can reach the limit. A second try would find the series as known and say nothing."""
    _with_six(library, 0)
    library.monkeypatch.setattr(watchlist_refresh.cv, "limit_reached_since", lambda _started: True)

    library.refresh()

    assert _told(library)[2] == "comicvine_lists_none"


def test_a_series_comicvine_emptied_can_be_removed_by_hand(library):
    _with_six(library, 0)
    library.refresh()

    assert series_service.delete_comic(runtime.current(), SERIES)["success"]

    assert not _rows(library, issues)
    assert not _rows(library, comics)


def test_a_series_comicvine_deleted_says_so(library):
    before = _with_six(library, 6)
    library.comicvine.fail = {"volume:%s" % SERIES: NOT_FOUND}

    library.refresh()

    assert _what_a_person_has(library) == before
    assert _told(library) == ("refresh", "failed", "comicvine_series_gone", None)


@pytest.mark.parametrize("first_page", [ConnectionError("dropped"), RATE_LIMITED])
def test_a_refresh_without_an_issue_list_leaves_the_series_as_it_was(library, first_page):
    """Without its publication run, no download would be matched to the series."""
    _with_six(library, 6)
    library.comicvine.edited[SERIES] = ("Harbor Lamps", "Harbor", "https://cv.example/lamps", "2004")
    library.comicvine.fail = {"issues:%s:0" % SERIES: first_page}
    series = library.series_row()

    library.refresh()

    assert library.series_row() == series
    assert _told(library) == ("refresh", "failed", "refresh_failed", None)


@pytest.mark.parametrize("gone", [1, 2, 3])
def test_issues_that_go_while_half_or_more_stay_are_removed(library, gone):
    before = _with_six(library, 6 - gone)

    library.refresh()

    left = list(before)[: 6 - gone]
    assert _what_a_person_has(library) == {name: before[name] for name in left}
    assert _told(library)[:2] == ("refresh", "succeeded")
    assert not library.series_row()["cv_removed"]


def test_the_one_wrong_issue_of_a_short_series_is_removed(library):
    _with_six(library, 1)
    with library.engine.begin() as conn:
        conn.execute(issues.delete().where(issues.c.IssueID > SERIES + "001"))
    library.comicvine.entries[1] = ("990001", 2, "Another")

    library.refresh()

    assert list(_rows(library, issues)) == ["990001"]
    assert _told(library)[:2] == ("refresh", "succeeded")


def _without_turned_down(before):
    return {name: row for name, row in before.items() if row["AcquisitionIntent"] not in ("skipped", "ignored")}


def test_most_issues_gone_at_once_stay_and_new_ones_come(library):
    had = _with_six(library, 1)
    before = _without_turned_down(had)
    with library.engine.begin() as conn:
        # Nobody has or chose this one.
        row = {"IssueID": SERIES + "099", "Issue_Number": "99", "ComicID": SERIES, "Status": "Skipped"}
        conn.execute(issues.insert(), {**row, "IssueDate": "2004-01-01", "ReleaseDate": "2004-01-01"})

    library.refresh()

    # What was turned down stays until the next refresh, for the volume it moved to.
    assert _what_a_person_has(library) == had
    assert _told(library) == ("refresh", "failed", "comicvine_lists_few", "#2, #3, #6")
    assert library.series_row()["LastUpdated"] > "2024-01-01 00:00:00"

    # The series goes on, and what was kept is less than half of it.
    library.comicvine.entries.update({n: ("99%04d" % n, 100 + n, "New") for n in range(2, 30)})
    library.comicvine.volumes[SERIES] = ("Harbor Lights", 29)
    library.refresh()
    with library.engine.begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueName == "New").values(Status="Downloaded"))
    library.refresh()

    after = _what_a_person_has(library)
    assert len(after) == 32
    assert {name: after[name] for name in before} == before
    # Said once: the refresh does its work again.
    assert _told(library) == ("refresh", "succeeded", None, None)


@pytest.mark.parametrize("status", ["Skipped", "Ignored"])
def test_a_person_can_let_the_issues_go_that_comicvine_was_right_to_remove(library, status):
    _with_six(library, 1)
    library.refresh()
    for number in (2, 3, 6):
        assert series_service.set_issue_status(None, "%s%03d" % (SERIES, number), status, "owner")["success"]

    library.refresh()

    assert list(_what_a_person_has(library)) == [SERIES + "001"]
    assert _told(library)[:2] == ("refresh", "succeeded")
    assert not library.series_row()["cv_removed"]


@pytest.mark.parametrize("old_series_first", [True, False])
@pytest.mark.parametrize("want_all", [True, False])
def test_issues_that_move_into_a_series_of_the_library_keep_their_state(library, old_series_first, want_all):
    """A merge: without this the other series would download them again."""
    library.config.AUTOWANT_ALL = want_all
    before = _with_six(library, 1)
    with library.engine.begin() as conn:
        conn.execute(comics.insert(), {**library.series_row(), "ComicID": "8000", "ComicName": "Harbor Days"})
        row = {"Issue_Number": "50", "ComicID": "8000", "Status": "Downloaded", "ReleaseDate": "2004-01-01"}
        conn.execute(issues.insert(), {**row, "IssueID": "8000050", "IssueDate": "2004-01-01"})
    library.comicvine.volumes["8000"] = ("Harbor Days", 6)
    moved = {n: ("%s%03d" % (SERIES, n), n, "N") for n in range(2, 7)}
    listed = library.comicvine._issues

    def page(volume_id, offset):
        library.comicvine.entries = {1: ("8000050", 50, "N"), **moved} if volume_id == "8000" else {}
        return listed(volume_id, offset)

    library.monkeypatch.setattr(library.comicvine, "_issues", page)

    for comicid in (SERIES, "8000", SERIES) if old_series_first else ("8000", SERIES):
        library.refresh(comicid)

    rows = _rows(library, issues)
    assert sorted(rows) == sorted([*before, "8000050"])
    assert {name for name, row in rows.items() if row["ComicID"] == SERIES} == {SERIES + "001"}
    for number in range(2, 7):
        name = "%s%03d" % (SERIES, number)
        assert {**before[name], "ComicID": "8000"} == {field: rows[name][field] for field in KEPT}


def test_issues_that_come_back_end_the_exception(library):
    before = _without_turned_down(_with_six(library, 1))
    library.refresh()

    library.comicvine.volumes[SERIES] = ("Harbor Lights", 6)
    library.refresh()

    after = _what_a_person_has(library)
    assert {name: after[name] for name in before} == before
    assert _told(library)[:2] == ("refresh", "succeeded")
    assert not library.series_row()["cv_removed"]

    library.comicvine.volumes[SERIES] = ("Harbor Lights", 5)
    library.refresh()

    assert len(_what_a_person_has(library)) == 5


def test_issues_that_moved_to_a_volume_in_the_library_are_not_taken_back(library):
    _with_six(library, 2)
    stored = watchlist_refresh.db.select_all

    def read(stmt):
        rows = stored(stmt)
        if "FROM issues" in str(stmt):
            # The other volume is added while this refresh waits.
            with library.engine.begin() as conn:
                conn.execute(issues.update().where(issues.c.IssueID > SERIES + "002").values(ComicID="8000"))
        return rows

    library.monkeypatch.setattr(watchlist_refresh.db, "select_all", read)

    library.refresh()

    assert sorted(_what_a_person_has(library)) == [SERIES + "001", SERIES + "002"]
    assert len(_rows(library, issues)) == 6
    assert _told(library)[:2] == ("refresh", "succeeded")


EDITS = {
    "year, publisher and address": ("Harbor Lights", "Boom", "https://cv.example/new", "2005"),
    "name, which changes the address, and year": ("Harbor Lamps", "Harbor", "https://cv.example/lamps", "2005"),
    "everything": ("Harbor Lamps", "Boom", "https://cv.example/lamps", "2005"),
}


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
@pytest.mark.parametrize(
    "before, flag", [("Active", None), ("Paused", 1)], ids=["running", "paused by an older version"]
)
def test_a_corrected_series_is_not_paused(library, edit, before, flag):
    had = _with_six(library, 6)
    library.set_series(Status=before, cv_removed=flag)
    library.comicvine.edited[SERIES] = edit

    library.refresh()

    series = library.series_row()
    assert (series["ComicName"], series["ComicPublisher"], series["DetailURL"], series["ComicYear"]) == edit
    assert (series["Status"], series["cv_removed"] or 0) == (before, 0)
    assert _what_a_person_has(library) == had
    assert _told(library)[:2] == ("refresh", "succeeded")


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
def test_another_series_in_its_place_is_paused_and_says_why(library, edit):
    before = _with_six(library, 6)
    library.comicvine.edited[SERIES] = edit
    library.comicvine.entries.update({n: ("99%04d" % n, n, "Else") for n in range(1, 7)})

    library.refresh()

    series = library.series_row()
    assert (series["Status"], series["cv_removed"], series["ComicName"]) == ("Paused", 1, "Harbor Lights")
    assert _what_a_person_has(library) == before
    assert _told(library) == ("refresh", "failed", "comicvine_other_series", "%s (2005)" % edit[0])


def test_a_corrected_series_without_any_issue_yet_is_not_paused(library):
    """A new volume is often corrected before its first issue is listed. There is nothing to lose."""
    _with_six(library, 6)
    with library.engine.begin() as conn:
        conn.execute(issues.update().values(ComicID="8000"))
    library.comicvine.edited[SERIES] = EDITS["everything"]

    library.refresh()

    assert library.series_row()["Status"] == "Active"


def test_a_corrected_series_without_an_issue_list_is_not_paused(library):
    _with_six(library, 6)
    library.comicvine.edited[SERIES] = EDITS["everything"]
    library.comicvine.fail = {"issues:%s:0" % SERIES: ConnectionError("dropped")}

    library.refresh()

    assert library.series_row()["Status"] == "Active"
    assert _told(library)[:3] == ("refresh", "failed", "refresh_failed")


@pytest.mark.parametrize("how", ["deleted", "emptied"])
@pytest.mark.parametrize("hidden", [0, 1])
def test_an_annual_comicvine_no_longer_has_does_not_stop_its_series(library, how, hidden):
    _with_six(library, 7)
    library.add_annuals()
    _change(library, ANNUAL + "001", annuals, Status="Downloaded", Location="a.cbz", Deleted=hidden)
    _change(library, ANNUAL + "002", annuals, Deleted=hidden)
    if how == "deleted":
        library.comicvine.fail = {"volume:%s" % ANNUAL: NOT_FOUND}
    else:
        library.comicvine.volumes[ANNUAL] = ("Harbor Lights Special", 0)

    for _ in range(2):
        library.refresh()

        assert SERIES + "007" in _rows(library, issues)
        assert [row["Status"] for row in _rows(library, annuals).values()] == ["Downloaded", "Archived"]
        assert {row["Deleted"] for row in _rows(library, annuals).values()} == {hidden}
        assert _told(library)[:2] == ("refresh", "succeeded")


def test_an_emptied_annual_nobody_has_goes(library):
    _with_six(library, 6)
    library.add_annuals()
    for number in ("001", "002"):
        _change(library, ANNUAL + number, annuals, Status="Skipped")
    library.comicvine.volumes[ANNUAL] = ("Harbor Lights Special", 0)

    library.refresh()

    assert not _rows(library, annuals)
    assert _told(library)[:2] == ("refresh", "succeeded")


def test_an_annual_that_moved_into_its_series_is_stored_once(library):
    _with_six(library, 7)
    library.add_annuals()
    _change(library, ANNUAL + "002", annuals, Status="Skipped")
    library.comicvine.entries[7] = (ANNUAL + "001", "Annual 1", "N")
    library.comicvine.volumes[ANNUAL] = ("Harbor Lights Special", 0)

    library.refresh()

    assert _rows(library, issues)[ANNUAL + "001"]["Status"] == "Archived"
    assert list(_rows(library, annuals)) == [ANNUAL + "002"]


def test_issues_listed_again_with_another_title_are_not_kept_as_well(library):
    _with_six(library, 6)
    library.comicvine.entries.update({n: ("99%04d" % n, n, "A new title") for n in range(3, 7)})
    for n in range(3, 7):
        _change(library, "%s%03d" % (SERIES, n), IssueName="An old title")

    library.refresh()

    numbers = [row["Issue_Number"] for row in _rows(library, issues).values()]
    assert sorted(numbers) == ["1", "2", "3", "4", "5", "6"]
    assert _told(library)[:2] == ("refresh", "succeeded")
