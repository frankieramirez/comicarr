#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Tagging a whole series or many issues must not answer success when it tags nothing."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from comicarr.app.core import db, runtime
from comicarr.app.core.context import get_context
from comicarr.app.core.security import require_session
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.metadata import router, service

ISSUES = ["i1", "i2", "i3"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    config = SimpleNamespace(ANNUALS_ON=True, CV_BATCH_LIMIT_PROTECTION=True, CV_BATCH_LIMIT_THRESHOLD=2)
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert(), [{"ComicID": key, "ComicName": "Harbor", "ComicYear": "2024"} for key in "12"])
        conn.execute(issues.insert(), [{"IssueID": key, "ComicID": "1", "Location": key + ".cbz"} for key in ISSUES])
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[require_session] = lambda: "user"
    app.dependency_overrides[get_context] = lambda: SimpleNamespace(background_workers=None)
    yield TestClient(app)
    db.shutdown_engine()


@pytest.fixture
def started(monkeypatch):
    start = Mock()
    monkeypatch.setattr(service, "start_background_thread", start)
    return start


def _post(client, kind, body):
    (path,) = [route.path for route in router.router.routes if route.path.endswith("/metatag/" + kind)]
    return client.post(path, json=body)


@pytest.mark.parametrize("kind", ["bulk", "group"])
def test_more_files_than_the_limit_are_refused_with_the_reason(client, started, kind):
    answer = _post(client, kind, {"comic_id": "1", "issue_ids": ISSUES})

    assert answer.status_code == 409
    assert "Tagging 3 files at once" in answer.json()["detail"]
    assert "up to 2 issues" in answer.json()["detail"]
    assert not started.called


@pytest.mark.parametrize("kind", ["bulk", "group"])
@pytest.mark.parametrize(("comic_id", "reason"), [("2", "no files to tag"), ("9", "no longer in the library")])
def test_nothing_to_tag_is_not_a_success(client, started, kind, comic_id, reason):
    answer = _post(client, kind, {"comic_id": comic_id, "issue_ids": ISSUES})

    assert answer.status_code == 409
    assert reason in answer.json()["detail"]
    assert not started.called


def test_the_chosen_files_are_tagged(client, started):
    assert _post(client, "bulk", {"comic_id": "1", "issue_ids": ["i1", "i3"]}).status_code == 200

    comicinfo, files = started.call_args.kwargs["args"]
    assert comicinfo == {"ComicID": "1", "ComicName": "Harbor", "ComicYear": "2024"}
    assert [file["IssueID"] for file in files] == ["i1", "i3"]


@pytest.mark.parametrize("path", ["bulk", "group"])
def test_an_unexpected_error_is_not_shown_to_the_browser(monkeypatch, path):
    def broken(*_args, **_kwargs):
        raise RuntimeError("/secret/path leaked")

    monkeypatch.setattr(service, "_do_%s_metatag" % path, broken)
    ctx = SimpleNamespace(background_workers=None)
    result = service.bulk_metatag(ctx, "1", ["2"]) if path == "bulk" else service.group_metatag(ctx, "1")

    assert result == {"success": False, "error": service._TAGGING_FAILED}
