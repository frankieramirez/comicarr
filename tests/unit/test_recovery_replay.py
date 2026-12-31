#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""U6 — startup recovery replay orchestrator UNIT tests.

Exercises recovery.replay_pipeline() / recovery.finalize_post_processing()
against a real pipeline_journal on a temp DB, with fake downloader probes via
the U5 `probes=` seam and the five queues replaced by real queue.Queue
instances. Covers every U6 scenario from the plan: anchor reconstruction (and
the completed-not-reconstructed disambiguation), the two-marker finalizer
(decided ONLY by `moved`, no file probe), one-off journal-authoritative,
snapshot-then-recheck skip, AE3 cross-replay exactly-once, AE4 gone->failed,
`still` re-enqueue, monotonic no-op, the per-row error path, empty journal,
and the lock-free (no init_lock) property.
"""

import json
import queue as queue_module
import types
from unittest.mock import patch

import pytest
from sqlalchemy import event, select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.attention import RecordOutcome
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import (
    annuals,
    comics,
    ddl_info,
    issues,
    metadata,
    nzblog,
    pipeline_journal,
    snatched,
    storyarcs,
)
from comicarr.app.downloads import journal, postprocessing, recovery, recovery_classify
from comicarr.app.downloads.recovery import _MAX_INLINE_PP_REDRIVE_PER_PASS


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if not hasattr(runtime.current(), "log_level") or runtime.current().log_level is None:
        monkeypatch.setattr(runtime.current(), "log_level", 0, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        types.SimpleNamespace(
            HIGHCOUNT=0,
            SAB_APIKEY="k",
            SAB_HOST="http://sab.local",
            MANUAL_PP_FOLDER=str(tmp_path),
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "ddl_stuck_notified", set(), raising=False)
    monkeypatch.setattr(runtime.current(), "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(runtime.current(), "acquisition_block_reason", None, raising=False)
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(
        "comicarr.app.downloads.sabnzbd.SABnzbd.queuecheck",
        lambda self, nzo_id, ignore_category=False: False,
    )
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    yield
    shutdown_engine()


@pytest.fixture
def queues(monkeypatch):
    pp = queue_module.Queue()
    sn = queue_module.Queue()
    nz = queue_module.Queue()
    dl = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "pp_queue", pp, raising=False)
    monkeypatch.setattr(runtime.current(), "snatched_queue", sn, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", nz, raising=False)
    monkeypatch.setattr(runtime.current(), "ddl_queue", dl, raising=False)
    return {"pp": pp, "snatched": sn, "nzb": nz, "ddl": dl}


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def _insert_journal(release_key, stage, payload=None, **fields):
    with get_engine().begin() as conn:
        conn.execute(
            pipeline_journal.insert().values(
                release_key=release_key,
                stage=stage,
                stage_rank=journal.stage_rank(stage),
                updated_date="2026-05-17 00:00:00",
                payload_json=json.dumps(payload) if payload is not None else None,
                **fields,
            )
        )
    return journal.read_one(release_key)


def _journal_row(key):
    return journal.read_one(key)


def _probe(value):
    return {dt: (lambda row, v=value: v) for dt in ("torrent", "nzb", "sab", "sabnzbd", "nzbget", "ddl", "DDL")}


def _artifact_folder(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir(exist_ok=True)
    return str(folder)


# ---------------------------------------------------------------------------
# Empty journal — fast no-op
# ---------------------------------------------------------------------------


def test_empty_journal_is_noop(queues):
    summary = recovery.replay_pipeline(probes=_probe("complete"))
    assert summary["open"] == 0
    assert summary["reconstructed"] == 0
    assert _drain(queues["pp"]) == []


def test_startup_replay_is_a_noop_while_acquisition_workers_are_fenced(queues, monkeypatch):
    monkeypatch.setattr(runtime.current(), "acquisition_workers_blocked", True)
    monkeypatch.setattr(runtime.current(), "acquisition_block_reason", "persistent_maintenance")

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert summary["actions"] == {"blocked": 1}
    assert _drain(queues["pp"]) == []


# ---------------------------------------------------------------------------
# Does NOT acquire init_lock (no deadlock/starvation vs a SIGTERM halt())
# ---------------------------------------------------------------------------


def test_replay_does_not_acquire_init_lock(queues):
    # Hold init_lock for the entire replay — if replay tried to acquire it
    # this would deadlock. It must complete lock-free.
    with runtime.current().init_lock:
        summary = recovery.replay_pipeline(probes=_probe("complete"))
    assert summary["open"] == 0


# ---------------------------------------------------------------------------
# COMPLETE -> PP enqueue, journal_release_key stamped (U4 propagation)
# ---------------------------------------------------------------------------


def test_complete_sab_recovery_keeps_historycheck_folder(queues, tmp_path, monkeypatch):
    """A snatched SAB row has nzo_id/nzb_name but no nzb_folder (addfile only
    returns nzo_ids). Historycheck already resolved the completed folder;
    recovery must keep that path on the PP item instead of raising
    PostProcessCommandError("nzb_folder is required")."""
    sab_root = tmp_path / "sab-complete"
    sab_root.mkdir()
    completed = sab_root / "Spawn.344"
    completed.mkdir()
    monkeypatch.setattr(runtime.current().config, "SAB_DIRECTORY", str(sab_root), raising=False)

    nzb_name = "Spawn.344.cbz"
    history = {
        "status": True,
        "location": str(completed),
        "name": nzb_name,
        "failed": False,
    }
    rkey = journal.release_key("681", "nzb.su", nzbname=nzb_name)
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="681", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="681", Status="Snatched"))
    payload = {
        "issueid": "681",
        "comicid": "C681",
        "provider": "nzb.su",
        "route": "sabnzbd",
        "nzo_id": "SABnzbd_nzo_spawn344",
        "nzb_name": nzb_name,
        "download_info": {"provider": "nzb.su", "nzo_id": "SABnzbd_nzo_spawn344"},
    }
    assert "nzb_folder" not in payload
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload=payload,
        issueid="681",
        provider="nzb.su",
        downloader_type="sabnzbd",
    )

    import comicarr.app.downloads.sabnzbd as sabnzbd_mod

    monkeypatch.setattr(sabnzbd_mod.SABnzbd, "historycheck", lambda self, nzbinfo, **k: history)

    action = recovery._resolve_row(journal.read_one(rkey))
    assert action == "complete-pp-enqueued"

    items = _drain(queues["pp"])
    assert len(items) == 1
    assert items[0]["nzb_folder"] == history["location"]
    assert items[0]["nzb_name"] == nzb_name
    assert items[0]["journal_release_key"] == rkey

    persisted = journal.load_payload(journal.read_one(rkey)["payload_json"])
    assert persisted["nzb_folder"] == history["location"]
    row_after = journal.read_one(rkey)
    assert row_after["stage"] == journal.DOWNLOADED
    assert row_after.get("fail_reason") in (None, "")


def test_sab_queue_hit_reenqueues_nzb_monitor(queues, monkeypatch):
    rkey = journal.release_key("970q", "nzb.su", nzbname="Queue.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="970q", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="970q", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={
            "issueid": "970q",
            "comicid": "C970",
            "provider": "nzb.su",
            "route": "sabnzbd",
            "nzo_id": "nzo-still-in-queue",
            "nzb_name": "Queue.cbz",
            "download_info": {"provider": "nzb.su", "nzo_id": "nzo-still-in-queue"},
        },
        issueid="970q",
        provider="nzb.su",
        downloader_type="sabnzbd",
    )
    monkeypatch.setattr(
        "comicarr.app.downloads.sabnzbd.SABnzbd.queuecheck",
        lambda self, nzo_id, ignore_category=False: nzo_id == "nzo-still-in-queue",
    )
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck") as hist:
        action = recovery._resolve_row(journal.read_one(rkey))
        hist.assert_not_called()
    assert action == "still-reenqueued"
    assert _drain(queues["pp"]) == []
    nz = _drain(queues["nzb"])
    assert len(nz) == 1
    assert nz[0]["nzo_id"] == "nzo-still-in-queue"


def test_complete_without_folder_quarantines_instead_of_pp_queue(queues):
    rkey = journal.release_key("970c", "nzb.su", nzbname="NoFolder.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="970c", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="970c", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "970c", "comicid": "C970", "nzb_name": "NoFolder.cbz"},
        issueid="970c",
        provider="nzb.su",
        downloader_type="nzb",
    )
    action = recovery._resolve_row(journal.read_one(rkey), probes=_probe("complete"))
    assert action == "complete-manual-review"
    assert _drain(queues["pp"]) == []
    row = _journal_row(rkey)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert str(row.get("fail_reason") or "").startswith("invalid_recovered_postprocess_command:")


def test_complete_enqueues_pp_with_stamped_key(queues, tmp_path):
    rkey = journal.release_key("10", "nzb.su", nzbname="A.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="10", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="10", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.DOWNLOADED,
        payload={
            "issueid": "10",
            "comicid": "C1",
            "nzb_name": "A.cbz",
            "nzb_folder": _artifact_folder(tmp_path, "A"),
        },
        issueid="10",
        provider="nzb.su",
        downloader_type="nzb",
    )
    recovery.replay_pipeline(probes=_probe("complete"))
    items = _drain(queues["pp"])
    assert len(items) == 1
    assert items[0]["journal_release_key"] == rkey
    assert items[0]["issueid"] == "10"


def test_downloaded_with_valid_artifact_command_skips_downloader_probe(queues, tmp_path):
    rkey = journal.release_key("direct-pp", "nzb.su")
    _insert_journal(
        rkey,
        journal.DOWNLOADED,
        payload={
            "issueid": "direct-pp",
            "comicid": "comic-1",
            "nzb_name": "Direct.cbz",
            "nzb_folder": _artifact_folder(tmp_path, "Direct"),
        },
        issueid="direct-pp",
        provider="nzb.su",
        downloader_type="nzb",
    )

    def must_not_probe(*args, **kwargs):
        raise AssertionError("downloaded artifacts are already accepted for PP")

    recovery.replay_pipeline(probes={"nzb": must_not_probe})

    items = _drain(queues["pp"])
    assert len(items) == 1
    assert items[0]["journal_release_key"] == rkey


# ---------------------------------------------------------------------------
# STILL -> re-enqueue onto snatched_queue (torrent) / nzb_queue (sab)
# ---------------------------------------------------------------------------


def test_still_torrent_reenqueued_on_snatched_queue(queues):
    rkey = journal.release_key("20", "torznab", hash="deadbeef")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="20", PROVIDER="torznab"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "20", "comicid": "C2", "hash": "deadbeef", "provider": "torznab"},
        issueid="20",
        provider="torznab",
        downloader_type="torrent",
        hash="deadbeef",
    )
    recovery.replay_pipeline(probes=_probe("still"))
    sn = _drain(queues["snatched"])
    assert len(sn) == 1
    assert sn[0]["hash"] == "deadbeef"
    assert sn[0]["issueid"] == "20"
    assert _drain(queues["pp"]) == []


def test_still_nzb_reenqueued_on_nzb_queue(queues):
    rkey = journal.release_key("21", "nzb.su", nzbname="B.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="21", PROVIDER="nzb.su"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "21", "comicid": "C3", "provider": "nzb.su", "download_info": {"nzo_id": "z21"}},
        issueid="21",
        provider="nzb.su",
        downloader_type="nzb",
    )
    recovery.replay_pipeline(probes=_probe("still"))
    nz = _drain(queues["nzb"])
    assert len(nz) == 1
    assert nz[0]["issueid"] == "21"


def test_still_sab_rebuilds_monitor_shape_with_current_secret_in_memory_only(queues):
    rkey = journal.release_key("sab-restart", "nzb.su")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="sab-restart", PROVIDER="nzb.su"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={
            "issueid": "sab-restart",
            "comicid": "comic-1",
            "provider": "nzb.su",
            "route": "sabnzbd",
            "nzo_id": "sab-job-restart",
            "download_info": {"provider": "nzb.su", "id": "provider-result"},
        },
        issueid="sab-restart",
        provider="nzb.su",
        downloader_type="sabnzbd",
    )

    recovery.replay_pipeline(probes=_probe("still"))

    item = _drain(queues["nzb"])[0]
    assert item["nzo_id"] == "sab-job-restart"
    assert item["journal_release_key"] == rkey
    assert item["clientmode"] == "sabnzbd"
    assert item["queue"]["apikey"] == "k"
    persisted = journal.load_payload(journal.read_one(rkey)["payload_json"])
    assert "queue" not in persisted
    assert "apikey" not in str(persisted).lower()


def test_legacy_ddl_downloading_without_exact_anchor_becomes_manual_review(queues):
    with get_engine().begin() as conn:
        conn.execute(
            ddl_info.insert().values(
                ID="legacy-ddl",
                issueid="legacy-issue",
                comicid="legacy-comic",
                filename="Legacy.cbz",
                status="Downloading",
            )
        )

    summary = recovery.replay_pipeline(probes=_probe("still"))

    assert summary["legacy_ddl_review"] == 1
    row = journal.read_one(journal.release_key("legacy-issue", "DDL", discriminant="legacy-ddl"))
    assert row["stage"] == journal.MANUAL_REVIEW
    with get_engine().connect() as conn:
        durable = conn.execute(select(ddl_info).where(ddl_info.c.ID == "legacy-ddl")).mappings().one()
    assert durable["status"] == "Manual Review"


# ---------------------------------------------------------------------------
# DDL `still` is quarantined after restart because the direct sender has no
# durable acceptance identity and cannot be safely replayed.
# ---------------------------------------------------------------------------


def test_still_ddl_is_quarantined_without_duplicate_sender_call(queues):
    rkey = journal.release_key("40", "DDL", nzbname="Saga.DDL.cbz", discriminant="ddl-9")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="40", PROVIDER="DDL"))
        conn.execute(issues.insert().values(IssueID="40", ComicID="C4", Status="Snatched"))
        conn.execute(
            ddl_info.insert().values(
                ID="ddl-9",
                issueid="40",
                comicid="C4",
                filename="Saga.DDL.cbz",
                status="Downloading",
            )
        )
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={
            "issueid": "40",
            "comicid": "C4",
            "provider": "DDL",
            "id": "ddl-9",
            "series": "Saga DDL",
            "filename": "Saga.DDL.cbz",
            "ddl": True,
        },
        issueid="40",
        provider="DDL",
        downloader_type="ddl",
    )
    recovery.replay_pipeline(probes=_probe("still"))
    dl = _drain(queues["ddl"])
    assert dl == []
    attention_row = journal.read_one(rkey)
    assert attention_row["stage"] == journal.MANUAL_REVIEW
    assert attention_row["fail_reason"] == "ambiguous_ddl_acceptance_after_restart"
    with get_engine().connect() as conn:
        issue = conn.execute(select(issues).where(issues.c.IssueID == "40")).mappings().one()
        durable = conn.execute(select(ddl_info).where(ddl_info.c.ID == "ddl-9")).mappings().one()
    assert issue["Status"] == "Wanted"
    assert durable["status"] == "Manual Review"
    assert _drain(queues["nzb"]) == []
    assert _drain(queues["snatched"]) == []


# ---------------------------------------------------------------------------
# P2-5(b) — DDL `complete` rebuilds a PP item with non-None nzb paths
# ---------------------------------------------------------------------------


def test_complete_ddl_rebuilds_pp_item_with_paths(queues, tmp_path):
    rkey = journal.release_key("41", "DDL", nzbname="Saga.DDL.041.cbz", discriminant="ddl-11")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="41", PROVIDER="DDL"))
        conn.execute(issues.insert().values(IssueID="41", Status="Snatched"))
    # The enriched ddlc_payload (P2-5b) carries nzb_folder/nzb_name.
    artifact_folder = _artifact_folder(tmp_path, "Saga.DDL.041")
    _insert_journal(
        rkey,
        journal.DOWNLOADED,
        payload={
            "issueid": "41",
            "comicid": "C5",
            "provider": "DDL",
            "id": "ddl-11",
            "ddl": True,
            "nzb_folder": artifact_folder,
            "nzb_name": "Saga.DDL.041.cbz",
            "download_info": {"provider": "DDL", "id": "ddl-11"},
        },
        issueid="41",
        provider="DDL",
        downloader_type="ddl",
    )
    recovery.replay_pipeline(probes=_probe("complete"))
    items = _drain(queues["pp"])
    assert len(items) == 1
    assert items[0]["nzb_folder"] == artifact_folder
    assert items[0]["nzb_name"] == "Saga.DDL.041.cbz"
    assert items[0]["journal_release_key"] == rkey


# ---------------------------------------------------------------------------
# AE4 — GONE -> failed, NOT enqueued, NOT retried
# ---------------------------------------------------------------------------


def test_ae4_gone_marks_failed_not_enqueued(queues):
    rkey = journal.release_key("30", "nzb.su", nzbname="C.cbz")
    # No done-signal: issue not post-processed, nzblog present, client
    # reachable + absent => GONE.
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="30", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="30", PROVIDER="nzb.su"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "30", "provider": "nzb.su"},
        issueid="30",
        provider="nzb.su",
        downloader_type="nzb",
    )
    recovery.replay_pipeline(probes=_probe("absent"))
    assert _drain(queues["pp"]) == []
    assert _drain(queues["snatched"]) == []
    assert _drain(queues["nzb"]) == []
    row = _journal_row(rkey)
    assert row["stage"] == journal.FAILED
    assert row["fail_reason"] == recovery_classify.FAIL_REASON_GONE


def test_failed_no_auto_handling_closes_journal_not_pp(queues):
    """SAB failed_no_auto_handling must close the journal on restart recovery.
    Mapping it as complete would enqueue PP; leaving it unmapped keeps the row
    open forever."""
    from comicarr.app.downloads import failed as failed_mod

    rkey = journal.release_key("30fail", "nzb.su", nzbname="C.cbz")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "30fail", "provider": "nzb.su", "nzbname": "C.cbz"},
        issueid="30fail",
        provider="nzb.su",
        downloader_type="nzb",
        nzbname="C.cbz",
    )
    recovery.replay_pipeline(probes=_probe({"status": "failed_no_auto_handling", "failed": True, "name": "C.cbz"}))
    assert _drain(queues["pp"]) == []
    assert _drain(queues["nzb"]) == []
    row = _journal_row(rkey)
    assert row["stage"] == journal.FAILED
    assert row["fail_reason"] == failed_mod.FAIL_REASON_NO_AUTO_HANDLING


def test_apply_verdict_lost_transition_reports_no_write_and_makes_no_claim(monkeypatch):
    """A lost journal transition is not a write. apply_verdict() must report
    False (its docstring: "Returns True iff a journal write occurred") and must
    NOT log the blocklisted/re-wanted claim for work another writer did."""
    rkey = journal.release_key("31", "nzb.su", nzbname="L.cbz")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "31", "provider": "nzb.su"},
        issueid="31",
        provider="nzb.su",
        downloader_type="nzb",
    )
    row = _journal_row(rkey)

    monkeypatch.setattr(
        recovery_classify,
        "record",
        lambda entry, conn=None: RecordOutcome(
            transition_won=False,
            base_reason=recovery_classify.FAIL_REASON_GONE,
            actionable=True,
            reconciliation="noop",
        ),
    )
    warnings = []
    monkeypatch.setattr(recovery_classify.logger, "warn", lambda message: warnings.append(message))

    assert recovery_classify.apply_verdict(row, recovery_classify.GONE) is False
    assert not any("release blocklisted and" in message for message in warnings)


def test_apply_verdict_won_transition_reports_write_and_makes_the_claim(monkeypatch):
    """The winner of the transition does report True and does make the claim."""
    rkey = journal.release_key("32", "nzb.su", nzbname="W.cbz")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "32", "provider": "nzb.su"},
        issueid="32",
        provider="nzb.su",
        downloader_type="nzb",
    )
    row = _journal_row(rkey)

    warnings = []
    monkeypatch.setattr(recovery_classify.logger, "warn", lambda message: warnings.append(message))

    assert recovery_classify.apply_verdict(row, recovery_classify.GONE) is True
    assert any("release blocklisted and" in message for message in warnings)


# ---------------------------------------------------------------------------
# UNKNOWN -> stage left unchanged
# ---------------------------------------------------------------------------


def test_unknown_leaves_stage_unchanged(queues):
    rkey = journal.release_key("40", "nzb.su", nzbname="D.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="40", PROVIDER="nzb.su"))
    _insert_journal(
        rkey, journal.SNATCHED, payload={"issueid": "40"}, issueid="40", provider="nzb.su", downloader_type="nzb"
    )
    recovery.replay_pipeline(probes=_probe("unreachable"))
    assert _journal_row(rkey)["stage"] == journal.SNATCHED
    assert _drain(queues["pp"]) == []


def test_unprobeable_without_done_signal_leaves_stage_without_blaming_client(queues, capture_logs):
    """#832: a row we cannot probe (no client id) is not a transient
    downloader outage. Without a done-signal it stays UNKNOWN / snatched
    and the recovery log must not accuse the client."""
    rkey = journal.release_key("832", "nzbgeek", nzbname="NoId.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="832", PROVIDER="nzbgeek"))
        conn.execute(issues.insert().values(IssueID="832", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "832"},
        issueid="832",
        provider="nzbgeek",
        downloader_type="nzbget",
    )
    summary = recovery.replay_pipeline(probes=_probe("unprobeable"))
    assert _journal_row(rkey)["stage"] == journal.SNATCHED
    assert _drain(queues["pp"]) == []
    assert summary["actions"].get("unknown-unchanged") == 1
    assert "no client id to probe" in capture_logs.text
    assert "transient downloader outage" not in capture_logs.text


def test_unprobeable_with_done_signal_enqueues_pp_not_unknown(queues, tmp_path):
    """#832: unprobeable still hits the done-signal / eviction guard.
    History-evicted completion without placement is COMPLETE (same as
    absent), so recovery re-drives PP instead of looping as a fake outage."""
    rkey = journal.release_key("832b", "nzbgeek", nzbname="Done.cbz")
    folder = _artifact_folder(tmp_path, "Done")
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="832b", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={
            "issueid": "832b",
            "provider": "nzbgeek",
            "nzb_name": "Done.cbz",
            "nzb_folder": folder,
        },
        issueid="832b",
        provider="nzbgeek",
        downloader_type="nzbget",
    )
    summary = recovery.replay_pipeline(probes=_probe("unprobeable"))
    row = _journal_row(rkey)
    assert row["stage"] == journal.DOWNLOADED
    assert summary["actions"].get("complete-pp-enqueued") == 1
    assert summary["actions"].get("unknown-unchanged") is None
    assert len(_drain(queues["pp"])) == 1


def test_nzbget_empty_payload_done_signal_matches_absent_via_builtin_probe(queues):
    """#832: a reconstructed NZBGet row with an empty payload (no NZBID)
    and no nzblog must go through the built-in `_nzbget_history`
    unprobeable branch and match absent — COMPLETE / downloaded / PP
    enqueued — not the #734 unreachable → manual_review path.

    The injectable `unprobeable` seam is not enough: this calls
    `replay_pipeline()` with no probes so the empty-payload branch
    cannot drift from classify's raw-state handling. A complete verdict
    without a usable folder is quarantined at recovery, not handed to PP."""
    rkey = journal.release_key("832c", "nzbgeek", nzbname="Reconstructed.cbz")
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="832c", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={},
        issueid="832c",
        provider="nzbgeek",
        downloader_type="nzbget",
    )
    with patch("comicarr.app.downloads.nzbget.NZBGet.historycheck") as hist:
        summary = recovery.replay_pipeline()
        hist.assert_not_called()
    row = _journal_row(rkey)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert summary["actions"].get("complete-manual-review") == 1
    assert summary["actions"].get("done-unplaced-manual-review") is None
    assert summary["actions"].get("unknown-unchanged") is None
    assert _drain(queues["pp"]) == []
    assert str(row.get("fail_reason") or "").startswith("invalid_recovered_postprocess_command:")


def test_imported_oneoff_missing_nzbid_marks_done_after_library_status_fix(queues):
    """#832 + #831 observed restart: synthetic one-off, empty payload, no
    NZBID, issues already Downloaded with a Location. Recovery's early
    done-check now sees a real done-signal and marks post_processed —
    it must not loop as unknown-unchanged or accuse NZBGet."""
    rkey = "oneoff|nzbgeek|One-Punch.Man.v30.2025.Digital.LuCaZ|hash832r"
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="1099556", Status="Downloaded", Location="v30.cbz"))
        conn.execute(nzblog.insert().values(IssueID="1099556", PROVIDER="nzbgeek"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={},
        issueid="1099556",
        provider="nzbgeek",
        downloader_type="nzbget",
    )
    with patch("comicarr.app.downloads.nzbget.NZBGet.historycheck") as hist:
        summary = recovery.replay_pipeline()
        hist.assert_not_called()
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    assert summary["actions"].get("done-check") == 1
    assert summary["actions"].get("unknown-unchanged") is None
    assert _drain(queues["pp"]) == []


# ---------------------------------------------------------------------------
# Two-marker finalizer — decided ONLY by `moved`, no file probe
# ---------------------------------------------------------------------------


def test_finalizer_moved_finishes_dbfacts_only_no_reimport(queues, monkeypatch):
    rkey = journal.release_key("50", "nzb.su", nzbname="E.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="50", PROVIDER="nzb.su"))
    _insert_journal(
        rkey,
        journal.MOVED,
        payload={"issueid": "50", "provider": "nzb.su"},
        issueid="50",
        provider="nzb.su",
        downloader_type="nzb",
    )
    # If the finalizer tried to re-import it would construct postprocessing._post_process —
    # blow up if that happens for the `moved` path.

    def _boom(*a, **k):
        raise AssertionError("moved path must NOT re-import (no postprocessing._post_process)")

    monkeypatch.setattr(postprocessing, "_post_process", _boom)

    recovery.replay_pipeline(probes=_probe("complete"))

    # nzblog deleted + journal advanced to post_processed (U9 atomic DB-fact).
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    with get_engine().connect() as conn:
        rem = conn.execute(select(nzblog).where(nzblog.c.IssueID == "50")).fetchall()
    assert rem == []
    assert _drain(queues["pp"]) == []


def test_finalizer_post_processing_redrives_in_full(queues, monkeypatch, tmp_path):
    rkey = journal.release_key("51", "nzb.su", nzbname="F.cbz")
    _insert_journal(
        rkey,
        journal.POST_PROCESSING,
        payload={
            "issueid": "51",
            "comicid": "C5",
            "nzb_name": "F.cbz",
            "nzb_folder": _artifact_folder(tmp_path, "F"),
        },
        issueid="51",
        provider="nzb.su",
        downloader_type="nzb",
    )
    calls = {}

    def _fake_post_process(item):
        calls["nzb_name"] = item["nzb_name"]
        calls["rkey"] = item["journal_release_key"]
        calls["ran"] = True

    monkeypatch.setattr(postprocessing, "_post_process", _fake_post_process)
    recovery.replay_pipeline(probes=_probe("complete"))
    assert calls.get("ran") is True
    # Authoritative release_key threaded so postprocessor markers advance THIS
    # row (single-derivation invariant).
    assert calls["rkey"] == rkey
    assert calls["nzb_name"] == "F.cbz"
    # NOT routed through pp_queue (the U4 claim would lose on a row already at
    # post_processing).
    assert _drain(queues["pp"]) == []


# ---------------------------------------------------------------------------
# Snapshot-then-RECHECK — a row a live worker advanced is skipped
# ---------------------------------------------------------------------------


def test_recheck_skips_row_advanced_between_snapshot_and_act(queues, monkeypatch):
    rkey = journal.release_key("60", "nzb.su", nzbname="G.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="60", PROVIDER="nzb.su"))
    _insert_journal(
        rkey, journal.SNATCHED, payload={"issueid": "60"}, issueid="60", provider="nzb.su", downloader_type="nzb"
    )

    real_read_open = journal.read_open

    def _read_open_then_advance():
        rows = real_read_open()
        # Simulate a live worker advancing the row AFTER the snapshot read but
        # BEFORE _resolve_row's recheck.
        journal.record_transition(rkey, journal.POST_PROCESSED)
        return rows

    monkeypatch.setattr(journal, "read_open", _read_open_then_advance)
    summary = recovery.replay_pipeline(probes=_probe("complete"))
    # Rechecked stage is terminal -> skipped, no redundant re-enqueue.
    assert _drain(queues["pp"]) == []
    assert summary["actions"].get("skip-terminal", 0) == 1


def test_recheck_skips_when_stage_advanced_not_terminal(queues, monkeypatch):
    rkey = journal.release_key("61", "nzb.su", nzbname="H.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="61", PROVIDER="nzb.su"))
    _insert_journal(
        rkey, journal.SNATCHED, payload={"issueid": "61"}, issueid="61", provider="nzb.su", downloader_type="nzb"
    )
    real_read_open = journal.read_open

    def _read_open_then_advance():
        rows = real_read_open()
        journal.record_transition(rkey, journal.DOWNLOADED)
        return rows

    monkeypatch.setattr(journal, "read_open", _read_open_then_advance)
    summary = recovery.replay_pipeline(probes=_probe("still"))
    assert _drain(queues["snatched"]) == []
    assert summary["actions"].get("skip-advanced", 0) == 1


# ---------------------------------------------------------------------------
# Monotonic — worker advanced to post_processed before replay write -> no-op
# ---------------------------------------------------------------------------


def test_monotonic_replay_write_is_noop_when_worker_finished(queues):
    rkey = journal.release_key("70", "nzb.su", nzbname="I.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="70", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="70", Status="Post-Processed"))
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "70"},
        issueid="70",
        provider="nzb.su",
        downloader_type="nzb",
    )
    # post_processed is terminal -> excluded from read_open entirely.
    summary = recovery.replay_pipeline(probes=_probe("complete"))
    assert summary["open"] == 0
    assert _drain(queues["pp"]) == []
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED


# ---------------------------------------------------------------------------
# Done-check — Status==Post-Processed -> mark_done, skip
# ---------------------------------------------------------------------------


def test_done_check_marks_done_and_skips(queues):
    rkey = journal.release_key("80", "nzb.su", nzbname="J.cbz")
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="80", Status="Post-Processed"))
    _insert_journal(
        rkey, journal.SNATCHED, payload={"issueid": "80"}, issueid="80", provider="nzb.su", downloader_type="nzb"
    )
    recovery.replay_pipeline(probes=_probe("absent"))
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    assert _drain(queues["pp"]) == []


# ---------------------------------------------------------------------------
# One-off in-flight — synthetic IssueID, nzblog not matchable, kept open
# ---------------------------------------------------------------------------


def test_oneoff_inflight_not_stranded_as_false_done(queues):
    # Synthetic HIGHCOUNT IssueID (>= 900000): nzblog-presence is advisory
    # only; the row must be classified (still) and re-driven, NOT done-checked
    # into a false-complete.
    rkey = journal.release_key(None, "nzb.su", nzbname="K.cbz", discriminant="disc-K")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "900123", "provider": "nzb.su", "download_info": {"nzo_id": "zK"}},
        issueid="900123",
        provider="nzb.su",
        downloader_type="nzb",
    )
    recovery.replay_pipeline(probes=_probe("still"))
    # Kept open + re-driven (re-enqueued), NOT marked done.
    assert _journal_row(rkey)["stage"] == journal.SNATCHED
    assert len(_drain(queues["nzb"])) == 1


# ---------------------------------------------------------------------------
# Per-row error path — one bad row logged + skipped, loop continues, rerunnable
# ---------------------------------------------------------------------------


def test_one_bad_row_skipped_loop_continues_and_is_rerunnable(queues, monkeypatch, capture_logs, tmp_path):
    bad = journal.release_key("90", "nzb.su", nzbname="BAD.cbz")
    good = journal.release_key("91", "nzb.su", nzbname="GOOD.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="90", PROVIDER="nzb.su"))
        conn.execute(nzblog.insert().values(IssueID="91", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="90", Status="Snatched"))
        conn.execute(issues.insert().values(IssueID="91", Status="Snatched"))
    _insert_journal(
        bad,
        journal.SNATCHED,
        payload={
            "issueid": "90",
            "provider": "nzb.su",
            "nzo_id": "bad-90",
            "route": "sabnzbd",
            "nzb_name": "BAD.cbz",
            "nzb_folder": _artifact_folder(tmp_path, "BAD"),
        },
        issueid="90",
        provider="nzb.su",
        downloader_type="nzb",
    )
    _insert_journal(
        good,
        journal.DOWNLOADED,
        payload={
            "issueid": "91",
            "nzb_name": "GOOD.cbz",
            "nzb_folder": _artifact_folder(tmp_path, "GOOD"),
        },
        issueid="91",
        provider="nzb.su",
        downloader_type="nzb",
    )

    real_details = recovery_classify.classify_details
    fail_once = {"done": False}

    def _classify_details(row, probes=None, payload=None, **kwargs):
        if row.get("release_key") == bad and not fail_once["done"]:
            fail_once["done"] = True
            raise RuntimeError("boom: simulated bad row")
        return real_details(row, probes=probes, payload=payload, **kwargs)

    monkeypatch.setattr(recovery_classify, "classify_details", _classify_details)
    summary = recovery.replay_pipeline(probes=_probe("complete"))
    # Good row still processed despite the bad row raising.
    pp = _drain(queues["pp"])
    assert any(i["journal_release_key"] == good for i in pp)
    assert summary["actions"].get("error", 0) == 1
    assert "[RECOVERY]" in capture_logs.text

    # Re-run replay: the skipped bad row is re-attempted (now succeeds).
    summary2 = recovery.replay_pipeline(probes=_probe("complete"))
    pp2 = _drain(queues["pp"])
    assert any(i["journal_release_key"] == bad for i in pp2)
    assert summary2["actions"].get("error", 0) == 0


# ---------------------------------------------------------------------------
# AE3 — same release interrupted across TWO replays -> completed exactly once
# ---------------------------------------------------------------------------


def test_ae3_two_replays_complete_exactly_once(queues, tmp_path):
    rkey = journal.release_key("100", "nzb.su", nzbname="L.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="100", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="100", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.DOWNLOADED,
        payload={
            "issueid": "100",
            "nzb_name": "L.cbz",
            "nzb_folder": _artifact_folder(tmp_path, "L"),
        },
        issueid="100",
        provider="nzb.su",
        downloader_type="nzb",
    )
    # First replay: enqueues PP once.
    recovery.replay_pipeline(probes=_probe("complete"))
    first = _drain(queues["pp"])
    assert len(first) == 1

    # The PP consumer (U4) wins the claim downloaded -> post_processing, then
    # completes -> post_processed. Simulate that durable progression — a real
    # import also writes the library placement facts (#736/#742: without them
    # the terminal row would rightly be reopened by the startup backfill).
    assert journal.record_transition(rkey, journal.POST_PROCESSING) is True
    journal.record_transition(rkey, journal.POST_PROCESSED)
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "100").values(Status="Downloaded", Location="L.cbz"))

    # Second replay (process restarted again): row is terminal -> NOT
    # re-driven. Exactly once overall.
    recovery.replay_pipeline(probes=_probe("complete"))
    assert _drain(queues["pp"]) == []


# ---------------------------------------------------------------------------
# Anchor reconstruction — rebuild missing journal row from durable state
# ---------------------------------------------------------------------------


def test_anchor_reconstruct_when_no_advanced_sibling_and_nzblog_present(queues):
    # Durable snatched + nzblog exist, but the strictly-last journal write was
    # lost (no journal row). No Downloaded/Post-Processed sibling -> rebuild.
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID="200",
                ComicID="C200",
                ComicName="Series",
                Issue_Number="1",
                Status="Snatched",
                Provider="nzb.su",
                Hash=None,
            )
        )
        conn.execute(nzblog.insert().values(IssueID="200", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="200", Status="Snatched"))

    summary = recovery.replay_pipeline(probes=_probe("complete"))
    assert summary["reconstructed"] == 1
    rkey = journal.release_key("200", "nzb.su", nzbname=None, hash=None)
    row = _journal_row(rkey)
    assert row is not None
    # Reconstructed then classified complete; without a usable folder the
    # command is quarantined rather than handed to PP.
    assert summary["actions"].get("complete-manual-review") == 1
    assert _drain(queues["pp"]) == []


def test_completed_release_with_live_snatched_sibling_not_reconstructed(queues):
    # A fully-completed release: the original Status='Snatched' row is NEVER
    # deleted (snatched UniqueConstraint keys on IssueID,Status,Provider) and
    # lives forever ALONGSIDE the Post-Processed row. nzblog absent (deleted
    # on PP success), journal empty. Must NOT reconstruct / re-drive.
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID="201",
                ComicID="C201",
                ComicName="S",
                Issue_Number="1",
                Status="Snatched",
                Provider="nzb.su",
            )
        )
        conn.execute(
            snatched.insert().values(
                IssueID="201",
                ComicID="C201",
                ComicName="S",
                Issue_Number="1",
                Status="Post-Processed",
                Provider="nzb.su",
            )
        )
        conn.execute(issues.insert().values(IssueID="201", Status="Post-Processed"))
        # nzblog absent (PP success deleted it).

    summary = recovery.replay_pipeline(probes=_probe("complete"))
    assert summary["reconstructed"] == 0
    rkey = journal.release_key("201", "nzb.su", nzbname=None, hash=None)
    assert _journal_row(rkey) is None
    assert _drain(queues["pp"]) == []


def test_anchor_already_journaled_not_duplicated(queues):
    # A live Status='Snatched' row whose journal row ALREADY exists -> the
    # residual window does not apply; reconstruction is skipped.
    rkey = journal.release_key("202", "nzb.su", nzbname=None, hash=None)
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID="202",
                ComicID="C202",
                ComicName="S",
                Issue_Number="1",
                Status="Snatched",
                Provider="nzb.su",
            )
        )
        conn.execute(nzblog.insert().values(IssueID="202", PROVIDER="nzb.su"))
        conn.execute(issues.insert().values(IssueID="202", Status="Snatched"))
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "202"},
        issueid="202",
        provider="nzb.su",
        downloader_type="nzb",
    )
    summary = recovery.replay_pipeline(probes=_probe("still"))
    assert summary["reconstructed"] == 0
    # The existing (not duplicated) row is still resolved normally.
    assert len(_drain(queues["nzb"])) == 1


# ---------------------------------------------------------------------------
# Startup availability cap — excess inline post_processing re-drives deferred
# ---------------------------------------------------------------------------


def test_post_processing_redrive_capped_per_pass_and_rerun_processes_rest(queues, monkeypatch, tmp_path):
    """A backlog of `post_processing` rows must not run unbounded full inline
    PP before the web server binds: replay caps inline re-drives per pass,
    defers the excess (loud log), and a re-run processes the remainder
    (replay is idempotent/re-runnable)."""
    cap = recovery._MAX_INLINE_PP_REDRIVE_PER_PASS
    total = cap + 3
    keys = []
    for i in range(total):
        rkey = journal.release_key("PPC%d" % i, "nzb.su", nzbname="C%d.cbz" % i)
        keys.append(rkey)
        _insert_journal(
            rkey,
            journal.POST_PROCESSING,
            payload={
                "issueid": "PPC%d" % i,
                "comicid": "C1",
                "nzb_name": "C%d.cbz" % i,
                "nzb_folder": _artifact_folder(tmp_path, "C%d" % i),
            },
            issueid="PPC%d" % i,
            provider="nzb.su",
            downloader_type="nzb",
        )

    processed = []

    def _fake_post_process(item):
        processed.append(item["journal_release_key"])
        # Mark this row terminal so a re-run does not re-drive it (the
        # finalizer's real C3 block does this; the fake must emulate
        # idempotency so the second pass only picks up the deferred rows).
        journal.mark_done(item["journal_release_key"])

    monkeypatch.setattr(postprocessing, "_post_process", _fake_post_process)

    # Pass 1: only `cap` rows re-driven inline; the rest deferred.
    s1 = recovery.replay_pipeline(probes=_probe("complete"))
    assert len(processed) == cap
    assert s1["actions"].get("post_processing-redrive") == cap
    assert s1["actions"].get("skip-pp-cap-deferred") == total - cap

    # Pass 2: the deferred rows now resume and are processed.
    s2 = recovery.replay_pipeline(probes=_probe("complete"))
    assert len(processed) == total
    assert s2["actions"].get("post_processing-redrive") == total - cap
    assert "skip-pp-cap-deferred" not in s2["actions"]
    assert sorted(processed) == sorted(keys)


# ---------------------------------------------------------------------------
# Story-arc nzblog "S"+IssueArcID vs plain issueid (P1 #2)
# ---------------------------------------------------------------------------
#
# snatch_record.nzblog() stores story-arc rows with IssueID = "S" + str(IssueArcID),
# while the snatched table / journal use the un-prefixed IssueArcID. Recovery
# must match EITHER form or it silently drops in-flight story-arc obligations
# (anchor reconstruction, _nzblog_present presence gate) and orphans story-arc
# nzblog rows on finalize.


def test_anchor_reconstruct_story_arc_nzblog_S_prefixed(queues):
    """In-flight story-arc obligation: snatched IssueID=IssueArcID, nzblog
    IssueID="S"+IssueArcID (same PROVIDER), NO journal row. Anchor
    reconstruction must REBUILD it (not skip it as nzblog-absent/done) and the
    rebuilt row must carry the durable NZBName from the "S"-prefixed nzblog
    row."""
    arcid = "300"  # below HIGHCOUNT floor -> NOT a synthetic one-off
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID=arcid,
                ComicID="C300",
                ComicName="Arc Series",
                Issue_Number="1",
                Status="Snatched",
                Provider="nzb.su",
                Hash=None,
            )
        )
        # Story-arc nzblog row is "S"-prefixed and carries the durable name.
        conn.execute(
            nzblog.insert().values(
                IssueID="S" + arcid,
                PROVIDER="nzb.su",
                NZBName="Arc.Issue.001.cbz",
                SARC="My Story Arc",
            )
        )
        conn.execute(issues.insert().values(IssueID=arcid, Status="Snatched"))
        # Durable story-arc discriminator: snatch_record.foundsearch ALWAYS upserts
        # a storyarcs row keyed IssueArcID for a story-arc snatch, and the
        # snatched IssueID IS that IssueArcID — this is what makes the row a
        # *real* story-arc obligation (so the "S"+id nzblog arm is scoped to
        # arcs only and a plain/arc id collision cannot occur).
        conn.execute(storyarcs.insert().values(IssueArcID=arcid, StoryArc="My Story Arc"))

    summary = recovery.replay_pipeline(probes=_probe("still"))
    assert summary["reconstructed"] == 1
    rkey = journal.release_key(arcid, "nzb.su", nzbname="Arc.Issue.001.cbz", hash=None)
    row = _journal_row(rkey)
    assert row is not None, "story-arc obligation was NOT reconstructed (S-prefix miss)"
    # The durable NZBName came from the "S"-prefixed nzblog row, so a STILL
    # re-drive has a usable name.
    payload = journal.load_payload(row.get("payload_json"))
    assert payload.get("nzbname") == "Arc.Issue.001.cbz"


def test_anchor_reconstruct_plain_issue_still_works_regression(queues):
    """Regression guard for P1 #2: a plain (non-arc) issue whose nzblog row is
    the un-prefixed IssueID must still reconstruct exactly as before."""
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID="301",
                ComicID="C301",
                ComicName="Plain Series",
                Issue_Number="1",
                Status="Snatched",
                Provider="nzb.su",
                Hash=None,
            )
        )
        conn.execute(nzblog.insert().values(IssueID="301", PROVIDER="nzb.su", NZBName="Plain.001.cbz"))
        conn.execute(issues.insert().values(IssueID="301", Status="Snatched"))

    summary = recovery.replay_pipeline(probes=_probe("still"))
    assert summary["reconstructed"] == 1
    rkey = journal.release_key("301", "nzb.su", nzbname="Plain.001.cbz", hash=None)
    assert _journal_row(rkey) is not None


def test_nzblog_present_matches_S_prefixed_story_arc():
    """_nzblog_present must answer True for a story-arc obligation whose
    nzblog row is "S"+IssueArcID — otherwise the anchor-skip presence gate
    reads "nzblog absent => PP done" and silently drops the in-flight arc."""
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="S302", PROVIDER="nzb.su"))
    assert recovery_classify._nzblog_present("302", "nzb.su", story_arc=True) is True
    # Plain issueid still matched (regression).
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="303", PROVIDER="nzb.su"))
    assert recovery_classify._nzblog_present("303", "nzb.su") is True
    # Genuinely absent stays absent.
    assert recovery_classify._nzblog_present("999", "nzb.su") is False


def test_finalizer_moved_deletes_S_prefixed_story_arc_nzblog(queues, monkeypatch):
    """finalize_post_processing on a `moved` story-arc row must delete the
    "S"+IssueArcID nzblog row (PROVIDER-scoped) — not orphan it."""
    arcid = "304"
    rkey = journal.release_key(arcid, "nzb.su", nzbname="Arc.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="S" + arcid, PROVIDER="nzb.su", SARC="Arc"))
        # Real story-arc obligation: storyarcs row keyed IssueArcID == the
        # journal/snatched IssueID (the durable arc discriminator).
        conn.execute(storyarcs.insert().values(IssueArcID=arcid, StoryArc="Arc"))
    _insert_journal(
        rkey,
        journal.MOVED,
        payload={"issueid": arcid, "provider": "nzb.su", "mode": "story_arc"},
        issueid=arcid,
        provider="nzb.su",
        downloader_type="nzb",
    )

    def _boom(*a, **k):
        raise AssertionError("moved path must NOT re-import")

    monkeypatch.setattr(postprocessing, "_post_process", _boom)

    recovery.replay_pipeline(probes=_probe("complete"))

    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    with get_engine().connect() as conn:
        rem = conn.execute(select(nzblog).where(nzblog.c.IssueID == "S" + arcid)).fetchall()
    assert rem == [], "S-prefixed story-arc nzblog row leaked on finalize"


# ---------------------------------------------------------------------------
# Adversarial plain/arc id collision (round-2 correctness completion of #2)
# ---------------------------------------------------------------------------
#
# A PLAIN issue obligation IssueID="302" and an UNRELATED story arc whose
# nzblog row is IssueID="S302" exist under the SAME PROVIDER. The bare
# `IssueID == str(id) OR == "S"+str(id)` widening (incomplete fix #2) would
# let the plain issue read / delete the unrelated arc's "S302" row. The
# completed fix scopes the "S"+id arm to story-arc obligations only (durable
# payload["mode"]/storyarcs discriminator) with an NZBName-pinned fallback,
# so the plain issue must NOT touch the arc row, while a real story-arc
# obligation still matches its own "S"+IssueArcID row (the #2 positives).


def test_plain_issue_does_not_read_unrelated_arc_S_row_in_nzblog_present():
    """has_done_signal/_nzblog_present for a PLAIN issue 302 must NOT read an
    unrelated arc's S302 nzblog presence (no plain 302 row exists; the arc's
    S302 row must not be consumed as the plain issue's presence)."""
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="S302", PROVIDER="nzb.su", SARC="Other Arc"))
    # Explicit plain-issue signal (the journal payload's mode for a plain
    # issue is NOT "story_arc"): the S302 row must be invisible.
    assert recovery_classify._nzblog_present("302", "nzb.su", story_arc=False) is False
    # And via has_done_signal: a plain-issue journal row whose payload mode is
    # not story_arc ⇒ nzblog treated ABSENT ⇒ done-signal True (plain PP
    # completed), NOT a false-presence keeping it open.
    row = {
        "release_key": "rk-302",
        "issueid": "302",
        "provider": "nzb.su",
        "stage": journal.SNATCHED,
        "payload_json": json.dumps({"issueid": "302", "provider": "nzb.su", "mode": "want"}),
    }
    assert recovery_classify.has_done_signal(row) is True


def test_plain_issue_anchor_does_not_pick_unrelated_arc_S_nzbname(queues):
    """_reconstruct_anchors for a PLAIN issue 302 (no storyarcs row) must not
    pick an unrelated arc's S302 NZBName, and must not be mis-skipped by the
    arc row's presence."""
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID="302",
                ComicID="C302",
                ComicName="Plain Series",
                Issue_Number="1",
                Status="Snatched",
                Provider="nzb.su",
                Hash=None,
            )
        )
        conn.execute(issues.insert().values(IssueID="302", Status="Snatched"))
        # The plain issue has its OWN plain nzblog row...
        conn.execute(nzblog.insert().values(IssueID="302", PROVIDER="nzb.su", NZBName="Plain.302.cbz"))
        # ...and an UNRELATED arc has S302 under the SAME provider.
        conn.execute(
            nzblog.insert().values(IssueID="S302", PROVIDER="nzb.su", NZBName="UnrelatedArc.cbz", SARC="Other Arc")
        )

    summary = recovery.replay_pipeline(probes=_probe("still"))
    assert summary["reconstructed"] == 1
    rkey = journal.release_key("302", "nzb.su", nzbname="Plain.302.cbz", hash=None)
    row = _journal_row(rkey)
    assert row is not None, "plain issue must reconstruct off its OWN plain nzblog row"
    payload = journal.load_payload(row.get("payload_json"))
    assert payload.get("nzbname") == "Plain.302.cbz", "must NOT pick the unrelated arc's S302 NZBName"


def test_plain_issue_finalize_does_not_delete_unrelated_arc_S_row(queues, monkeypatch):
    """finalize_post_processing for a PLAIN issue 302 (mode != story_arc, no
    storyarcs row) must NOT delete an unrelated arc's S302 nzblog row."""
    rkey = journal.release_key("302", "nzb.su", nzbname="Plain.302.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="302", PROVIDER="nzb.su", NZBName="Plain.302.cbz"))
        conn.execute(
            nzblog.insert().values(IssueID="S302", PROVIDER="nzb.su", NZBName="UnrelatedArc.cbz", SARC="Other Arc")
        )
    _insert_journal(
        rkey,
        journal.MOVED,
        payload={"issueid": "302", "provider": "nzb.su", "mode": "want", "nzbname": "Plain.302.cbz"},
        issueid="302",
        provider="nzb.su",
        downloader_type="nzb",
    )

    monkeypatch.setattr(
        postprocessing, "_post_process", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no reimport"))
    )

    recovery.replay_pipeline(probes=_probe("complete"))

    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    with get_engine().connect() as conn:
        plain = conn.execute(select(nzblog).where(nzblog.c.IssueID == "302")).fetchall()
        arc = conn.execute(select(nzblog).where(nzblog.c.IssueID == "S302")).fetchall()
    assert plain == [], "the plain issue's own nzblog row must still be deleted"
    assert len(arc) == 1, "the UNRELATED arc's S302 row must NOT be deleted by a plain finalize"


# ===========================================================================
# #734 — a done-signal proves the DOWNLOAD finished, not that the IMPORT ran.
# Recovery must never advance a row to `post_processed` (=> activity
# "import / succeeded") without library placement evidence.
# ===========================================================================


def _issue_row(issueid, status="Snatched", location=None):
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID=issueid, ComicID="C%s" % issueid, Status=status, Location=location))


def test_done_signal_without_placement_is_not_marked_post_processed(queues):
    """#734 repro: done-signal (nzblog ABSENT) + no placement + the
    downloader probe is transiently unreachable. The row must NOT become
    `post_processed`; it is quarantined to manual_review so the operator
    sees needs_attention instead of a false import/succeeded.

    A reconstructed NZBGet row with no client id is a different state
    (`unprobeable`) and matches absent — see
    test_nzbget_empty_payload_done_signal_matches_absent_via_builtin_probe.
    This test injects `unreachable` for the genuine outage path only."""
    rkey = journal.release_key("734", "nzb.su", nzbname="Ghosted.001.cbz")
    _issue_row("734")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "734", "provider": "nzb.su", "nzbname": "Ghosted.001.cbz"},
        issueid="734",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("unreachable"))

    row = _journal_row(rkey)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert str(row["fail_reason"] or "").startswith("done_signal_without_library_placement")
    assert _drain(queues["pp"]) == []
    assert summary["actions"].get("done-check") is None


def test_done_signal_without_placement_redrives_import_when_probe_resolves_folder(queues, tmp_path):
    """When the downloader history is still available and resolves the
    completed folder, the unplaced row falls through to classification and
    is re-driven through PP (real import) instead of being marked done."""
    rkey = journal.release_key("735", "nzb.su", nzbname="Ghosted.002.cbz")
    completed = _artifact_folder(tmp_path, "Ghosted.002")
    _issue_row("735")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "735", "provider": "nzb.su", "nzbname": "Ghosted.002.cbz"},
        issueid="735",
        provider="nzb.su",
        downloader_type="nzb",
    )

    probes = _probe({"status": True, "location": completed, "name": "Ghosted.002.cbz"})
    recovery.replay_pipeline(probes=probes)

    row = _journal_row(rkey)
    assert row["stage"] == journal.DOWNLOADED, "#734: unplaced done-signal row is re-driven, not marked done"
    items = _drain(queues["pp"])
    assert len(items) == 1
    assert items[0]["nzb_folder"] == completed
    assert items[0]["journal_release_key"] == rkey


def test_done_signal_with_placement_evidence_still_marks_done(queues):
    """The history-eviction guard is preserved: nzblog absent AND the issue
    row shows the import happened (Location written by placement) => the
    done-check marks the journal terminal without re-importing."""
    rkey = journal.release_key("736", "nzb.su", nzbname="Ghosted.003.cbz")
    _issue_row("736", status="Downloaded", location="Ghosted 003 (2026).cbz")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "736", "provider": "nzb.su", "nzbname": "Ghosted.003.cbz"},
        issueid="736",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("absent"))

    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    assert summary["actions"].get("done-check") == 1
    assert _drain(queues["pp"]) == []


# ===========================================================================
# #742 — rows already falsely terminalized to `post_processed` by the
# pre-#736 code have no open obligation for replay to revisit. The startup
# backfill must reopen exactly those rows (terminal post_processed, library
# still tracks the issue, NO placement evidence, no operator-intent status)
# so the #736 placement contract re-evaluates them in the same pass.
# ===========================================================================


def test_false_terminal_without_placement_is_reopened_and_quarantined(queues):
    """#742 repro: a row the pre-#736 recovery marked `post_processed` off a
    bare done-signal — issue still Snatched, Location NULL, files stranded in
    the download directory. The backfill reopens it; the downloader cannot be
    probed (old payload has no client id), so the #736 path quarantines it to
    manual_review with the placement reason instead of leaving it a false
    import/succeeded forever."""
    rkey = journal.release_key("742", "nzb.su", nzbname="Stranded.001.cbz")
    _issue_row("742")
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "742", "provider": "nzb.su", "nzbname": "Stranded.001.cbz"},
        issueid="742",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("unreachable"))

    assert summary["reopened_false_terminal"] == 1
    row = _journal_row(rkey)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert str(row["fail_reason"] or "").startswith("done_signal_without_library_placement")
    assert _drain(queues["pp"]) == []


def test_false_terminal_reopen_redrives_import_when_probe_resolves_folder(queues, tmp_path):
    """When the downloader history still resolves the completed folder, a
    reopened #742 row is re-driven through PP (real import) in the SAME
    replay pass instead of being quarantined."""
    rkey = journal.release_key("743", "nzb.su", nzbname="Stranded.002.cbz")
    completed = _artifact_folder(tmp_path, "Stranded.002")
    _issue_row("743")
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={
            "issueid": "743",
            "provider": "nzb.su",
            "nzbname": "Stranded.002.cbz",
            "download_info": {"nzo_id": "nzo743"},
        },
        issueid="743",
        provider="nzb.su",
        downloader_type="nzb",
    )

    probes = _probe({"status": True, "location": completed, "name": "Stranded.002.cbz"})
    summary = recovery.replay_pipeline(probes=probes)

    assert summary["reopened_false_terminal"] == 1
    row = _journal_row(rkey)
    assert row["stage"] == journal.DOWNLOADED
    items = _drain(queues["pp"])
    assert len(items) == 1
    assert items[0]["nzb_folder"] == completed
    assert items[0]["journal_release_key"] == rkey


def test_legit_post_processed_with_placement_is_left_terminal(queues):
    """A genuinely-imported row (Location written by placement) must NEVER be
    reopened — the backfill is scoped to rows the library contradicts."""
    rkey = journal.release_key("744", "nzb.su", nzbname="Placed.001.cbz")
    _issue_row("744", status="Downloaded", location="Placed 001 (2026).cbz")
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "744", "provider": "nzb.su", "nzbname": "Placed.001.cbz"},
        issueid="744",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert summary["reopened_false_terminal"] == 0
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    assert _drain(queues["pp"]) == []


def test_post_processed_oneoff_is_left_terminal(queues):
    """A synthetic-HIGHCOUNT one-off has no library row by design — placement
    is unverifiable, so the backfill must leave it terminal."""
    rkey = "oneoff|nzb.su|OneOff.cbz|disc1"
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "900001", "provider": "nzb.su", "nzbname": "OneOff.cbz"},
        issueid="900001",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("unreachable"))

    assert summary["reopened_false_terminal"] == 0
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED


def test_post_processed_with_operator_intent_status_is_left_terminal(queues):
    """An issue the operator has since set to Ignored/Skipped/Archived is an
    explicit decision — the backfill must not resurrect the download."""
    rkey = journal.release_key("745i", "nzb.su", nzbname="Ignored.001.cbz")
    _issue_row("745i", status="Ignored")
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "745i", "provider": "nzb.su", "nzbname": "Ignored.001.cbz"},
        issueid="745i",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("unreachable"))

    assert summary["reopened_false_terminal"] == 0
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED


def test_post_processed_with_no_library_row_is_left_terminal(queues):
    """The library no longer tracks the issue (series removed): nothing to
    recover into, so the row stays terminal."""
    rkey = journal.release_key("746", "nzb.su", nzbname="Deleted.001.cbz")
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "746", "provider": "nzb.su", "nzbname": "Deleted.001.cbz"},
        issueid="746",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("unreachable"))

    assert summary["reopened_false_terminal"] == 0
    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED


def test_backfill_is_idempotent_across_restarts(queues):
    """Second boot after the quarantine: the row is manual_review, not
    post_processed — the backfill must not touch it again."""
    rkey = journal.release_key("747", "nzb.su", nzbname="Stranded.003.cbz")
    _issue_row("747")
    _insert_journal(
        rkey,
        journal.POST_PROCESSED,
        payload={"issueid": "747", "provider": "nzb.su", "nzbname": "Stranded.003.cbz"},
        issueid="747",
        provider="nzb.su",
        downloader_type="nzb",
    )

    first = recovery.replay_pipeline(probes=_probe("unreachable"))
    assert first["reopened_false_terminal"] == 1
    assert _journal_row(rkey)["stage"] == journal.MANUAL_REVIEW

    second = recovery.replay_pipeline(probes=_probe("unreachable"))
    assert second["reopened_false_terminal"] == 0
    assert _journal_row(rkey)["stage"] == journal.MANUAL_REVIEW


def test_reopen_false_terminal_only_demotes_post_processed():
    """journal.reopen_false_terminal is the single sanctioned backward write:
    gated on stage == post_processed exactly — failed / manual_review / open
    rows and absent keys are all no-ops."""
    done = _insert_journal("j742-done|p", journal.POST_PROCESSED, issueid="800", provider="p")
    assert journal.reopen_false_terminal(done["release_key"]) is True
    row = journal.read_one(done["release_key"])
    assert row["stage"] == journal.SNATCHED
    assert row["stage_rank"] == journal.stage_rank(journal.SNATCHED)

    failed = _insert_journal("j742-failed|p", journal.FAILED, issueid="801", provider="p")
    review = _insert_journal("j742-review|p", journal.MANUAL_REVIEW, issueid="802", provider="p")
    open_row = _insert_journal("j742-open|p", journal.DOWNLOADED, issueid="803", provider="p")
    assert journal.reopen_false_terminal(failed["release_key"]) is False
    assert journal.reopen_false_terminal(review["release_key"]) is False
    assert journal.reopen_false_terminal(open_row["release_key"]) is False
    assert journal.reopen_false_terminal("j742-absent|p") is False
    assert journal.read_one(failed["release_key"])["stage"] == journal.FAILED
    assert journal.read_one(review["release_key"])["stage"] == journal.MANUAL_REVIEW
    assert journal.read_one(open_row["release_key"])["stage"] == journal.DOWNLOADED


def test_done_signal_without_placement_absent_probe_enqueues_pp_not_done(queues):
    """Downloader history evicted (probe absent) + done-signal + NO placement:
    the cross-check inside classification still yields COMPLETE (never GONE).
    Recovery validates the PP command before enqueue and quarantines a
    missing folder instead of marking the row post_processed."""
    rkey = journal.release_key("737", "nzb.su", nzbname="Ghosted.004.cbz")
    _issue_row("737")
    _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "737", "provider": "nzb.su", "nzbname": "Ghosted.004.cbz"},
        issueid="737",
        provider="nzb.su",
        downloader_type="nzb",
    )

    summary = recovery.replay_pipeline(probes=_probe("absent"))

    row = _journal_row(rkey)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert summary["actions"].get("done-check") is None
    assert summary["actions"].get("complete-manual-review") == 1
    assert _drain(queues["pp"]) == []
    assert str(row.get("fail_reason") or "").startswith("invalid_recovered_postprocess_command:")


# ===========================================================================
# A `post_processing` row whose work is PROVABLY already done must self-heal.
#
# The inverse of the #734 rule above, through the SAME evidence gate: #734
# says absent placement evidence must never be promoted to post_processed;
# this says positive placement evidence (issue `Downloaded` + a verified file
# under the series root) proves the move committed and only the marker write
# was lost — so recovery finishes the DB facts instead of re-driving PP
# forever against a source folder it already emptied.
# ===========================================================================


def _placed_issue(tmp_path, issueid, filename, *, status="Downloaded", create=True, location=None):
    """Create a comics row with a real series root plus an issue row, and
    (optionally) the placed file itself. Returns the series root."""
    root = tmp_path / ("series-%s" % issueid)
    root.mkdir(exist_ok=True)
    if create:
        (root / filename).write_bytes(b"cbz")
    with get_engine().begin() as conn:
        conn.execute(comics.insert().values(ComicID="C%s" % issueid, ComicLocation=str(root)))
        conn.execute(
            issues.insert().values(
                IssueID=issueid,
                ComicID="C%s" % issueid,
                Status=status,
                Location=str(root / filename) if location is None else location,
            )
        )
    return root


def _pp_obligation(tmp_path, issueid, name):
    rkey = journal.release_key(issueid, "nzb.su", nzbname=name)
    _insert_journal(
        rkey,
        journal.POST_PROCESSING,
        payload={
            "issueid": issueid,
            "comicid": "C%s" % issueid,
            "nzb_name": name,
            "nzb_folder": _artifact_folder(tmp_path, "src-%s" % issueid),
        },
        issueid=issueid,
        provider="nzb.su",
        downloader_type="nzb",
    )
    return rkey


def _forbid_reimport(monkeypatch):

    monkeypatch.setattr(
        postprocessing,
        "_post_process",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not re-drive a fulfilled obligation")),
    )


def _capture_reimport(monkeypatch):
    calls = {}

    def _fake_post_process(item):
        calls["rkey"] = item["journal_release_key"]
        calls["ran"] = True

    monkeypatch.setattr(postprocessing, "_post_process", _fake_post_process)
    return calls


def test_post_processing_with_verified_placement_finishes_without_redrive(queues, tmp_path, monkeypatch):
    """The file is already in the library and the issue reads Downloaded, so
    the move committed — recovery must close the obligation with DB facts
    only, exactly as it does for a `moved` row, and never re-import."""
    _placed_issue(tmp_path, "901", "Series v01.cbz")
    rkey = _pp_obligation(tmp_path, "901", "Series.v01.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="901", PROVIDER="nzb.su", NZBName="Series.v01.cbz"))
    _forbid_reimport(monkeypatch)

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    assert summary["actions"].get("post_processing-already-fulfilled") == 1
    with get_engine().connect() as conn:
        assert conn.execute(select(nzblog).where(nzblog.c.IssueID == "901")).fetchall() == []
    assert _drain(queues["pp"]) == []


def test_post_processing_not_downloaded_still_redrives(queues, tmp_path, monkeypatch):
    """A placed-looking file is not enough: until the issue row itself reads
    Downloaded the obligation is unproven, so the pre-existing re-drive must
    still run."""
    _placed_issue(tmp_path, "902", "Series v02.cbz", status="Snatched")
    rkey = _pp_obligation(tmp_path, "902", "Series.v02.cbz")
    calls = _capture_reimport(monkeypatch)

    recovery.replay_pipeline(probes=_probe("complete"))

    assert calls.get("ran") is True
    assert calls["rkey"] == rkey


def test_post_processing_with_missing_file_still_redrives(queues, tmp_path, monkeypatch):
    """A Downloaded row whose Location does not exist on disk is NOT evidence
    — the check fails closed and the obligation is re-driven."""
    _placed_issue(tmp_path, "903", "Series v03.cbz", create=False)
    _pp_obligation(tmp_path, "903", "Series.v03.cbz")
    calls = _capture_reimport(monkeypatch)

    recovery.replay_pipeline(probes=_probe("complete"))

    assert calls.get("ran") is True


def test_post_processing_with_file_outside_series_root_still_redrives(queues, tmp_path, monkeypatch):
    """A file that exists but resolves OUTSIDE the series root proves nothing
    about this series, so it must not close the obligation."""
    stray = tmp_path / "stray.cbz"
    stray.write_bytes(b"cbz")
    _placed_issue(tmp_path, "904", "Series v04.cbz", create=False, location=str(stray))
    _pp_obligation(tmp_path, "904", "Series.v04.cbz")
    calls = _capture_reimport(monkeypatch)

    recovery.replay_pipeline(probes=_probe("complete"))

    assert calls.get("ran") is True


def test_post_processing_with_file_in_a_retained_folder_still_redrives(queues, tmp_path, monkeypatch):
    """Only the damaged-manga check counts the folders a moved series kept."""
    old_folder = _placed_issue(tmp_path, "905", "Series v05.cbz")
    new_folder = tmp_path / "moved"
    new_folder.mkdir()
    with get_engine().begin() as conn:
        conn.execute(
            comics.update()
            .where(comics.c.ComicID == "C905")
            .values(ComicLocation=str(new_folder), RetainedLocations=json.dumps([str(old_folder)]))
        )
    _pp_obligation(tmp_path, "905", "Series.v05.cbz")
    calls = _capture_reimport(monkeypatch)

    recovery.replay_pipeline(probes=_probe("complete"))

    assert calls.get("ran") is True


def test_fulfilled_backlog_larger_than_the_cap_drains_in_one_pass(queues, tmp_path, monkeypatch):
    """The inline cap exists to bound expensive re-drives. A provably
    fulfilled row costs only the same DB facts as `moved`, so it must not be
    charged to that budget — otherwise a backlog of already-done rows needs
    one restart per five to clear."""
    keys = []
    for n in range(_MAX_INLINE_PP_REDRIVE_PER_PASS + 3):
        issueid = "95%d" % n
        _placed_issue(tmp_path, issueid, "Series v%02d.cbz" % n)
        keys.append(_pp_obligation(tmp_path, issueid, "Series.v%02d.cbz" % n))
    _forbid_reimport(monkeypatch)

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert summary["actions"].get("skip-pp-cap-deferred") is None
    assert all(_journal_row(k)["stage"] == journal.POST_PROCESSED for k in keys)


def test_fulfilled_row_still_closes_after_the_cap_is_exhausted(queues, tmp_path, monkeypatch):
    """Fulfilment is checked BEFORE the cap, not after.

    The all-fulfilled test above cannot show this: with nothing to re-drive
    the counter never increments, so the cap is never reached and the
    deferral branch never runs. Here the budget is spent in full by real
    re-drives first, and the fulfilled row arrives last, if a later change
    consulted the cap before the fulfilment check, this row would defer
    instead of closing, and every other test would stay green.
    """
    # _MAX unfulfilled rows, oldest-first, consume the whole re-drive budget.
    for n in range(_MAX_INLINE_PP_REDRIVE_PER_PASS):
        _pp_obligation(tmp_path, "97%d" % n, "Nope.v%02d.cbz" % n)

    # One fulfilled row, stamped newer so read_open()'s oldest-first ordering
    # puts it after the cap has already been spent.
    _placed_issue(tmp_path, "979", "Series v79.cbz")
    fulfilled = _pp_obligation(tmp_path, "979", "Series.v79.cbz")
    with get_engine().begin() as conn:
        conn.execute(
            pipeline_journal.update()
            .where(pipeline_journal.c.release_key == fulfilled)
            .values(updated_date="2026-05-18 00:00:00")
        )

    redriven = []

    def _fake_post_process(item):
        redriven.append(item["journal_release_key"])

    monkeypatch.setattr(postprocessing, "_post_process", _fake_post_process)

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert len(redriven) == _MAX_INLINE_PP_REDRIVE_PER_PASS, "the cap must still bound real re-drives"
    assert fulfilled not in redriven, "a fulfilled obligation must never be re-imported"
    assert summary["actions"].get("skip-pp-cap-deferred") is None
    assert _journal_row(fulfilled)["stage"] == journal.POST_PROCESSED, (
        "fulfilled row was deferred by a budget it does not spend"
    )


def test_unfulfilled_rows_are_still_capped(queues, tmp_path, monkeypatch):
    """The cap still bounds real re-drives: with no placement evidence, only
    _MAX_INLINE_PP_REDRIVE_PER_PASS rows run and the rest defer."""
    for n in range(_MAX_INLINE_PP_REDRIVE_PER_PASS + 3):
        _pp_obligation(tmp_path, "96%d" % n, "Nope.v%02d.cbz" % n)
    ran = {"count": 0}

    def _fake_post_process(item):
        ran["count"] += 1

    monkeypatch.setattr(postprocessing, "_post_process", _fake_post_process)

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert ran["count"] == _MAX_INLINE_PP_REDRIVE_PER_PASS
    assert summary["actions"].get("skip-pp-cap-deferred") == 3


def test_unanswerable_story_arc_clears_the_S_anchor_from_nzb_name(queues, tmp_path, monkeypatch):
    """When the story-arc discriminator cannot answer, the fallback narrows the
    nzblog delete by release NAME so it can safely clear both the plain and the
    `S<issueid>` anchor. The PP seam writes that name as `nzb_name`, so reading
    only `nzbname` left the fallback nameless, deleted just the unprefixed row,
    and still advanced the journal to `post_processed` — stranding the `S`
    anchor with no obligation left to clean it up."""
    _placed_issue(tmp_path, "902", "Arc v01.cbz")
    rkey = _pp_obligation(tmp_path, "902", "Arc.v01.cbz")
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="902", PROVIDER="nzb.su", NZBName="Arc.v01.cbz"))
        conn.execute(nzblog.insert().values(IssueID="S902", PROVIDER="nzb.su", NZBName="Arc.v01.cbz"))
    # the discriminator's own unanswerable case: no issueid, or the lookup raised
    from comicarr.app.downloads import _postprocess_completion

    monkeypatch.setattr(_postprocess_completion, "_is_story_arc_obligation", lambda issueid: None)
    _forbid_reimport(monkeypatch)

    summary = recovery.replay_pipeline(probes=_probe("complete"))

    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
    assert summary["actions"].get("post_processing-already-fulfilled") == 1
    with get_engine().connect() as conn:
        left = conn.execute(select(nzblog.c.IssueID).where(nzblog.c.IssueID.in_(["902", "S902"]))).fetchall()
    assert left == [], "story-arc S anchor was stranded: %r" % (left,)


def test_stop_rows_rotate_then_quarantine_after_recovery_bound(queues, monkeypatch, tmp_path):
    """A legacy stop leaves post_processing open. Re-drives rotate oldest-first
    so the cap cannot pin the same rows, then the restart bound quarantines."""
    from comicarr.app.acquisition.runs import MAX_RECOVERY_ATTEMPTS

    monkeypatch.setattr(recovery, "_ENQUEUE_THROTTLE_SECONDS", 0)
    total = _MAX_INLINE_PP_REDRIVE_PER_PASS + 1
    keys = []
    for i in range(total):
        rkey = journal.release_key("STOP%d" % i, "nzb.su", nzbname="S%d.cbz" % i)
        keys.append(rkey)
        with get_engine().begin() as conn:
            conn.execute(
                pipeline_journal.insert().values(
                    release_key=rkey,
                    stage=journal.POST_PROCESSING,
                    stage_rank=journal.stage_rank(journal.POST_PROCESSING),
                    updated_date="2026-05-17 00:00:%02d" % i,
                    payload_json=json.dumps(
                        {
                            "issueid": "STOP%d" % i,
                            "comicid": "C1",
                            "nzb_name": "S%d.cbz" % i,
                            "nzb_folder": _artifact_folder(tmp_path, "S%d" % i),
                        }
                    ),
                    issueid="STOP%d" % i,
                    provider="nzb.su",
                    downloader_type="nzb",
                )
            )

    attempted = []

    def stop_execute(item):
        attempted.append(item["journal_release_key"])
        return None

    monkeypatch.setattr(postprocessing, "_execute", stop_execute)

    newest = keys[-1]
    for _ in range(3):
        recovery.replay_pipeline(probes=_probe("complete"))

    assert newest in attempted, "the newest row must be re-driven within three passes"

    for _ in range(MAX_RECOVERY_ATTEMPTS * 2):
        if all((_journal_row(key) or {}).get("stage") == journal.MANUAL_REVIEW for key in keys):
            break
        recovery.replay_pipeline(probes=_probe("complete"))

    for key in keys:
        row = _journal_row(key)
        assert row["stage"] == journal.MANUAL_REVIEW
        assert str(row.get("fail_reason") or "").startswith("recovery_attempts_exhausted")


def _seed_gone_getcomics_grab(issue_status):
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="77", ComicID="1", Status=issue_status))
        conn.execute(
            snatched.insert().values(
                IssueID="77",
                ComicID="1",
                ComicName="Example",
                Issue_Number="3",
                Status="Snatched",
                Provider="DDL(GetComics)",
            )
        )
        conn.execute(nzblog.insert().values(IssueID="77", PROVIDER="DDL(GetComics)", NZBName="Example.3.(2015)"))


def _issue_status(issueid):
    with get_engine().connect() as conn:
        return conn.execute(select(issues.c.Status).where(issues.c.IssueID == issueid)).scalar_one()


@pytest.mark.parametrize("chosen", ["Skipped", "Ignored", "Archived"])
def test_replay_keeps_a_status_the_operator_set_after_a_gone_download(queues, chosen):
    _seed_gone_getcomics_grab(chosen)

    summary = recovery.replay_pipeline()

    assert summary["reconstructed"] == 1
    assert summary["actions"] == {"gone-failed": 1}
    assert _issue_status("77") == chosen

    again = recovery.replay_pipeline()

    assert again["band_reconcile"]["results"] == {"blocklisted_status_kept": 1}
    assert _issue_status("77") == chosen


def test_replay_still_rewants_an_issue_stranded_at_snatched(queues):
    _seed_gone_getcomics_grab("Snatched")

    summary = recovery.replay_pipeline()

    assert summary["actions"] == {"gone-failed": 1}
    assert _issue_status("77") == "Wanted"


def test_restart_rewants_a_stranded_issue_once_then_keeps_the_operators_status(queues):
    _seed_gone_getcomics_grab("Snatched")
    recovery.replay_pipeline()
    assert _issue_status("77") == "Wanted"

    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "77").values(Status="Skipped"))
    again = recovery.replay_pipeline()

    assert again["band_reconcile"]["results"] == {"blocklisted_status_kept": 1}
    assert _issue_status("77") == "Skipped"


@pytest.mark.parametrize(
    ("answer", "action", "expected"), [("still", "still-reenqueued", "Snatched"), ("absent", "gone-failed", "Wanted")]
)
def test_replay_leaves_the_status_to_a_newer_grab(queues, answer, action, expected):
    """An old failed row must not re-want an issue that a newer grab is
    downloading; when this same start finds that grab gone, it is re-wanted."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="77", ComicID="1", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="77", PROVIDER="nzbgeek", NZBName="Example.3"))
    _insert_journal("77|ddl|ddl:1", journal.FAILED, issueid="77", provider="DDL", fail_reason="download_gone")
    _insert_journal(
        "77|nzbgeek",
        journal.SNATCHED,
        payload={"issueid": "77", "provider": "nzbgeek", "nzo_id": "SABnzbd_nzo_1"},
        issueid="77",
        provider="nzbgeek",
        downloader_type="nzb",
        nzbname="Example.3",
    )

    summary = recovery.replay_pipeline(probes=_probe(answer))

    assert summary["band_reconcile"]["results"] == {"blocklisted_status_kept": 1}
    assert summary["actions"] == {action: 1}
    assert _issue_status("77") == expected


def test_replay_rewants_when_the_grab_and_its_rebuilt_getcomics_record_are_both_gone(queues):
    _seed_gone_getcomics_grab("Snatched")
    # A start of an earlier version rebuilt this one beside the grab's own record.
    _insert_journal(
        "77|ddl(getcomics)|ddl:Example.3.(2015)",
        journal.SNATCHED,
        payload={"issueid": "77", "provider": "DDL(GetComics)"},
        issueid="77",
        provider="DDL(GetComics)",
        downloader_type="ddl",
        nzbname="Example.3.(2015)",
    )
    _insert_journal(
        "77|ddl|ddl:1",
        journal.SNATCHED,
        payload={"issueid": "77", "provider": "DDL", "ddl_id": "1", "ddl": True},
        issueid="77",
        provider="DDL",
        downloader_type="ddl",
        nzbname="Example.3.(2015)",
    )
    with get_engine().begin() as conn:
        conn.execute(nzblog.insert().values(IssueID="77", PROVIDER="DDL", NZBName="Example.3.(2015)"))

    summary = recovery.replay_pipeline()

    assert summary["reconstructed"] == 0
    assert summary["actions"] == {"gone-failed": 2}
    assert _issue_status("77") == "Wanted"


# ===========================================================================
# Startup scans read the download history once, not once per past download.
# ===========================================================================


def _seed_history(start, count):
    """Finished downloads as post-processing leaves them: the `Snatched` row
    stays beside a `Post-Processed` one and the journal row is terminal."""
    with get_engine().begin() as conn:
        for number in range(start, start + count):
            issueid = str(number)
            conn.execute(issues.insert().values(IssueID=issueid, Status="Downloaded", Location="a.cbz"))
            for status in ("Snatched", "Post-Processed"):
                conn.execute(snatched.insert().values(IssueID=issueid, Status=status, Provider="nzb.su"))
            conn.execute(
                pipeline_journal.insert().values(
                    release_key="%s|nzb.su" % issueid,
                    issueid=issueid,
                    provider="nzb.su",
                    stage=journal.POST_PROCESSED,
                    stage_rank=journal.stage_rank(journal.POST_PROCESSED),
                    updated_date="2026-05-17 00:00:00",
                )
            )


def _count_statements(run):
    statements = []

    def seen(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(get_engine(), "before_cursor_execute", seen)
    try:
        run()
    finally:
        event.remove(get_engine(), "before_cursor_execute", seen)
    return len(statements)


def test_startup_cost_does_not_grow_with_finished_downloads(queues):
    _seed_history(1, 1)
    few = _count_statements(recovery.replay_pipeline)
    _seed_history(2, 40)

    assert _count_statements(recovery.replay_pipeline) == few


def _mixed_history():
    """Every combination that decides whether a history row needs work."""
    snatches = []
    logged = []
    library = {issues: [], annuals: [], storyarcs: []}
    terminal = []
    number = 1000
    for sibling in (None, "Downloaded", "Post-Processed", "Failed"):
        for nzblog_id in (None, "%s", "S%s"):
            for provider in ("nzb.su", "DDL", ""):
                for arc in (False, True):
                    number += 1
                    issueid = str(number)
                    snatches.append({"IssueID": issueid, "Status": "Snatched", "Provider": provider})
                    if sibling:
                        snatches.append({"IssueID": issueid, "Status": sibling, "Provider": provider})
                    if nzblog_id:
                        logged.append({"IssueID": nzblog_id % issueid, "PROVIDER": provider or "dog", "NZBName": "n"})
                    if arc:
                        library[storyarcs].append({"IssueArcID": issueid, "Status": "Snatched"})
    # Another provider finishing the issue says nothing about this grab.
    snatches += [
        {"IssueID": "2000", "Status": "Snatched", "Provider": "nzb.su"},
        {"IssueID": "2000", "Status": "Post-Processed", "Provider": "dog"},
        {"IssueID": "900010", "Status": "Snatched", "Provider": "nzb.su"},
        {"IssueID": "900099", "Status": "Snatched", "Provider": "nzb.su"},
        {"IssueID": None, "Status": "Snatched", "Provider": "nzb.su"},
    ]
    logged += [{"IssueID": "2000", "PROVIDER": "nzb.su"}, {"IssueID": None, "PROVIDER": "nzb.su"}]
    statuses = (None, "", "Snatched", "Wanted", "Failed", "Downloaded", "Skipped", "Archived")
    for table, key in ((issues, "IssueID"), (annuals, "IssueID"), (storyarcs, "IssueArcID")):
        for status in statuses:
            for location in (None, " \t", "a.cbz"):
                for mode in (None, "want", "story_arc"):
                    number += 1
                    library[table].append({key: str(number), "Status": status, "Location": location})
                    terminal.append((str(number), {"mode": mode} if mode else None))
    # One library row still wanted, the other already placed.
    library[issues].append({"IssueID": "3000", "Status": "Wanted"})
    library[storyarcs].append({"IssueArcID": "3000", "Status": "Downloaded"})
    terminal += [("3000", None), ("3001", None), ("900010", None), (None, None)]
    return snatches, logged, library, terminal


def test_startup_scans_change_the_rows_that_checking_every_row_would(monkeypatch):
    monkeypatch.setattr(runtime.current().config, "HIGHCOUNT", 900050)
    monkeypatch.setattr(journal, "_now", lambda: "2026-05-17 00:00:00")
    snatches, logged, library, terminal = _mixed_history()

    def scan():
        with get_engine().begin() as conn:
            for table in (snatched, nzblog, issues, annuals, storyarcs, pipeline_journal):
                conn.execute(table.delete())
            for table, rows in ((snatched, snatches), (nzblog, logged), *library.items()):
                for row in rows:
                    conn.execute(table.insert().values(**row))
        for number, (issueid, payload) in enumerate(terminal):
            _insert_journal("done-%d" % number, journal.POST_PROCESSED, payload=payload, issueid=issueid)
        changed = (recovery._reclassify_false_terminal_imports(), recovery._reconstruct_anchors())
        with get_engine().connect() as conn:
            rows = [dict(row._mapping) for row in conn.execute(select(pipeline_journal))]
        return changed, sorted(rows, key=lambda row: row["release_key"])

    narrowed = scan()
    monkeypatch.setattr(recovery, "_select_history", lambda stmt, **hints: recovery.db.select_all(stmt))
    checked_every_row = scan()

    assert narrowed == checked_every_row
    assert min(narrowed[0]) > 10


def test_startup_scans_check_every_row_when_the_hints_cannot_be_read(monkeypatch):
    """MySQL raises when it compares columns of two different collations."""
    _seed_history(1, 1)
    _issue_row("742")
    _insert_journal("742|nzb.su", journal.POST_PROCESSED, issueid="742", provider="nzb.su")
    with get_engine().begin() as conn:
        conn.execute(snatched.insert().values(IssueID="200", Status="Snatched", Provider="nzb.su"))
        conn.execute(nzblog.insert().values(IssueID="200", PROVIDER="nzb.su"))
    read = recovery.db.select_all

    def refuse_hints(stmt):
        if {"advanced", "unplaced"} & set(stmt.selected_columns.keys()):
            raise RuntimeError("Illegal mix of collations")
        return read(stmt)

    monkeypatch.setattr(recovery.db, "select_all", refuse_hints)

    assert recovery._reclassify_false_terminal_imports() == 1
    assert recovery._reconstruct_anchors() == 1
    assert _journal_row("742|nzb.su")["stage"] == journal.SNATCHED
    assert _journal_row("200|nzb.su")["stage"] == journal.SNATCHED


@pytest.mark.parametrize("status, rebuilt", [("Queued", 0), ("Completed", 1)])
def test_a_direct_download_still_in_the_queue_gets_no_second_journal_row(queues, status, rebuilt):
    with get_engine().begin() as conn:
        conn.execute(
            snatched.insert().values(
                IssueID="210", ComicID="C210", Issue_Number="1", Status="Snatched", Provider="DDL(GetComics)"
            )
        )
        conn.execute(nzblog.insert().values(IssueID="210", PROVIDER="DDL(GetComics)"))
        conn.execute(issues.insert().values(IssueID="210", Status="Snatched"))
        conn.execute(ddl_info.insert().values(ID="4241", issueid="210", status=status))

    assert recovery.replay_pipeline(probes=_probe("still"))["reconstructed"] == rebuilt


def _grab_on_its_way(monkeypatch, journal_label, link_label, client, mode="want", link_id="78"):
    """A grab as the search stores it: the journal's label holds the indexer's type, nzblog's does not."""
    for name in ("use_sabnzbd", "use_nzbget", "use_qbittorrent", "use_deluge", "use_rtorrent"):
        monkeypatch.setattr(runtime.current(), name, name == "use_" + client, raising=False)
    rkey = journal.release_key("78", journal_label)
    with get_engine().begin() as conn:
        if link_label:
            conn.execute(nzblog.insert().values(IssueID=link_id, PROVIDER=link_label))
        conn.execute(issues.insert().values(IssueID="78", Status="Snatched"))
    return _insert_journal(
        rkey,
        journal.SNATCHED,
        payload={"issueid": "78", "mode": mode, "route": client},
        issueid="78",
        provider=journal_label,
        downloader_type=client,
    )


def _nothing_answers(row):
    return "unreachable"


@pytest.mark.parametrize(
    "journal_label, link_label, client",
    [
        ("Indexer (newznab)", "Indexer", "sabnzbd"),
        ("Indexer (newznab)", "Indexer", "nzbget"),
        ("Indexer (newznab) [RSS]", "indexer", "sabnzbd"),
        ("Indexer (newznab)", "Indexer [nzbhydra]", "sabnzbd"),
        ("Prowlarr (Usenet) (newznab)", "Prowlarr (Usenet)", "nzbget"),
        ("Prowlarr (torznab)", "Prowlarr", "qbittorrent"),
        ("Tracker (torznab)", "Tracker", "deluge"),
        ("experimental", "experimental", "sabnzbd"),
    ],
)
def test_a_client_that_is_still_starting_does_not_send_its_downloads_to_the_person(
    queues, monkeypatch, journal_label, link_label, client
):
    """After a restart of the host, Comicarr can be up before SABnzbd."""
    rkey = _grab_on_its_way(monkeypatch, journal_label, link_label, client)["release_key"]

    recovery.replay_pipeline(probes={client: _nothing_answers})

    row = _journal_row(rkey)
    assert (row["stage"], row["fail_reason"]) == (journal.SNATCHED, None)
    # The in-flight sweep asks again.
    assert journal.load_payload(row["payload_json"])[recovery.RECHECK_FLAG] is True


@pytest.mark.parametrize(
    "link_label, link_id, in_use",
    [
        (None, None, "sabnzbd"),  # the link goes when the comic is imported
        ("Another", "78", "sabnzbd"),
        ("Indexer", "S78", "sabnzbd"),  # a story arc with the same number
        ("Indexer", "78", "nzbget"),  # SABnzbd was replaced, so it never answers
    ],
)
def test_a_download_that_is_done_or_has_no_client_left_is_still_told(queues, monkeypatch, link_label, link_id, in_use):
    rkey = _grab_on_its_way(monkeypatch, "Indexer (newznab)", link_label, "sabnzbd", link_id=link_id)["release_key"]
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", in_use == "sabnzbd")
    monkeypatch.setattr(runtime.current(), "use_nzbget", in_use == "nzbget")

    recovery.replay_pipeline(probes={"sabnzbd": _nothing_answers})

    row = _journal_row(rkey)
    assert (row["stage"], row["fail_reason"]) == (journal.MANUAL_REVIEW, "done_signal_without_library_placement")


def test_an_imported_download_is_closed_while_its_client_is_down(queues, monkeypatch):
    rkey = _grab_on_its_way(monkeypatch, "Indexer (newznab)", "Indexer", "sabnzbd")["release_key"]
    with get_engine().begin() as conn:
        conn.execute(issues.update().values(Status="Downloaded", Location="78.cbz"))

    recovery.replay_pipeline(probes={"sabnzbd": _nothing_answers})

    assert _journal_row(rkey)["stage"] == journal.POST_PROCESSED
