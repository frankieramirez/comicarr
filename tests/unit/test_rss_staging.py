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
from sqlalchemy import event

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, rssdb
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


@pytest.mark.parametrize(
    "title, wanted, found",
    [
        ("Aurora 001 (2024) (Digital)", "1", True),
        ("Aurora 010 (2024)", "10", True),
        ("Aurora 000 (2024)", "0", True),
        ("Aurora 010 (2024)", "1", False),
    ],
)
def test_a_zero_padded_release_matches_its_issue(feed, title, wanted, found):
    """#1798: "001" was compared with "1" as text."""
    from comicarr.app.search.rss_feeds import rssdbupdate

    vars(runtime.current().config).update(
        RSS_CHECKINTERVAL=20, IGNORE_SEARCH_WORDS=[], ANNUALS_ON=False, READ2FILENAME=False, ENABLE_TORRENTS=False
    )
    with feed.begin() as conn:
        conn.execute(rssdb.delete())
    rssdbupdate([{"Title": title, "Link": "l", "Pubdate": "p", "Site": "test", "Size": "1"}], 1, "usenet")
    row = _candidate("1")

    entries = nzbdbsearch(None, None, rsslist=[row[:2] + (wanted,) + row[3:]])["entries"]

    assert [entry["info"]["Issue_Number"] for entry in entries] == ([wanted] if found else [])


def _store(feed, *titles):
    from comicarr.app.search.rss_feeds import rssdbupdate

    vars(runtime.current().config).update(
        RSS_CHECKINTERVAL=20, IGNORE_SEARCH_WORDS=[], ANNUALS_ON=False, READ2FILENAME=False, ENABLE_TORRENTS=False
    )
    with feed.begin() as conn:
        conn.execute(rssdb.delete())
    rssdbupdate([{"Title": t, "Link": "l", "Pubdate": "p", "Site": "test", "Size": "1"} for t in titles], 1, "usenet")


def test_an_alternate_name_matches_a_release_with_dots(feed):
    """The manga RSS job looks the series up by its alternate names too."""
    with feed.begin() as conn:
        comics.create(conn)
        conn.execute(
            comics.insert().values(ComicID="c1", ComicName="Kurofune Port", AlternateSearch="Black Ship##Old Port")
        )
    _store(feed, "Old.Port.c012.2024.Digital", "Port.Old.c012.2024.Digital")

    found = nzbdbsearch("Kurofune Port", "12", "c1", "test")

    assert [entry["title"] for entry in found["entries"]] == ["Old.Port.c012.2024.Digital"]


def test_staging_does_nothing_that_postgresql_refuses(feed):
    """There a failed statement ends the transaction, and a boolean does not go into an integer column."""
    failed, booleans = [], []

    def note_error(context):
        failed.append(context.statement)

    def note_booleans(_conn, _cursor, statement, parameters, _context, _executemany):
        rows = parameters if isinstance(parameters, list) else [parameters]
        booleans.extend(statement for row in rows for value in row if isinstance(value, bool))

    event.listen(feed, "handle_error", note_error)
    event.listen(feed, "before_cursor_execute", note_booleans)
    for _pass in range(2):
        assert len(nzbdbsearch(None, None, rsslist=[_candidate("1")])["entries"]) == 1

    assert (failed, booleans) == ([], [])
