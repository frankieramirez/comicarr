#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A MangaDex ID or link finds its series, and a search names the provider it asked (#1821)."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from comicarr.app.core import runtime
from comicarr.app.manga import mangadex, myanimelist
from comicarr.app.search import mb, service

ID = "a1b2c3d4-0000-4000-8000-1234567890ab"


@pytest.mark.parametrize(
    "text",
    [
        ID,
        ID.upper(),
        "md-" + ID,
        "https://mangadex.org/title/%s/example-series" % ID,
        " mangadex.org/title/%s?tab=art " % ID,
    ],
)
def test_an_id_or_a_link_is_looked_up_by_id(text, monkeypatch):
    asked = []
    monkeypatch.setattr(runtime.current(), "config", MagicMock(MANGADEX_ENABLED=True))
    monkeypatch.setattr(mangadex, "listLibrary", lambda: {})
    monkeypatch.setattr(mangadex, "_make_request", lambda path, params=None, **kwargs: asked.append(params))

    mangadex.search_manga(text)

    assert asked[0]["ids[]"] == [ID]
    assert "title" not in asked[0]


@pytest.mark.parametrize("text", ["Example Series", ID + "0", "https://evil.test/title/" + ID, "", None])
def test_other_text_is_no_id(text):
    assert mangadex.id_from(text) is None


@pytest.fixture
def ctx(monkeypatch):
    def answer(name):
        return lambda *args, **kwargs: {"results": [], "pagination": {"total": 0}, "from": name}

    monkeypatch.setattr(mangadex, "search_manga", answer("mangadex"))
    monkeypatch.setattr(myanimelist, "search_manga", answer("myanimelist"))
    return SimpleNamespace(config=SimpleNamespace(MANGADEX_ENABLED=True, MAL_ENABLED=True, MAL_CLIENT_ID="id"))


@pytest.mark.parametrize("text, provider", [("Example Series", "myanimelist"), (ID, "mangadex")])
def test_a_manga_search_names_the_provider_it_asked(ctx, text, provider):
    found = service.find_manga(ctx, text)

    assert (found["from"], found["searched"]) == (provider, provider)


@pytest.mark.parametrize("use_metron, provider", [(True, "metron"), (False, "comicvine")])
def test_a_comic_search_names_the_provider_it_asked(ctx, monkeypatch, use_metron, provider):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(USE_METRON_SEARCH=use_metron))
    monkeypatch.setattr(runtime.current(), "metron_api", object())
    monkeypatch.setattr(mb, "findComic", lambda *args, **kwargs: {"results": []})

    assert service.find_comic(ctx, "Example")["searched"] == provider
