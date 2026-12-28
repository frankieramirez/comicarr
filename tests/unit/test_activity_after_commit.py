#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A journal write inside its caller's transaction is announced once that has committed.

An open page learns of a grab or an import only from the ``activity`` event, so a
caller that commits the row and never publishes it leaves the page stale.
"""

from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import activity_events, comics, issues, metadata, nzblog
from comicarr.app.downloads import _postprocess_completion, journal, postprocessing, service
from comicarr.app.downloads.postprocess_pipeline import PostProcessContext

KEY = "901|SAB|x"


@pytest.fixture
def published(tmp_path, monkeypatch):
    """``(activity, status)`` of each event, and whether its row was durable when it went out."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(POST_PROCESSING=True))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(comics).values(ComicID="42", ComicName="Saga"))
        conn.execute(insert(issues).values(IssueID="901", ComicID="42", ComicName="Saga", Issue_Number="1"))
        conn.execute(insert(nzblog).values(IssueID="901", PROVIDER="SAB", NZBName="x"))
    events = []

    def publish(_event_type, payload):
        with engine.connect() as other:
            row = other.execute(
                select(activity_events.c.event_id).where(activity_events.c.event_id == payload["event_id"])
            ).first()
        events.append((payload["activity"], payload["status"], payload["parent_series_id"], row is not None))
        return True

    monkeypatch.setattr(
        "comicarr.app.activity.events.get_runtime_if_initialized",
        lambda: SimpleNamespace(event_bus=SimpleNamespace(publish_sync=publish)),
    )
    yield events
    db.shutdown_engine()


def _context():
    return PostProcessContext(
        issue_id="901",
        issue_arc_id=None,
        comic_id="42",
        nzb_name="x",
        nzb_folder="/downloads/x",
        api_call=True,
        ddl=False,
        canonical_release_key=KEY,
        log_module="[TEST]",
    )


def _ddl_item():
    return {"id": "ddl-1", "issueid": "901", "comicid": "42", "series": "Saga", "filename": "Saga 001.cbz"}


def test_a_finished_import_is_announced(published):
    journal.record_transition(KEY, journal.POST_PROCESSING, issueid="901")
    published.clear()

    assert _postprocess_completion.complete(_context(), issue_id="901", anchor_ids=("901",)).recorded

    assert published == [("import", "succeeded", "42", True)]


def test_an_import_that_was_already_finished_stays_silent(published):
    _postprocess_completion.complete(_context(), issue_id="901")
    published.clear()

    assert not _postprocess_completion.complete(_context(), issue_id="901").recorded

    assert published == []


def test_an_import_that_rolled_back_is_not_announced(published, monkeypatch):
    write = journal.record_transition

    def write_then_fail(*args, **kwargs):
        write(*args, **kwargs)
        raise RuntimeError("disk full")

    monkeypatch.setattr(_postprocess_completion._JOURNAL_STAGE._journal, "record_transition", write_then_fail)

    with pytest.raises(RuntimeError):
        _postprocess_completion.complete(_context(), issue_id="901")

    assert published == []


def test_a_recovered_import_is_announced(published):
    journal.record_transition(KEY, journal.MOVED, issueid="901")
    published.clear()

    _postprocess_completion.finish_obligation(KEY, {"issueid": "901", "provider": "SAB"}, {"mode": "want"})

    assert published == [("import", "succeeded", "42", True)]


def test_a_finished_direct_download_is_announced(published, monkeypatch):
    queued = []
    monkeypatch.setattr(runtime.current(), "pp_queue", SimpleNamespace(put=lambda item: queued.append(len(published))))
    monkeypatch.setattr(service, "check_file_condition", lambda path: {"status": True})

    assert service._finalize_ddl_download(
        _ddl_item(), {"success": True, "filename": "Saga 001.cbz", "path": "/downloads/Saga 001.cbz"}, KEY
    )

    assert published == [("download", "succeeded", "42", True)]
    assert queued == [1], "the download is announced before its import can start"


def test_an_import_that_is_tried_again_is_announced(published):
    journal.mark_manual_review(KEY, "no_library_match", issueid="901")
    published.clear()

    assert postprocessing._reopen_import({"issueid": "901", "comicid": "42", "nzb_name": "x"}, KEY)

    assert published == [("import", "started", "42", True)]
