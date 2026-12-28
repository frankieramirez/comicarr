#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Library-sized answers are encoded off the event loop, with the bytes FastAPI would send."""

import asyncio
import datetime
import enum
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy.engine.result import SimpleResultMetaData
from sqlalchemy.engine.row import Row

from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.responses import LargeJSONResponse
from comicarr.app.downloads import service as downloads_service
from comicarr.app.downloads.router import router as downloads_router
from comicarr.app.series import queries as series_queries
from comicarr.app.series import service as series_service
from comicarr.app.series.router import router as series_router


class _Tone(str, enum.Enum):
    WARM = "warm"


class _Level(enum.IntEnum):
    HIGH = 3


def _row_mapping():
    metadata = SimpleResultMetaData(["ComicID", "Have"])
    return Row(metadata, None, metadata._key_to_index, ("1", 2))._mapping


class _EncodeProbe:
    """Records whether it is turned into JSON on the event loop."""

    def __init__(self):
        self.on_event_loop = []

    def __iter__(self):
        try:
            asyncio.get_running_loop()
            self.on_event_loop.append(True)
        except RuntimeError:
            self.on_event_loop.append(False)
        return iter([("probe", 1)])


ROUTES = [
    ("/api/series", series_service, "list_comics"),
    ("/api/series/1", series_service, "get_comic_detail"),
    ("/api/wanted", series_service, "get_wanted"),
    ("/api/watchlist", series_service, "havetotals"),
    ("/api/comics", series_queries, "list_comics_full"),
    ("/api/comic/1/issues", series_queries, "get_issues_full"),
    ("/api/downloads/history", downloads_service, "get_history"),
]


@pytest.fixture
def client():
    app = FastAPI()
    for router in (series_router, downloads_router):
        app.include_router(router)
        for route in router.routes:
            for dependency in route.dependencies:
                app.dependency_overrides[dependency.dependency] = lambda: "alice"
    app.dependency_overrides[get_context] = lambda: AppContext(config=SimpleNamespace())
    return TestClient(app)


@pytest.mark.parametrize(("path", "module", "function"), ROUTES)
def test_library_sized_answers_are_encoded_off_the_event_loop(client, monkeypatch, path, module, function):
    probe = _EncodeProbe()
    monkeypatch.setattr(module, function, lambda *_args, **_kwargs: {"comic": [{"ComicID": "1"}], "value": probe})

    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.content == b'{"comic":[{"ComicID":"1"}],"value":{"probe":1}}'
    assert probe.on_event_loop == [False]


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"none": None, "yes": True, "int": 10**20, "float": 1e-07, "big": 1e16, "text": 'Müller 日本 \u2028 "\\\n'},
        {1: "int key", None: "null key", 1.5: "float key", False: "bool key"},
        {"sum": Decimal("5"), "ratio": Decimal("1.50")},
        {"at": datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.timezone.utc), "day": datetime.date(2026, 1, 2)},
        {"took": datetime.timedelta(seconds=90), "id": uuid.UUID(int=1), "raw": b"ab"},
        {"tuple": (1, 2), "set": {1}, "tone": _Tone.WARM, "level": _Level.HIGH},
        [_row_mapping()],
    ],
)
def test_bytes_and_headers_match_what_fastapi_sends(value):
    expected = JSONResponse(jsonable_encoder(value))
    actual = LargeJSONResponse(value)

    assert actual.body == expected.body
    assert actual.raw_headers == expected.raw_headers


@pytest.mark.parametrize("value", [float("nan"), float("inf"), b"\xff", "\ud800"])
def test_values_fastapi_refuses_are_still_refused(value):
    with pytest.raises(ValueError):
        JSONResponse(jsonable_encoder({"value": value}))
    with pytest.raises(ValueError):
        LargeJSONResponse({"value": value})
