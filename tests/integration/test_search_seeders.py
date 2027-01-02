#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""What comes last: no seeders, a very old post, another language. And a dead link is followed by the next release.

The search runs from the indexer's answer to the hand-off. Only the indexers and
the download client are played.
"""

import datetime
from email.utils import formatdate
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest
import requests

from comicarr.app.config.registry import DEFAULT_IGNORED_SEARCH_WORDS, REGISTRY
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, failed, issues, pipeline_journal, provider_searches, rssdb
from comicarr.app.downloads import journal, next_release
from comicarr.app.search import backlog, engine, rss_feeds
from comicarr.app.search import service as search_service
from comicarr.app.search.evaluation import EvaluationSession
from tests.integration.test_acquisition_pipeline import _isolated_db  # noqa: F401

ONE = "Absolute Batman 001 (2024) (Digital) (Zone-Empire)"
TWO = "Absolute Batman 001 (2024) (Digital) (Shan-Empire)"
THREE = "Absolute Batman 001 (2024) (Webrip) (The Last Kryptonian-DCP)"
FOUR = "Absolute Batman 001 (2024) (Digital) (Son of Ultron-Empire)"
LOGIN_PAGE = b"<!DOCTYPE html><html>Please log in</html>"
NO_SUCH_ITEM = b'<?xml version="1.0"?><error code="300" description="No such item"/>'
LIMIT_REACHED = b'<?xml version="1.0"?><error code="501" description="Download limit reached"/>'


def _answer(status, body, headers=None):
    response = requests.Response()
    response.status_code = status
    response._content = body
    response._content_consumed = True
    response.headers.update(headers or {})
    return response


def _item(host, title, seeders, kind, posted=1733000000, usenetdate=None, extra=""):
    """One result as Jackett and Prowlarr write it: "seeders" is neither the first nor the last attribute."""
    link = "http://%s/dl/%s" % (host, title.replace(" ", "+"))
    values = [
        ("category", "7030"),
        ("seeders", seeders),
        ("peers", 3),
        ("downloadvolumefactor", 0),
        ("usenetdate", usenetdate),
    ]
    attrs = "".join('<%s:attr name="%s" value="%s"/>' % (kind, n, v) for n, v in values if v is not None)
    return (
        "<item><title>%s</title><guid>http://%s/details/%s</guid><link>%s</link><pubDate>%s</pubDate>"
        '<size>41943040</size><enclosure url="%s" length="41943040" type="application/x-bittorrent"/>%s%s</item>'
        % (escape(title), host, abs(hash(title)), link, formatdate(posted), link, attrs, extra)
    )


class Indexers:
    """What each indexer offers, and what its links give."""

    def __init__(self):
        self.offers = {}
        self.links = {}
        self.asked = []
        self.fetched = []
        self.sent = []
        self.client_refuses = False

    def get(self, url, **_kwargs):
        host, _, path = url.partition("://")[2].partition("/")
        if path.startswith("dl/"):
            title = path[3:].replace("+", " ")
            self.fetched.append(title)
            status, body = self.links.get(title, (200, b"d8:announce3:abce"))
            return _answer(status, body, {} if b"<" in body or status != 200 else {"x-dnzb-name": title + ".nzb"})
        self.asked.append(url)
        kind = "newznab" if host.startswith("usenet") else "torznab"
        items = "".join(_item(host, title, seeders, kind, *when) for title, seeders, *when in self.offers.get(host, ()))
        return _answer(
            200,
            (
                '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" '
                'xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/" '
                'xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><title>x</title>%s</channel></rss>'
                % items
            ).encode(),
        )

    def load_torrent(self, filepath, comicid=None):
        self.sent.append(self.fetched[-1])
        if self.client_refuses:
            return {"status": False, "error": "Torrent already exists"}
        return {"hash": "a" * 40, "name": self.fetched[-1], "status": True}


@pytest.fixture
def indexers(_isolated_db, tmp_path, monkeypatch):  # noqa: F811
    world = Indexers()
    ctx = runtime.current()
    config = SimpleNamespace(**{name: setting.default for name, setting in REGISTRY.items()})
    config.CACHE_DIR = str(tmp_path / "cache")
    (tmp_path / "cache").mkdir()
    config.ENABLE_TORRENTS = config.ENABLE_TORRENT_SEARCH = config.NEWZNAB = True
    config.ENABLE_RSS = config.ENFORCE_PERMS = False
    monkeypatch.setattr(ctx, "config", config, raising=False)
    monkeypatch.setattr(ctx, "user_agent", "test", raising=False)
    monkeypatch.setattr(ctx, "scheduler", None, raising=False)
    for client in ("utorrent", "rtorrent", "transmission", "deluge", "watchdir", "blackhole", "nzbget"):
        monkeypatch.setattr(ctx, "use_" + client, False, raising=False)
    monkeypatch.setattr(ctx, "use_qbittorrent", True, raising=False)
    monkeypatch.setattr(ctx, "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(engine, "_honour_search_delay", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(engine, "_indexer_cooldowns", {})
    monkeypatch.setattr(engine.download_limits, "_rests", {})
    monkeypatch.setattr(engine.download_limits, "_told", {})
    monkeypatch.setattr(engine.download_limits, "UNNAMED_WAIT_SECONDS", 0)
    monkeypatch.setattr(engine, "notify_snatch", lambda *_args: None)
    monkeypatch.setattr(engine.search_failures, "unreachable", lambda _host: None)
    monkeypatch.setattr(search_service, "block_provider_check", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(engine, "get_http_session", lambda **_kwargs: world)
    monkeypatch.setattr(rss_feeds.cfscrape, "create_scraper", lambda: world)
    client = SimpleNamespace(connect=lambda *_args: True, load_torrent=world.load_torrent)
    monkeypatch.setattr(rss_feeds.qbittorrent, "TorrentClient", lambda: client)
    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID="1", ComicName="Absolute Batman", ComicYear="2024", Status="Active", ComicVersion="v1", Total=1
            )
        )
        conn.execute(
            issues.insert().values(
                IssueID="11",
                ComicID="1",
                ComicName="Absolute Batman",
                Issue_Number="1",
                Int_IssueNumber=1000,
                Status="Wanted",
                IssueDate="2024-11-20",
                ReleaseDate="2024-11-20",
            )
        )
    return world


def _search(world, monkeypatch, *, review=False, date="2024-11-20"):
    hosts = list(world.offers)
    entries = [(host, "http://%s/api" % host, "0", "key", "7030", "1", n) for n, host in enumerate(hosts, 300)]
    kinds = ["newznab" if host.startswith("usenet") else "torznab" for host in hosts]
    listed = [(kind, {"provider": "%s: %s" % (kind, e[0]), "info": e}) for kind, e in zip(kinds, entries)]
    providers = {
        "prov_order": [entry["provider"] for _kind, entry in listed],
        "newznab_info": [entry for kind, entry in listed if kind == "newznab"],
        "torznab_info": [entry for kind, entry in listed if kind == "torznab"],
        "totalproviders": len(hosts),
    }
    monkeypatch.setattr(engine, "provider_order", lambda **_kwargs: providers)
    evaluator = EvaluationSession(review=review)
    found, provider = engine.search_init(
        *("Absolute Batman", "1", date[:4], date[:4], "DC Comics", date, date, "11"),
        ComicID="1",
        ComicVersion="v1",
        smode="want",
        allow_packs=False,
        oneoff=False,
        manual=review,
        booktype="Print",
        _ai_expanded=True,
        evaluator=evaluator,
    )
    return evaluator if review else (found["status"], provider)


def test_a_shared_release_goes_before_one_that_nobody_shares(indexers, monkeypatch):
    indexers.offers["one.test"] = [(ONE, 0), (TWO, 50)]

    assert _search(indexers, monkeypatch) == (True, "one.test")
    assert indexers.sent == [TWO]


@pytest.mark.parametrize("other", ["two.test", "usenet.test"])
def test_another_indexer_is_asked_before_a_release_without_seeders(indexers, monkeypatch, other):
    indexers.offers = {"one.test": [(ONE, 0)], other: [(TWO, 50)]}
    sent = []
    monkeypatch.setattr(engine.sabnzbd, "SABnzbd", lambda *_args: _Sab(sent))

    assert _search(indexers, monkeypatch) == (True, other)
    assert (indexers.fetched, len(sent)) == ([TWO], other == "usenet.test")


class _Sab:
    def __init__(self, sent):
        self.sent = sent

    def sender(self, _nzbpath):
        self.sent.append(1)
        return {"status": True, "nzo_id": "SABnzbd_nzo_1"}


def test_a_release_without_seeders_is_still_taken_when_there_is_nothing_else(indexers, monkeypatch):
    """The indexer's number may be hours old."""
    indexers.offers = {"one.test": [(ONE, 0)], "two.test": []}

    assert _search(indexers, monkeypatch) == (True, "one.test")
    assert indexers.sent == [ONE]
    assert journal.read_one(journal.release_key("11", "one.test"))["stage"] == journal.SNATCHED
    assert db.select_one(issues.select())["Status"] == "Snatched"


@pytest.mark.parametrize("seeders", [None, "", "unknown", 1])
def test_a_release_with_no_usable_number_keeps_its_place(indexers, monkeypatch, seeders):
    indexers.offers["one.test"] = [(ONE, 0), (TWO, seeders), (THREE, 50)]

    _search(indexers, monkeypatch)
    assert indexers.sent == [TWO]


def _take_usenet_too(monkeypatch):
    monkeypatch.setattr(engine.sabnzbd, "SABnzbd", lambda *_args: _Sab([]))


@pytest.mark.parametrize("tag", ["(French)", "[ES]", "(Spanish) (Digital)", "[ITA]", "(Digital-FR)", "(PT-BR)"])
@pytest.mark.parametrize("host", ["one.test", "usenet.test"])
def test_a_release_in_another_language_comes_last(indexers, monkeypatch, tag, host):
    _take_usenet_too(monkeypatch)
    indexers.offers[host] = [("Absolute Batman 001 (2024) " + tag, 50), (THREE, 5)]

    assert _search(indexers, monkeypatch) == (True, host)
    assert indexers.fetched == [THREE]


FRENCH = "Absolute Batman 001 (2024) (French) (Digital)"


def test_another_indexer_is_asked_before_a_release_in_another_language(indexers, monkeypatch):
    _take_usenet_too(monkeypatch)
    indexers.offers = {"usenet.test": [(FRENCH, None)], "two.test": [(TWO, 50)]}

    assert _search(indexers, monkeypatch) == (True, "two.test")
    assert indexers.fetched == [TWO]


def test_the_order_of_what_comes_last(indexers, monkeypatch):
    nobody_shares_it = FRENCH.replace("French", "Spanish")
    indexers.offers["one.test"] = [(nobody_shares_it, 0), (ONE, 0), (FRENCH, 5)]
    indexers.links = {FRENCH: (404, b""), ONE: (404, b"")}

    assert _search(indexers, monkeypatch) == (True, "one.test")
    assert indexers.fetched == [FRENCH, ONE, nobody_shares_it]


def test_the_languages_of_the_setting_keep_their_place(indexers, monkeypatch):
    runtime.current().config.MANGADEX_LANGUAGES = "en, fr"
    indexers.offers["one.test"] = [(FRENCH.replace("French", "German"), 5), (FRENCH, 5), (TWO, 5)]

    _search(indexers, monkeypatch)
    assert indexers.sent == [FRENCH]


def test_a_stored_feed_entry_in_another_language_waits_for_the_indexers(indexers, monkeypatch):
    runtime.current().config.ENABLE_RSS = True
    entry = {
        **{
            "title": FRENCH,
            "link": "http://one.test/dl/" + FRENCH.replace(" ", "+"),
            "pubdate": formatdate(1733000000),
        },
        **{"site": "one.test", "length": "41943040", "pack": False, "issues": None, "id": "9"},
    }
    monkeypatch.setattr(engine.rsscheck, "nzbdbsearch", lambda *_args, **_kwargs: {"entries": [entry]})
    indexers.offers["one.test"] = [(TWO, 5)]

    _search(indexers, monkeypatch)
    assert indexers.sent == [TWO]


def test_review_lists_the_seeders_and_every_release(indexers, monkeypatch):
    indexers.offers["one.test"] = [(ONE, 0), (TWO, 50), (THREE, None)]

    found = [e.as_dict() for e in _search(indexers, monkeypatch, review=True).evaluations]

    assert {(e["candidate"]["title"], e["candidate"]["metrics"].get("seeders")) for e in found} == {
        (ONE, 0),
        (TWO, 50),
        (THREE, None),
    }
    assert all(e["verdict"]["accepted"] for e in found)
    assert indexers.fetched == []


@pytest.mark.parametrize("dead", [(404, b"Not found"), (500, b"error"), (200, LOGIN_PAGE), (200, b"")])
def test_a_dead_torrent_link_is_followed_by_the_next_release(indexers, monkeypatch, dead):
    indexers.offers["one.test"] = [(ONE, 5), (TWO, 5)]
    indexers.links[ONE] = dead

    assert _search(indexers, monkeypatch) == (True, "one.test")
    # The error page itself never gets to the client.
    assert indexers.sent == [TWO]
    row = journal.read_one(journal.release_key("11", "one.test"))
    assert (row["stage"], row["fail_reason"]) == (journal.SNATCHED, None)


def test_dead_links_of_releases_without_seeders_count_the_same(indexers, monkeypatch):
    indexers.offers["one.test"] = [(ONE, 0), (TWO, 0)]
    indexers.links[ONE] = (404, b"")

    assert _search(indexers, monkeypatch) == (True, "one.test")
    assert indexers.sent == [TWO]


def test_an_indexer_of_which_every_link_is_dead_is_left_alone(indexers, monkeypatch):
    indexers.offers = {"one.test": [(ONE, 5), (TWO, 5), (THREE, 5), (FOUR, 5)], "two.test": [(FOUR, 5)]}
    indexers.links = {title: (200, LOGIN_PAGE) for title in (ONE, TWO, THREE)}

    _search(indexers, monkeypatch)
    assert indexers.fetched[:3] == [ONE, TWO, THREE]
    # The same three for each spelling of the number, then the next indexer.
    assert set(indexers.fetched[:-1]) == {ONE, TWO, THREE}
    assert indexers.sent == [FOUR]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_an_indexer_that_refuses_is_not_asked_for_the_next_release(indexers, monkeypatch, status):
    indexers.offers["one.test"] = [(ONE, 5), (TWO, 5)]
    indexers.links[ONE] = (status, b"")

    assert _search(indexers, monkeypatch)[0] is False
    assert set(indexers.fetched) == {ONE}
    detail = journal.load_payload(journal.read_one(journal.release_key("11", "one.test"))["payload_json"])
    assert detail["fail_detail"] == "The indexer's link gave no torrent (HTTP %s)." % status


def test_a_client_that_refuses_is_not_a_dead_link(indexers, monkeypatch):
    indexers.offers["one.test"] = [(ONE, 5), (TWO, 5), (THREE, 5)]
    indexers.links[ONE] = (404, b"")
    indexers.client_refuses = True

    assert _search(indexers, monkeypatch)[0] is False
    assert set(indexers.sent) == {TWO}


@pytest.mark.parametrize("dead", [(404, b"Not found"), (410, b""), (200, NO_SUCH_ITEM)])
def test_a_dead_nzb_link_is_followed_by_the_next_release(indexers, monkeypatch, dead):
    indexers.offers["usenet.test"] = [(ONE, None), (TWO, None)]
    indexers.links[ONE] = dead
    sent = []
    monkeypatch.setattr(engine.sabnzbd, "SABnzbd", lambda *_args: _Sab(sent))

    assert _search(indexers, monkeypatch) == (True, "usenet.test")
    assert (indexers.fetched, len(sent)) == ([ONE, TWO], 1)


@pytest.mark.parametrize("refusal", [(200, LIMIT_REACHED), (429, b""), (503, b""), (200, LOGIN_PAGE)])
def test_a_usenet_indexer_that_refuses_is_not_asked_for_the_next_release(indexers, monkeypatch, refusal):
    indexers.offers["usenet.test"] = [(ONE, None), (TWO, None), (THREE, None)]
    indexers.links = {ONE: (404, b""), TWO: refusal}

    assert _search(indexers, monkeypatch)[0] is False
    assert set(indexers.fetched) == {ONE, TWO}


def test_the_attributes_of_a_newznab_item_are_read():
    """feedparser 6 renamed what the reader called, and hid the error."""
    item = _item("usenet.test", ONE, None, "newznab").replace("peers", "size")
    feed = '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/"><channel>%s</channel></rss>'

    entry = rss_feeds.feedparser.parse(feed % item).entries[0]

    assert entry["newznab"]["size"] == "3"
    assert entry["newznab"]["categories"] == ["7030"]


OLD_ONE = ONE.replace("2024", "2012")
OLD_TWO = TWO.replace("2024", "2012")
IN_2012, IN_2024 = 1333000000, 1733000000
RELEASED = "2012-03-14"


@pytest.fixture
def usenet(indexers, monkeypatch):
    indexers.nzbs = []
    monkeypatch.setattr(engine.sabnzbd, "SABnzbd", lambda *_args: _Sab(indexers.nzbs))
    return indexers


def test_a_post_of_2012_is_found_with_the_settings_as_shipped(usenet, monkeypatch):
    usenet.offers["usenet.test"] = [(OLD_ONE, None, IN_2012)]

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, "usenet.test")
    assert (usenet.fetched, len(usenet.nzbs)) == ([OLD_ONE], 1)
    # Whether maxage=0 means no limit is not defined, so it is left out.
    assert not [url for url in usenet.asked if "maxage" in url]


@pytest.mark.parametrize("other, seeders", [("one.test", 50), ("usenet2.test", None)])
def test_an_old_post_comes_after_what_any_other_indexer_has(usenet, monkeypatch, other, seeders):
    """The server may not have it any more, and the torrent of it arrived before old posts were asked for."""
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2012)], other: [(OLD_TWO, seeders, IN_2024)]}

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, other)
    assert usenet.fetched == [OLD_TWO]


def test_who_sets_the_days_of_their_server_gets_old_posts_in_their_place(usenet, monkeypatch):
    runtime.current().config.USENET_RETENTION = 9000
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2012)], "one.test": [(OLD_TWO, 50, IN_2024)]}

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is True
    assert usenet.fetched == [OLD_ONE]
    assert "&maxage=9000" in usenet.asked[0]


def test_old_posts_wait_while_every_usenet_download_fails(usenet, monkeypatch):
    """A server that does not reach back this far would fail hundreds of them, each for one NZB of the daily limit."""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_engine().begin() as conn:
        for n in range(5):
            row = {"ID": str(n), "Provider": "usenet.test", "NZBName": "Other %s" % n, "IssueID": "other-%s" % n}
            conn.execute(failed.insert().values(Status=next_release.DEAD, DateFailed=now, **row))
    usenet.offers["usenet.test"] = [(OLD_ONE, None, IN_2012)]

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is False
    assert usenet.fetched == []
    assert db.select_one(issues.select())["Status"] == "Wanted"

    # A post of an issue that no server has lost yet does not wait.
    usenet.offers["usenet.test"] = [(TWO, None, IN_2024)]
    assert _search(usenet, monkeypatch)[0] is True
    assert usenet.fetched == [TWO]


@pytest.mark.parametrize("setting", [("FAILED_DOWNLOAD_HANDLING", True), ("RETRY_FAILED_DOWNLOADS", False)])
def test_old_posts_wait_whatever_happens_to_failed_downloads(usenet, monkeypatch, setting):
    setattr(runtime.current().config, *setting)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_engine().begin() as conn:
        for n in range(5):
            row = {"release_key": "other-%s|n" % n, "stage": journal.FAILED, "downloader_type": "sabnzbd"}
            rank = journal.STAGE_RANK[journal.FAILED]
            conn.execute(pipeline_journal.insert().values(stage_rank=rank, updated_date=now, **row))
    usenet.offers["usenet.test"] = [(OLD_ONE, None, IN_2012)]

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is False
    assert usenet.fetched == []


def test_the_day_an_indexer_listed_a_post_does_not_make_it_new(usenet, monkeypatch):
    """Many indexers give that day as the date. The issue is of 2012, so the post may be too."""
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2024)], "one.test": [(OLD_TWO, 50, IN_2024)]}

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, "one.test")
    assert usenet.fetched == [OLD_TWO]


ON_USENET_IN_2024, ON_USENET_IN_2012 = "Sun, 01 Dec 2024 10:00:00 +0000", "Thu, 29 Mar 2012 10:00:00 +0000"


def test_an_old_comic_that_was_posted_lately_is_taken_at_once(usenet, monkeypatch):
    usenet.offers = {
        "usenet.test": [(OLD_ONE, None, IN_2024, ON_USENET_IN_2024)],
        "one.test": [(OLD_TWO, 50, IN_2024)],
    }

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is True
    assert (usenet.fetched, len(usenet.asked)) == ([OLD_ONE], 1)
    # Many indexers name the day of the post only when they are asked for it.
    assert usenet.asked[0].endswith("&extended=1")


FROM_PROWLARR = '<prowlarrindexer id="1" type="private">NZBs</prowlarrindexer>'
FROM_JACKETT = '<jackettindexer id="nzbs">NZBs</jackettindexer>'
FROM_NZBHYDRA2 = '<newznab:attr name="hydraIndexerName" value="Prowlarr"/>'


def test_an_indexer_that_prowlarr_added_gives_the_day_of_the_post_as_its_date(usenet, monkeypatch):
    usenet.offers = {
        "usenet.test": [(OLD_ONE, None, IN_2024, None, FROM_PROWLARR)],
        "one.test": [(OLD_TWO, 50, IN_2024)],
    }

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is True
    assert (usenet.fetched, len(usenet.asked)) == ([OLD_ONE], 1)


@pytest.mark.parametrize(
    "date, source, day",
    [
        (IN_2012, FROM_PROWLARR, None),
        (IN_2024, FROM_PROWLARR, ON_USENET_IN_2012),
        (IN_2024, FROM_JACKETT, None),
        (IN_2024, FROM_NZBHYDRA2, None),
    ],
)
def test_the_date_of_a_post_settles_nothing_otherwise(usenet, monkeypatch, date, source, day):
    """It is long ago, a day is named after all, or it is not Prowlarr that answers."""
    usenet.offers = {
        "usenet.test": [(OLD_ONE, None, date, day, source)],
        "one.test": [(OLD_TWO, 50, IN_2024)],
    }

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, "one.test")
    assert usenet.fetched == [OLD_TWO]


@pytest.mark.parametrize("day", [ON_USENET_IN_2012, "", "not a day"])
def test_a_day_that_is_long_ago_or_no_day_leaves_the_order_as_it_was(usenet, monkeypatch, day):
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2024, day)], "one.test": [(OLD_TWO, 50, IN_2024)]}

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, "one.test")
    assert usenet.fetched == [OLD_TWO]


def test_only_usenet_and_a_day_long_ago_still_takes_one_request(usenet, monkeypatch):
    usenet.offers = {
        "usenet.test": [(OLD_ONE, None, IN_2024, ON_USENET_IN_2012)],
        "usenet2.test": [(OLD_TWO, None, IN_2024, ON_USENET_IN_2024)],
    }

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is True
    assert (usenet.fetched, len(usenet.asked)) == ([OLD_ONE], 1)


def test_a_new_issue_is_asked_for_as_before(usenet, monkeypatch):
    usenet.offers["usenet.test"] = [(ONE, None, IN_2024)]

    assert _search(usenet, monkeypatch)[0] is True
    assert "extended" not in usenet.asked[0]


def test_of_two_posts_that_may_be_old_the_newer_one_goes_first(usenet, monkeypatch):
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2012)], "usenet2.test": [(OLD_TWO, None, IN_2024)]}

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, "usenet2.test")
    assert usenet.fetched == [OLD_TWO]


def test_the_first_old_post_ends_the_search_when_only_usenet_is_left(usenet, monkeypatch):
    """Every post of the issue may be old, so no other answer can come before the first one."""
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2024)], "usenet2.test": [(OLD_TWO, None, IN_2024)]}

    assert _search(usenet, monkeypatch, date=RELEASED)[0] is True
    assert (usenet.fetched, len(usenet.asked)) == ([OLD_ONE], 1)


def test_an_old_post_whose_link_is_dead_is_followed_by_the_next_indexer(usenet, monkeypatch):
    usenet.offers = {"usenet.test": [(OLD_ONE, None, IN_2024)], "usenet2.test": [(OLD_TWO, None, IN_2024)]}
    usenet.links[OLD_ONE] = (200, NO_SUCH_ITEM)

    assert _search(usenet, monkeypatch, date=RELEASED) == (True, "usenet2.test")
    assert usenet.fetched[-1] == OLD_TWO


def test_review_shows_an_old_post(usenet, monkeypatch):
    usenet.offers["usenet.test"] = [(OLD_ONE, None, IN_2012)]

    (found,) = _search(usenet, monkeypatch, review=True, date=RELEASED).evaluations
    assert found.verdict["accepted"] and "2012" in found.candidate["published_at"]
    assert not [url for url in usenet.asked if "maxage" in url]


EBOOK = "DC-Absolute.Batman.2024.No.01.2024.HYBRID.COMIC.eBook-GRP"


@pytest.fixture
def usual_words(indexers):
    runtime.current().config.IGNORE_SEARCH_WORDS = list(DEFAULT_IGNORED_SEARCH_WORDS)
    return indexers


def test_the_ebook_of_a_comic_is_taken_when_there_is_nothing_else(usual_words, monkeypatch):
    usual_words.offers = {"one.test": [(EBOOK, 5)], "two.test": []}

    assert _search(usual_words, monkeypatch) == (True, "one.test")
    assert usual_words.sent == [EBOOK]


@pytest.mark.parametrize("second", ["one.test", "usenet.test"])
def test_the_ebook_of_a_comic_comes_after_every_other_copy(usual_words, monkeypatch, second):
    monkeypatch.setattr(engine.sabnzbd, "SABnzbd", lambda *_args: _Sab([]))
    usual_words.offers = {"one.test": [(EBOOK, 5)]}
    usual_words.offers.setdefault(second, []).append((TWO, 5))

    assert _search(usual_words, monkeypatch) == (True, second)
    assert usual_words.fetched == [TWO]


DOTS = "Absolute.Batman.001.2024.Digital.Zone-Empire"
# The feed is read in the order of the titles.
GERMAN_FIRST = "Absolute Batman 001 (2024) (Digital) (German)"
GERMAN_LAST = "Absolute Batman 001 (2024) (German) (Digital)"


@pytest.fixture
def feeds(usenet, monkeypatch):
    """One RSS run over what "usenet.test" and "usenet2.test" have listed."""
    hosts = ["usenet.test", "usenet2.test"]
    getcomics = "DDL(GetComics)"
    entries = [(host, "http://%s/api" % host, "0", "key", "7030", "1", n) for n, host in enumerate(hosts, 300)]
    listed = [{"provider": "newznab: " + entry[0], "info": entry} for entry in entries]
    order = {"prov_order": [e["provider"] for e in listed] + [getcomics], "newznab_info": listed, "torznab_info": []}
    monkeypatch.setattr(engine, "provider_order", lambda **_kwargs: dict(order, totalproviders=2))
    monkeypatch.setattr(engine, "search_providers_available", lambda _config: True)
    monkeypatch.setattr(rss_feeds, "_dead_links", {})
    runtime.current().config.EXTRA_NEWZNABS = entries
    with db.get_engine().begin() as conn:
        for host in [*hosts, getcomics]:
            kind = "newznab" if host in hosts else "DDL"
            row = {"provider": host, "type": kind, "lastrun": 0, "active": "1", "hits": 0}
            conn.execute(provider_searches.insert().values(**row))

    def run(*titles, sites=hosts):
        with db.get_engine().begin() as conn:
            for host, title in zip(sites, titles):
                link = "http://%s/dl/%s" % (host, title.replace(" ", "+"))
                row = {"Title": title, "Link": link, "Pubdate": formatdate(1733000000), "Site": host}
                row |= {"Size": "41943040", "Issue_Number": "1", "ComicName": "Absolute Batman"}
                conn.execute(rssdb.insert().values(**row))
        engine.searchforissue(rsschecker="yes")
        return usenet.fetched

    return run


def test_an_issue_in_the_feeds_of_two_indexers_is_downloaded_once(usenet, feeds):
    assert feeds(ONE, DOTS) == [ONE]
    assert len(usenet.nzbs) == 1
    assert db.select_one(issues.select())["Status"] == "Snatched"


@pytest.mark.parametrize("answer", [(404, b""), (200, NO_SUCH_ITEM), (200, LOGIN_PAGE), (429, b"")])
def test_a_grab_from_the_feeds_that_fails_is_followed_by_the_next(usenet, feeds, answer):
    usenet.links[ONE] = answer

    assert feeds(ONE, DOTS)[-1] == DOTS
    assert (usenet.fetched[0], len(usenet.nzbs)) == (ONE, 1)


def test_the_next_run_takes_another_release_when_the_download_failed(usenet, feeds):
    assert feeds(TWO, ONE) == [TWO]
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(Status="Wanted"))
        row = {"ID": "1", "NZBName": TWO, "Provider": "usenet.test", "IssueID": "11"}
        conn.execute(failed.insert().values(Status=next_release.DEAD, DateFailed="2026-12-31 10:00:00", **row))
    backlog.mark_rssdb_refreshed("the next feed")

    assert feeds() == [TWO, ONE]
    assert len(usenet.nzbs) == 2


def test_one_in_english_is_still_taken_after_one_in_another_language(feeds):
    assert feeds(GERMAN_FIRST, ONE) == [GERMAN_FIRST, ONE]


def test_one_in_another_language_is_not_taken_after_one_in_english(feeds):
    assert feeds(ONE, GERMAN_LAST) == [ONE]


def test_a_pack_is_still_taken_after_the_issue(feeds, monkeypatch):
    evaluate = EvaluationSession.evaluate

    def second_is_a_pack(self, entries, *args, **kwargs):
        batch = evaluate(self, entries, *args, **kwargs)
        if entries[0]["title"] == DOTS:
            batch.selected[0].verdict["match_kind"] = "pack"
        return batch

    monkeypatch.setattr(EvaluationSession, "evaluate", second_is_a_pack)
    assert feeds(ONE, DOTS) == [ONE, DOTS]


@pytest.mark.parametrize(
    "sites, taken",
    [(["DDL(GetComics)", "usenet.test"], [ONE, DOTS]), (["usenet.test", "DDL(GetComics)"], [ONE])],
)
def test_a_direct_download_does_not_replace_a_usenet_release(feeds, monkeypatch, sites, taken):
    """When it fails, no other release is searched for at once."""
    sent = []

    def verification(matches, is_info):
        sent.append(matches[0].candidate["title"])
        is_info["foundc"]["status"] = True

    monkeypatch.setattr(engine, "verification", verification)
    feeds(ONE, DOTS, sites=sites)
    assert sent == taken
