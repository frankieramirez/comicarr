#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A GetComics post whose file is gone must not be fetched at every search.

The search, page parser, DDL worker, journal and database are real. The site and
an indexer are a small HTTP server on this machine.
"""

import datetime
import functools
import http.server
import json
import queue
import threading
from collections import Counter
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, insert, select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import activity_events, comics, issues, metadata
from comicarr.app.downloads import getcomics, grabs, service
from comicarr.app.search import engine as search
from tests.fakes.nntp import nzb_document
from tests.fakes.pipeline import comic_archive, comic_issue_row, comic_series_row, default_config

ISSUE = comic_issue_row()["IssueID"]
INFO = (
    '<p style="text-align: center;">Absolute Batman #1<br/><strong>Language :</strong> English | '
    "<strong>Year :</strong> 2024 | <strong>Size :</strong> 50 MB</p>"
)
NZB = """<?xml version="1.0"?><rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">
<channel><newznab:response offset="0" total="%d"/>%s</channel></rss>"""
NZB_ITEM = """<item><title>Absolute Batman 001 (2024) (Digital)</title><guid>nzb-1</guid>
<link>%s/nzb/api?t=get&amp;id=nzb-1</link><pubDate>Wed, 09 Oct 2024 10:00:00 +0000</pubDate>
<enclosure url="%s/nzb/api?t=get&amp;id=nzb-1" length="50000000" type="application/x-nzb"/>
<newznab:attr name="size" value="50000000"/></item>"""


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        world, query = self.server.world, parse_qs(url.query)
        world.asked[url.path] += 1
        base = world.url
        if url.path == "/wp-json/wp/v2/posts":
            self.answer(
                json.dumps(
                    [
                        {
                            "id": post,
                            "date": "2024-10-09T10:00:00",
                            "link": "%s/post/%s" % (base, post),
                            "title": {"rendered": "Absolute Batman #1 (2024)"},
                            "excerpt": {"rendered": INFO},
                        }
                        for post in world.posts
                    ]
                ).encode()
            )
        elif url.path.startswith("/post/"):
            link = "%s/dls/%s.cbz" % (base, url.path.split("/")[-1])
            button = '<p style="text-align: center;"><div class="aio-pulse"><a title="Download Now" href="%s">x</a></div></p>'
            self.answer((INFO + button % link).encode())
        elif url.path.startswith("/dls/"):
            alive = url.path.split("/")[-1].split(".")[0] in world.alive
            self.answer(comic_archive() if alive else b"<html>File not found</html>", 200 if alive else 404)
        elif url.path == "/nzb/api" and query.get("t") == ["get"]:
            world.nzbs += 1
            self.answer(
                nzb_document([("a.cbz", "a@indexer.invalid", 4096)]), name="Absolute Batman 001 (2024) (Digital)"
            )
        elif url.path == "/nzb/api":
            self.answer((NZB % (world.indexer, NZB_ITEM % (base, base) if world.indexer else "")).encode())
        else:
            self.answer(b"", 404)

    def answer(self, body, status=200, name=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if name:
            self.send_header("X-DNZB-Name", name)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def world(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    for folder in ("html_cache", "blackhole", "ddl"):
        (tmp_path / folder).mkdir()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    url = "http://127.0.0.1:%d" % server.server_port
    world = server.world = SimpleNamespace(url=url, posts=["11"], alive=set(), indexer=0, asked=Counter(), nzbs=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(getcomics, "GC_URL", url)
    config = default_config(
        CACHE_DIR=str(tmp_path),
        SECURE_DIR=str(tmp_path),
        LOG_DIR=str(tmp_path),
        DDL_LOCATION=str(tmp_path / "ddl"),
        BLACKHOLE_DIR=str(tmp_path / "blackhole"),
        ENABLE_DDL=True,
        ENABLE_GETCOMICS=True,
        DDL_QUERY_DELAY=0,
        PROVIDER_ORDER={"0": "DDL(GetComics)", "1": "Indexer"},
        NEWZNAB=True,
        EXTRA_NEWZNABS=[("Indexer", url + "/nzb", "0", "key", "7030", "1", 1)],
        DDL_PRIORITY_ORDER=["mega", "mediafire", "pixeldrain", "main"],
        IGNORE_SEARCH_WORDS=[],
    )
    monkeypatch.setattr(ctx, "config", config)
    for name, value in dict(
        ddl_queue=queue.Queue(),
        pp_queue=queue.Queue(),
        nzb_queue=queue.Queue(),
        search_queue=queue.Queue(),
        ddl_queued=set(),
        ddl_stuck_notified=set(),
        pack_issueids_dont_queue={},
        use_blackhole=True,
        use_sabnzbd=False,
        use_nzbget=False,
        acquisition_workers_blocked=False,
    ).items():
        monkeypatch.setattr(ctx, name, value, raising=False)
    monkeypatch.setattr(service.pacing, "stopped_within", lambda _seconds: ctx.ddl_queue.put("exit"))
    monkeypatch.setattr(search, "_honour_search_delay", lambda *_args, **_kwargs: None)
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(**comic_series_row(tmp_path / "library")))
        conn.execute(insert(issues).values(**comic_issue_row()))
    yield world
    server.shutdown()
    server.server_close()
    shutdown_engine()


def _day(world):
    """One scheduled search and the direct downloads it queued, then a day goes by. What the site had to send."""
    before = _fetched(world)
    search.searchforissue(ISSUE)
    service._ddl_downloader_loop(runtime.current().ddl_queue, {}, {"value": None})
    with get_engine().begin() as conn:
        for event in conn.execute(select(activity_events.c.event_id, activity_events.c.created_at)).all():
            earlier = datetime.datetime.fromisoformat(event.created_at) - datetime.timedelta(days=1)
            row = update(activity_events).where(activity_events.c.event_id == event.event_id)
            conn.execute(row.values(created_at=earlier.isoformat()))
    return _fetched(world) - before


def _fetched(world):
    return sum(count for path, count in world.asked.items() if path.startswith("/dls/"))


def _status():
    with get_engine().connect() as conn:
        return conn.execute(select(issues.c.Status)).scalar()


def test_a_dead_post_is_tried_less_and_less_often(world):
    assert [_day(world) for _ in range(30)] == [
        *(1, 1, 0, 1, 0, 0, 0, 0, 1),
        *(0, 0, 0, 0, 0, 0, 1),
        *(0, 0, 0, 0, 0, 0, 1),
        *(0, 0, 0, 0, 0, 0, 1),
    ]
    assert _status() == "Wanted"


def test_the_next_provider_gets_its_turn(world):
    world.indexer = 1
    for _ in range(3):
        _day(world)

    assert world.nzbs == 1
    assert _status() == "Snatched"


def test_one_failure_costs_no_time(world):
    assert _day(world) == 1
    world.alive = {"11"}

    assert _day(world) == 1
    assert _status() == "Snatched"


def test_a_post_that_was_repaired_is_found_again(world):
    for _ in range(4):
        _day(world)
    world.alive = {"11"}

    assert [_day(world) for _ in range(5)] == [0, 0, 0, 0, 1]
    assert _status() == "Snatched"


def test_somebody_who_picks_the_post_gets_it(world, monkeypatch):
    for _ in range(2):
        _day(world)
    # What Interactive Search adds to a candidate that somebody picked.
    monkeypatch.setattr(search, "handoff_matches", functools.partial(search.handoff_matches, manual_grab=True))

    assert _day(world) == 1


def test_only_the_post_that_keeps_failing_for_this_issue_rests(world):
    for _ in range(2):
        _day(world)

    assert grabs.direct_download_rests(ISSUE, "11")
    assert not grabs.direct_download_rests(ISSUE, "12")
    assert not grabs.direct_download_rests("523815", "11")
    assert not grabs.direct_download_rests(None, "11")


def test_a_clock_that_was_ahead_does_not_hold_a_post_back(world):
    for _ in range(2):
        _day(world)
    with get_engine().begin() as conn:
        last = conn.execute(select(func.max(activity_events.c.event_id))).scalar()
        ahead = update(activity_events).where(activity_events.c.event_id == last)
        conn.execute(ahead.values(created_at="2099-01-01T00:00:00+00:00"))

    assert not grabs.direct_download_rests(ISSUE, "11")
