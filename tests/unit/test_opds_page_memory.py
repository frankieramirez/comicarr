#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Reading resized pages must not use up the memory or the threads of the app."""

import asyncio
import io
import subprocess
import sys
import textwrap
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image, ImageChops, ImageDraw, ImageStat

from comicarr.app.core.context import get_context
from comicarr.app.core.security import require_opds_auth
from comicarr.app.library import getimage
from comicarr.app.opds import router as opds_router
from comicarr.app.opds import service

MB = 1024**2


def _page(mode="RGB", size=(1201, 1803), kind="jpeg", **options):
    """An encoded page with outlines, flat colours and small letters."""
    image = Image.new("RGB", size, (240, 235, 220))
    draw = ImageDraw.Draw(image)
    for n in range(0, size[1], 90):
        draw.ellipse((n / 3, n, n / 3 + 400, n + 160), fill=(n % 256, 90, 200), outline="black", width=5)
        draw.text((450, n), "WHAT IF THEY NEVER COME BACK?", fill="black", font_size=34)
    out = io.BytesIO()
    image.convert(mode).save(out, kind, **options)
    return out.getvalue()


def _open(data):
    return Image.open(io.BytesIO(data))


def test_waiting_pages_leave_threads_for_the_rest_of_the_app(monkeypatch):
    go_on = threading.Event()
    reading = []

    def slow(issue_id):
        reading.append(issue_id)
        go_on.wait(20)
        return None, None, None

    monkeypatch.setattr(opds_router, "_resolve_issue_file", slow)
    monkeypatch.setattr(opds_router, "_owned_volume_path", lambda volume_id: None)
    app = FastAPI()
    app.include_router(opds_router.router)
    app.dependency_overrides[require_opds_auth] = lambda: None
    app.dependency_overrides[get_context] = lambda: None
    app.get("/other")(lambda: "answered")

    async def read():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            pages = [
                asyncio.create_task(client.get("/opds/stream/i%d?page=0&width=100" % n, timeout=30)) for n in range(60)
            ]
            try:
                while len(reading) < service.MOST_PAGES_AT_ONCE:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.2)
                other = await asyncio.wait_for(client.get("/other"), 5)
                at_once = len(reading)
            finally:
                go_on.set()
            return other, at_once, await asyncio.gather(*pages)

    other, at_once, pages = asyncio.run(read())

    assert other.json() == "answered"
    assert at_once <= service.MOST_PAGES_AT_ONCE
    assert len(reading) == len(pages) == 60
    assert all("Issue Not Found" in page.text for page in pages)


def test_pages_are_resized_a_few_at_a_time(monkeypatch):
    at_once = []
    now = []

    def scale(*args, **kwargs):
        now.append(1)
        at_once.append(len(now))
        time.sleep(0.02)
        now.pop()
        return b"page"

    monkeypatch.setattr(service, "scale_image", scale)
    monkeypatch.setattr(service, "_resizing", threading.BoundedSemaphore(2))
    threads = [threading.Thread(target=service.resize_page, args=(None, "jpeg", 100)) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert (len(at_once), max(at_once)) == (8, 2)


def test_a_page_that_cannot_be_resized_makes_room_for_the_next(monkeypatch):
    monkeypatch.setattr(service, "_resizing", threading.BoundedSemaphore(1))
    monkeypatch.setattr(service, "scale_image", lambda *args, **kwargs: 1 / 0)
    for _ in range(3):
        with pytest.raises(ZeroDivisionError):
            service.resize_page(None, "jpeg", 100)


@pytest.mark.parametrize(
    ("memory", "pages"), [(100 * MB, 1), (256 * MB, 1), (512 * MB, 1), (1024 * MB, 2), (4096 * MB, 8), (None, 8)]
)
def test_the_number_of_pages_at_once_follows_the_memory(monkeypatch, memory, pages):
    monkeypatch.setattr(service, "_memory_size", lambda: memory)
    assert service._pages_at_once() == pages


@pytest.mark.parametrize(
    ("limits", "size"),
    [
        ([str(256 * MB)], 256 * MB),
        (["max"], 4096 * MB),
        (["9223372036854771712"], 4096 * MB),
        (["max", str(512 * MB)], 512 * MB),
        ([], 4096 * MB),
        (["", "0", "no number"], 4096 * MB),
    ],
)
def test_the_limit_of_the_container_counts(monkeypatch, tmp_path, limits, size):
    files = [tmp_path / str(n) for n in range(len(limits) + 1)]  # The last one is missing.
    for file, limit in zip(files, limits):
        file.write_text(limit + "\n")
    monkeypatch.setattr(service, "_MEMORY_LIMITS", files)
    monkeypatch.setattr(service.os, "sysconf", {"SC_PHYS_PAGES": 1024**2, "SC_PAGE_SIZE": 4096}.get, raising=False)
    assert service._memory_size() == size


def test_unknown_memory_and_another_c_library_change_nothing(monkeypatch):
    def missing(*args):
        raise ValueError("unknown")

    monkeypatch.setattr(service, "_MEMORY_LIMITS", ())
    monkeypatch.setattr(service.os, "sysconf", missing, raising=False)
    monkeypatch.setattr(service.ctypes, "CDLL", missing)
    service._give_memory_back.cache_clear()
    try:
        assert service._memory_size() is None
        assert _open(service.resize_page(_open(_page()), "jpeg", 300)).size == (300, 450)
    finally:
        service._give_memory_back.cache_clear()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_the_memory_of_resized_pages_is_given_back():
    code = """
    import ctypes, io, sys, threading
    from PIL import Image
    from comicarr.app.opds import service
    if not hasattr(ctypes.CDLL(None), "mallopt"):
        sys.exit(77)
    page = io.BytesIO()
    Image.effect_noise((2000, 3000), 40).convert("RGB").save(page, "jpeg")
    def kept():
        return int(open("/proc/self/statm").read().split()[1]) * 4096 // 1024**2
    together = threading.Barrier(6)
    sent = []
    def read():
        for _ in range(3):
            together.wait(30)
            sent.append(service.resize_page(Image.open(io.BytesIO(page.getvalue())), "jpeg", 1080))
        together.wait(30)  # Six threads, each with memory of its own.
    before = kept()
    threads = [threading.Thread(target=read) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    print(kept() - before)
    """
    done = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=100)
    if done.returncode == 77:
        pytest.skip("not glibc")
    assert done.returncode == 0, done.stderr
    assert int(done.stdout.split()[-1]) < 100  # Otherwise about 270.


@pytest.mark.parametrize(
    "page",
    [
        _page(mode="CMYK"),
        _page(mode="P", kind="png"),
        _page(mode="1", kind="png"),
        _page(mode="RGBA", kind="png"),
        _page(kind="webp"),
        _page(size=(1190, 1803)),
    ],
    ids=["cmyk", "palette", "1 bit", "rgba", "webp", "less than 3 times the width"],
)
def test_most_pages_look_exactly_as_before(page):
    assert service.resize_page(_open(page), "jpeg", 400) == getimage.scale_image(_open(page), "jpeg", 400)


@pytest.mark.parametrize("options", [{}, {"mode": "L"}, {"progressive": True}], ids=["colour", "grey", "progressive"])
def test_a_large_page_is_decoded_smaller_and_looks_the_same(options):
    source = _open(_page(**options))
    small = _open(service.resize_page(source, "jpeg", 400))
    before = _open(getimage.scale_image(_open(_page(**options)), "jpeg", 400))

    assert source.size == (601, 902)
    assert (small.size, small.mode) == (before.size, before.mode)
    assert max(ImageStat.Stat(ImageChops.difference(small, before)).rms) < 6
