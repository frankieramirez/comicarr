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

requests still follows every redirect after the first, as before; an adapter mounted for
``magnet:`` ends the chain at the magnet link. Tests use the real scraper session with
``responses`` so that requests' own redirect handling is what is exercised.
"""

import base64
import re
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
import responses

from comicarr.app.core import runtime
from comicarr.app.search import rss_feeds as rsscheck

MANAGER_URL = "https://manager.example/getnzb/api/123?apikey=x"
INDEXER_URL = "https://indexer.example/1/download?link=abc"
MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Some+Series+001"
TORRENT = b"d8:announce...e"


@pytest.fixture
def torrent_client_configured(tmp_path, monkeypatch):
    """qBittorrent as the only client, a temporary cache dir, and no .netrc or proxy from the host environment."""
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_utorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_rtorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_transmission", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_deluge", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_watchdir", False, raising=False)
    config = MagicMock()
    config.CACHE_DIR = str(tmp_path)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    # No ~/.netrc or proxy of the machine running the tests may leak in.
    monkeypatch.setenv("NETRC", str(tmp_path / "no-netrc"))
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _qbittorrent():
    qc = MagicMock()
    qc.connect.return_value = True
    qc.load_torrent.return_value = {"status": True}
    return qc


def _send(qc, url=MANAGER_URL):
    with patch.object(rsscheck.qbittorrent, "TorrentClient", return_value=qc):
        return rsscheck.torsend2client("Some Series", "1", "2020", url, "Example Torznab")


def _redirect(url, location, status=302):
    responses.add(responses.GET, url, status=status, headers={"Location": location})


def _requested():
    return [call.request.url for call in responses.calls]


# --- the bug: a magnet link behind more than one redirect -----------------------------------------


@responses.activate
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_magnet_behind_two_redirects_is_sent_to_client(torrent_client_configured, status):
    cache_dir = torrent_client_configured
    _redirect(MANAGER_URL, INDEXER_URL)
    _redirect(INDEXER_URL, MAGNET, status)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET
    assert result["link"] == MAGNET
    assert _requested() == [MANAGER_URL, INDEXER_URL]
    # The hops after the first are requested as on main: requests' defaults, not the first request's settings.
    assert responses.calls[1].request.req_kwargs["verify"] is True
    assert responses.calls[1].request.req_kwargs["stream"] is True
    assert responses.calls[1].request.headers["User-Agent"] != responses.calls[0].request.headers["User-Agent"]
    assert list(cache_dir.iterdir()) == []


@responses.activate
def test_magnet_behind_three_redirects_is_sent_to_client(torrent_client_configured):
    _redirect(MANAGER_URL, INDEXER_URL)
    _redirect(INDEXER_URL, "/go")
    _redirect("https://indexer.example/go", MAGNET)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET


@responses.activate
def test_magnet_behind_one_redirect_still_works(torrent_client_configured):
    _redirect(MANAGER_URL, MAGNET)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET
    assert _requested() == [MANAGER_URL]


@responses.activate
def test_torrent_file_behind_two_redirects_is_saved_and_sent(torrent_client_configured):
    cache_dir = torrent_client_configured
    _redirect(MANAGER_URL, INDEXER_URL)
    _redirect(INDEXER_URL, "https://cdn.example/item.torrent")
    responses.add(responses.GET, "https://cdn.example/item.torrent", status=200, body=TORRENT)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    sent = qc.load_torrent.call_args.args[0]
    assert sent.startswith(str(cache_dir))
    assert Path(sent).read_bytes() == TORRENT


@responses.activate
@pytest.mark.parametrize("redirects", [1, 2])
@pytest.mark.parametrize("scheme", ["MAGNET:", "Magnet:"])
def test_magnet_scheme_in_another_case_is_sent_as_a_magnet(torrent_client_configured, redirects, scheme):
    cache_dir = torrent_client_configured
    other_case = scheme + MAGNET[len("magnet:") :]
    if redirects == 1:
        _redirect(MANAGER_URL, other_case)
    else:
        _redirect(MANAGER_URL, INDEXER_URL)
        _redirect(INDEXER_URL, other_case)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET
    assert list(cache_dir.iterdir()) == []


@responses.activate
def test_magnet_behind_redirects_with_a_proxy_configured(torrent_client_configured, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    _redirect(MANAGER_URL, INDEXER_URL)
    _redirect(INDEXER_URL, MAGNET)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert qc.load_torrent.call_args.args[0] == MAGNET


# --- the adapter itself ------------------------------------------------------------------------------


def test_magnet_adapter_answers_without_a_connection():
    session = requests.Session()
    session.mount("magnet:", rsscheck._MagnetLinkAdapter())

    with session.get("MAGNET:" + MAGNET[len("magnet:") :], stream=True) as r:
        assert r.url == MAGNET
        assert r.history == []
        assert b"".join(r.iter_content(chunk_size=1024)) == b""


def test_a_session_without_the_adapter_still_refuses_magnet_links(torrent_client_configured):
    with responses.RequestsMock() as rsps:
        rsps.add(responses.GET, MANAGER_URL, status=302, headers={"Location": INDEXER_URL})
        rsps.add(responses.GET, INDEXER_URL, status=302, headers={"Location": MAGNET})
        assert _send(_qbittorrent()) != "fail"

    with pytest.raises(requests.exceptions.InvalidSchema):
        rsscheck.cfscrape.create_scraper().get(MAGNET)


# --- redirect targets: what requests does on later hops, and now also on the first ------------------


@responses.activate
@pytest.mark.parametrize(
    "location, fetched",
    [
        ("/files/item.torrent", "https://indexer.example/files/item.torrent"),
        ("item.torrent", "https://indexer.example/1/item.torrent"),
        ("//cdn.example/item.torrent", "https://cdn.example/item.torrent"),
        ("magnets/1.torrent", "https://indexer.example/1/magnets/1.torrent"),
        (
            "/files/Café 001.torrent".encode("utf8").decode("latin1"),
            "https://indexer.example/files/Caf%C3%A9%20001.torrent",
        ),
    ],
)
def test_redirect_target_after_the_first_is_resolved_by_requests(torrent_client_configured, location, fetched):
    _redirect(MANAGER_URL, INDEXER_URL)
    _redirect(INDEXER_URL, location)
    responses.add(responses.GET, fetched, status=200, body=TORRENT)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == TORRENT
    assert _requested()[-1] == fetched


@responses.activate
@pytest.mark.parametrize(
    "location, fetched",
    [
        ("/dl/1.torrent", "https://manager.example/dl/1.torrent"),
        ("1.torrent", "https://manager.example/getnzb/api/1.torrent"),
        ("?download=1", "https://manager.example/getnzb/api/123?download=1"),
        ("//cdn.example/item.torrent", "https://cdn.example/item.torrent"),
        ("magnets/1.torrent", "https://manager.example/getnzb/api/magnets/1.torrent"),
        ("/dl/a:b.torrent", "https://manager.example/dl/a:b.torrent"),
        (
            "/files/Café 001.torrent".encode("utf8").decode("latin1"),
            "https://manager.example/files/Caf%C3%A9%20001.torrent",
        ),
        (
            "https://indexer.example/files/Café 001.torrent".encode("utf8").decode("latin1"),
            "https://indexer.example/files/Caf%C3%A9%20001.torrent",
        ),
    ],
)
def test_first_redirect_target_is_resolved(torrent_client_configured, location, fetched):
    _redirect(MANAGER_URL, location)
    responses.add(responses.GET, fetched, status=200, body=TORRENT)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == TORRENT
    assert _requested() == [MANAGER_URL, fetched]


@responses.activate
@pytest.mark.parametrize(
    "location",
    [
        "https://indexer.example/files/item.torrent?a=1&b=two%20words",
        "HTTPS://Indexer.Example/files/item.torrent",
        "https://indexer.example/files/My Item.torrent",
        "https://cdn.example\\@indexer.example/f",
    ],
)
def test_absolute_first_redirect_target_is_requested_as_given(torrent_client_configured, location):
    # What requests makes of the Location when it is handed over untouched, as before.
    expected = requests.Request("GET", location).prepare().url
    _redirect(MANAGER_URL, location)
    responses.add(responses.GET, re.compile(r"https://(indexer|cdn)\.example/.*"), status=200, body=TORRENT)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert _requested() == [MANAGER_URL, expected]


@responses.activate
@pytest.mark.parametrize("location", ["https:/indexer.example/files/item.torrent", "https:files/item.torrent"])
def test_scheme_without_host_is_not_resolved_against_the_sender(torrent_client_configured, location):
    # A Location with a scheme is requested as given, as on main, even when it has no host.
    _redirect(MANAGER_URL, location)
    responses.add(responses.GET, re.compile(r"https://manager\.example/.+"), status=200, body=TORRENT)
    qc = _qbittorrent()

    assert _send(qc) == "fail"
    qc.load_torrent.assert_not_called()
    assert _requested() == [MANAGER_URL]


@responses.activate
@pytest.mark.parametrize("redirects", [1, 2])
@pytest.mark.parametrize("mode", ["TORRENT_LOCAL", "TORRENT_SEEDBOX"])
def test_magnet_with_a_watch_folder_fails_cleanly(torrent_client_configured, monkeypatch, redirects, mode):
    cache_dir = torrent_client_configured
    config = runtime.current().config
    config.TORRENT_LOCAL = mode == "TORRENT_LOCAL"
    config.TORRENT_SEEDBOX = mode == "TORRENT_SEEDBOX"
    config.LOCAL_WATCHDIR = str(cache_dir / "watch")
    config.SEEDBOX_WATCHDIR = "/watch"
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_watchdir", True, raising=False)
    if redirects == 1:
        _redirect(MANAGER_URL, MAGNET)
    else:
        _redirect(MANAGER_URL, INDEXER_URL)
        _redirect(INDEXER_URL, MAGNET)

    with patch("comicarr.app.downloads.seedbox.put_torrent") as put_torrent:
        assert _send(_qbittorrent()) == "fail"
    put_torrent.assert_not_called()
    assert list(cache_dir.iterdir()) == []


@responses.activate
@pytest.mark.parametrize("headers", [{}, {"Location": ""}])
def test_first_redirect_without_location_fails_without_sending(torrent_client_configured, headers):
    cache_dir = torrent_client_configured
    responses.add(responses.GET, MANAGER_URL, status=302, headers=headers)
    qc = _qbittorrent()

    result = _send(qc)

    assert result == "fail"
    qc.load_torrent.assert_not_called()
    assert list(cache_dir.iterdir()) == []
    assert _requested() == [MANAGER_URL]


# --- limits: requests' own ---------------------------------------------------------------------------


def _chain(further):
    """MANAGER_URL's redirect, then ``further`` more redirects; returns the last hop's URL."""
    hops = ["https://indexer.example/hop/%d" % n for n in range(further + 1)]
    _redirect(MANAGER_URL, hops[0])
    for n, hop in enumerate(hops[:-1]):
        _redirect(hop, hops[n + 1])
    return hops[-1]


@responses.activate
@pytest.mark.parametrize("further, succeeds", [(30, True), (31, False)])
def test_torrent_file_at_requests_redirect_limit(torrent_client_configured, further, succeeds):
    responses.add(responses.GET, _chain(further), status=200, body=TORRENT)
    qc = _qbittorrent()

    result = _send(qc)

    assert (result != "fail") is succeeds
    assert qc.load_torrent.called is succeeds


@responses.activate
@pytest.mark.parametrize("further, succeeds", [(29, True), (30, False)])
def test_magnet_at_requests_redirect_limit(torrent_client_configured, further, succeeds):
    # The redirect to the magnet link counts as one of the 30.
    _redirect(_chain(further), MAGNET)
    qc = _qbittorrent()

    result = _send(qc)

    assert (result != "fail") is succeeds
    if succeeds:
        assert qc.load_torrent.call_args.args[0] == MAGNET
    else:
        qc.load_torrent.assert_not_called()


@responses.activate
def test_endless_redirects_fail_without_sending(torrent_client_configured):
    cache_dir = torrent_client_configured
    loop = ["https://indexer.example/hop/%d" % n for n in range(3)]
    _redirect(MANAGER_URL, loop[0])
    for n, hop in enumerate(loop):
        _redirect(hop, loop[(n + 1) % 3])
    qc = _qbittorrent()

    result = _send(qc)

    assert result == "fail"
    qc.load_torrent.assert_not_called()
    assert list(cache_dir.iterdir()) == []


# --- credentials, .netrc and cookies: requests' own ---------------------------------------------------


def _basic(user, password):
    return "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()


def _recording(sent, status, headers=None, body=b""):
    def callback(request):
        sent.append((urllib.parse.urlsplit(request.url).hostname, request.headers.get("Authorization")))
        return (status, headers or {}, body)

    return callback


START = re.compile(r"https://(user:secret@)?indexer\.example/start")
ANYWHERE = re.compile(r"https?://[^/]*(indexer|cdn|manager)\.example(:8443)?/.*")


@responses.activate
@pytest.mark.parametrize(
    "target, host, kept",
    [
        ("/files/item.torrent", "indexer.example", True),
        ("https://indexer.example/files/item.torrent", "indexer.example", True),
        ("https://cdn.example/item.torrent", "cdn.example", False),
        ("http://indexer.example/files/item.torrent", "indexer.example", False),
        ("https://indexer.example:8443/files/item.torrent", "indexer.example", False),
    ],
)
def test_credentials_in_a_redirect_follow_requests_rules(torrent_client_configured, target, host, kept):
    sent = []
    _redirect(MANAGER_URL, "https://user:secret@indexer.example/start")
    responses.add_callback(responses.GET, START, callback=_recording(sent, 302, {"Location": target}))
    responses.add_callback(responses.GET, ANYWHERE, callback=_recording(sent, 200, body=TORRENT))
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    secret = _basic("user", "secret")
    assert sent == [("indexer.example", secret), (host, secret if kept else None)]


@responses.activate
def test_dropped_credentials_do_not_come_back_on_the_original_host(torrent_client_configured):
    sent = []
    _redirect(MANAGER_URL, "https://user:secret@indexer.example/start")
    responses.add_callback(
        responses.GET, START, callback=_recording(sent, 302, {"Location": "https://cdn.example/hop"})
    )
    responses.add_callback(
        responses.GET,
        "https://cdn.example/hop",
        callback=_recording(sent, 302, {"Location": "https://indexer.example/files/item.torrent"}),
    )
    responses.add_callback(responses.GET, ANYWHERE, callback=_recording(sent, 200, body=TORRENT))
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert sent == [("indexer.example", _basic("user", "secret")), ("cdn.example", None), ("indexer.example", None)]


@responses.activate
@pytest.mark.parametrize("location", ["https://cdn.example\\@indexer.example/f", "//cdn.example\\@indexer.example/f"])
def test_a_backslash_before_at_sends_no_credentials_to_another_host(torrent_client_configured, location):
    sent = []
    _redirect(MANAGER_URL, "https://user:secret@indexer.example/start")
    responses.add_callback(responses.GET, START, callback=_recording(sent, 302, {"Location": location}))
    responses.add_callback(responses.GET, ANYWHERE, callback=_recording(sent, 200, body=TORRENT))
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert len(sent) == 2
    assert all(host == "indexer.example" for host, auth in sent if auth)


@responses.activate
def test_netrc_credentials_are_used_on_every_hop_as_requests_does(torrent_client_configured, tmp_path, monkeypatch):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine indexer.example login nuser password npass\n")
    monkeypatch.setenv("NETRC", str(netrc))
    sent = []
    _redirect(MANAGER_URL, "https://user:secret@indexer.example/start")
    responses.add_callback(
        responses.GET, START, callback=_recording(sent, 302, {"Location": "https://indexer.example/files/item.torrent"})
    )
    responses.add_callback(responses.GET, ANYWHERE, callback=_recording(sent, 200, body=TORRENT))
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert sent == [("indexer.example", _basic("nuser", "npass"))] * 2


@responses.activate
@pytest.mark.parametrize("netrc_entry", [False, True])
def test_credentials_in_the_link_are_not_passed_on_to_an_absolute_redirect(
    torrent_client_configured, tmp_path, monkeypatch, netrc_entry
):
    # An absolute redirect is a new request, so only .netrc (if any) authenticates it, not the link's userinfo.
    if netrc_entry:
        netrc = tmp_path / "netrc"
        netrc.write_text("machine manager.example login nuser password npass\n")
        monkeypatch.setenv("NETRC", str(netrc))
    sent = []
    link = "https://user:secret@manager.example/dl"
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?manager\.example/dl"),
        callback=_recording(sent, 302, {"Location": "https://manager.example/files/item.torrent"}),
    )
    responses.add_callback(responses.GET, ANYWHERE, callback=_recording(sent, 200, body=TORRENT))
    qc = _qbittorrent()

    result = _send(qc, link)

    assert result != "fail"
    later = _basic("nuser", "npass") if netrc_entry else None
    assert sent[1:] == [("manager.example", later)]


@responses.activate
@pytest.mark.parametrize(
    "location, host, kept",
    [
        ("/files/item.torrent", "manager.example", True),
        ("//cdn.example/item.torrent", "cdn.example", False),
    ],
)
def test_a_relative_first_redirect_keeps_the_link_credentials_on_the_same_host(
    torrent_client_configured, location, host, kept
):
    # A relative Location is resolved against the link, userinfo included, as requests resolves a relative
    # redirect, so it is requested with the link's credentials; nothing reaches another host.
    sent = []
    responses.add_callback(
        responses.GET,
        re.compile(r"https://(user:secret@)?manager\.example/dl"),
        callback=_recording(sent, 302, {"Location": location}),
    )
    responses.add_callback(responses.GET, ANYWHERE, callback=_recording(sent, 200, body=TORRENT))
    qc = _qbittorrent()

    result = _send(qc, "https://user:secret@manager.example/dl")

    assert result != "fail"
    assert sent[1:] == [(host, _basic("user", "secret") if kept else None)]


def test_a_magnet_link_given_directly_in_another_case_still_fails(torrent_client_configured):
    # The adapter is mounted only for the redirect chain, so a direct MAGNET: link fails as on main.
    cache_dir = torrent_client_configured
    qc = _qbittorrent()

    assert _send(qc, MAGNET.replace("magnet:", "MAGNET:", 1)) == "fail"
    qc.load_torrent.assert_not_called()
    assert list(cache_dir.iterdir()) == []


@responses.activate
def test_cookies_set_on_the_way_are_sent_on_later_hops(torrent_client_configured):
    seen = []
    responses.add(
        responses.GET, MANAGER_URL, status=302, headers={"Location": INDEXER_URL, "Set-Cookie": "session=1; Path=/"}
    )
    responses.add(responses.GET, INDEXER_URL, status=302, headers={"Location": "https://manager.example/back"})

    def back(request):
        seen.append(request.headers.get("Cookie"))
        return (200, {}, TORRENT)

    responses.add_callback(responses.GET, "https://manager.example/back", callback=back)
    qc = _qbittorrent()

    result = _send(qc)

    assert result != "fail"
    assert seen == ["session=1"]
    assert Path(qc.load_torrent.call_args.args[0]).read_bytes() == TORRENT


# --- the watch folder -------------------------------------------------------------------------------


@pytest.fixture
def watch_folder(torrent_client_configured, monkeypatch):
    """What Settings saves for "Watch folder": the folder. TORRENT_LOCAL is not in Settings and is off."""
    watch = torrent_client_configured / "watch"
    watch.mkdir()
    config = runtime.current().config
    config.TORRENT_LOCAL = config.TORRENT_SEEDBOX = False
    config.LOCAL_WATCHDIR = str(watch)
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_watchdir", True, raising=False)
    return watch


@responses.activate
@pytest.mark.parametrize("url", [MANAGER_URL, "https://manager.example/dl/1.torrent"])
def test_the_folder_from_settings_is_enough_for_a_watch_folder(watch_folder, monkeypatch, url):
    torrent = b"d4:infod4:name1:aee"
    responses.add(responses.GET, url, body=torrent)
    read_hash = rsscheck.common_utilities.get_the_hash
    offered = []

    def hash_of(path):
        offered.extend(watch_folder.glob("*.torrent"))
        return read_hash(path)

    monkeypatch.setattr(rsscheck.common_utilities, "get_the_hash", hash_of)

    result = _send(_qbittorrent(), url)

    assert result["clientmode"] == "watchdir"
    # A client takes only files of this name from its folder, and may take one the moment it is there.
    [saved] = watch_folder.iterdir()
    assert saved.suffix == ".torrent" and saved.read_bytes() == torrent
    assert result["filepath"] == str(saved)
    assert offered == []


@responses.activate
def test_a_torrent_that_cannot_be_read_is_not_offered_to_the_client(watch_folder):
    runtime.current().config.TORRENT_LOCAL = True
    responses.add(responses.GET, MANAGER_URL, body=b"d8:announce3:url4:info")

    assert _send(_qbittorrent()) == "fail"
    assert list(watch_folder.glob("*.torrent")) == []


@responses.activate
def test_a_watch_folder_that_is_gone_is_a_clean_failure(watch_folder):
    """Nothing was sent, so the grab is tried again and not kept as "submission result unknown"."""
    runtime.current().config.TORRENT_LOCAL = True
    watch_folder.rmdir()
    responses.add(responses.GET, MANAGER_URL, body=TORRENT)

    assert _send(_qbittorrent()) == "fail"


@pytest.mark.parametrize(
    "local, seedbox, seedbox_folder, expected",
    [(False, False, None, True), (True, True, "/s", True), (False, True, None, True), (False, True, "/s", False)],
)
def test_a_seedbox_from_the_config_file_keeps_its_place(local, seedbox, seedbox_folder, expected):
    config = SimpleNamespace(
        LOCAL_WATCHDIR="/w", TORRENT_LOCAL=local, TORRENT_SEEDBOX=seedbox, SEEDBOX_WATCHDIR=seedbox_folder
    )
    assert rsscheck.has_local_watch_folder(config) is expected
    config.LOCAL_WATCHDIR = ""
    assert rsscheck.has_local_watch_folder(config) is False
