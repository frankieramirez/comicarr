#  Copyright (C) 2027 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A server that takes a request and then says nothing must not hold up the queue that asked it."""

import ast
import io
import pathlib
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

import comicarr
from comicarr.app.core import runtime
from comicarr.app.metadata import service as metadata_service
from comicarr.app.search import rss_feeds, rss_utorrent

APP = pathlib.Path(comicarr.__file__).parent / "app"
SENDERS = ("requests", "session", "scraper")
VERBS = {"get", "post", "put", "head", "delete", "request"}


def _without_timeout(source):
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in VERBS):
            continue
        sender = ast.unparse(node.func.value).lower()
        # ``**settings`` carries the timeout of its caller.
        settled = {"timeout", None} & {keyword.arg for keyword in node.keywords}
        if sender.endswith(SENDERS) and not settled:
            yield node.lineno


def test_every_request_has_a_timeout():
    found = [
        "%s:%s" % (path.relative_to(APP), line)
        for path in sorted(APP.rglob("*.py"))
        for line in _without_timeout(path.read_text(encoding="utf-8"))
    ]
    assert found == [], "requests waits for ever without a timeout"


def test_a_request_without_a_timeout_is_found():
    assert list(_without_timeout("requests.get(url)\nself.session.post(url, data=x)\nget_it(url)")) == [1, 2]
    assert not list(_without_timeout("requests.get(url, timeout=3)\nsession.get(url, **settings)\nself.get(url)"))


def _jpeg():
    out = io.BytesIO()
    Image.effect_noise((200, 300), 90).convert("RGB").save(out, "JPEG")
    return out.getvalue()


def _dies(data):
    yield data
    raise requests.exceptions.ReadTimeout("Read timed out.")


GOOD = _jpeg()
ANSWERS = {
    "silent": requests.exceptions.ReadTimeout("Read timed out."),
    "silent half way": (200, _dies(GOOD[:9000])),
    "a page": (200, [b"<html><body>Just a moment</body></html>"]),
    "nothing": (200, []),
    "an error": (503, [b"busy"]),
}


@pytest.fixture
def covers(monkeypatch, tmp_path):
    config = SimpleNamespace(CACHE_DIR=str(tmp_path), CVAPI_RATE=2, CV_VERIFY=True)
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "cv_headers", {})

    def fetch(answer, **kwargs):
        asked = []

        def get(_url, **options):
            asked.append(options.get("timeout"))
            if isinstance(answer, Exception):
                raise answer
            status, chunks = answer
            return SimpleNamespace(status_code=status, headers={}, iter_content=lambda **_kwargs: iter(chunks))

        monkeypatch.setattr(metadata_service.requests, "get", get)
        result = metadata_service.getImage("7001", "https://cv.example/i.jpg", wait=lambda: None, **kwargs)
        assert asked[0], "it waits for ever"
        return result

    return SimpleNamespace(fetch=fetch, folder=tmp_path, file=tmp_path / "7001.jpg")


def test_a_whole_cover_is_stored(covers):
    assert covers.fetch((200, [GOOD[:500], GOOD[500:]])) == {"coversize": len(GOOD), "status": "success"}
    assert covers.file.read_bytes() == GOOD
    assert list(covers.folder.iterdir()) == [covers.file]


@pytest.mark.parametrize("kind", ["silent", "a page", "nothing", "an error"])
def test_a_cover_that_does_not_come_is_asked_for_again_later(covers, kind):
    assert covers.fetch(ANSWERS[kind])["status"] == "retry"
    assert list(covers.folder.iterdir()) == [], "a stored file would count as the cover from now on"


@pytest.mark.parametrize("kind", list(ANSWERS))
def test_a_cover_that_does_not_come_leaves_the_one_there_was(covers, kind):
    covers.file.write_bytes(GOOD)
    answer = (200, _dies(GOOD[:9000])) if kind == "silent half way" else ANSWERS[kind]

    covers.fetch(answer)

    assert covers.file.read_bytes() == GOOD
    assert list(covers.folder.iterdir()) == [covers.file]


def test_a_folder_picture_that_does_not_come_leaves_no_file(covers, tmp_path):
    picture = tmp_path / "folder.jpg"
    for answer in (ANSWERS["silent"], (200, _dies(GOOD[:9000])), ANSWERS["a page"]):
        assert covers.fetch(answer, thumbnail_path=str(picture))["status"] != "success"
        assert not picture.exists()


class _Slow:
    """A server that needs ``seconds`` before it answers."""

    def __init__(self, seconds, body=b"ok"):
        self.seconds, self.body, self.asked = seconds, body, 0

    def __call__(self, url, timeout=None, **_kwargs):
        self.asked += 1
        if self.seconds > timeout:
            raise requests.exceptions.ReadTimeout("Read timed out.")
        response = requests.Response()
        response.status_code, response.url, response.raw = 200, url, io.BytesIO(self.body)
        return response


TORRENT = b"d4:infod6:lengthi1e4:name1:a12:piece lengthi1e6:pieces20:" + b"x" * 20 + b"ee"


@pytest.mark.parametrize("seconds, added", [(45, True), (10**6, False)])
def test_a_slow_link_and_a_slow_utorrent_still_get_the_torrent(monkeypatch, tmp_path, seconds, added):
    """What came too late would be sought again, and uTorrent may have taken it."""
    link, client = _Slow(seconds, TORRENT), _Slow(seconds * 2)
    context = runtime.current()
    config = SimpleNamespace(CACHE_DIR=str(tmp_path), UTORRENT_LABEL=None)
    monkeypatch.setattr(context, "config", config)
    monkeypatch.setattr(context, "user_agent", "x")
    for name in ("use_rtorrent", "use_transmission", "use_deluge", "use_qbittorrent", "use_watchdir"):
        monkeypatch.setattr(context, name, False)
    monkeypatch.setattr(context, "use_utorrent", True)
    monkeypatch.setattr(rss_feeds.cfscrape, "create_scraper", lambda: SimpleNamespace(get=link))
    monkeypatch.setattr(rss_utorrent.utorrentclient, "__init__", lambda self: vars(self).update(_LOGGED_IN))
    monkeypatch.setattr(rss_utorrent.requests, "post", client)

    sent = rss_feeds.torsend2client("Harbor Lights", "1", "2024", "https://tracker.example/1", "Tracker")

    assert (sent != "fail") is added
    assert (link.asked, client.asked) == ((1, 1) if added else (1, 0))


_LOGGED_IN = {"utorrent_url": "http://u.example/gui/", "auth": None, "token": "t", "cookies": {}}


@pytest.mark.parametrize("name", ["../out.jpg", "a/../../out.jpg", "/out.jpg", ""])
def test_an_image_is_only_stored_inside_its_folder(tmp_path, name):
    folder = tmp_path / "cache"
    folder.mkdir()
    answer = SimpleNamespace(iter_content=lambda **_kwargs: iter([GOOD]))

    with pytest.raises(ValueError):
        metadata_service.save_image(answer, str(folder), name)

    assert [path.name for path in tmp_path.rglob("*")] == ["cache"]
