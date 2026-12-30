#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A mirror without a usable link falls through to the next one, and a post with
only HD links is still downloaded when upscaled releases aren't preferred."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads.getcomics import GC


def _info(label):
    return (
        '<p style="text-align: center;">Example Series %s<br/>'
        "<strong>Language :</strong> English | <strong>Year :</strong> 2025 | "
        "<strong>Size :</strong> 50 MB</p>" % label
    )


INFO = _info("HD-Digital")


def _button(title, href):
    return '<p style="text-align: center;"><div class="aio-pulse"><a title="%s" href="%s">%s</a></div></p>' % (
        title,
        href,
        title,
    )


MAIN = _button("Download Now", "https://getcomics.org/dls/main")
MEGA = _button("Mega Link", "https://mega.example/file")
PIXELDRAIN = _button("PixelDrain Link", "https://pixeldrain.example/file")


def _parse(tmp_path, monkeypatch, html, order, link_type_failure=None, prefer_upscaled=True):
    cache = tmp_path / "html_cache"
    cache.mkdir()
    (cache / "getcomics-post.html").write_text(html, encoding="utf-8")
    config = SimpleNamespace(
        CACHE_DIR=str(tmp_path),
        DDL_PRIORITY_ORDER=order,
        DDL_PREFER_UPSCALED=prefer_upscaled,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)

    gc = GC.__new__(GC)
    gc.loadsite = lambda *args, **kwargs: None
    queued = []
    gc._queue_download_batch = lambda item_id, mainlink, links, *args: queued.extend(links) or {"success": True}
    result = gc.parse_downloadresults("post", "https://getcomics.org/post", link_type_failure=link_type_failure)
    return result, queued


@pytest.mark.parametrize(
    "html, link_type_failure",
    [
        pytest.param(INFO + MAIN + MEGA + PIXELDRAIN, ["GC-Main"], id="main-link-failed-before"),
        pytest.param(INFO + MEGA + PIXELDRAIN, None, id="post-has-no-main-link"),
    ],
)
def test_main_first_without_usable_main_link_tries_next_mirror(tmp_path, monkeypatch, html, link_type_failure):
    result, queued = _parse(tmp_path, monkeypatch, html, ["main", "mega", "mediafire", "pixeldrain"], link_type_failure)

    assert result == {"success": True}
    assert [link["links"] for link in queued] == ["https://mega.example/file"]


def test_main_first_with_main_link_still_uses_it(tmp_path, monkeypatch):
    result, queued = _parse(
        tmp_path, monkeypatch, INFO + MAIN + MEGA + PIXELDRAIN, ["main", "mega", "mediafire", "pixeldrain"]
    )

    assert result == {"success": True}
    assert [link["links"] for link in queued] == ["https://getcomics.org/dls/main"]


MEDIAFIRE = _button("MediaFire Link", "https://mediafire.example/file")
MIRROR = _button("Mirror Download", "https://getcomics.org/dls/mirror")
READ = _button("Read Online", "https://reader.example/read")
DEFAULT_ORDER = ["mega", "mediafire", "pixeldrain", "main"]


def _section(label, *buttons):
    """One quality on a post; "Read Online" is what ends it on GetComics."""
    return _info(label) + "".join(buttons) + READ


@pytest.mark.parametrize(
    "first, expected",
    [
        ("mega", "https://mega.example/file"),
        ("mediafire", "https://mediafire.example/file"),
        ("pixeldrain", "https://pixeldrain.example/file"),
        ("main", "https://getcomics.org/dls/main"),
    ],
)
@pytest.mark.parametrize("label", ["HD-Digital", "HD-Upscaled"])
def test_hd_only_post_uses_the_first_mirror_when_upscaled_is_not_preferred(
    tmp_path, monkeypatch, label, first, expected
):
    html = _info(label) + MAIN + MIRROR + MEGA + MEDIAFIRE + PIXELDRAIN
    order = [first] + [mirror for mirror in DEFAULT_ORDER if mirror != first]

    result, queued = _parse(tmp_path, monkeypatch, html, order, prefer_upscaled=False)

    assert result == {"success": True}
    assert [link["links"] for link in queued] == [expected]


def test_sd_link_on_a_later_mirror_beats_an_hd_link_when_upscaled_is_not_preferred(tmp_path, monkeypatch):
    sd = _button("PixelDrain Link", "https://pixeldrain.example/sd")
    html = _section("HD-Digital", MEGA, MAIN) + _section("SD-Digital", sd)

    result, queued = _parse(tmp_path, monkeypatch, html, DEFAULT_ORDER, prefer_upscaled=False)

    assert result == {"success": True}
    assert [link["links"] for link in queued] == ["https://pixeldrain.example/sd"]


@pytest.mark.parametrize(
    "prefer_upscaled, expected",
    [(False, "https://getcomics.org/dls/digital"), (True, "https://getcomics.org/dls/upscaled")],
)
def test_quality_order_when_only_hd_mirror_downloads_are_left(tmp_path, monkeypatch, prefer_upscaled, expected):
    html = _section("HD-Upscaled", _button("Mirror Download", "https://getcomics.org/dls/upscaled")) + _section(
        "HD-Digital", _button("Mirror Download", "https://getcomics.org/dls/digital")
    )

    result, queued = _parse(tmp_path, monkeypatch, html, DEFAULT_ORDER, prefer_upscaled=prefer_upscaled)

    assert result == {"success": True}
    assert [link["links"] for link in queued] == [expected]


def test_mirror_order_comes_before_hd_quality(tmp_path, monkeypatch):
    html = _section("HD-Upscaled", MEGA) + _section("HD-Digital", PIXELDRAIN)

    result, queued = _parse(tmp_path, monkeypatch, html, DEFAULT_ORDER, prefer_upscaled=False)

    assert result == {"success": True}
    assert [link["links"] for link in queued] == ["https://mega.example/file"]


@pytest.mark.parametrize(
    "extra, expected",
    [
        pytest.param(
            '<a href="https://pixeldrain.example/file">Pixeldrain</a>', "https://mega.example/file", id="link"
        ),
        pytest.param("<span>Soon</span>", "https://mega.example/file", id="no-link"),
    ],
)
def test_a_button_without_a_title_does_not_end_the_grab(tmp_path, monkeypatch, extra, expected):
    plain = '<p style="text-align: center;"><div class="aio-pulse">%s</div></p>' % extra

    result, queued = _parse(tmp_path, monkeypatch, INFO + plain + MEGA, ["mega", "pixeldrain", "mediafire", "main"])

    assert result == {"success": True}
    assert [link["links"] for link in queued] == [expected]


def test_a_button_without_a_title_is_read_by_its_text(tmp_path, monkeypatch):
    plain = '<p style="text-align: center;"><div class="aio-pulse"><a href="https://getcomics.org/dls/main">Download Now</a></div></p>'

    result, queued = _parse(tmp_path, monkeypatch, INFO + plain, ["main", "mega", "mediafire", "pixeldrain"])

    assert result == {"success": True}
    assert [link["links"] for link in queued] == ["https://getcomics.org/dls/main"]
