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
