#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A magnet link reached through more than one redirect is handed to the client.

Indexer managers answer a torrent download with a redirect to the indexer's own link
(often an indexer proxy), which then redirects to a ``magnet:`` URI. ``torsend2client``
only checked the first redirect for a magnet; it fetched the second hop with redirects
on, so ``requests`` tried to open the magnet itself and raised ``InvalidSchema`` ("No
connection adapters were found"). The grab was then marked Failed.
"""

import base64
import re
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
import responses

from comicarr.app.core import runtime
from comicarr.app.search import rss_feeds as rsscheck

MANAGER_URL = "https://manager.example/getnzb/api/123?apikey=x"
INDEXER_URL = "https://indexer.example/1/download?link=abc"
MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Some+Series+001"


@pytest.fixture
def torrent_client_configured(tmp_path, monkeypatch):
    """Minimal globals for torsend2client's generic (non-32P/DEM/WWT) path."""
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_utorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_rtorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_transmission", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_deluge", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_watchdir", False, raising=False)
    config = MagicMock()
    config.CACHE_DIR = str(tmp_path)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    return tmp_path


def _response(url, status, location=None, body=b""):
    r = MagicMock()
    r.url = url
    r.status_code = status
    r.headers = {"Location": location} if location else {}
    r.iter_content.return_value = [body] if body else []
    return r


def _scraper(routes):
    """A scraper whose get() behaves like requests for the given redirect map.

    ``routes`` maps a URL to ``(status, location_or_None, body)``. With
    ``allow_redirects`` on (the requests default), redirects are followed, and
    reaching a ``magnet:`` URI raises ``InvalidSchema`` exactly as requests does.
    """

    def get(url, *args, **kwargs):
        follow = kwargs.get("allow_redirects", True)
        for _ in range(10):
            if url.startswith("magnet:"):
                raise requests.exceptions.InvalidSchema("No connection adapters were found for %r" % url)
            status, location, body = routes[url]
            if not (follow and location):
                return _response(url, status, location, body)
            url = location
        raise requests.exceptions.TooManyRedirects()

    scraper = MagicMock()
    scraper.get.side_effect = get
    return scraper


def _send(scraper, qc):
    with (
        patch.object(rsscheck.cfscrape, "create_scraper", return_value=scraper),
        patch.object(rsscheck.qbittorrent, "TorrentClient", return_value=qc),
    ):
        return rsscheck.torsend2client("Some Series", "1", "2020", MANAGER_URL, "Example Torznab")


def _qbittorrent():
    qc = MagicMock()
    qc.connect.return_value = True
    qc.load_torrent.return_value = {"status": True}
    return qc


def test_magnet_behind_two_redirects_is_sent_to_client(torrent_client_configured):
    scraper = _scraper({MANAGER_URL: (302, INDEXER_URL, b""), INDEXER_URL: (302, MAGNET, b"")})
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET
    assert result["link"] == MAGNET


def test_magnet_behind_one_redirect_still_works(torrent_client_configured):
    scraper = _scraper({MANAGER_URL: (302, MAGNET, b"")})
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET


def test_torrent_file_behind_two_redirects_is_saved_and_sent(torrent_client_configured):
    cache_dir = torrent_client_configured
    scraper = _scraper({MANAGER_URL: (302, INDEXER_URL, b""), INDEXER_URL: (200, None, b"d8:announce...e")})
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert result != "fail"
    sent = qc.load_torrent.call_args.args[0]
    assert sent.startswith(str(cache_dir))
    assert Path(sent).read_bytes() == b"d8:announce...e"


def test_endless_redirects_fail_without_sending(torrent_client_configured):
    cache_dir = torrent_client_configured
    loop = ["https://indexer.example/hop/%d" % n for n in range(3)]
    routes = {MANAGER_URL: (302, loop[0], b"")}
    routes.update({u: (302, loop[(n + 1) % 3], b"") for n, u in enumerate(loop)})
    qc = _qbittorrent()

    result = _send(_scraper(routes), qc)

    assert result == "fail"
    qc.load_torrent.assert_not_called()
    assert list(cache_dir.iterdir()) == []


# The fake scraper above can't resolve relative redirects the way requests does, so these use the real
# scraper session with `responses` standing in for the network.


def _send_with_real_scraper(qc, url=MANAGER_URL):
    with patch.object(rsscheck.qbittorrent, "TorrentClient", return_value=qc):
        return rsscheck.torsend2client("Some Series", "1", "2020", url, "Example Torznab")


@responses.activate
def test_relative_redirect_after_the_first_is_resolved(torrent_client_configured):
    cache_dir = torrent_client_configured
    responses.add(responses.GET, MANAGER_URL, status=302, headers={"Location": INDEXER_URL})
    responses.add(responses.GET, INDEXER_URL, status=302, headers={"Location": "/files/item.torrent"})
    responses.add(responses.GET, "https://indexer.example/files/item.torrent", status=200, body=b"d8:announce...e")
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    sent = qc.load_torrent.call_args.args[0]
    assert sent.startswith(str(cache_dir))
    assert Path(sent).read_bytes() == b"d8:announce...e"


@responses.activate
def test_relative_first_redirect_is_resolved(torrent_client_configured):
    responses.add(responses.GET, MANAGER_URL, status=302, headers={"Location": "/dl/1.torrent"})
    responses.add(responses.GET, "https://manager.example/dl/1.torrent", status=200, body=b"d8:announce...e")
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == b"d8:announce...e"


@responses.activate
def test_magnet_behind_two_redirects_with_the_real_scraper(torrent_client_configured):
    responses.add(responses.GET, MANAGER_URL, status=302, headers={"Location": INDEXER_URL})
    responses.add(responses.GET, INDEXER_URL, status=302, headers={"Location": MAGNET})
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET


@responses.activate
def test_non_ascii_location_is_decoded_like_requests_does(torrent_client_configured):
    # http.client hands header bytes over as latin-1; a server's UTF-8 Location arrives garbled.
    garbled = "/files/Caf\u00e9 001.torrent".encode("utf8").decode("latin1")
    responses.add(responses.GET, MANAGER_URL, status=302, headers={"Location": INDEXER_URL})
    responses.add(responses.GET, INDEXER_URL, status=302, headers={"Location": garbled})
    responses.add(
        responses.GET, "https://indexer.example/files/Caf%C3%A9%20001.torrent", status=200, body=b"d8:announce...e"
    )
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == b"d8:announce...e"


@responses.activate
def test_non_ascii_first_location_is_decoded_like_requests_does(torrent_client_configured):
    garbled = "/files/Café 001.torrent".encode("utf8").decode("latin1")
    responses.add(responses.GET, MANAGER_URL, status=302, headers={"Location": garbled})
    responses.add(
        responses.GET, "https://manager.example/files/Caf%C3%A9%20001.torrent", status=200, body=b"d8:announce...e"
    )
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == b"d8:announce...e"


@responses.activate
def test_scheme_relative_redirect_is_resolved(torrent_client_configured):
    responses.add(responses.GET, MANAGER_URL, status=302, headers={"Location": INDEXER_URL})
    responses.add(responses.GET, INDEXER_URL, status=302, headers={"Location": "//cdn.example/item.torrent"})
    responses.add(responses.GET, "https://cdn.example/item.torrent", status=200, body=b"d8:announce...e")
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == b"d8:announce...e"


@responses.activate
@pytest.mark.parametrize("further, succeeds", [(30, True), (31, False)])
def test_redirect_limit_is_the_one_requests_applied(torrent_client_configured, further, succeeds):
    # Before the hand-followed loop, requests followed every redirect after the first, up to 30 of them.
    for url, (status, location, body) in _chain(further, (200, None, b"d8:announce...e")).items():
        if location:
            responses.add(responses.GET, url, status=status, headers={"Location": location})
        else:
            responses.add(responses.GET, url, status=status, body=body)
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert (result != "fail") is succeeds
    assert qc.load_torrent.called is succeeds


def _basic(user, password):
    return "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()


ITEM_ROUTE = re.compile(r"https?://(user:secret@)?(indexer|cdn)\.example(:8443)?/(files/)?item\.torrent")


def _recording(sent, status, headers=None, body=b""):
    def callback(request):
        sent.append(request.headers.get("Authorization"))
        return (status, headers or {}, body)

    return callback


@responses.activate
@pytest.mark.parametrize(
    "target, kept",
    [
        ("/files/item.torrent", True),
        ("https://indexer.example/files/item.torrent", True),
        ("https://cdn.example/item.torrent", False),
        ("http://indexer.example/files/item.torrent", False),
        ("https://indexer.example:8443/files/item.torrent", False),
    ],
)
def test_credentials_in_a_redirect_follow_the_rules_requests_applied(torrent_client_configured, target, kept):
    # Before the hand-followed loop, requests kept a redirect's credentials for later hops on the same host,
    # scheme and port, and dropped them when a hop left them (Session.should_strip_auth).
    sent = []
    responses.add(
        responses.GET, MANAGER_URL, status=302, headers={"Location": "https://user:secret@indexer.example/start"}
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?indexer\.example/start"),
        callback=_recording(sent, 302, {"Location": target}),
    )
    responses.add_callback(responses.GET, ITEM_ROUTE, callback=_recording(sent, 200, body=b"d8:announce...e"))
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert sent == [_basic("user", "secret"), _basic("user", "secret") if kept else None]


@responses.activate
def test_dropped_credentials_do_not_come_back_on_the_original_host(torrent_client_configured):
    sent = []
    responses.add(
        responses.GET, MANAGER_URL, status=302, headers={"Location": "https://user:secret@indexer.example/start"}
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?indexer\.example/start"),
        callback=_recording(sent, 302, {"Location": "https://cdn.example/hop"}),
    )
    responses.add_callback(
        responses.GET,
        "https://cdn.example/hop",
        callback=_recording(sent, 302, {"Location": "https://indexer.example/files/item.torrent"}),
    )
    responses.add_callback(responses.GET, ITEM_ROUTE, callback=_recording(sent, 200, body=b"d8:announce...e"))
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert sent == [_basic("user", "secret"), None, None]


@responses.activate
@pytest.mark.parametrize(
    "target, kept",
    [("https://manager.example/files/item.torrent", True), ("https://cdn.example/item.torrent", False)],
)
def test_credentials_in_the_link_carry_on_to_same_host_hops(torrent_client_configured, target, kept):
    sent = []
    link = "https://user:secret@manager.example/dl"
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?manager\.example/dl"),
        callback=_recording(sent, 302, {"Location": target}),
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?(manager|cdn)\.example/(files/)?item\.torrent"),
        callback=_recording(sent, 200, body=b"d8:announce...e"),
    )
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc, link)

    assert result != "fail"
    assert sent == [_basic("user", "secret"), _basic("user", "secret") if kept else None]


@responses.activate
def test_credentials_in_a_redirect_replace_the_carried_ones(torrent_client_configured):
    sent = []
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?manager\.example/dl"),
        callback=_recording(sent, 302, {"Location": "https://u2:p2@manager.example/mid"}),
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(u2:p2@)?manager\.example/mid"),
        callback=_recording(sent, 302, {"Location": "/files/item.torrent"}),
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(u2:p2@)?manager\.example/files/item\.torrent"),
        callback=_recording(sent, 200, body=b"d8:announce...e"),
    )
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc, "https://user:secret@manager.example/dl")

    assert result != "fail"
    assert sent == [_basic("user", "secret"), _basic("u2", "p2"), _basic("u2", "p2")]


def _recording_hosts(sent):
    def callback(request):
        sent.append((urllib.parse.urlsplit(request.url).hostname, request.headers.get("Authorization")))
        return (200, {}, b"d8:announce...e")

    return callback


@responses.activate
@pytest.mark.parametrize("location", ["https://cdn.example\\@indexer.example/f", "//cdn.example\\@indexer.example/f"])
def test_a_backslash_before_at_does_not_send_credentials_to_another_host(torrent_client_configured, location):
    # urlparse reads the host after "@", urllib3 (and a browser) the one before the backslash. The request goes
    # where urllib3 sends it, so the credentials must be dropped for it.
    sent = []
    responses.add(
        responses.GET, MANAGER_URL, status=302, headers={"Location": "https://user:secret@indexer.example/start"}
    )
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?indexer\.example/start"),
        callback=_recording(sent, 302, {"Location": location}),
    )
    responses.add_callback(
        responses.GET, re.compile(r"https://[^/]*(indexer|cdn)\.example/.*"), callback=_recording_hosts(sent)
    )
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc)

    assert result != "fail"
    assert sent[0] == _basic("user", "secret")
    assert sent[1:] == [("cdn.example", None)]


@responses.activate
def test_a_backslash_before_at_does_not_send_the_link_credentials_to_another_host(torrent_client_configured):
    sent = []
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?manager\.example/dl"),
        callback=_recording(sent, 302, {"Location": "https://cdn.example\\@manager.example/f"}),
    )
    responses.add_callback(
        responses.GET, re.compile(r"https://[^/]*(manager|cdn)\.example/.*"), callback=_recording_hosts(sent)
    )
    qc = _qbittorrent()

    result = _send_with_real_scraper(qc, "https://user:secret@manager.example/dl")

    assert result != "fail"
    assert sent[0] == _basic("user", "secret")
    assert sent[1:] == [("cdn.example", None)]


def _chain(further, final):
    """Routes for MANAGER_URL's redirect, then ``further`` more redirects, then ``final``."""
    hops = ["https://indexer.example/hop/%d" % n for n in range(further + 1)]
    routes = {MANAGER_URL: (302, hops[0], b"")}
    for n, hop in enumerate(hops[:-1]):
        routes[hop] = (302, hops[n + 1], b"")
    routes[hops[-1]] = final
    return routes


@pytest.mark.parametrize("extra, succeeds", [(0, True), (1, False)])
def test_torrent_file_at_the_redirect_limit(torrent_client_configured, extra, succeeds):
    limit = rsscheck.MAX_TORRENT_REDIRECTS
    scraper = _scraper(_chain(limit + extra, (200, None, b"d8:announce...e")))
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert (result != "fail") is succeeds
    assert qc.load_torrent.called is succeeds
    assert scraper.get.call_count == 2 + limit


@pytest.mark.parametrize("extra, succeeds", [(0, True), (1, False)])
def test_magnet_at_the_redirect_limit(torrent_client_configured, extra, succeeds):
    limit = rsscheck.MAX_TORRENT_REDIRECTS
    scraper = _scraper(_chain(limit + extra, (302, MAGNET, b"")))
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert (result != "fail") is succeeds
    if succeeds:
        assert qc.load_torrent.call_args.args[0] == MAGNET
    assert scraper.get.call_count == 2 + limit


def test_relative_path_starting_with_magnet_is_fetched_not_sent(torrent_client_configured):
    cache_dir = torrent_client_configured
    resolved = "https://indexer.example/1/magnets/1.torrent"
    scraper = _scraper(
        {
            MANAGER_URL: (302, INDEXER_URL, b""),
            INDEXER_URL: (302, "magnets/1.torrent", b""),
            resolved: (200, None, b"d8:announce...e"),
        }
    )
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert result != "fail"
    sent = qc.load_torrent.call_args.args[0]
    assert sent.startswith(str(cache_dir))
    assert Path(sent).read_bytes() == b"d8:announce...e"


@pytest.mark.parametrize("redirects", [1, 2])
def test_uppercase_magnet_scheme_is_sent_as_a_magnet(torrent_client_configured, tmp_path, monkeypatch, redirects):
    cache_dir = torrent_client_configured
    work_dir = tmp_path / "cwd"
    work_dir.mkdir()
    monkeypatch.chdir(work_dir)
    upper = MAGNET.replace("magnet:", "MAGNET:", 1)
    if redirects == 1:
        routes = {MANAGER_URL: (302, upper, b"")}
    else:
        routes = {MANAGER_URL: (302, INDEXER_URL, b""), INDEXER_URL: (302, upper, b"")}
    qc = _qbittorrent()

    result = _send(_scraper(routes), qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET
    assert list(work_dir.iterdir()) == []
    assert [p for p in cache_dir.iterdir() if p != work_dir] == []


def test_redirect_without_location_fails_without_sending(torrent_client_configured):
    cache_dir = torrent_client_configured
    scraper = _scraper({MANAGER_URL: (302, INDEXER_URL, b""), INDEXER_URL: (302, None, b"")})
    qc = _qbittorrent()

    result = _send(scraper, qc)

    assert result == "fail"
    qc.load_torrent.assert_not_called()
    assert list(cache_dir.iterdir()) == []
