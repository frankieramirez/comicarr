#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A share that stopped answering keeps the pages that look at it waiting, and nothing else."""

import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from comicarr.app.core.context import AppContext, get_context
from comicarr.app.core.security import require_session
from comicarr.app.search import router as search_router
from comicarr.app.search import service as search_service
from comicarr.app.series import router as series_router
from comicarr.app.series import service as series_service

DETAIL = {"comic": [{"ComicID": "1"}], "issues": []}
SERIES = ("/api/series/1", series_service, "get_comic_detail", DETAIL)
HEALTH = ("/api/search/health", search_service, "get_health", {"routes": {}})


@pytest.fixture
def client(monkeypatch):
    for _path, module, function, answer in (SERIES, HEALTH):
        monkeypatch.setattr(module, function, lambda *_args, answer=answer: answer)
    monkeypatch.setattr(series_service, "list_comic_names", lambda _ctx: [])
    app = FastAPI()
    app.include_router(series_router.router)
    app.include_router(search_router.router)
    app.dependency_overrides[require_session] = lambda: "alice"
    app.dependency_overrides[get_context] = lambda: AppContext(config=SimpleNamespace())
    # One event loop for every request, as in the running app: worker threads are counted per loop.
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(("dead", "alive"), [(SERIES, HEALTH), (HEALTH, SERIES)], ids=["series page", "health"])
def test_reads_stuck_on_a_dead_share_leave_other_requests_running(client, monkeypatch, dead, alive):
    """More stuck reads than there are worker threads."""
    path, module, function, answer = dead
    share_is_back = threading.Event()
    all_threads_stuck = threading.Semaphore(0)

    def hang(*_args):
        all_threads_stuck.release()
        share_is_back.wait(60)
        return answer

    monkeypatch.setattr(module, function, hang)
    stuck = []
    waiting = [threading.Thread(target=lambda: stuck.append(client.get(path).json())) for _ in range(60)]
    for thread in waiting:
        thread.start()
    try:
        for _ in range(40):
            assert all_threads_stuck.acquire(timeout=20)
        done = []
        others = threading.Thread(
            target=lambda: done.extend(client.get(url).json() for url in ("/api/series/names", alive[0]))
        )
        others.start()
        others.join(10)
        assert done == [[], alive[3]]
    finally:
        share_is_back.set()
        for thread in waiting:
            thread.join(20)
    assert stuck == [answer] * 60
