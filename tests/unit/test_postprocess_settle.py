#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Which files post-processing waits for before it imports them, and how long.

A file that something else may still be writing is left alone until ten seconds
after its last change. A direct download is not: Comicarr wrote and closed it.
"""

import os
import queue
import threading
import time

import pytest

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.downloads import journal, postprocess_match, postprocessing, service
from tests.fakes import pipeline

TAGGED = "Absolute Batman 001 (2024)[__%s__].cbz" % pipeline.ISSUE_ID
# Built once: a zip records the time it was made.
ARCHIVE = pipeline.comic_archive()


class Clock:
    """The matcher's clock. Sleeping moves it on and lets a writer do more work."""

    def __init__(self):
        self.ahead = 0.0
        self.slept = []
        self.woke = None
        self.while_asleep = lambda: None

    def time(self):
        return time.time() + self.ahead

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.ahead += seconds
        self.woke = self.time()
        self.while_asleep()


def _age_when_woken(clock, path):
    """How old the file was when the wait ended, however long the steps before the wait took."""
    return clock.woke - path.stat().st_mtime


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(postprocess_match, "time", clock)
    return clock


@pytest.fixture
def library(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
            DDL_LOCATION=str(tmp_path / "downloads"),
            CHECK_FOLDER=str(tmp_path / "downloads"),
            FILE_OPTS="copy",
            ENABLE_META=False,
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(runtime.current(), "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(runtime.current(), "pp_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "api_lock", threading.Lock(), raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    series_root = tmp_path / "library" / "Absolute Batman (2024)"
    series_root.mkdir(parents=True)
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.comic_series_row(series_root)))
        conn.execute(issues.insert().values(**{**pipeline.comic_issue_row(), "Status": "Snatched"}))
    yield series_root
    db.shutdown_engine()


def _write_now(path, content=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ARCHIVE if content is None else content)
    return path


def _owned(series_root):
    return [path.read_bytes() for path in series_root.iterdir()]


def _command(path, **values):
    return {
        "nzb_name": path.name,
        "nzb_folder": str(path),
        "issueid": pipeline.ISSUE_ID,
        "comicid": pipeline.COMIC_ID,
        "failed": False,
        "apicall": True,
        **values,
    }


def _direct_download(path):
    """The request the direct-download worker queues."""
    return _command(
        path,
        ddl=True,
        download_info={"provider": "DDL", "id": "g1"},
        journal_release_key="%s|DDL|g1" % pipeline.ISSUE_ID,
    )


def test_a_direct_download_is_imported_without_a_wait(tmp_path, library, clock):
    path = _write_now(tmp_path / "downloads" / TAGGED)

    result = postprocessing.run(_direct_download(path))

    assert result.outcome == "completed"
    assert _owned(library) == [ARCHIVE]
    assert clock.slept == []


def test_a_direct_download_continued_after_a_restart_is_imported_without_a_wait(tmp_path, library, clock):
    item = _direct_download(_write_now(tmp_path / "downloads" / TAGGED))
    key = item["journal_release_key"]
    journal.record_transition(key, journal.POST_PROCESSING, payload=item, issueid=item["issueid"], provider="DDL")

    result = postprocessing.recover(key)

    assert result.outcome == "completed"
    assert _owned(library) == [ARCHIVE]
    assert clock.slept == []


def _from_a_client(path):
    return _command(
        path.parent,
        ddl=False,
        download_info={"provider": "indexer", "id": "n1"},
        journal_release_key="%s|indexer|n1" % pipeline.ISSUE_ID,
    )


def _from_the_process_endpoint(path):
    service.force_process(path.name, str(path.parent), issueid=pipeline.ISSUE_ID, comicid=pipeline.COMIC_ID, ddl=True)
    return runtime.current().pp_queue.get_nowait()


def _from_a_needs_attention_import(path):
    from comicarr.app.attention._resolution import _RuntimeResolutionEffects

    item = _command(path, ddl=True, provider="DDL", attention_release_key="%s|DDL|g1" % pipeline.ISSUE_ID)
    assert _RuntimeResolutionEffects(None).enqueue_import(item)["success"]
    return runtime.current().pp_queue.get_nowait()


def _from_a_folder_scan(path):
    return {"nzb_name": "Manual Run", "nzb_folder": str(path.parent), "source": "monitor"}


@pytest.mark.parametrize(
    "request_for",
    [_from_a_client, _from_the_process_endpoint, _from_a_needs_attention_import, _from_a_folder_scan],
)
def test_a_new_file_from_anywhere_else_waits_ten_seconds(tmp_path, library, clock, request_for):
    path = _write_now(tmp_path / "downloads" / "job" / pipeline.FILENAME)

    result = postprocessing.run(request_for(path))

    assert result.outcome == "completed"
    assert _owned(library) == [ARCHIVE]
    assert len(clock.slept) == 1
    assert _age_when_woken(clock, path) == pytest.approx(10, abs=0.5)


@pytest.mark.parametrize("name", [pipeline.FILENAME, TAGGED])
def test_a_half_written_archive_in_a_monitored_folder_is_not_imported(tmp_path, library, clock, name):
    path = _write_now(tmp_path / "downloads" / name, ARCHIVE[: len(ARCHIVE) // 2])

    postprocessing.run(_from_a_folder_scan(path))

    assert _owned(library) == []
    assert path.read_bytes() == ARCHIVE[: len(ARCHIVE) // 2]

    path.write_bytes(ARCHIVE)
    postprocessing.run(_from_a_folder_scan(path))

    assert _owned(library) == [ARCHIVE]


def test_a_pdf_still_growing_in_a_monitored_folder_is_imported_once_whole(tmp_path, library, clock):
    """The archive check passes any PDF, so only the wait protects this one."""
    pages = [b"%PDF-1.7\n", b"page 1\n", b"page 2\n", b"%%EOF\n"]
    path = _write_now(tmp_path / "downloads" / "Absolute Batman 001 (2024).pdf", pages[0])
    left = pages[1:]

    def write_a_page():
        if left:
            with path.open("ab") as copy:
                copy.write(left.pop(0))
            os.utime(path, (clock.time(), clock.time()))

    clock.while_asleep = write_a_page

    postprocessing.run(_from_a_folder_scan(path))

    assert _owned(library) == [b"".join(pages)]


@pytest.mark.parametrize("age", [0.1, 4, 9.5])
def test_the_wait_lasts_only_until_the_file_is_ten_seconds_old(tmp_path, clock, age):
    path = _write_now(tmp_path / "new.cbz")
    clock.ahead = age

    postprocess_match.wait_until_settled(str(path))

    assert len(clock.slept) == 1
    assert _age_when_woken(clock, path) == pytest.approx(10, abs=0.3)


@pytest.mark.parametrize("age", [-60, 10.1])
def test_an_old_or_future_file_is_not_waited_for(tmp_path, clock, age):
    path = _write_now(tmp_path / "new.cbz")
    clock.ahead = age

    postprocess_match.wait_until_settled(str(path))

    assert clock.slept == []
