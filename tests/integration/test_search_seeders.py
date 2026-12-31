#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A torrent without seeders or a release in another language comes last, and a dead link is followed by the next release.

The search runs from the indexer's answer to the hand-off. Only the indexers and
the download client are played.
"""

from email.utils import formatdate
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest
import requests

from comicarr.app.config.registry import REGISTRY
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues
from comicarr.app.downloads import journal
from comicarr.app.search import engine, rss_feeds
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


def _item(host, title, seeders, kind):
    """One result as Jackett and Prowlarr write it: "seeders" is neither the first nor the last attribute."""
    link = "http://%s/dl/%s" % (host, title.replace(" ", "+"))
    values = [("category", "7030"), ("seeders", seeders), ("peers", 3), ("downloadvolumefactor", 0)]
    attrs = "".join('<%s:attr name="%s" value="%s"/>' % (kind, n, v) for n, v in values if v is not None)
    return (
        "<item><title>%s</title><guid>http://%s/details/%s</guid><link>%s</link><pubDate>%s</pubDate>"
        '<size>41943040</size><enclosure url="%s" length="41943040" type="application/x-bittorrent"/>%s</item>'
        % (escape(title), host, abs(hash(title)), link, formatdate(1733000000), link, attrs)
    )


class Indexers:
    """What each indexer offers, and what its links give."""

    def __init__(self):
        self.offers = {}
        self.links = {}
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
        kind = "newznab" if host.startswith("usenet") else "torznab"
        items = "".join(_item(host, title, seeders, kind) for title, seeders in self.offers.get(host, ()))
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


def _search(world, monkeypatch, *, review=False):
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
        *("Absolute Batman", "1", "2024", "2024", "DC Comics", "2024-11-20", "2024-11-20", "11"),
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
