#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Cover sizes, browser caching and the bounded provider fetch behind GET /api/metadata/art/{comic_id}."""

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from anyio import CapacityLimiter
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.exceptions import register_exception_handlers
from comicarr.app.core.security import require_session
from comicarr.app.metadata import cover_thumbs, image_fetch
from comicarr.app.metadata import router as metadata_router
from comicarr.app.metadata import service as metadata_service
from comicarr.app.series import service as series_service
from comicarr.app.storyarcs import router as storyarcs_router
from comicarr.app.storyarcs import service as arc_service


def _cover(path, size=(640, 984), mode="RGB", fmt="JPEG", **save):
    Image.effect_noise(size, 40).convert(mode).save(path, fmt, **save)
    return str(path)


@pytest.fixture
def cache(tmp_path):
    folder = tmp_path / "cache"
    folder.mkdir()
    return folder


@pytest.fixture
def client(cache):
    app = FastAPI()
    app.include_router(metadata_router.router)
    register_exception_handlers(app)
    ctx = AppContext(config=SimpleNamespace(CACHE_DIR=str(cache)), jwt_secret_key=b"k" * 32, jwt_generation=0)
    app.dependency_overrides[get_context] = lambda: ctx
    app.dependency_overrides[require_session] = lambda: "user"
    image_fetch.forget_failures()
    with TestClient(app) as client:
        yield client
    image_fetch.forget_failures()


@pytest.fixture
def arc_pictures(client, cache, monkeypatch):
    """The folder of the story arc pictures, with their route added to the client."""
    client.app.include_router(storyarcs_router.router)
    config = SimpleNamespace(CACHE_DIR=str(cache))
    monkeypatch.setattr(arc_service.runtime, "current", lambda: SimpleNamespace(config=config))
    folder = cache / "storyarcs"
    folder.mkdir()
    return folder


@pytest.fixture
def renders(monkeypatch):
    calls = []
    real = cover_thumbs._render
    monkeypatch.setattr(cover_thumbs, "_render", lambda path, width: calls.append(width) or real(path, width))
    return calls


@pytest.mark.parametrize("width", [120, 240, 360])
def test_a_width_gets_a_small_copy_made_once(client, cache, renders, width):
    source = _cover(cache / "1.jpg")

    first = client.get("/api/metadata/art/1?w=%d" % width)
    second = client.get("/api/metadata/art/1?w=%d" % width)

    with Image.open(BytesIO(first.content)) as img:
        assert img.size == (width, round(984 * width / 640))
    assert len(first.content) < os.path.getsize(source) / 2
    assert second.content == first.content
    assert renders == [width]


def test_no_width_is_the_cover_byte_for_byte(client, cache, renders):
    source = _cover(cache / "1.jpg")
    assert client.get("/api/metadata/art/1").content == open(source, "rb").read()
    assert renders == []


@pytest.mark.parametrize("width", ["0", "97", "-1", "100000", "x", ""])
def test_other_widths_are_refused(client, cache, renders, width):
    _cover(cache / "1.jpg")
    assert client.get("/api/metadata/art/1?w=%s" % width).status_code == 422
    assert renders == []


def test_a_landscape_cover_still_fills_the_slot(client, cache):
    _cover(cache / "1.jpg", size=(1200, 800))
    with Image.open(BytesIO(client.get("/api/metadata/art/1?w=120").content)) as img:
        assert img.size == (270, 180)


def test_a_replaced_cover_is_shown_even_with_an_older_date(client, cache):
    source = cache / "1.jpg"
    _cover(source)
    before = client.get("/api/metadata/art/1?w=120")

    Image.new("RGB", (640, 984), "red").save(source, "JPEG")
    os.utime(source, (1_000_000_000, 1_000_000_000))
    after = client.get("/api/metadata/art/1?w=120", headers={"If-None-Match": before.headers["etag"]})

    assert after.status_code == 200
    with Image.open(BytesIO(after.content)) as img:
        assert img.getpixel((60, 90))[0] > 200


@pytest.mark.parametrize("url", ["/api/metadata/art/1", "/api/metadata/art/1?w=120"])
def test_an_unchanged_cover_is_not_sent_again(client, cache, url):
    _cover(cache / "1.jpg")
    first = client.get(url)

    again = client.get(url, headers={"If-None-Match": '"other", W/%s' % first.headers["etag"]})

    assert (again.status_code, again.content) == (304, b"")
    assert again.headers["etag"] == first.headers["etag"]


def test_a_story_arc_picture_has_small_copies_and_is_not_sent_again(client, arc_pictures, renders):
    source = _cover(arc_pictures / "7-banner.jpg")
    url = "/api/storyarcs/images/7"

    full, small = client.get(url), client.get(url + "?w=120")

    assert full.content == open(source, "rb").read()
    with Image.open(BytesIO(small.content)) as img:
        assert img.width == 120
    for address, answer in ((url, full), (url + "?w=120", small)):
        again = client.get(address, headers={"If-None-Match": answer.headers["etag"]})
        assert (again.status_code, again.content) == (304, b"")
    assert renders == [120]


def test_a_story_arc_picture_that_is_missing_or_broken(client, arc_pictures):
    assert client.get("/api/storyarcs/images/7?w=120").status_code == 404
    assert client.get("/api/storyarcs/images/x?w=120").status_code == 404
    (arc_pictures / "7-banner.jpg").write_bytes(b"not a picture")
    assert client.get("/api/storyarcs/images/7?w=120").content == b"not a picture"


def test_a_story_arc_picture_replaced_by_a_refresh_is_shown(client, arc_pictures):
    source = _cover(arc_pictures / "7-banner.jpg")
    before = client.get("/api/storyarcs/images/7?w=120")
    Image.new("RGB", (640, 984), "red").save(source, "JPEG")

    after = client.get("/api/storyarcs/images/7?w=120", headers={"If-None-Match": before.headers["etag"]})

    with Image.open(BytesIO(after.content)) as img:
        assert img.width == 120
        assert img.getpixel((60, 90))[0] > 200


def _truncate(path):
    data = open(path, "rb").read()
    open(path, "wb").write(data[: len(data) // 2])


@pytest.mark.parametrize("case", ["small", "transparent", "rotated", "truncated", "bomb", "disk full"])
def test_the_cover_itself_is_served_when_no_copy_can_be_made(client, cache, monkeypatch, case):
    monkeypatch.setattr("PIL.ImageFile.LOAD_TRUNCATED_IMAGES", False)
    source = str(cache / "1.jpg")
    if case == "small":
        _cover(source, size=(90, 140))
    elif case == "transparent":
        _cover(source, mode="RGBA", fmt="PNG")
    elif case == "rotated":
        exif = Image.Exif()
        exif[0x0112] = 6
        _cover(source, exif=exif)
    else:
        _cover(source)
    if case == "truncated":
        _truncate(source)
    elif case == "bomb":
        monkeypatch.setattr(cover_thumbs, "MAX_SOURCE_PIXELS", 1000)
        monkeypatch.setattr(Image.Image, "resize", lambda *_a, **_k: pytest.fail("decoded an oversized image"))
    elif case == "disk full":
        monkeypatch.setattr(cover_thumbs.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("no space")))

    response = client.get("/api/metadata/art/1?w=120")

    assert response.status_code == 200
    assert response.content == open(source, "rb").read()
    folder = cache / cover_thumbs.THUMBS_FOLDER
    assert not folder.exists() or os.listdir(folder) == []


def test_a_read_only_cache_costs_no_decoding(client, cache, monkeypatch, renders):
    source = _cover(cache / "1.jpg")
    monkeypatch.setattr(cover_thumbs.os, "access", lambda *_a: False)
    assert client.get("/api/metadata/art/1?w=120").content == open(source, "rb").read()
    assert renders == []


def test_an_empty_copy_is_made_again(client, cache, renders):
    source = _cover(cache / "1.jpg")
    first = client.get("/api/metadata/art/1?w=120")
    copy = cache / cover_thumbs.THUMBS_FOLDER / "1.120.jpg"
    copy.write_bytes(b"")
    stat = os.stat(source)
    os.utime(copy, ns=(stat.st_mtime_ns, stat.st_mtime_ns))

    assert client.get("/api/metadata/art/1?w=120").content == first.content
    assert renders == [120, 120]


def test_a_busy_server_sends_the_full_cover_instead_of_waiting(client, cache, monkeypatch):
    source, other = _cover(cache / "1.jpg"), _cover(cache / "2.jpg")
    monkeypatch.setattr(cover_thumbs, "_MAX_QUEUE_SECONDS", 0.05)
    monkeypatch.setattr(cover_thumbs, "_generators", CapacityLimiter(1))
    started, release = threading.Event(), threading.Event()
    real = cover_thumbs._render

    def render(path, width):
        if path == other:
            started.set()
            release.wait(20)
        return real(path, width)

    monkeypatch.setattr(cover_thumbs, "_render", render)
    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(client.get, "/api/metadata/art/2?w=120")
        try:
            assert started.wait(10)
            assert client.get("/api/metadata/art/1?w=120").content == open(source, "rb").read()
        finally:
            release.set()
        assert slow.result().status_code == 200
    assert len(client.get("/api/metadata/art/1?w=120").content) < os.path.getsize(source) / 2


def test_a_copy_that_started_in_time_is_not_thrown_away(client, cache, monkeypatch):
    source = _cover(cache / "1.jpg")
    monkeypatch.setattr(cover_thumbs, "_MAX_QUEUE_SECONDS", 0.05)
    real = cover_thumbs._render
    monkeypatch.setattr(cover_thumbs, "_render", lambda *args: time.sleep(0.2) or real(*args))
    assert len(client.get("/api/metadata/art/1?w=120").content) < os.path.getsize(source) / 2


def test_copies_made_at_the_same_time_are_whole(client, cache):
    source = _cover(cache / "1.jpg")
    with ThreadPoolExecutor(8) as pool:
        paths = list(pool.map(lambda _n: cover_thumbs.make_thumb(source, 120), range(24)))
    folder = cache / cover_thumbs.THUMBS_FOLDER
    assert set(paths) == {str(folder / "1.120.jpg")}
    assert os.listdir(folder) == ["1.120.jpg"]
    with Image.open(paths[0]) as img:
        img.load()


def test_deleting_a_series_deletes_its_small_covers_only(client, cache, monkeypatch):
    for comic_id in ("1", "11"):
        _cover(cache / ("%s.jpg" % comic_id))
        for width in cover_thumbs.CoverWidth:
            client.get("/api/metadata/art/%s?w=%d" % (comic_id, width))
    monkeypatch.setattr(
        series_service.series_queries, "get_comic_for_delete", lambda _id: {"ComicName": "A", "ComicYear": "1"}
    )
    monkeypatch.setattr(series_service.series_queries, "delete_comic", lambda _id: None)

    result = series_service.delete_comic(SimpleNamespace(config=SimpleNamespace(CACHE_DIR=str(cache))), "1")

    assert result["success"] is True
    assert sorted(os.listdir(cache / cover_thumbs.THUMBS_FOLDER)) == ["11.120.jpg", "11.240.jpg", "11.360.jpg"]
    assert (cache / "1.jpg").exists()


@pytest.fixture
def provider(monkeypatch):
    """A fake image host: ``provider.answer`` is called for each request."""
    fake = SimpleNamespace(calls=[], answer=None)

    def get(_session, url, **_kwargs):
        fake.calls.append(url)
        return fake.answer(url)

    monkeypatch.setattr(image_fetch.requests.Session, "get", get)
    return fake


def _answer(status, body=b""):
    return SimpleNamespace(
        status_code=status,
        headers={"Content-Type": "image/jpeg"},
        iter_content=lambda chunk_size: [body],
        close=lambda: None,
    )


def test_a_refused_image_is_found_as_soon_as_it_is_there(provider):
    provider.answer = lambda _url: _answer(503)
    url = "https://comicvine.gamespot.com/a/gone.jpg"
    image_fetch.forget_failures()
    assert [image_fetch.fetch_allowed_image(url) for _ in range(5)] == [None] * 5

    provider.answer = lambda _url: _answer(200, b"image")
    assert image_fetch.fetch_allowed_image(url) == (b"image", "image/jpeg")


def test_an_unreachable_host_is_skipped_until_it_may_be_back(provider, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(image_fetch.time, "monotonic", lambda: clock[0])
    image_fetch.forget_failures()

    def down(_url):
        raise requests.ConnectTimeout("no answer")

    provider.answer = down
    urls = ["https://comicvine.gamespot.com/a/%d.jpg" % n for n in range(20)]
    assert [image_fetch.fetch_allowed_image(url) for url in urls] == [None] * 20
    assert len(provider.calls) == 3

    provider.answer = lambda _url: _answer(200, b"image")
    assert image_fetch.fetch_allowed_image("https://static.metron.cloud/b.jpg") is not None
    clock[0] += image_fetch.UNREACHABLE_HOST_SECONDS
    assert all(image_fetch.fetch_allowed_image(url) for url in urls)


def test_covers_waiting_on_a_slow_host_leave_other_requests_running(client, cache, monkeypatch):
    """More missing covers than there are worker threads, on a host that does not answer."""
    release = threading.Event()
    lock = threading.Lock()
    running = [0, 0]

    def hang(_ctx, _comic_id):
        with lock:
            running[0] += 1
            running[1] = max(running)
        release.wait(20)
        with lock:
            running[0] -= 1

    monkeypatch.setattr(metadata_service, "get_artwork", hang)
    _cover(cache / "ready.jpg")
    statuses = []
    waiting = [
        threading.Thread(target=lambda n=n: statuses.append(client.get("/api/metadata/art/m%d" % n).status_code))
        for n in range(60)
    ]
    for thread in waiting:
        thread.start()
    try:
        done = []
        other = threading.Thread(target=lambda: done.append(client.get("/api/metadata/art/ready?w=120").status_code))
        other.start()
        other.join(10)
        assert done == [200]
    finally:
        release.set()
        for thread in waiting:
            thread.join(20)
    assert statuses == [404] * 60
    assert running[1] == metadata_router._provider_fetches.total_tokens


def test_the_frontend_asks_only_for_widths_the_server_makes():
    source = (Path(__file__).parents[2] / "frontend/src/lib/series-utils.ts").read_text()
    widths = re.search(r"COVER_WIDTH = \{(.*?)\}", source, re.S).group(1)
    assert {name: int(width) for name, width in re.findall(r"(\w+): (\d+)", widths)} == {
        width.name: width.value for width in cover_thumbs.CoverWidth
    }
