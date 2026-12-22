#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""With the GetComics server first in the mirror order, a post without a usable
main link falls through to the next mirror instead of failing."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads.getcomics import GC

INFO = (
    '<p style="text-align: center;">Example Series HD-Digital<br/>'
    "<strong>Language :</strong> English | <strong>Year :</strong> 2025 | "
    "<strong>Size :</strong> 50 MB</p>"
)


def _button(title, href):
    return '<p style="text-align: center;"><div class="aio-pulse"><a title="%s" href="%s">%s</a></div></p>' % (
        title,
        href,
        title,
    )


MAIN = _button("Download Now", "https://getcomics.org/dls/main")
MEGA = _button("Mega Link", "https://mega.example/file")
PIXELDRAIN = _button("PixelDrain Link", "https://pixeldrain.example/file")


def _parse(tmp_path, monkeypatch, html, order, link_type_failure=None):
    cache = tmp_path / "html_cache"
    cache.mkdir()
    (cache / "getcomics-post.html").write_text(html, encoding="utf-8")
    config = SimpleNamespace(
        CACHE_DIR=str(tmp_path),
        DDL_PRIORITY_ORDER=order,
        DDL_PREFER_UPSCALED=True,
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
