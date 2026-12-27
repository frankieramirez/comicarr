#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A stopped import or an unreachable-at-boot download is retried while running.

Before, both waited for the next restart: a stopped post-processing claim made
every later attempt a duplicate, and a row whose downloader was down during
startup replay was in no monitor queue.
"""

import datetime
import json
import threading
import types

import pytest
from sqlalchemy import insert, select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import metadata, pipeline_journal
from comicarr.app.downloads import (
    inflight_sweep,
    journal,
    postprocess_pipeline,
    postprocessing,
    recovery,
    recovery_classify,
    sab_reconcile,
)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        types.SimpleNamespace(
            HIGHCOUNT=0,
            MANUAL_PP_FOLDER=str(tmp_path),
            POST_PROCESSING=True,
            FILE_OPTS="move",
            ENABLE_META=False,
            IGNORE_SEARCH_WORDS=[],
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(runtime.current(), "api_lock", threading.Lock(), raising=False)
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    yield tmp_path
    shutdown_engine()


def _row(key):
    with get_engine().connect() as conn:
        result = conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == key)).fetchone()
    return dict(result._mapping) if result else None


def _payload(key):
    return json.loads(_row(key)["payload_json"])


def _insert(key, stage, payload, updated="2026-09-05 00:00:00", **fields):
    with get_engine().begin() as conn:
        conn.execute(
            insert(pipeline_journal).values(
                release_key=key,
                stage=stage,
                stage_rank=journal.stage_rank(stage),
                issueid="I1",
                payload_json=json.dumps(payload),
                updated_date=updated,
                **fields,
            )
        )


def _stopped_payload(tmp_path, **extra):
    payload = {
        "issueid": "I1",
        "comicid": "C1",
        "nzb_name": "Saga.001.cbz",
        "nzb_folder": str(tmp_path),
        "failed": False,
        "apicall": True,
        "ddl": False,
        "fail_detail": "postprocess_stopped",
    }
    payload.update(extra)
    return payload


def _item(tmp_path, key):
    return {
        "nzb_name": "Saga.001.cbz",
        "nzb_folder": str(tmp_path),
        "issueid": "I1",
        "comicid": "C1",
        "failed": False,
        "apicall": True,
        "ddl": False,
        "download_info": None,
        "source": "queued",
        "journal_release_key": key,
    }


def test_run_reclaims_a_stopped_claim_instead_of_calling_it_a_duplicate(monkeypatch, tmp_path):
    key = "stopped-release"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path))
    calls = []
    monkeypatch.setattr(postprocessing, "_execute", lambda item: calls.append(item))

    result = postprocessing.run(_item(tmp_path, key))

    assert result.status == "processed"
    assert len(calls) == 1
    assert _payload(key)["recovery_count"] == 1


def test_run_still_refuses_a_claim_that_did_not_stop(monkeypatch, tmp_path):
    key = "running-release"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path, fail_detail="postprocess_unfinished"))
    calls = []
    monkeypatch.setattr(postprocessing, "_execute", lambda item: calls.append(item))

    assert postprocessing.run(_item(tmp_path, key)).status == "duplicate"
    assert calls == []


def test_run_sends_a_stopped_claim_to_manual_review_once_the_bound_is_spent(monkeypatch, tmp_path):
    from comicarr.app.acquisition.runs import MAX_RECOVERY_ATTEMPTS

    key = "exhausted-release"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path, recovery_count=MAX_RECOVERY_ATTEMPTS))
    calls = []
    monkeypatch.setattr(postprocessing, "_execute", lambda item: calls.append(item))

    result = postprocessing.run(_item(tmp_path, key))

    assert result.status == "failed"
    assert calls == []
    assert _row(key)["stage"] == journal.MANUAL_REVIEW


def test_sweep_redrives_a_stopped_import_after_the_disk_is_freed(monkeypatch, tmp_path):
    key = "disk-full-release"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path))
    outcomes = iter([[{"mode": "stop"}], None])

    def process(request, *, match, deps):
        return next(outcomes)

    monkeypatch.setattr(postprocess_pipeline, "process_download", process)
    later = datetime.datetime(2026, 9, 5, 1, 0, 0)

    first = inflight_sweep.sweep(now=later)
    assert first["redriven"] == 1
    assert _payload(key)["recovery_count"] == 1

    # Backoff doubles: a pass ten minutes after the second attempt waits.
    updated = datetime.datetime.strptime(_row(key)["updated_date"], "%Y-%m-%d %H:%M:%S")
    assert inflight_sweep.sweep(now=updated + datetime.timedelta(minutes=10))["redriven"] == 0
    assert inflight_sweep.sweep(now=updated + datetime.timedelta(minutes=21))["redriven"] == 1


def test_sweep_waits_out_the_backoff_for_a_fresh_stop(monkeypatch, tmp_path):
    key = "fresh-stop"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path), updated="2026-09-05 00:55:00")
    monkeypatch.setattr(postprocessing, "recover", lambda k: pytest.fail("not due yet"))

    summary = inflight_sweep.sweep(now=datetime.datetime(2026, 9, 5, 1, 0, 0))

    assert summary == {"stopped": 1, "redriven": 0, "rechecked": 0}


def test_sweep_does_nothing_while_post_processing_is_off(monkeypatch, tmp_path):
    runtime.current().config.POST_PROCESSING = False
    _insert("off", journal.POST_PROCESSING, _stopped_payload(tmp_path))
    monkeypatch.setattr(postprocessing, "recover", lambda k: pytest.fail("post-processing is off"))

    assert inflight_sweep.sweep()["redriven"] == 0


def test_unreachable_torrent_at_boot_is_flagged_then_resumed_by_the_sweep(monkeypatch, tmp_path):
    key = "torrent-release"
    _insert(
        key,
        journal.SNATCHED,
        {"issueid": "I1", "comicid": "C1", "hash": "abc123"},
        downloader_type="torrent",
        hash="abc123",
    )
    verdicts = iter(
        [
            {"verdict": recovery_classify.UNKNOWN, "raw_state": "unreachable"},
            {"verdict": recovery_classify.STILL, "raw_state": "downloading"},
        ]
    )
    monkeypatch.setattr(recovery_classify, "has_done_signal", lambda row: False)
    monkeypatch.setattr(recovery_classify, "classify_details", lambda row, **kw: next(verdicts))
    queued = []
    monkeypatch.setattr(runtime.current(), "snatched_queue", types.SimpleNamespace(put=queued.append), raising=False)

    assert recovery._resolve_row(_row(key)) == "unknown-unchanged"
    assert _payload(key)[recovery.RECHECK_FLAG] is True
    assert queued == []

    summary = inflight_sweep.sweep()

    assert summary["rechecked"] == 1
    assert len(queued) == 1
    assert _payload(key)[recovery.RECHECK_FLAG] is False
    # Back on the monitor queue: the next pass leaves it alone.
    assert inflight_sweep.sweep()["rechecked"] == 0


def test_a_flagged_row_resumed_at_startup_is_not_queued_again_by_the_sweep(monkeypatch):
    key = "flagged-torrent"
    _insert(
        key,
        journal.SNATCHED,
        {"issueid": "I1", "comicid": "C1", "hash": "abc123", recovery.RECHECK_FLAG: True},
        downloader_type="qbittorrent",
        hash="abc123",
    )
    monkeypatch.setattr(recovery_classify, "has_done_signal", lambda row: False)
    monkeypatch.setattr(
        recovery_classify,
        "classify_details",
        lambda row, **kw: {"verdict": recovery_classify.STILL, "raw_state": "still"},
    )
    queued = []
    monkeypatch.setattr(runtime.current(), "snatched_queue", types.SimpleNamespace(put=queued.append), raising=False)

    assert recovery.replay_pipeline()["actions"] == {"still-reenqueued": 1}
    assert _payload(key)[recovery.RECHECK_FLAG] is False

    assert inflight_sweep.sweep()["rechecked"] == 0
    assert len(queued) == 1


def test_a_recheck_that_fails_the_row_and_then_raises_leaves_it_failed(monkeypatch):
    key = "failed-then-raised"
    payload = {"issueid": "I1", "comicid": "C1", "hash": "abc123", recovery.RECHECK_FLAG: True}
    _insert(key, journal.SNATCHED, payload, downloader_type="torrent", hash="abc123")

    def fail_the_row_then_raise(row, probes=None):
        journal.mark_failed(key, "download_gone")
        raise RuntimeError("reconciliation broke")

    monkeypatch.setattr(recovery, "_resolve_row", fail_the_row_then_raise)

    assert recovery.replay_pipeline()["actions"] == {"error": 1}

    assert _row(key)["stage"] == journal.FAILED
    assert _row(key)["fail_reason"] == "download_gone"
    assert _payload(key)["hash"] == "abc123"


def test_a_failure_recorded_while_startup_clears_the_flag_is_kept(monkeypatch):
    key = "failed-meanwhile"
    payload = {"issueid": "I1", "comicid": "C1", "hash": "abc123", recovery.RECHECK_FLAG: True}
    _insert(key, journal.SNATCHED, payload, downloader_type="qbittorrent", hash="abc123")
    prior_context = journal._prior_context

    def fail_the_row_first(conn, release_key):
        monkeypatch.setattr(journal, "_prior_context", prior_context)
        journal.mark_failed(key, "download_gone")
        return prior_context(conn, release_key)

    monkeypatch.setattr(journal, "_prior_context", fail_the_row_first)

    assert recovery.replay_pipeline()["actions"] == {"skip-terminal": 1}

    assert _row(key)["stage"] == journal.FAILED
    assert _row(key)["fail_reason"] == "download_gone"
    assert _row(key)["hash"] == "abc123"


def test_a_recheck_that_raises_is_tried_again_on_the_next_pass(monkeypatch):
    key = "probe-raises"
    _insert(key, journal.SNATCHED, {"issueid": "I1", recovery.RECHECK_FLAG: True}, downloader_type="torrent")

    def fail(row, probes=None):
        raise RuntimeError("probe broke")

    monkeypatch.setattr(recovery, "_resolve_row", fail)
    assert inflight_sweep.sweep()["rechecked"] == 0
    assert _payload(key)[recovery.RECHECK_FLAG] is True

    monkeypatch.setattr(recovery, "_resolve_row", lambda row, probes=None: "still-reenqueued")
    assert inflight_sweep.sweep()["rechecked"] == 1
    assert _payload(key)[recovery.RECHECK_FLAG] is False


def test_activity_offers_retry_for_a_stopped_import_from_any_client(tmp_path):
    key = "torrent-stop"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path), downloader_type="torrent")
    row = _row(key)

    assert sab_reconcile.retry_postprocess_eligible(row, json.loads(row["payload_json"])) is True


def test_operator_retry_queues_a_stopped_import(monkeypatch, tmp_path):
    key = "retry-stop"
    _insert(key, journal.POST_PROCESSING, _stopped_payload(tmp_path))
    queued = []
    monkeypatch.setattr(runtime.current(), "pp_queue", types.SimpleNamespace(put=queued.append), raising=False)

    result = sab_reconcile.retry_postprocess(key)

    assert result["action"] == "enqueued"
    assert queued[0]["journal_release_key"] == key
