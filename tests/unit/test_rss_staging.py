#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""SQLite staging for the scheduled RSS watchlist lookup."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import rssdb
from comicarr.app.search.rss_feeds import nzbdbsearch
from tests.query_count import count_statements


@pytest.fixture
def feed(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(PREFERRED_QUALITY=0))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    with engine.begin() as conn:
        rssdb.create(conn)
        conn.execute(rssdb.insert().values(Title="Aurora 001", ComicName="Aurora", Issue_Number="1", Site="test"))
    yield engine
    db.shutdown_engine()


def _candidate(issue_id, publisher="First"):
    return (
        "Aurora",
        "Aurora",
        "1",
        "2024",
        "2023",
        publisher,
        "2024-01-01",
        "2024-01-02",
        issue_id,
        None,
        False,
        "v1",
        None,
        None,
        "want",
        "yes",
        "series",
        "Aurora",
        True,
        False,
        "2024-01-04",
        "Comic",
        True,
    )


@pytest.mark.parametrize(("size", "calls"), [(1, 1), (250, 1), (501, 3)])
def test_staging_batches_keep_the_first_candidate_per_id(feed, size, calls):
    rows = [_candidate(str(i)) for i in range(size)]
    if size > 1:
        rows[-1] = _candidate("0", "Later")

    with count_statements(feed) as statements:
        entries = nzbdbsearch(None, None, rsslist=rows)["entries"]

    by_id = {entry["info"]["IssueID"]: entry["info"] for entry in entries}
    assert len(entries) == len(by_id) == max(1, size - 1)
    assert by_id["0"]["Publisher"] == "First"
    assert by_id["0"]["AllowPacks"] is True
    assert by_id["0"]["OneOff"] is False
    assert by_id["0"]["ignore_booktype"] is True
    assert sum(sql.startswith("INSERT INTO") for sql in statements.statements) == calls


@pytest.mark.parametrize("bad", [_candidate("2")[:-1], _candidate(None), _candidate("2", object())])
def test_staging_error_still_searches_the_valid_prefix(feed, bad):
    rows = [_candidate("1") + ("ignored extra field",), bad, _candidate("3")]
    entries = nzbdbsearch(None, None, rsslist=rows)["entries"]
    assert [entry["info"]["IssueID"] for entry in entries] == ["1"]


def test_repeated_passes_reuse_the_compiled_statements(feed):
    """SQLAlchemy's statement cache kept every pass's own staging table alive."""

    def run_pass(number):
        entries = nzbdbsearch(None, None, rsslist=[_candidate(str(number)), _candidate("again")])["entries"]
        assert [entry["info"]["IssueID"] for entry in entries] == [str(number), "again"]
        return len(feed._compiled_cache)

    first = run_pass(0)

    assert [run_pass(number) for number in range(1, 5)] == [first] * 4
