#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""An OPDS reader that asks for an issue Comicarr has no file of gets "not found"."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert

from comicarr.app.core import db, runtime
from comicarr.app.core.context import get_context
from comicarr.app.core.security import require_opds_auth
from comicarr.app.core.tables import annuals, comics, issues, metadata
from comicarr.app.opds import router as opds_router


@pytest.fixture
def reader(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(), raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(comics).values(ComicID="1", ComicName="Example", ComicLocation=str(tmp_path)))
        conn.execute(insert(comics).values(ComicID="2", ComicName="No Folder", ComicLocation=None))
        conn.execute(insert(issues).values(IssueID="wanted", ComicID="1", Location=None))
        conn.execute(insert(issues).values(IssueID="no-folder", ComicID="2", Location="Example 001.cbz"))
        conn.execute(insert(annuals).values(IssueID="annual", ComicID="1", Location=None))
    app = FastAPI()
    app.include_router(opds_router.router)
    app.dependency_overrides[require_opds_auth] = lambda: None
    app.dependency_overrides[get_context] = lambda: None
    yield TestClient(app)
    db.shutdown_engine()


@pytest.mark.parametrize("issue_id", ["wanted", "no-folder", "annual"])
@pytest.mark.parametrize("path", ["/opds/issues/%s", "/opds/stream/%s?page=0&width=100"])
def test_an_issue_without_a_file_is_not_found(reader, issue_id, path):
    answer = reader.get(path % issue_id)

    assert "Issue Not Found" in answer.text
