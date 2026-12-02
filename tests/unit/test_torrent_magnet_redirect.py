#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A magnet link reached through more than one redirect is handed to the client.

Indexer managers answer a torrent download with a redirect to
the indexer's own link (often an indexer proxy), which then redirects to a
``magnet:`` URI. ``torsend2client`` only checked the first redirect for a
magnet; it fetched the second hop with redirects on, so ``requests`` tried to
open the magnet itself and raised ``InvalidSchema`` ("No connection adapters
were found"). The grab was then marked Failed.
"""

from unittest.mock import MagicMock, patch

import pytest
import requests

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


def _response(status, location=None, body=b""):
    r = MagicMock()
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
                return _response(status, location, body)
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
    assert open(sent, "rb").read() == b"d8:announce...e"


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
