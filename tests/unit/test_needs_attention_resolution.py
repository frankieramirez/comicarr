#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""#483 — needs-attention band resolution actions.

Seams under test (agreed):
  1. attention.read / journal.stamp_resolution
  3. search_issue scoped entry
  4. attention.resolve actions: retry / search-again / stop-wanting / import
  5. acquisition_repair evidence skips resolved statuses
  6. same-provider re-snatch: SNATCHED against failed wins
"""

import queue as queuelib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

import comicarr
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.attention import (
    BATCH_CAP,
    PROBLEM_STATUS,
    InvalidAttentionRequest,
    ResolutionRequest,
    resolve,
)
from comicarr.app.attention import read as read_attention
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, comics, failed, issues, metadata, pipeline_journal, storyarcs
from comicarr.app.downloads import journal, postprocessing
from comicarr.app.downloads import service as dl_service
from comicarr.app.search import service as search_service
from comicarr.app.system.acquisition_repair import RepairService


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if not hasattr(runtime.current(), "log_level") or runtime.current().log_level is None:
        monkeypatch.setattr(runtime.current(), "log_level", 0, raising=False)
    monkeypatch.setattr(runtime.current(), "provider_blocklist", {}, raising=False)
    monkeypatch.setattr(runtime.current(), "search_queue", queuelib.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "pp_queue", queuelib.Queue(), raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            FAILED_DOWNLOAD_HANDLING=True,
            FAILED_AUTO=False,
            HIGHCOUNT=0,
            DDL_LOCATION=str(tmp_path / "ddl"),
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
        ),
        raising=False,
    )
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    yield
    shutdown_engine()


def _seed_issue(*, issueid="1001", comicid="C1", status="Failed", intent=None):
    with get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID=comicid,
                ComicName="Saga",
                ComicYear="2012",
                Status="Active",
            )
        )
        conn.execute(
            issues.insert().values(
                IssueID=issueid,
                ComicID=comicid,
                ComicName="Saga",
                Issue_Number="1",
                Status=status,
                AcquisitionIntent=intent,
            )
        )


def _seed_failed_row(
    *,
    key="1001|nzbgeek",
    issueid="1001",
    provider="nzbgeek",
    status=None,
    retry_count=None,
    payload=None,
):
    journal.record_transition(
        key,
        journal.SNATCHED,
        payload=payload
        or {
            "issueid": issueid,
            "provider": provider,
            "nzbname": "Saga.001",
            "comicname": "Saga",
            "issuenumber": "1",
        },
        issueid=issueid,
        provider=provider,
        nzbname="Saga.001",
    )
    journal.mark_failed(key, "download_failed_no_auto_handling", issueid=issueid, provider=provider)
    if status is not None or retry_count is not None:
        with get_engine().begin() as conn:
            values = {}
            if status is not None:
                values["status"] = status
            if retry_count is not None:
                values["retry_count"] = retry_count
            conn.execute(pipeline_journal.update().where(pipeline_journal.c.release_key == key).values(**values))
    return key


def _seed_manual_review_row(
    *,
    key="1001|ddl",
    issueid="1001",
    provider="ddl",
    nzb_name="Saga.001.cbz",
    nzb_folder=None,
):
    payload = {
        "issueid": issueid,
        "provider": provider,
        "nzb_name": nzb_name,
        "nzbname": nzb_name,
        "nzb_folder": nzb_folder or "/tmp/pp/Saga.001",
    }
    journal.record_transition(
        key,
        journal.SNATCHED,
        payload=payload,
        issueid=issueid,
        provider=provider,
        nzbname=nzb_name,
    )
    journal.record_transition(key, journal.DOWNLOADED, payload=payload)
    journal.mark_manual_review(key, "path_unsafe", payload=payload, issueid=issueid, provider=provider)
    return key


def _issue_row(issueid="1001"):
    return db.select_one(select(issues).where(issues.c.IssueID == issueid))


def _journal_row(key):
    return journal.read_one(key)


def _attention_release_keys():
    return {member.release_key for group in read_attention().groups for member in group.members}


def _resolve(ctx, action, release_keys):
    """One operator command through the public Attention seam."""
    return resolve(ctx, ResolutionRequest(action=action, release_keys=tuple(release_keys), actor="op"))


def _resolve_one(ctx, key, action):
    report = _resolve(ctx, action, [key])
    assert len(report.results) == 1
    return report.results[0]


def _status_code(item):
    """The per-item HTTP status ``POST /api/attention/resolve`` reports."""
    return None if item.ok else PROBLEM_STATUS.get(item.problem, 500)


def _drain_pp():
    runtime.current().pp_queue.put("exit")
    dl_service.postprocess_main(runtime.current().pp_queue)


def _manual_pp_config(tmp_path, root):
    return SimpleNamespace(
        FAILED_DOWNLOAD_HANDLING=True,
        FAILED_AUTO=False,
        HIGHCOUNT=0,
        DDL_LOCATION=str(tmp_path / "ddl"),
        CACHE_DIR=str(tmp_path / "cache"),
        DESTINATION_DIR=str(tmp_path / "library"),
        MANUAL_PP_FOLDER=str(root),
    )


# ---------------------------------------------------------------------------
# 1. Band query + stamp_resolution
# ---------------------------------------------------------------------------


def test_attention_read_settled_predicate():
    _seed_issue()
    on_band = _seed_failed_row(key="1001|a")
    off_retried = _seed_failed_row(key="1001|b", status=journal.STATUS_RETRIED)
    off_ignored = _seed_failed_row(key="1001|c", status=journal.STATUS_IGNORED)
    off_imported = _seed_failed_row(key="1001|d", status=journal.STATUS_IMPORTED)
    open_key = journal.release_key("1001", "open")
    journal.record_transition(open_key, journal.SNATCHED, issueid="1001", provider="open")

    keys = _attention_release_keys()
    assert on_band in keys
    assert off_retried not in keys
    assert off_ignored not in keys
    assert off_imported not in keys
    assert open_key not in keys


def test_stamp_resolution_retried_increments_retry_count_without_stage_change():
    _seed_issue()
    key = _seed_failed_row()
    before = _journal_row(key)
    assert before["stage"] == journal.FAILED
    assert before.get("retry_count") in (None, 0)

    assert journal.stamp_resolution(key, journal.STATUS_RETRIED, increment_retry=True) is True

    after = _journal_row(key)
    assert after["stage"] == journal.FAILED
    assert after["stage_rank"] == before["stage_rank"]
    assert after["status"] == journal.STATUS_RETRIED
    assert after["retry_count"] == 1
    assert key not in _attention_release_keys()


def test_stamp_resolution_rejects_open_stage():
    key = journal.release_key("9", "p")
    journal.record_transition(key, journal.SNATCHED, issueid="9", provider="p")
    assert journal.stamp_resolution(key, journal.STATUS_IGNORED) is False
    assert _journal_row(key)["stage"] == journal.SNATCHED
    assert _journal_row(key).get("status") is None


# ---------------------------------------------------------------------------
# 6. Same-provider re-snatch (SNATCHED against failed wins)
# ---------------------------------------------------------------------------


def test_snatched_against_failed_resets_and_wins():
    """NZB/torrent snatch path writes SNATCHED, not RESERVED — must not silent-no-op."""
    key = journal.release_key("500", "nzbgeek")
    journal.record_transition(key, journal.SNATCHED, issueid="500", provider="nzbgeek")
    journal.mark_failed(key, "gone")
    journal.stamp_resolution(key, journal.STATUS_RETRIED, increment_retry=True)

    won = journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"issueid": "500", "provider": "nzbgeek", "nzbname": "retry.cbz"},
        issueid="500",
        provider="nzbgeek",
        nzbname="retry.cbz",
    )

    assert won is True
    row = _journal_row(key)
    assert row["stage"] == journal.SNATCHED
    assert row["fail_reason"] is None
    assert row.get("status") is None  # reset clears resolution stamp for new attempt


# ---------------------------------------------------------------------------
# 3. search_issue
# ---------------------------------------------------------------------------


def test_search_issue_blocked_when_no_viable_route(monkeypatch):
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {"viable_route": False, "routes": {}},
    )
    result = search_service.search_issue(ctx, "1001")
    assert result["success"] is False
    assert result["status"] == "blocked"


def test_search_issue_enqueues_when_route_ready(monkeypatch):
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {
            "viable_route": True,
            "routes": {"nzb": {"ready": True, "viable": True}},
        },
    )
    fake_cmd = SimpleNamespace(run_id="run-1", issueid="1001")
    with patch("comicarr.app.search.commands.enqueue_search_command", return_value=fake_cmd) as enq:
        result = search_service.search_issue(ctx, "1001", trigger="band_retry")
    assert result["success"] is True
    assert result["run_id"] == "run-1"
    enq.assert_called_once()
    assert enq.call_args.kwargs["trigger"] == "band_retry"
    assert enq.call_args.args[0] == {"issueid": "1001"}


def test_search_issue_threads_entity_type(monkeypatch):
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {
            "viable_route": True,
            "routes": {"nzb": {"ready": True, "viable": True}},
        },
    )
    fake_cmd = SimpleNamespace(run_id="run-ann", issueid="A1")
    with patch("comicarr.app.search.commands.enqueue_search_command", return_value=fake_cmd) as enq:
        result = search_service.search_issue(ctx, "A1", trigger="band_retry", entity_type="annual")
    assert result["success"] is True
    assert enq.call_args.args[0] == {"issueid": "A1", "entity_type": "annual"}


# ---------------------------------------------------------------------------
# 4. attention.resolve actions
# ---------------------------------------------------------------------------


def test_retry_failed_wants_stamps_and_searches(monkeypatch):
    _seed_issue(status="Failed")
    key = _seed_failed_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {"viable_route": True, "routes": {"nzb": {"ready": True}}},
    )
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="r1", issueid="1001"),
    ):
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    assert _issue_row()["Status"] == "Wanted"
    assert _issue_row()["AcquisitionIntent"] == "wanted"
    row = _journal_row(key)
    assert row["status"] == journal.STATUS_RETRIED
    assert row["retry_count"] == 1
    assert row["stage"] == journal.FAILED
    assert key not in _attention_release_keys()


def _seed_bad_download_mark(*, release_id, issueid="1001", provider="TorrentSite (Prowlarr)"):
    with get_engine().begin() as conn:
        conn.execute(
            failed.insert().values(
                ID=release_id,
                Status="Failed",
                ComicID="C1",
                IssueID=issueid,
                Provider=provider,
                ComicName="Saga",
                Issue_Number="1",
                NZBName="Saga.001",
                DateFailed="2026-01-01 00:00:00",
            )
        )


def _bad_download_marks():
    with get_engine().connect() as conn:
        return sorted(row.ID for row in conn.execute(select(failed.c.ID)))


def _seed_rejected_submission(*, key="1001|torrentsite (prowlarr)", issueid="1001", provider="torrentsite (prowlarr)"):
    journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"issueid": issueid, "provider": "TorrentSite (Prowlarr) (torznab)", "route": "qbittorrent"},
        issueid=issueid,
        provider=provider,
        nzbname="Saga.001",
    )
    journal.mark_failed(key, "submission_rejected", issueid=issueid, provider=provider)
    return key


def test_retry_of_rejected_submission_lets_the_search_pick_the_release_again(monkeypatch):
    _seed_issue(status="Failed")
    key = _seed_rejected_submission()
    _seed_bad_download_mark(release_id="xt=urn:btih:rejected")
    _seed_bad_download_mark(release_id="xt=urn:btih:other-indexer", provider="OtherSite (Prowlarr)")
    _seed_bad_download_mark(release_id="xt=urn:btih:other-issue", issueid="1002")
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="r1", issueid="1001"),
    ):
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    assert _bad_download_marks() == ["xt=urn:btih:other-indexer", "xt=urn:btih:other-issue"]


def test_retry_of_a_failed_download_keeps_its_bad_download_mark(monkeypatch):
    _seed_issue(status="Failed")
    key = _seed_failed_row(provider="torrentsite (prowlarr)", key="1001|torrentsite (prowlarr)")
    _seed_bad_download_mark(release_id="xt=urn:btih:broken")
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="r1", issueid="1001"),
    ):
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    assert _bad_download_marks() == ["xt=urn:btih:broken"]


def test_retry_blocked_does_not_stamp(monkeypatch):
    _seed_issue(status="Failed")
    key = _seed_failed_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {"viable_route": False, "routes": {}},
    )
    result = _resolve_one(ctx, key, "retry")
    assert result.ok is False
    assert result.status == "blocked"
    assert _journal_row(key).get("status") not in journal.RESOLVED_STATUSES
    assert key in _attention_release_keys()


def test_retry_missing_issue_row_is_reported(monkeypatch):
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {"viable_route": True, "routes": {"automatic": True}},
    )
    key = _seed_failed_row(issueid="gone")
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "retry")
    assert result.ok is False
    assert _status_code(result) == 404
    assert result.message == "No matching issue, annual, or story-arc row to re-want"
    assert key in _attention_release_keys()


def test_stop_wanting_failed_stamps_and_sets_intent():
    _seed_issue(status="Failed")
    key = _seed_failed_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    report = _resolve(ctx, "stop_wanting", [key])
    result = report.results[0]
    assert result.ok is True
    assert report.action == "stop_wanting"
    assert _issue_row()["AcquisitionIntent"] == "ignored"
    assert _issue_row()["Status"] == "Ignored"
    # The durable stamp keeps its old spelling — renaming a persisted status
    # would re-admit every row already stamped.
    assert _journal_row(key)["status"] == journal.STATUS_IGNORED
    assert _journal_row(key)["stage"] == journal.FAILED


def test_stop_wanting_without_library_row_still_dismisses():
    key = _seed_failed_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "stop_wanting")
    assert result.ok is True
    assert result.status == "ignored"
    assert db.select_one(select(issues).where(issues.c.IssueID == "1001")) is None
    assert _journal_row(key)["status"] == journal.STATUS_IGNORED
    assert key not in _attention_release_keys()


def test_retired_ignore_action_id_is_rejected():
    _seed_issue(status="Failed")
    key = _seed_failed_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    # The canonical route answers an InvalidAttentionRequest with 400.
    with pytest.raises(InvalidAttentionRequest):
        _resolve(ctx, "ignore", [key])
    assert key in _attention_release_keys()


def test_search_again_manual_review(monkeypatch):
    _seed_issue(status="Snatched")
    key = _seed_manual_review_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {"viable_route": True, "routes": {"nzb": {"ready": True}}},
    )
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="r2", issueid="1001"),
    ):
        result = _resolve_one(ctx, key, "search_again")
    assert result.ok is True
    assert _issue_row()["Status"] == "Wanted"
    assert _journal_row(key)["status"] == journal.STATUS_RETRIED
    assert _journal_row(key)["stage"] == journal.MANUAL_REVIEW


def _imports_into(processed):
    """A processor that places its file, so the journal row closes as a real import's does."""

    def execute(item):
        processed.append(dict(item))
        assert journal.mark_done(item["journal_release_key"])

    return execute


@pytest.mark.parametrize("again", [False, True])
def test_an_import_that_places_nothing_stays_under_needs_you(tmp_path, monkeypatch, again):
    """#1784: the entry read as imported while the issue stayed Snatched."""
    _seed_issue()
    root = tmp_path / "pp"
    folder = root / "job"
    folder.mkdir(parents=True)
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)
    monkeypatch.setattr("comicarr.app.downloads.postprocessing._execute", lambda item: None)
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    assert _resolve_one(ctx, key, "import").ok is True
    attempt_key = runtime.current().pp_queue.queue[0]["journal_release_key"]
    _drain_pp()

    attempt = _journal_row(attempt_key)
    assert (attempt["stage"], attempt["fail_reason"]) == (
        journal.MANUAL_REVIEW,
        "done_signal_without_library_placement",
    )
    on_band = _attention_release_keys()
    assert attempt_key in on_band and key not in on_band

    if again:
        processed = []
        monkeypatch.setattr("comicarr.app.downloads.postprocessing._execute", _imports_into(processed))
        assert _resolve_one(ctx, attempt_key, "import").ok is True
        _drain_pp()
        assert len(processed) == 1
        assert not _attention_release_keys()


def test_import_stamps_only_on_success(tmp_path, monkeypatch):
    _seed_issue()
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        _imports_into(processed),
    )

    result = _resolve_one(ctx, key, "import")
    assert result.ok is True
    assert result.status == "queued"
    assert _journal_row(key).get("status") != journal.STATUS_IMPORTED
    assert not runtime.current().pp_queue.empty()
    queued = runtime.current().pp_queue.queue[0]
    assert queued["journal_release_key"].startswith("%s|import:" % key)
    assert queued["attention_release_key"] == key

    _drain_pp()

    assert _journal_row(key)["status"] == journal.STATUS_IMPORTED
    assert _journal_row(key)["stage"] == journal.MANUAL_REVIEW
    assert len(processed) == 1
    attempt_key = processed[0]["journal_release_key"]
    assert attempt_key.startswith("%s|import:" % key)
    attempt = _journal_row(attempt_key)
    assert attempt["stage"] == journal.POST_PROCESSED
    payload = journal.load_payload(attempt.get("payload_json"))
    assert payload["attention_release_key"] == key


def _seed_unlocated_download(*, key="1001|nzbsite", issueid="1001", nzb_name="Saga.001.2024.Digital"):
    payload = {"issueid": issueid, "provider": "nzbsite", "nzbname": nzb_name, "route": "sabnzbd"}
    journal.record_transition(
        key, journal.SNATCHED, payload=payload, issueid=issueid, provider="nzbsite", nzbname=nzb_name
    )
    journal.mark_manual_review(
        key, "sab_completed_file_not_found", payload=payload, issueid=issueid, provider="nzbsite"
    )
    return key


def test_import_finds_the_job_folder_when_the_row_never_recorded_one(tmp_path, monkeypatch):
    _seed_issue()
    completed = tmp_path / "completed"
    job = completed / "Saga.001.2024.Digital"
    job.mkdir(parents=True)
    key = _seed_unlocated_download()
    config = _manual_pp_config(tmp_path, tmp_path / "pp")
    config.SAB_DIRECTORY = str(completed)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    result = _resolve_one(ctx, key, "import")

    assert result.ok is True
    assert result.status == "queued"
    queued = runtime.current().pp_queue.queue[0]
    assert queued["nzb_folder"] == str(job)
    _drain_pp()


def test_import_without_a_recorded_or_findable_folder_still_reports_it(tmp_path, monkeypatch):
    _seed_issue()
    key = _seed_unlocated_download()
    config = _manual_pp_config(tmp_path, tmp_path / "pp")
    config.SAB_DIRECTORY = str(tmp_path / "completed")
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    result = _resolve_one(ctx, key, "import")

    assert result.ok is False
    assert runtime.current().pp_queue.empty()


def test_import_validation_failure_keeps_band(tmp_path, monkeypatch):
    _seed_issue()
    # folder outside any configured root / missing
    key = _seed_manual_review_row(nzb_folder=str(tmp_path / "evil" / "path"), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            MANUAL_PP_FOLDER=str(tmp_path / "pp"),
            DDL_LOCATION=str(tmp_path / "ddl"),
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
        ),
        raising=False,
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "import")
    assert result.ok is False
    assert result.message
    assert _journal_row(key).get("status") != journal.STATUS_IMPORTED
    assert key in _attention_release_keys()


def test_import_uses_row_scoped_key_despite_prior_keyless_post_processed(tmp_path, monkeypatch):
    _seed_issue(issueid="123", comicid="C1")
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    prior = journal.release_key("123", "")
    journal.record_transition(prior, journal.SNATCHED, issueid="123", provider="")
    journal.record_transition(prior, journal.DOWNLOADED)
    journal.record_transition(prior, journal.POST_PROCESSING)
    journal.mark_done(prior)
    key = _seed_manual_review_row(
        key="123|nzbgeek",
        issueid="123",
        provider="nzbgeek",
        nzb_folder=str(folder),
        nzb_name="Saga.001.cbz",
    )
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        _imports_into(processed),
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    result = _resolve_one(ctx, key, "import")
    assert result.ok is True
    assert result.status == "queued"
    assert processed == []
    _drain_pp()

    assert len(processed) == 1
    attempt_key = processed[0]["journal_release_key"]
    assert attempt_key.startswith("123|nzbgeek|import:")
    assert _journal_row(attempt_key)["stage"] == journal.POST_PROCESSED
    assert _journal_row(key)["status"] == journal.STATUS_IMPORTED
    assert _journal_row(prior)["stage"] == journal.POST_PROCESSED


def test_import_refused_claim_does_not_stamp_band_row(tmp_path, monkeypatch):
    _seed_issue()
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)
    original = journal.record_transition

    def refuse_import_claim(release_key, stage, *args, **kwargs):
        if stage == journal.POST_PROCESSING and "|import:" in str(release_key):
            return False
        return original(release_key, stage, *args, **kwargs)

    monkeypatch.setattr("comicarr.app.downloads.journal.record_transition", refuse_import_claim)
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        lambda item: processed.append(item),
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    result = _resolve_one(ctx, key, "import")
    assert result.ok is True
    assert result.status == "queued"
    _drain_pp()

    assert processed == []
    assert _journal_row(key).get("status") != journal.STATUS_IMPORTED
    assert key in _attention_release_keys()


def test_force_process_stays_unjournaled(tmp_path, monkeypatch):
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            FAILED_DOWNLOAD_HANDLING=True,
            FAILED_AUTO=False,
            HIGHCOUNT=0,
            DDL_LOCATION=str(tmp_path / "ddl"),
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
            MANUAL_PP_FOLDER=str(root),
        ),
        raising=False,
    )
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        lambda item: processed.append(item),
    )

    queued = dl_service.force_process(
        nzb_name="Saga.001.cbz",
        nzb_folder=str(folder),
        issueid="1001",
        comicid="C1",
    )
    assert queued["success"] is True
    item = runtime.current().pp_queue.get_nowait()
    assert item["source"] == "manual"
    assert "journal_release_key" not in item
    runtime.current().pp_queue.put(item)
    runtime.current().pp_queue.put("exit")
    dl_service.postprocess_main(runtime.current().pp_queue)

    assert len(processed) == 1
    assert journal.read_one("1001|") is None
    assert processed[0].get("journal_release_key") in (None, "")


def test_the_process_route_refuses_a_download_it_cannot_match(monkeypatch):
    """The worker ended in a TypeError, only in the log, and the caller had read "success"."""
    from comicarr.app.downloads import router

    commands = queuelib.Queue()
    monkeypatch.setattr(runtime.current(), "pp_queue", commands)

    def post(**extra):
        return router.force_process({"nzb_name": "Saga 001", "nzb_folder": "/downloads/Saga 001", **extra})

    for extra in ({}, {"issueid": "", "comicid": None}):
        answer = post(**extra)
        assert answer.status_code == 400
        assert b"Missing issueid or comicid" in answer.body
    assert commands.empty()

    for extra in (
        {"issueid": "1001"},
        {"comicid": "C1"},
        {"failed": True},
        {"nzb_name": "Manual Run"},
        {"nzb_name": "0-Day Week of 2026.12.30"},
    ):
        assert post(**extra)["success"] is True
    assert commands.qsize() == 5


def test_import_busy_lock_does_not_fail_http(tmp_path, monkeypatch):
    _seed_issue()
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        lambda item: processed.append(item),
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    lock = runtime.current().api_lock
    assert lock.acquire(blocking=False)
    try:
        result = _resolve_one(ctx, key, "import")
        assert result.ok is True
        assert result.status == "queued"
        assert _journal_row(key).get("status") != journal.STATUS_IMPORTED
        item = runtime.current().pp_queue.get_nowait()
        outcome = postprocessing.run(item)
        assert outcome.status == "busy"
        assert processed == []
        assert _journal_row(key).get("status") != journal.STATUS_IMPORTED
        assert key in _attention_release_keys()
        runtime.current().pp_queue.put(item)
    finally:
        lock.release()
    _drain_pp()
    assert len(processed) == 1
    assert _journal_row(key)["status"] == journal.STATUS_IMPORTED


def test_failed_import_does_not_leave_two_band_rows(tmp_path, monkeypatch):
    _seed_issue()
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)

    def boom(item):
        raise RuntimeError("pp exploded")

    monkeypatch.setattr("comicarr.app.downloads.postprocessing._execute", boom)
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "import")
    assert result.ok is True
    _drain_pp()

    attempt_key = journal.import_attempt_key("1001", "ddl", attempt_id=key)
    assert _journal_row(key)["status"] == journal.STATUS_IMPORTED
    assert _journal_row(attempt_key)["stage"] == journal.MANUAL_REVIEW
    band = _attention_release_keys()
    assert band == {attempt_key}


def test_double_import_reuses_attempt_key(tmp_path, monkeypatch):
    _seed_issue()
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        _imports_into(processed),
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    first = _resolve_one(ctx, key, "import")
    second = _resolve_one(ctx, key, "import")
    assert first.ok is True
    assert second.ok is True
    queued = list(runtime.current().pp_queue.queue)
    assert len(queued) == 2
    assert queued[0]["journal_release_key"] == queued[1]["journal_release_key"]
    attempt_key = queued[0]["journal_release_key"]
    _drain_pp()
    assert len(processed) == 1
    with get_engine().connect() as conn:
        import_keys = [
            row._mapping["release_key"]
            for row in conn.execute(select(pipeline_journal))
            if "|import:" in str(row._mapping["release_key"])
        ]
    assert import_keys == [attempt_key]
    assert _journal_row(key)["status"] == journal.STATUS_IMPORTED


def test_force_process_failure_does_not_write_shared_key(tmp_path, monkeypatch):
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    monkeypatch.setattr(runtime.current(), "config", _manual_pp_config(tmp_path, root), raising=False)

    def boom(item):
        raise RuntimeError("pp exploded")

    monkeypatch.setattr("comicarr.app.downloads.postprocessing._execute", boom)
    queued = dl_service.force_process(
        nzb_name="Saga.001.cbz",
        nzb_folder=str(folder),
        issueid="1001",
        comicid="C1",
    )
    assert queued["success"] is True
    _drain_pp()
    with get_engine().connect() as conn:
        rows = list(conn.execute(select(pipeline_journal)))
    assert rows == []


def test_import_attempt_key_is_derived_from_the_band_row():
    assert journal.import_attempt_key("123", "nzbgeek", attempt_id="retry-1") == "123|nzbgeek|import:retry-1"
    assert journal.import_attempt_key("123", "nzbgeek", attempt_id="retry-1") != journal.release_key("123", "nzbgeek")
    assert journal.import_attempt_key("123", "nzbgeek", attempt_id="retry-1") != journal.release_key("123", "")


def test_retry_not_allowed_on_manual_review():
    _seed_issue()
    key = _seed_manual_review_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "retry")
    assert result.ok is False


def test_import_not_allowed_on_failed():
    _seed_issue()
    key = _seed_failed_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "import")
    assert result.ok is False


def test_already_resolved_returns_409_without_side_effects(monkeypatch):
    _seed_issue(status="Failed")
    key = _seed_failed_row(status=journal.STATUS_RETRIED, retry_count=1)
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    enqueued = []
    monkeypatch.setattr(
        "comicarr.app.search.commands.enqueue_search_command",
        lambda *a, **k: enqueued.append(1) or SimpleNamespace(run_id="x", issueid="1001"),
    )
    result = _resolve_one(ctx, key, "retry")
    assert result.ok is False
    assert _status_code(result) == 409
    assert enqueued == []
    assert _issue_row()["Status"] == "Failed"
    assert _journal_row(key)["status"] == journal.STATUS_RETRIED


# ---------------------------------------------------------------------------
# 7. Bulk fan-out (#525)
# ---------------------------------------------------------------------------


def test_batch_stop_wanting_clears_every_member():
    _seed_issue(issueid="1001", comicid="C1", status="Failed")
    _seed_issue(issueid="1002", comicid="C2", status="Failed")
    keys = [
        _seed_failed_row(key="1001|a", issueid="1001"),
        _seed_failed_row(key="1002|b", issueid="1002"),
    ]
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    report = _resolve(ctx, "stop_wanting", keys)

    assert report.success is True
    assert report.partial is False
    assert report.succeeded == 2
    assert report.failed == 0
    assert report.capped is False
    assert {r.release_key for r in report.results} == set(keys)
    assert not _attention_release_keys() & set(keys)


def test_batch_is_best_effort_and_reports_partials():
    """One bad member must not cost its siblings their resolution."""
    _seed_issue(issueid="1001", comicid="C1", status="Failed")
    good = _seed_failed_row(key="1001|a", issueid="1001")
    # No issueid on the row or in its payload — stop_wanting cannot resolve it.
    orphan = journal.release_key("orphan", "p")
    journal.record_transition(orphan, journal.SNATCHED, payload={"provider": "p"}, provider="p")
    journal.mark_failed(orphan, "download_failed_no_auto_handling", provider="p")
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    report = _resolve(ctx, "stop_wanting", [good, orphan])

    assert report.success is True
    assert report.partial is True
    assert report.succeeded == 1
    assert report.failed == 1
    by_key = {r.release_key: r for r in report.results}
    assert by_key[good].ok is True
    assert by_key[orphan].ok is False
    assert by_key[orphan].message
    # The failed member stays on the band for another try; the sibling leaves.
    on_band = _attention_release_keys()
    assert orphan in on_band
    assert good not in on_band


def test_batch_caps_at_25_newest_first():
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    keys = []
    for index in range(30):
        issueid = "20%02d" % index
        _seed_issue(issueid=issueid, comicid="C%d" % index, status="Failed")
        key = _seed_failed_row(key="%s|p" % issueid, issueid=issueid)
        # Oldest first, so the cap has something meaningful to order.
        with get_engine().begin() as conn:
            conn.execute(
                pipeline_journal.update()
                .where(pipeline_journal.c.release_key == key)
                .values(updated_date="2026-07-%02d 10:00:00" % (index + 1))
            )
        keys.append(key)

    report = _resolve(ctx, "stop_wanting", keys)

    assert report.requested == 30
    assert report.processed == BATCH_CAP == 25
    assert report.capped is True
    assert report.skipped_for_cap == 5
    # Newest processed first: the five oldest are what got left behind.
    still_on_band = _attention_release_keys()
    assert still_on_band == set(keys[:5])


def test_batch_keeps_unknown_keys_where_they_were_submitted():
    """A cap must not quietly eat the keys whose failure the operator needs.

    Unknown keys fail per-item and that failure is the useful output. Ranking
    them behind every dated row would let a capped batch drop them silently.
    """
    _seed_issue(issueid="1001", comicid="C1", status="Failed")
    _seed_issue(issueid="1002", comicid="C2", status="Failed")

    older = _seed_failed_row(key="1001|old", issueid="1001")
    newer = _seed_failed_row(key="1002|new", issueid="1002")
    with get_engine().begin() as conn:
        conn.execute(
            pipeline_journal.update()
            .where(pipeline_journal.c.release_key == older)
            .values(updated_date="2026-07-01 10:00:00")
        )
        conn.execute(
            pipeline_journal.update()
            .where(pipeline_journal.c.release_key == newer)
            .values(updated_date="2026-07-20 10:00:00")
        )

    # Unknown keys both before and between the dated rows.
    submitted = ["ghost-a", older, "ghost-b", newer]
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    report = _resolve(ctx, "stop_wanting", submitted)
    ordered = [item.release_key for item in report.results]

    assert ordered[0] == "ghost-a"
    assert ordered[2] == "ghost-b"
    # The two dated slots are filled newest-first.
    assert [ordered[1], ordered[3]] == [newer, older]
    assert [item.ok for item in report.results] == [False, True, False, True]


def test_reason_to_stage_is_a_function():
    """No base ``fail_reason`` token may be written at two different stages.

    Band grouping keys on ``(comicid, base_reason)``, so while this holds, a
    *newly written* group is single-stage and gets group-level actions. It is
    not a safety net: unresolved band rows are never pruned, so a database
    written by an older Comicarr can still hold a mixed group today — which is
    why members carry their own ``available_actions`` regardless.

    Breaking this invariant is therefore a UX regression, not a correctness
    one: mixed groups would stop being rare, and every one of them costs the
    operator a row-by-row selection instead of one click.
    """
    import ast
    import collections
    import pathlib

    stage_of_writer = {
        "Failure": journal.FAILED,
        "ManualReview": journal.MANUAL_REVIEW,
        "mark_failed": journal.FAILED,
        "mark_manual_review": journal.MANUAL_REVIEW,
    }
    stages_by_token = collections.defaultdict(set)
    unresolved = set()
    direct_journal_writers = set()

    # Derived from the installed package, not the working directory, so the
    # scan cannot silently cover nothing when pytest runs from elsewhere.
    package_root = pathlib.Path(comicarr.__file__).resolve().parent
    repo_root = package_root.parent

    for path in package_root.rglob("*.py"):
        if "_vendor" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

        def enclosing_function(node):
            while node in parents:
                node = parents[node]
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return node.name
            return "<module>"

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name not in stage_of_writer:
                continue
            relative_path = path.relative_to(repo_root).as_posix()
            owner = enclosing_function(node)
            if name in {"Failure", "ManualReview"}:
                reason = next((kw.value for kw in node.keywords if kw.arg == "reason"), None)
                if reason is None:
                    continue
            else:
                direct_journal_writers.add((relative_path, owner, name))
                if len(node.args) >= 2:
                    reason = node.args[1]
                else:
                    reason = next(
                        (kw.value for kw in node.keywords if kw.arg in {"reason", "fail_reason"}),
                        None,
                    )
                if reason is None:
                    continue
            token = None
            if isinstance(reason, ast.Constant) and isinstance(reason.value, str):
                token = reason.value
            elif isinstance(reason, ast.JoinedStr) and reason.values:
                head = reason.values[0]
                token = head.value if isinstance(head, ast.Constant) else None
            elif isinstance(reason, ast.BinOp) and isinstance(reason.left, ast.Constant):
                token = reason.left.value
            if not isinstance(token, str):
                # Parameterized helper — record structural ownership plus the
                # exact source expression rather than source line numbers. Its
                # callers pin the concrete tokens, while the typed entry pins
                # the terminal stage; pinning the expression means a second
                # dynamic reason inside the same function cannot hide behind
                # an already-allowed (path, owner, name, stage) tuple.
                unresolved.add((relative_path, owner, name, stage_of_writer[name], ast.unparse(reason)))
                continue
            stages_by_token[token.split(":", 1)[0]].add(stage_of_writer[name])

    assert stages_by_token, "found no terminal record call sites — scan is broken"

    crossovers = {token: stages for token, stages in stages_by_token.items() if len(stages) > 1}
    assert not crossovers, "base tokens written at more than one stage: %s" % crossovers

    # Low-level journal writes are private to Attention.record. Every producer
    # must choose a typed Failure or ManualReview entry instead.
    assert direct_journal_writers == {
        ("comicarr/app/attention/_recording.py", "_record_on_connection", "mark_failed"),
        (
            "comicarr/app/attention/_recording.py",
            "_record_on_connection",
            "mark_manual_review",
        ),
    }

    # Dynamic reasons are allowed only at explicit typed pass-through seams,
    # and the reason expression itself is pinned (via ``ast.unparse``, which
    # is stable across source formatting): any *new* dynamic expression at an
    # allowed seam fails loudly instead of riding an existing tuple. Function
    # identity is stable across formatting and unrelated line edits.
    assert unresolved == {
        (
            "comicarr/app/attention/_recording.py",
            "_record_on_connection",
            "mark_failed",
            journal.FAILED,
            "entry.reason",
        ),
        (
            "comicarr/app/attention/_recording.py",
            "_record_on_connection",
            "mark_manual_review",
            journal.MANUAL_REVIEW,
            "entry.reason",
        ),
        (
            "comicarr/app/downloads/handoff.py",
            "record_acceptance",
            "ManualReview",
            journal.MANUAL_REVIEW,
            "reason",
        ),
        (
            "comicarr/app/downloads/recovery_classify.py",
            "apply_verdict",
            "Failure",
            journal.FAILED,
            "FAIL_REASON_GONE",
        ),
        (
            "comicarr/app/downloads/postprocessing.py",
            "_quarantine",
            "ManualReview",
            journal.MANUAL_REVIEW,
            "reason",
        ),
        (
            "comicarr/app/downloads/failed.py",
            "terminalize_failed_download",
            "Failure",
            journal.FAILED,
            "fail_reason",
        ),
    }, "a dynamic typed terminal seam changed: %s" % sorted(unresolved)


def test_batch_import_derives_paths_from_each_row_payload(tmp_path, monkeypatch):
    """Batch import sends no per-key overrides — every row uses its own payload."""
    _seed_issue()
    root = tmp_path / "pp"
    root.mkdir()
    folder = root / "job"
    folder.mkdir()
    key = _seed_manual_review_row(nzb_folder=str(folder), nzb_name="Saga.001.cbz")
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(
            FAILED_DOWNLOAD_HANDLING=True,
            FAILED_AUTO=False,
            HIGHCOUNT=0,
            DDL_LOCATION=str(tmp_path / "ddl"),
            CACHE_DIR=str(tmp_path / "cache"),
            DESTINATION_DIR=str(tmp_path / "library"),
            MANUAL_PP_FOLDER=str(root),
        ),
        raising=False,
    )
    processed = []
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocessing._execute",
        lambda item: processed.append(item),
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    report = _resolve(ctx, "import", [key])

    assert report.success is True
    assert report.succeeded == 1
    assert report.results[0].status == "queued"
    assert _journal_row(key).get("status") != journal.STATUS_IMPORTED
    _drain_pp()
    assert _journal_row(key)["status"] == journal.STATUS_IMPORTED
    assert len(processed) == 1
    assert processed[0]["nzb_name"] == "Saga.001.cbz"
    assert processed[0]["nzb_folder"] == str(folder)
    assert processed[0]["journal_release_key"].startswith("%s|import:" % key)


def test_batch_rejects_unknown_action_and_empty_keys():
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    # Both are InvalidAttentionRequest, which the canonical route answers with 400.
    with pytest.raises(InvalidAttentionRequest):
        _resolve(ctx, "nuke", ["k"])

    with pytest.raises(InvalidAttentionRequest):
        _resolve(ctx, "retry", [])


def test_batch_rejects_action_the_member_stage_disallows():
    _seed_issue(status="Snatched")
    key = _seed_manual_review_row()
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})

    report = _resolve(ctx, "retry", [key])

    # No member succeeded: the canonical route answers 409 for that report.
    assert report.success is False
    assert report.succeeded == 0
    assert report.results[0].ok is False
    assert _status_code(report.results[0]) == 409
    assert key in _attention_release_keys()


# ---------------------------------------------------------------------------
# 5. Repair evidence skips resolved statuses
# ---------------------------------------------------------------------------


def test_journal_evidence_skips_retried_failed_row():
    _seed_issue(status="Wanted", intent="wanted")
    key = _seed_failed_row(status=journal.STATUS_RETRIED)
    service = RepairService(get_engine())
    with get_engine().connect() as conn:
        evidence = service._journal_evidence(conn, "1001")
    assert evidence is None or evidence.get("reason") != "journal_failed"
    # If another journal row existed we might get different evidence; with only
    # the resolved failed row, evidence must not propose Failed.
    if evidence is not None:
        assert evidence.get("target_status") != "Failed"
    # Explicit: resolved row alone yields no journal evidence.
    with get_engine().begin() as conn:
        conn.execute(pipeline_journal.delete().where(pipeline_journal.c.release_key == key))
    # re-seed only resolved failed
    _seed_failed_row(key=key, status=journal.STATUS_RETRIED)
    with get_engine().connect() as conn:
        assert service._journal_evidence(conn, "1001") is None


# ---------------------------------------------------------------------------
# 8. Entity-aware re-want (#969)
# ---------------------------------------------------------------------------


def _seed_comic(*, comicid="C1"):
    with get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID=comicid,
                ComicName="Saga",
                ComicYear="2012",
                Status="Active",
            )
        )


def _seed_annual_row(*, issueid="A1", comicid="C1", status="Snatched"):
    with get_engine().begin() as conn:
        conn.execute(
            annuals.insert().values(
                IssueID=issueid,
                ComicID=comicid,
                ComicName="Saga",
                Issue_Number="Annual 1",
                Status=status,
            )
        )


def _seed_story_arc_row(*, arcid="SA1", status="Snatched"):
    with get_engine().begin() as conn:
        conn.execute(
            storyarcs.insert().values(
                IssueArcID=arcid,
                StoryArc="The War",
                ComicName="Saga",
                IssueNumber="1",
                Status=status,
                ComicID="C1",
            )
        )


def _ready_search(monkeypatch):
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *a, **k: {"viable_route": True, "routes": {"nzb": {"ready": True}}},
    )


def test_retry_annual_updates_annuals_without_phantom_issues_row(monkeypatch):
    _seed_comic()
    _seed_annual_row()
    key = _seed_failed_row(
        key="A1|nzbgeek",
        issueid="A1",
        payload={
            "issueid": "A1",
            "provider": "nzbgeek",
            "nzbname": "Saga.Annual.001",
            "mode": "want_ann",
        },
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="ann-1", issueid="A1"),
    ) as enq:
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    annual = db.select_one(select(annuals).where(annuals.c.IssueID == "A1"))
    assert annual["Status"] == "Wanted"
    assert annual["AcquisitionIntent"] == "wanted"
    assert db.select_one(select(issues).where(issues.c.IssueID == "A1")) is None
    assert enq.call_args.args[0]["entity_type"] == "annual"
    assert _journal_row(key)["status"] == journal.STATUS_RETRIED


def test_stop_wanting_annual_marks_annual_ignored_without_phantom():
    _seed_comic()
    _seed_annual_row()
    key = _seed_failed_row(
        key="A1|nzbgeek",
        issueid="A1",
        payload={"issueid": "A1", "provider": "nzbgeek", "nzbname": "Saga.Annual.001", "mode": "want_ann"},
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "stop_wanting")

    assert result.ok is True
    annual = db.select_one(select(annuals).where(annuals.c.IssueID == "A1"))
    assert annual["Status"] == "Ignored"
    assert annual["AcquisitionIntent"] == "ignored"
    assert db.select_one(select(issues).where(issues.c.IssueID == "A1")) is None
    assert _journal_row(key)["status"] == journal.STATUS_IGNORED


def test_retry_story_arc_updates_status_only_without_phantom(monkeypatch):
    _seed_comic()
    _seed_story_arc_row()
    key = _seed_failed_row(
        key="SA1|nzbgeek",
        issueid="SA1",
        payload={"issueid": "SA1", "provider": "nzbgeek", "nzbname": "Saga.Arc.001", "mode": "story_arc"},
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="arc-1", issueid="SA1"),
    ) as enq:
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    arc = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == "SA1"))
    assert arc["Status"] == "Wanted"
    assert db.select_one(select(issues).where(issues.c.IssueID == "SA1")) is None
    assert enq.call_args.args[0]["entity_type"] == "story_arc"


def test_stop_wanting_story_arc_marks_ignored_without_intent_column():
    _seed_comic()
    _seed_story_arc_row()
    key = _seed_failed_row(
        key="SA1|nzbgeek",
        issueid="SA1",
        payload={"issueid": "SA1", "provider": "nzbgeek", "nzbname": "Saga.Arc.001", "mode": "story_arc"},
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    result = _resolve_one(ctx, key, "stop_wanting")

    assert result.ok is True
    arc = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == "SA1"))
    assert arc["Status"] == "Ignored"
    assert db.select_one(select(issues).where(issues.c.IssueID == "SA1")) is None


def test_retry_without_mode_probes_annual_ahead_of_phantom_issues_row(monkeypatch):
    _seed_comic()
    _seed_annual_row()
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="A1", ComicID=None, Status="Wanted"))
    key = _seed_failed_row(key="A1|nzbgeek", issueid="A1")
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="probe-1", issueid="A1"),
    ) as enq:
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    annual = db.select_one(select(annuals).where(annuals.c.IssueID == "A1"))
    assert annual["Status"] == "Wanted"
    assert annual["AcquisitionIntent"] == "wanted"
    phantom = db.select_one(select(issues).where(issues.c.IssueID == "A1"))
    assert phantom["Status"] == "Wanted"
    assert phantom.get("AcquisitionIntent") in (None, "wanted")
    assert enq.call_args.args[0]["entity_type"] == "annual"


def test_retry_missing_library_row_does_not_insert_or_stamp(monkeypatch):
    key = _seed_failed_row(key="gone|nzbgeek", issueid="gone")
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    enqueued = []
    monkeypatch.setattr(
        "comicarr.app.search.commands.enqueue_search_command",
        lambda *a, **k: enqueued.append(1) or SimpleNamespace(run_id="x", issueid="gone"),
    )
    result = _resolve_one(ctx, key, "retry")

    assert result.ok is False
    assert _status_code(result) == 404
    assert result.message == "No matching issue, annual, or story-arc row to re-want"
    assert enqueued == []
    assert db.select_one(select(issues).where(issues.c.IssueID == "gone")) is None
    assert _journal_row(key).get("status") not in journal.RESOLVED_STATUSES
    assert key in _attention_release_keys()


def test_reconcile_excluded_rewants_annual_and_story_arc_without_phantoms():
    # Reconciliation has no public counterpart on the Attention seam; pin it
    # at its owner (the deleted activity.reconcile only re-exported it).
    from comicarr.app.attention import _reconciliation as band_reconcile

    _seed_comic()
    _seed_annual_row(issueid="A1")
    _seed_story_arc_row(arcid="SA1")

    annual_result = band_reconcile.reconcile_excluded(
        "ddl-worker-rejected",
        issueid="A1",
        payload={"mode": "want_ann"},
        strict=True,
    )
    arc_result = band_reconcile.reconcile_excluded(
        "ddl-worker-rejected",
        issueid="SA1",
        payload={"mode": "story_arc"},
        strict=True,
    )

    assert annual_result == "rewanted"
    assert arc_result == "rewanted"
    annual = db.select_one(select(annuals).where(annuals.c.IssueID == "A1"))
    assert annual["Status"] == "Wanted"
    assert annual["AcquisitionIntent"] == "wanted"
    arc = db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == "SA1"))
    assert arc["Status"] == "Wanted"
    assert db.select_one(select(issues).where(issues.c.IssueID.in_(("A1", "SA1")))) is None


def test_reconcile_excluded_keeps_a_skipped_annual_and_story_arc():
    from comicarr.app.attention import _reconciliation as band_reconcile

    _seed_comic()
    _seed_annual_row(issueid="A1", status="Skipped")
    _seed_story_arc_row(arcid="SA1", status="Skipped")

    annual_result = band_reconcile.reconcile_excluded(
        "ddl-worker-rejected",
        issueid="A1",
        payload={"mode": "want_ann"},
        strict=True,
    )
    arc_result = band_reconcile.reconcile_excluded(
        "ddl-worker-rejected",
        issueid="SA1",
        payload={"mode": "story_arc"},
        strict=True,
    )

    assert annual_result == "status_kept"
    assert arc_result == "status_kept"
    annual = db.select_one(select(annuals).where(annuals.c.IssueID == "A1"))
    assert annual["Status"] == "Skipped"
    assert annual["AcquisitionIntent"] is None
    assert db.select_one(select(storyarcs).where(storyarcs.c.IssueArcID == "SA1"))["Status"] == "Skipped"
    assert db.select_one(select(issues).where(issues.c.IssueID.in_(("A1", "SA1")))) is None


def test_retry_still_rewants_an_annual_the_operator_skipped(monkeypatch):
    _seed_comic()
    _seed_annual_row(status="Skipped")
    key = _seed_failed_row(
        key="A1|nzbgeek",
        issueid="A1",
        payload={"issueid": "A1", "provider": "nzbgeek", "nzbname": "Saga.Annual.001", "mode": "want_ann"},
    )
    ctx = AppContext(config=runtime.current().config, provider_blocklist={})
    _ready_search(monkeypatch)
    with patch(
        "comicarr.app.search.commands.enqueue_search_command",
        return_value=SimpleNamespace(run_id="ann-1", issueid="A1"),
    ):
        result = _resolve_one(ctx, key, "retry")

    assert result.ok is True
    assert db.select_one(select(annuals).where(annuals.c.IssueID == "A1"))["Status"] == "Wanted"
