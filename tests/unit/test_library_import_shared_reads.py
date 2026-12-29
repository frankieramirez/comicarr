#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A library import shares ComicVine requests between its series and loses nothing by it.

Only ComicVine's HTTP session, the image download and the file rescan are faked;
the queue, the ledger, the cache, the client and the add are the real ones.
"""

import re
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image
from sqlalchemy import delete, select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import acquisition_run_items, annuals, comics, issues, metadata
from comicarr.app.metadata import cv
from comicarr.app.metadata import service as metadata_service
from comicarr.app.metadata.cv_cache import CVCache
from comicarr.app.metadata.cv_shared import _MOST_UNPAID, SharedReads
from comicarr.app.series import add_workers, comic_add, folder_rescan, watchlist_refresh

REFUSED = "<response><error>Rate limit exceeded</error><status_code>107</status_code><results/></response>"


class _Config(SimpleNamespace):
    """Settings the test does not name read as switched off."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


class _ComicVine:
    """``series`` maps an ID to its number of issues; ``annual_of`` an annual's ID to its series.

    ``answer`` may replace the rows or the total of a shared request.
    """

    def __init__(self, series, annual_of=()):
        self.series = dict(series)
        self.annual_of = dict(annual_of)
        self.count_says = {}
        self.asked = []
        self.answer = lambda kind, ids, offset, rows, total: (rows, total)
        self.refuse = lambda name: False
        self.on_request = lambda name: None

    def issue_ids(self, comicid):
        return ["%s%04d" % (comicid, n) for n in range(1, self.series[comicid] + 1)]

    def get(self, url, **_kwargs):
        name, body = self._answer(url)
        self.asked.append(name)
        self.on_request(name)
        if self.refuse(name):
            body = REFUSED
        return SimpleNamespace(status_code=200, content=body.encode(), text=body)

    def _answer(self, url):
        offset = int(re.search(r"&offset=(\d+)", url + "&offset=0").group(1))
        if "/volume/" in url:
            comicid = re.search(r"/volume/4050-(\d+)/", url).group(1)
            listed = (
                "<issue><id>1</id><name>N</name><site_detail_url>u</site_detail_url></issue>" * self.series[comicid]
            )
            return "series %s" % comicid, _response(1, self._fields(comicid, "<issues>%s</issues>" % listed))
        ids = re.search(r"filter=[a-z]+:([^&]*)", url).group(1).split("|")
        if "/volumes/" in url:
            rows = ["<volume><id>%s</id>%s</volume>" % (i, self._fields(i)) for i in ids if i in self.series]
            rows, total = self.answer("series", ids, offset, rows, len(rows))
            return "shared series", _response(total, "".join(rows))
        if "/issues/" in url:
            rows = sorted((issue, i) for i in ids for issue in self.issue_ids(i))
            total, rows = len(rows), [self._issue(*row) for row in rows[offset : offset + 100]]
            if ",volume&" in url:
                rows, total = self.answer("issues", ids, offset, rows, total)
                return "shared issues", _response(total, "".join(rows))
            return "issues %s" % ids[0], _response(total, "".join(re.sub("<volume>.*</volume>", "", r) for r in rows))
        words = [word.lower() for word in re.sub("(^|,)name:", " ", ids[0]).split()]
        found = [i for i in self.annual_of if words[-1] == "annual" and self._name(self.annual_of[i]) in url]
        return "search", _response(
            len(found),
            "".join("<volume><id>%s</id>%s<last_issue/></volume>" % (i, self._fields(i)) for i in found),
        )

    def _name(self, comicid):
        return "Harbor%s" % comicid

    def _issue(self, issueid, comicid):
        return (
            "<issue><cover_date>2004-01-01</cover_date><description>&lt;p&gt;Text&lt;/p&gt;</description><id>%s</id>"
            "<issue_number>%d</issue_number><name>A &amp; B</name><store_date>2004-01-07</store_date>"
            "<volume><id>%s</id><name>V</name></volume></issue>" % (issueid, int(issueid[-4:]), comicid)
        )

    def _fields(self, comicid, listed=""):
        return (
            "<aliases>One\nTwo</aliases><count_of_issues>%s</count_of_issues><deck></deck>"
            "<description>About 4050-%s.</description>"
            "<first_issue><id>%s0001</id><name>N</name><issue_number>1</issue_number></first_issue>"
            "<image><super_url>big-%s</super_url><small_url>small</small_url></image>%s<name>%s</name>"
            "<publisher><id>1</id><name>Harbor</name></publisher><site_detail_url>https://cv.example/%s</site_detail_url>"
            "<start_year>2004</start_year>"
            % (
                self.count_says.get(comicid, self.series[comicid]),
                self.annual_of.get(comicid, "nothing"),
                comicid,
                comicid,
                listed,
                self._name(comicid),
                comicid,
            )
        )


def _response(total, results):
    return (
        "<response><error>OK</error><number_of_total_results>%s</number_of_total_results>"
        "<status_code>1</status_code><results>%s</results></response>" % (total, results)
    )


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    context = AppContext(data_dir=str(tmp_path))
    context.config = _Config(
        COMICVINE_API="key",
        CV_ONLY=True,
        CV_CACHE_ENABLED=True,
        CV_CACHE_TTL_METADATA=604800,
        CV_CACHE_TTL_SEARCH=86400,
        BIGGIE_PUB=55,
        INDIE_PUB=75,
        CREATE_FOLDERS=True,
        ALTERNATE_LATEST_SERIES_COVERS=False,
        SETDEFAULTVOLUME=False,
        ANNUALS_ON=False,
        AUTOWANT_ALL=False,
        CACHE_DIR=str(tmp_path / "cache"),
        DESTINATION_DIR=str(tmp_path / "library"),
        FOLDER_FORMAT="$Series ($Year)",
    )
    (tmp_path / "cache").mkdir()
    (tmp_path / "library").mkdir()
    context.cv_url = "https://cv.example/api/"
    context.cv_rate_limiter = MagicMock()
    context.cv_cache = CVCache(str(tmp_path / "cv_cache.db"))
    context.publisher_imprints = {"publishers": []}
    context.comic_sort = {"SortOrder": [], "LastOrderNo": 0, "LastOrderID": None}
    monkeypatch.setattr(runtime, "_runtime", context)
    monkeypatch.setattr(add_workers.time, "sleep", lambda _seconds: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(folder_rescan, "force_rescan", MagicMock())
    context.images = []

    def get_image(name, url, **_kwargs):
        context.images.append(url)
        Image.new("RGB", (8, 12)).save(tmp_path / "cache" / ("%s.jpg" % name))
        return {"coversize": (tmp_path / "cache" / ("%s.jpg" % name)).stat().st_size, "status": "success"}

    monkeypatch.setattr(metadata_service, "getImage", get_image)
    shutdown_engine()
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    yield context
    _drain(context)
    shutdown_engine()


def _drain(ctx):
    if ctx.mass_add_pool is not None:
        ctx.mass_add_pool.join(timeout=30)
        assert ctx.mass_add_pool is None or not ctx.mass_add_pool.is_alive()
    for worker in list(ctx.background_workers._workers):
        worker.join(timeout=30)


def _record(ids):
    """Leave an import in the ledger the way a stopped process does: no worker."""
    ledger = RunLedger()
    ledger.create_run("run", command_kind="add", trigger="library_import")
    ledger.accept_series("run", [{"comicid": i, "comicname": i, "seriesyear": "2004"} for i in ids])


def _import(ctx, comicvine, ids=None):
    ctx.cv_session = comicvine
    _record(ids or [i for i in comicvine.series if i not in comicvine.annual_of])
    add_workers.resume_library_imports()
    _drain(ctx)


def _stored(table=issues):
    stored = {}
    for row in db.select_all(select(table.c.ComicID, table.c.IssueID).order_by(table.c.IssueID)):
        stored.setdefault(row["ComicID"], []).append(row["IssueID"])
    return stored


def _everything(comicvine):
    return {i: comicvine.issue_ids(i) for i in comicvine.series if i not in comicvine.annual_of}


def _states(kind):
    rows = db.select_all(select(acquisition_run_items).where(acquisition_run_items.c.command_kind == kind))
    return [row["state"] for row in rows]


TWELVE = {str(1000 + n): 30 for n in range(12)}


def test_series_of_an_import_share_their_requests(ctx):
    comicvine = _ComicVine({**TWELVE, "2000": 250, "3000": 1, "3001": 100})

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert comicvine.asked.count("shared series") == 1
    # 11 series with 330 issues, then 250 + 1 + 100. The first series asked for itself.
    assert comicvine.asked.count("shared issues") == 4 + 4
    assert [name for name in comicvine.asked if not name.startswith(("shared", "search"))] == [
        "series 1000",
        "issues 1000",
    ]
    assert ctx.cv_rate_limiter.acquire.call_count == len(comicvine.asked), "every request keeps the pace"
    row = db.select_one(select(comics).where(comics.c.ComicID == "1003"))
    assert (row["ComicName"], row["Total"], row["Status"]) == ("Harbor1003", 30, "Active")
    assert (row["DetailURL"], row["AlternateSearch"]) == ("https://cv.example/1003", "One##Two")


def _swap_volume(rows, comicid):
    return [re.sub(r"<volume><id>\d+", "<volume><id>%s" % comicid, row) for row in rows]


WRONG = {
    "nothing": lambda ids, offset, rows, total: ([], 0),
    "the first series only": lambda ids, offset, rows, total: ([r for r in rows if "<id>%s<" % ids[0] in r], 30),
    "a series that was not asked for": lambda ids, offset, rows, total: (_swap_volume(rows, "9"), total),
    "no series": lambda ids, offset, rows, total: ([re.sub("<volume>.*</volume>", "", r) for r in rows], total),
    "half a page": lambda ids, offset, rows, total: (rows[:50], total),
    "a total that shrinks": lambda ids, offset, rows, total: (rows, total - offset // 100),
    "no total": lambda ids, offset, rows, total: (rows, ""),
    "the first page again": lambda ids, offset, rows, total: (rows if offset < 200 else rows[:1] * len(rows), total),
    "issues without end": lambda ids, offset, rows, total: (
        [re.sub("<id>%s" % ids[0], "<id>x%d-" % offset, rows[0].replace("0001<", "%d<" % n)) for n in range(100)]
        if rows
        else [],
        1000000,
    ),
    # What other tools and the ComicVine forum report, or its documentation allows.
    "a filter that is ignored": lambda ids, offset, rows, total: (_swap_volume(rows, "9"), 1100000),
    "the last series only": lambda ids, offset, rows, total: ([r for r in rows if "<id>%s<" % ids[-1] in r], 30),
    "the series from the first to the last": lambda ids, offset, rows, total: (
        _swap_volume(rows[:50], "9") + rows[50:],
        total,
    ),
    "a total without issues": lambda ids, offset, rows, total: ([], total),
    "an empty page in the middle": lambda ids, offset, rows, total: ([] if offset == 100 else rows, total),
    "the total of one page": lambda ids, offset, rows, total: (rows, len(rows)),
    "a total that is too small": lambda ids, offset, rows, total: (rows[: total - 60 - offset], total - 60),
    "the last issues twice": lambda ids, offset, rows, total: (
        rows if offset < 300 else rows[:-1] + rows[:1],
        total,
    ),
    "all pages at once": lambda ids, offset, rows, total: (
        [row.replace("0001<", "%04d<" % n) for row in rows if "0001<" in row for n in range(1, 31)] or rows,
        total,
    ),
}


@pytest.mark.parametrize("wrong", WRONG)
def test_a_wrong_answer_ends_the_shared_requests_and_no_issue_is_missing(ctx, wrong):
    comicvine = _ComicVine(TWELVE)
    comicvine.answer = lambda kind, *rest: WRONG[wrong](*rest) if kind == "issues" else rest[2:]

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert len([name for name in comicvine.asked if name.startswith("issues 10")]) == 12
    assert "shared issues" not in comicvine.asked[comicvine.asked.index("issues 1001") :]
    assert comicvine.asked.count("shared issues") <= 4


@pytest.mark.parametrize(
    "wrong",
    [
        lambda ids, rows: ([], 0),
        lambda ids, rows: ([], len(ids)),
        lambda ids, rows: (rows[:1], 1),
        lambda ids, rows: (rows[:5], len(rows)),
        lambda ids, rows: (rows, 160000),
        lambda ids, rows: (rows + rows[:1], len(rows) + 1),
        lambda ids, rows: ([row.replace("<volume><id>", "<volume><id>9") for row in rows], len(rows)),
        lambda ids, rows: ([row.replace("<volume><id>", "<volume><id>4050-") for row in rows], len(rows)),
        lambda ids, rows: ([re.sub("<volume><id>[0-9]+</id>", "<volume>", row) for row in rows], len(rows)),
        lambda ids, rows: ([re.sub("<count_of_issues>30", "<count_of_issues>7", row) for row in rows], len(rows)),
        lambda ids, rows: ([re.sub("<count_of_issues>30", "<count_of_issues>", row) for row in rows], len(rows)),
    ],
    ids="empty,total only,first,few,ignored,twice,other,prefix,no ID,old count,no count".split(","),
)
def test_a_wrong_answer_about_the_series_costs_a_few_requests_and_no_issue(ctx, wrong):
    comicvine = _ComicVine(TWELVE)
    comicvine.answer = lambda kind, ids, offset, rows, total: wrong(ids, rows) if kind == "series" else (rows, total)

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert len(_reads(comicvine)) <= 2 * 12 + _MOST_UNPAID


def _reads(comicvine):
    """The requests for the fields and the issues of series, alone or shared."""
    return [name for name in comicvine.asked if name != "search"]


@pytest.mark.parametrize(
    "body",
    [
        "<html><title>502 Bad Gateway</title></html>",
        "<html><title>Abnormal Traffic Detected</title><br></html>",
        "<response><error>Filter Error</error><status_code>104</status_code><results/></response>",
        "<response><error>Error in URL Format</error><status_code>102</status_code><results/></response>",
        "<response><error>OK</error><status_code>1</status_code></response>",
        "",
    ],
)
@pytest.mark.parametrize("kind", ["shared series", "shared issues"])
def test_a_refused_filter_is_not_asked_for_again_and_again(ctx, monkeypatch, kind, body):
    comicvine = _ComicVine(TWELVE)
    monkeypatch.setitem(globals(), "REFUSED", body)
    comicvine.refuse = lambda name: name == kind

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert comicvine.asked.count(kind) <= 3


def test_requests_that_save_nothing_come_to_an_end(ctx):
    """Pairs of a long series, whose count is out of date, and a series of one issue."""
    series = {str(1000 + n): 450 if n % 2 else 1 for n in range(41)}
    comicvine = _ComicVine(series)
    comicvine.count_says = {i: 449 for i, count in series.items() if count == 450}

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    alone = sum(1 + (count + 99) // 100 for count in series.values())
    assert alone < len(_reads(comicvine)) <= alone + _MOST_UNPAID


@pytest.mark.parametrize(("series", "shared"), [(1, 0), (2, 0), (3, 2)])
def test_a_shared_request_needs_two_series_to_share_it(ctx, series, shared):
    comicvine = _ComicVine(dict(list(TWELVE.items())[:series]))

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert len([name for name in comicvine.asked if name.startswith("shared")]) == shared


def test_no_more_series_are_asked_for_at_once_than_other_tools_ask_for(ctx):
    comicvine, asked = _ComicVine({str(1000 + n): 2 for n in range(61)}), []
    comicvine.answer = lambda kind, ids, offset, rows, total: (asked.append((kind, len(ids))) or rows, total)

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert asked == [("series", 60), ("issues", 50), ("issues", 10)]


def test_a_shared_request_that_keeps_failing_is_given_up(ctx, monkeypatch):
    monkeypatch.setattr(watchlist_refresh, "LIMIT_WAIT", 0)
    comicvine = _ComicVine(TWELVE)
    comicvine.refuse = lambda name: name == "shared issues"

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert comicvine.asked.count("shared issues") == 3


def test_one_failed_page_is_asked_for_again(ctx, monkeypatch):
    monkeypatch.setattr(watchlist_refresh, "LIMIT_WAIT", 0)
    comicvine = _ComicVine(TWELVE)
    comicvine.refuse = lambda name: name == "shared issues" and comicvine.asked.count(name) == 2

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert comicvine.asked.count("shared issues") == 5
    assert [name for name in comicvine.asked if name.startswith("issues ")] == ["issues 1000"]


@pytest.mark.parametrize("doubt", ["another count", "not listed", "no year"])
def test_a_doubtful_series_is_read_alone_and_the_others_together(ctx, doubt):
    comicvine = _ComicVine(TWELVE)
    if doubt == "another count":
        comicvine.count_says["1005"] = 31
    else:
        comicvine.answer = lambda kind, ids, offset, rows, total: (
            (rows, total)
            if kind == "issues"
            else (
                [r for r in rows if "<id>1005<" not in r]
                + [r.replace("2004", "") for r in rows if "<id>1005<" in r and doubt == "no year"],
                total - (doubt == "not listed"),
            )
        )

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert [name for name in comicvine.asked if not name.startswith(("shared", "search"))] == [
        "series 1000",
        "issues 1000",
        "series 1005",
        "issues 1005",
    ]


def test_shared_answers_expire_as_if_each_add_had_asked(ctx, tmp_path, monkeypatch):
    real = SharedReads.hand_over

    def an_hour_later(shared, comicid):
        shared._series_read_at -= 3600
        real(shared, comicid)
        shared._series_read_at += 3600

    monkeypatch.setattr(SharedReads, "hand_over", an_hour_later)
    _import(ctx, _ComicVine(TWELVE))
    now = time.time()

    with sqlite3.connect(tmp_path / "cv_cache.db") as cache:
        left = sorted(row[0] - now for row in cache.execute("SELECT expires_at FROM cv_metadata_cache"))
    # The issues and the fields of each series, and the shared answers themselves not at all.
    assert len(left) == 12 + 12
    assert left[10] <= 86400 - 3600 < left[11] <= 86400
    assert left[22] <= 604800 - 3600 < left[23] <= 604800


def test_an_import_without_the_cache_asks_for_each_series(ctx):
    ctx.config.CV_CACHE_ENABLED = False
    comicvine = _ComicVine(TWELVE)

    _import(ctx, comicvine)

    assert _stored() == _everything(comicvine)
    assert not [name for name in comicvine.asked if name.startswith("shared")]


def test_a_single_add_waits_for_one_request_not_for_the_group(ctx):
    comicvine = _ComicVine({**TWELVE, "5000": 3})

    def add_meanwhile(name):
        if name == "shared issues" and comicvine.asked.count(name) == 1:
            ctx.add_list.put({"comicid": "5000", "comicname": None})

    comicvine.on_request = add_meanwhile
    _import(ctx, comicvine, list(TWELVE))

    assert comicvine.asked[comicvine.asked.index("shared issues") + 1] == "series 5000"
    assert _stored() == _everything(comicvine)


def test_the_annuals_and_covers_follow_and_are_all_there_in_the_end(ctx, tmp_path):
    comicvine = _ComicVine({**TWELVE, "7003": 2}, annual_of={"7003": "1003"})

    _import(ctx, comicvine)

    assert _stored(annuals) == {"1003": comicvine.issue_ids("7003")}
    # Each series is searched once, after the last of them can be used.
    assert comicvine.asked.count("search") == 12
    assert comicvine.asked.index("search") > max(i for i, name in enumerate(comicvine.asked) if name == "shared issues")
    assert [call.args[0] for call in folder_rescan.force_rescan.call_args_list].count("1003") == 2
    assert sorted(ctx.images) == sorted("big-%s" % i for i in TWELVE)
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == sorted("%s.jpg" % i for i in TWELVE)
    sizes = {row["FirstImageSize"] for row in db.select_all(select(comics.c.FirstImageSize))}
    assert len(sizes) == 1 and sizes.pop() > 0


def test_a_stop_before_the_annuals_and_covers_loses_neither(ctx, monkeypatch, tmp_path):
    comicvine = _ComicVine({**TWELVE, "7003": 2}, annual_of={"7003": "1003"})
    with monkeypatch.context() as stopped:
        stopped.setattr(add_workers._Covers, "fetch", lambda *_args: None)
        stopped.setattr(add_workers, "_finish_library_import", lambda _item, queues: queues[0].put("exit"))
        _import(ctx, comicvine)
    assert (_stored() == _everything(comicvine), _stored(annuals), ctx.images) == (True, {}, [])

    assert add_workers.resume_library_imports() == 0, "nothing is left to add"
    _drain(ctx)

    assert _stored(annuals) == {"1003": comicvine.issue_ids("7003")}
    assert len(list((tmp_path / "cache").iterdir())) == 12
    assert set(_states("finish_add")) == {"succeeded"}


def test_covers_do_not_wait_for_the_annuals(ctx, monkeypatch):
    monkeypatch.setattr(add_workers, "_finish_library_import", lambda _item, queues: queues[0].put("exit"))

    _import(ctx, _ComicVine(TWELVE))

    assert sorted(ctx.images) == sorted("big-%s" % i for i in TWELVE)


def test_the_annuals_wait_for_the_request_limit_and_a_new_import_does_not(ctx, monkeypatch):
    comicvine = _ComicVine({"1000": 1, "1001": 1, "7001": 2, "8000": 1}, annual_of={"7001": "1001"})
    comicvine.refuse = lambda name: name == "search" and comicvine.asked.count(name) <= 2
    naps = []

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 5:
            ledger = RunLedger()
            ledger.create_run("later", command_kind="add", trigger="library_import")
            ledger.accept_series("later", [{"comicid": "8000", "comicname": "8000", "seriesyear": "2004"}])

    monkeypatch.setattr(add_workers.time, "sleep", nap)
    _import(ctx, comicvine, ["1000", "1001"])

    assert len(naps) == 5 + 200, "the first pause ends with the new import, the second after ten minutes"
    assert set(_stored()) == {"1000", "1001", "8000"}
    assert _stored(annuals) == {"1001": comicvine.issue_ids("7001")}
    assert set(_states("finish_add")) == {"succeeded"}


def test_an_annual_search_that_never_answers_does_not_hold_the_others_forever(ctx):
    comicvine = _ComicVine({"1000": 1, "1001": 1, "7001": 2}, annual_of={"7001": "1001"})
    comicvine.refuse = lambda name: name == "search" and comicvine.asked.count(name) <= add_workers._FINISH_TRIES

    _import(ctx, comicvine, ["1000", "1001"])

    assert _states("finish_add") == ["failed", "succeeded"]
    assert _states("add") == ["succeeded", "succeeded"]
    assert _stored(annuals) == {"1001": comicvine.issue_ids("7001")}


def test_a_series_deleted_before_its_annuals_does_not_come_back(ctx, monkeypatch):
    comicvine = _ComicVine({"1000": 1, "7000": 2}, annual_of={"7000": "1000"})
    monkeypatch.setattr(add_workers._Covers, "fetch", lambda *_args: None)
    real = comic_add.finish_add

    def deleted_first(comicid):
        with get_engine().begin() as conn:
            conn.execute(delete(comics))
        real(comicid)

    monkeypatch.setattr(comic_add, "finish_add", deleted_first)
    _import(ctx, comicvine, ["1000"])

    assert db.select_all(select(comics)) == []
    assert _stored(annuals) == {}
    assert _states("finish_add") == ["succeeded"]


def test_a_cover_an_open_page_fetched_is_not_fetched_again(ctx, tmp_path):
    db.upsert("comics", {"ComicName": "A", "ComicImageURL": "big"}, {"ComicID": "1000"})
    Image.new("RGB", (8, 12)).save(tmp_path / "cache" / "1000.jpg")

    comic_add.fetch_cover("1000")

    assert ctx.images == []
    row = db.select_one(select(comics))
    assert row["FirstImageSize"] == (tmp_path / "cache" / "1000.jpg").stat().st_size


def test_an_error_in_one_search_for_annuals_does_not_repeat_or_stop_the_rest(ctx, monkeypatch):
    comicvine = _ComicVine({"1000": 1, "1001": 1, "7001": 2}, annual_of={"7001": "1001"})
    real, tried = comic_add.finish_add, []

    def finish(comicid):
        tried.append(comicid)
        if comicid == "1000":
            raise KeyError("name")
        real(comicid)

    monkeypatch.setattr(comic_add, "finish_add", finish)
    _import(ctx, comicvine, ["1000", "1001"])

    assert tried == ["1000", "1001"]
    assert _stored(annuals) == {"1001": comicvine.issue_ids("7001")}


@pytest.mark.parametrize(
    "settings",
    [
        {"COMIC_COVER_LOCAL": True},
        {"COVER_FOLDER_LOCAL": True},
        {"ALTERNATE_LATEST_SERIES_COVERS": True},
        {"AUTOWANT_ALL": True, "ANNUALS_ON": True},
    ],
)
def test_settings_that_need_the_cover_or_the_annuals_get_them_in_the_add(ctx, settings):
    vars(ctx.config).update(settings)

    assert add_workers._can_finish_later("1000") is False
    vars(ctx.config).update(dict.fromkeys(settings, False))
    assert add_workers._can_finish_later("1000") is True
    assert add_workers._can_finish_later("md-1000") is False


def test_a_manga_in_front_of_the_comics_makes_no_shared_request(ctx, monkeypatch):
    """No shared answer holds a manga, so asking for one would repeat without end."""
    shared, asked = SharedReads(), []
    monkeypatch.setattr("comicarr.app.metadata.cv.pulldetails", lambda *args, **kwargs: asked.append(args))
    for name in ("md-a", "md-b", "md-c"):
        assert shared.read_next(name, lambda: ["1000", "1001"]) is False
    assert shared.read_next("md-d", lambda: []) is False
    assert asked == []


class _Clock:
    """The worker's clock, which only moves when the worker sleeps."""

    def __init__(self, monkeypatch):
        self.now = float(int(time.monotonic()))  # whole, so that adding ten minutes is exact
        monkeypatch.setattr(add_workers, "time", self)
        monkeypatch.setattr(cv, "time", SimpleNamespace(monotonic=self.monotonic, time=time.time))

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("refused", ["shared series", "shared issues"])
def test_nothing_is_asked_while_the_import_waits_for_the_limit(ctx, monkeypatch, refused):
    clock = _Clock(monkeypatch)
    comicvine = _ComicVine(TWELVE)
    asked_at = []
    comicvine.on_request = lambda name: asked_at.append((name, clock.now))
    comicvine.refuse = lambda name: name == refused and comicvine.asked.count(name) == 1

    _import(ctx, comicvine)

    first = [name for name, _at in asked_at].index(refused)
    assert asked_at[first + 1][0] == refused
    assert asked_at[first + 1][1] - asked_at[first][1] >= watchlist_refresh.LIMIT_WAIT
    assert _stored() == _everything(comicvine)
    assert set(_states("finish_add")) == {"succeeded"}


def test_the_end_of_an_add_waits_for_the_limit_too(ctx, monkeypatch):
    clock = _Clock(monkeypatch)
    ctx.cv_session = comicvine = _ComicVine({"1000": 1})
    asked_at = []
    comicvine.on_request = lambda name: asked_at.append((name, clock.now))
    real = add_workers._add_library_import

    def add(*args):
        real(*args)
        add_workers._start_comicvine_wait()

    monkeypatch.setattr(add_workers, "_add_library_import", add)

    _import(ctx, comicvine)

    ((_name, last_of_add), (search, at)) = asked_at[-2:]
    assert search == "search" and at - last_of_add >= watchlist_refresh.LIMIT_WAIT


def test_an_imported_series_in_its_own_folder_still_gets_its_cover(ctx, tmp_path):
    folder = tmp_path / "library" / "Harbor"
    folder.mkdir()
    ctx.cv_session = _ComicVine({"1000": 1})
    ledger = RunLedger()
    ledger.create_run("run", command_kind="add", trigger="library_import")
    ledger.accept_series(
        "run", [{"comicid": "1000", "comicname": "Harbor", "seriesyear": "2004", "folder": str(folder)}]
    )
    add_workers.resume_library_imports()
    _drain(ctx)

    assert db.select_one(select(comics))["ComicLocation"] == str(folder)
    assert _states("add") == _states("finish_add") == ["succeeded"]
    assert ctx.images == ["big-1000"]
