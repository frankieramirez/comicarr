#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""U5 — per-downloader startup classification tests.

Covers the U5 contract: classify() is PURE-VERDICT (never mutates the
journal) and decides still / complete / gone / unknown per downloader, with
the history-eviction guard and the one-off-journal-authoritative rule. The
GONE -> mark_failed mutation (the only journal write U5 owns) is exercised
via the thin apply_verdict() helper.

The real client-query paths (torrentinfo / SAB historycheck / NZBGet
historycheck / ddl_info+link recheck) are exercised through the injectable
`probes=` seam OR by patching the concrete client entry points — no network.
"""

import json
import types
from unittest.mock import patch

import pytest
from sqlalchemy import select

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, ddl_info, issues, metadata, nzblog, pipeline_journal
from comicarr.app.downloads import journal, recovery_classify

# nzblog has handed out synthetic one-off IssueIDs 900000..900999 (#1261).
ISSUED_HIGHCOUNT = 900999


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Each test gets its own temporary SQLite database (same convention as
    tests/unit/test_pipeline_journal.py)."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if not hasattr(runtime.current(), "log_level") or runtime.current().log_level is None:
        monkeypatch.setattr(runtime.current(), "log_level", 0, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        types.SimpleNamespace(HIGHCOUNT=ISSUED_HIGHCOUNT, SAB_APIKEY="k", SAB_HOST="http://sab.local"),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "ddl_stuck_notified", set(), raising=False)
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(
        "comicarr.app.downloads.sabnzbd.SABnzbd.queuecheck",
        lambda self, nzo_id, ignore_category=False: False,
    )
    engine = get_engine()
    metadata.create_all(engine)
    yield
    shutdown_engine()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _insert_journal(release_key, stage, **fields):
    payload = fields.pop("payload", None)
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
    with get_engine().connect() as conn:
        r = conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == key)).fetchone()
        return dict(r._mapping) if r else None


def _probe(value):
    return {dt: (lambda row, v=value: v) for dt in ("torrent", "nzb", "sab", "nzbget", "ddl", "DDL")}


# ---------------------------------------------------------------------------
# Happy path: still / complete / gone (SAB)
# ---------------------------------------------------------------------------


def test_sab_still_in_queue_is_still():
    row = _insert_journal("I1|sab|nzb1", journal.SNATCHED, issueid="I1", provider="sab", downloader_type="nzb")
    assert recovery_classify.classify(row, probes=_probe("still")) == recovery_classify.STILL


def test_string_complete_probe_still_classifies_complete_without_inventing_folder():
    """Existing test-seam contract: a string-only probe returning "complete"
    still classifies COMPLETE. Recovery must not invent a folder the probe
    did not return."""
    row = _insert_journal("I2s|sab|nzb2s", journal.SNATCHED, issueid="I2s", provider="sab", downloader_type="nzb")
    probes = _probe("complete")
    assert recovery_classify.classify(row, probes=probes) == recovery_classify.COMPLETE
    details = recovery_classify.classify_details(row, probes=probes)
    assert details["verdict"] == recovery_classify.COMPLETE
    assert details["location"] is None
    assert details["name"] is None


def test_sab_absent_no_done_signal_reachable_is_gone():
    """Absent AND no done-signal (issue not post-processed, nzblog present)
    AND client reachable ⇒ GONE."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="I3", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="I3", PROVIDER="sab"))
    row = _insert_journal("I3|sab|nzb3", journal.SNATCHED, issueid="I3", provider="sab", downloader_type="nzb")
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.GONE


# ---------------------------------------------------------------------------
# Edge: history eviction — absent BUT done-signal ⇒ complete, NOT gone
# ---------------------------------------------------------------------------


def test_absent_but_issue_post_processed_is_complete_not_gone():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="I4", Status="Post-Processed"))
        conn.execute(nzblog.insert().values(IssueID="I4", PROVIDER="sab"))
    row = _insert_journal("I4|sab|nzb4", journal.SNATCHED, issueid="I4", provider="sab", downloader_type="nzb")
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.COMPLETE


def test_absent_but_nzblog_absent_is_complete_not_gone():
    """nzblog row deleted on PP success ⇒ its ABSENCE is a done-signal for a
    standard (non-one-off) release: absent-in-client ⇒ COMPLETE, NOT GONE."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="I5", Status="Snatched"))
        # no nzblog row inserted -> absent
    row = _insert_journal("I5|sab|nzb5", journal.SNATCHED, issueid="I5", provider="sab", downloader_type="nzb")
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.COMPLETE


def test_absent_but_journal_stage_post_processing_is_complete():
    row = _insert_journal("I6|sab|nzb6", journal.POST_PROCESSING, issueid="I6", provider="sab", downloader_type="nzb")
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.COMPLETE


# ---------------------------------------------------------------------------
# Edge: in-flight one-off — journal authoritative, nzblog-absence NOT done
# ---------------------------------------------------------------------------


def test_inflight_oneoff_nzblog_absence_not_treated_as_done():
    """Synthetic-HIGHCOUNT one-off still downloading across a restart where
    HIGHCOUNT diverged: nzblog is not matchable (absent), but for one-offs
    nzblog-presence is ADVISORY only and the journal stage is authoritative.
    The probe says still -> STILL; it must NOT be false-completed/gone."""
    oneoff_key = "oneoff|ddlprov|file.cbz|abc123"
    row = _insert_journal(
        oneoff_key,
        journal.SNATCHED,
        issueid="900001",  # synthetic HIGHCOUNT
        provider="ddlprov",
        downloader_type="nzb",
    )
    # Even with no nzblog row (absent), a one-off must not be promoted to
    # done via the nzblog-absence signal: the done-signal check returns False.
    assert recovery_classify.has_done_signal(row) is False
    # Probe says still -> STILL (journal-authoritative in-flight).
    assert recovery_classify.classify(row, probes=_probe("still")) == recovery_classify.STILL


def test_inflight_oneoff_absent_with_no_done_signal_is_gone_only_if_truly_absent():
    """Conversely a one-off that is genuinely absent from a reachable client
    with no journal/issue done-signal is still GONE (nzblog-absence is simply
    ignored as a signal, not inverted)."""
    oneoff_key = "oneoff|ddlprov|file2.cbz|def456"
    row = _insert_journal(oneoff_key, journal.SNATCHED, issueid="900002", provider="ddlprov", downloader_type="nzb")
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.GONE


# ---------------------------------------------------------------------------
# Edge: torrent hash not in client -> explicit GONE (AE4)
# ---------------------------------------------------------------------------


def test_torrent_hash_not_in_client_is_gone_via_explicit_not_found():
    """The extended torrentinfo() returns an explicit NOT-FOUND marker dict
    (no longer the silent False fall-through). _probe_torrent maps it to
    'absent'; with no done-signal -> GONE (AE4)."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="T1", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="T1", PROVIDER="tor"))
    row = _insert_journal(
        "T1|tor|h1", journal.SNATCHED, issueid="T1", provider="tor", downloader_type="torrent", hash="H" * 40
    )

    with patch(
        "comicarr.app.search.service.torrentinfo",
        return_value={"snatch_status": "NOT FOUND", "hash": "H" * 40},
    ):
        assert recovery_classify.classify(row) == recovery_classify.GONE


def test_torrent_in_progress_is_still():
    row = _insert_journal(
        "T2|tor|h2", journal.SNATCHED, issueid="T2", provider="tor", downloader_type="torrent", hash="A" * 40
    )
    with patch(
        "comicarr.app.search.service.torrentinfo",
        return_value={"snatch_status": "IN PROGRESS"},
    ):
        assert recovery_classify.classify(row) == recovery_classify.STILL


@pytest.mark.parametrize("route", ["qbittorrent", "transmission", "utorrent", "deluge", "rtorrent"])
def test_accepted_torrent_is_probed_on_every_client(route, monkeypatch):
    """A row as the handoff records it for each torrent client is probed and
    goes back on the torrent monitor's queue."""
    import queue as queue_module

    from comicarr.app.downloads import handoff, recovery

    snatched_queue = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "snatched_queue", snatched_queue, raising=False)
    key = "T3|tor"
    handoff.reserve(key, route, issueid="T3", provider="tor")
    handoff.record_acceptance(key, route, {"status": True, "hash": "B" * 40}, issueid="T3", provider="tor")
    row = journal.read_one(key)

    with patch("comicarr.app.search.service.torrentinfo", return_value={"snatch_status": "IN PROGRESS"}) as probe:
        assert recovery_classify.classify(row) == recovery_classify.STILL
        assert recovery._resolve_row(row) == "still-reenqueued"

    assert probe.call_args.kwargs["torrent_hash"] == "B" * 40
    assert snatched_queue.get_nowait()["hash"] == "B" * 40


# ---------------------------------------------------------------------------
# Edge: DDL status=Downloading with dead source link -> GONE
# ---------------------------------------------------------------------------


def test_ddl_downloading_dead_link_is_gone():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="D1", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="D1", PROVIDER="DDL"))
        conn.execute(
            ddl_info.insert().values(
                ID="ddl-1", issueid="D1", status="Downloading", link="http://dead/x", mainlink="http://dead"
            )
        )
    row = _insert_journal(
        "D1|DDL|x",
        journal.SNATCHED,
        issueid="D1",
        provider="DDL",
        downloader_type="ddl",
        payload={"ddl": True, "download_info": {"provider": "DDL", "id": "ddl-1"}},
    )
    with patch.object(recovery_classify, "_ddl_link_alive", return_value=False):
        assert recovery_classify.classify(row) == recovery_classify.GONE


def test_ddl_downloading_live_link_is_still():
    with get_engine().begin() as conn:
        conn.execute(
            ddl_info.insert().values(
                ID="ddl-2", issueid="D2", status="Downloading", link="http://live/x", mainlink="http://live"
            )
        )
    row = _insert_journal(
        "D2|DDL|y",
        journal.SNATCHED,
        issueid="D2",
        provider="DDL",
        downloader_type="ddl",
        payload={"ddl": True, "download_info": {"provider": "DDL", "id": "ddl-2"}},
    )
    with patch.object(recovery_classify, "_ddl_link_alive", return_value=True):
        assert recovery_classify.classify(row) == recovery_classify.STILL


def test_ddl_completed_is_complete():
    with get_engine().begin() as conn:
        conn.execute(ddl_info.insert().values(ID="ddl-3", issueid="D3", status="Completed"))
    row = _insert_journal(
        "D3|DDL|z",
        journal.SNATCHED,
        issueid="D3",
        provider="DDL",
        downloader_type="ddl",
        payload={"ddl": True, "download_info": {"provider": "DDL", "id": "ddl-3"}},
    )
    assert recovery_classify.classify(row) == recovery_classify.COMPLETE


# ---------------------------------------------------------------------------
# Error path: API unreachable -> UNKNOWN, journal stage UNCHANGED
# ---------------------------------------------------------------------------


def test_api_unreachable_is_unknown_and_journal_unchanged():
    row = _insert_journal("U1|sab|n", journal.SNATCHED, issueid="U1", provider="sab", downloader_type="nzb")
    before = _journal_row("U1|sab|n")
    verdict = recovery_classify.classify(row, probes=_probe("unreachable"))
    assert verdict == recovery_classify.UNKNOWN
    after = _journal_row("U1|sab|n")
    # The classifier is pure: the row is untouched (stage + updated_date).
    assert after == before
    assert after["stage"] == journal.SNATCHED


def test_probe_raises_is_unknown_not_gone():
    row = _insert_journal("U2|sab|n", journal.SNATCHED, issueid="U2", provider="sab", downloader_type="nzb")

    def _boom(_):
        raise RuntimeError("client exploded")

    verdict = recovery_classify.classify(row, probes={"nzb": _boom})
    assert verdict == recovery_classify.UNKNOWN
    assert _journal_row("U2|sab|n")["stage"] == journal.SNATCHED


def test_classify_never_mutates_journal_for_any_verdict():
    """classify() is PURE: assert NO journal write happens for any verdict
    (mark_failed/record_transition are never called from classify())."""
    row = _insert_journal("P1|sab|n", journal.SNATCHED, issueid="P1", provider="sab", downloader_type="nzb")
    with patch.object(journal, "record_transition") as rt:
        for raw in ("still", "complete", "absent", "unreachable", "unprobeable"):
            recovery_classify.classify(row, probes=_probe(raw))
        rt.assert_not_called()


# ---------------------------------------------------------------------------
# GONE -> mark_failed via apply_verdict: distinguishable reason + payload kept
# ---------------------------------------------------------------------------


def test_apply_verdict_gone_marks_failed_with_reason_and_retains_payload():
    payload = {"nzb_name": "x.cbz", "issueid": "G1", "download_info": {"provider": "sab"}}
    row = _insert_journal(
        "G1|sab|n", journal.SNATCHED, issueid="G1", provider="sab", downloader_type="nzb", payload=payload
    )
    wrote = recovery_classify.apply_verdict(row, recovery_classify.GONE)
    assert wrote is True
    jr = _journal_row("G1|sab|n")
    assert jr["stage"] == journal.FAILED
    assert jr["fail_reason"] == recovery_classify.FAIL_REASON_GONE
    # R9: payload retained for a future manual retry.
    assert json.loads(jr["payload_json"]) == payload


def test_apply_verdict_noop_for_non_gone_verdicts():
    row = _insert_journal("G2|sab|n", journal.SNATCHED, issueid="G2", provider="sab", downloader_type="nzb")
    for v in (recovery_classify.STILL, recovery_classify.COMPLETE, recovery_classify.UNKNOWN):
        assert recovery_classify.apply_verdict(row, v) is False
    assert _journal_row("G2|sab|n")["stage"] == journal.SNATCHED


def test_apply_verdict_gone_reconciles_ddl_stuck_notified():
    """When U5 marks a DDL row GONE it registers the DDL id into
    runtime.current().ddl_stuck_notified so ddl_health_check does not double-report."""
    payload = {"ddl": True, "download_info": {"provider": "DDL", "id": "ddl-99"}}
    row = _insert_journal(
        "DG|DDL|n", journal.SNATCHED, issueid="DG", provider="DDL", downloader_type="ddl", payload=payload
    )
    recovery_classify.apply_verdict(row, recovery_classify.GONE)
    assert "ddl-99" in runtime.current().ddl_stuck_notified


def test_gone_failed_row_is_terminal_not_reenqueued_by_replay():
    """A row marked failed is terminal: read_open() (what replay iterates)
    excludes it, so replay never re-queues it (R6/R9)."""
    payload = {"issueid": "F1"}
    row = _insert_journal(
        "F1|sab|n", journal.SNATCHED, issueid="F1", provider="sab", downloader_type="nzb", payload=payload
    )
    recovery_classify.apply_verdict(row, recovery_classify.GONE)
    open_keys = [r["release_key"] for r in journal.read_open()]
    assert "F1|sab|n" not in open_keys
    assert journal.is_terminal(_journal_row("F1|sab|n")["stage"]) is True


# ---------------------------------------------------------------------------
# Real SAB historycheck path mapping (no network) — exercises _probe_nzb
# ---------------------------------------------------------------------------


def test_sab_real_historycheck_status_true_maps_complete():
    row = _insert_journal(
        "S1|sab|n",
        journal.SNATCHED,
        issueid="S1",
        provider="sab",
        downloader_type="nzb",
        payload={"comicid": "C1", "download_info": {"nzo_id": "nzoX"}},
    )
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": True, "failed": False}):
        assert recovery_classify.classify(row) == recovery_classify.COMPLETE


def test_sab_historycheck_keeps_completion_location():
    """Built-in SAB probe must not collapse historycheck to the string
    "complete" and drop the folder it already resolved."""
    location = "/downloads/Spawn.344"
    nzb_name = "Spawn.344.cbz"
    row = _insert_journal(
        "S1loc|sab|n",
        journal.SNATCHED,
        issueid="S1loc",
        provider="sab",
        downloader_type="sabnzbd",
        payload={
            "comicid": "C1",
            "route": "sabnzbd",
            "nzo_id": "nzoSpawn",
            "nzb_name": nzb_name,
            "download_info": {"nzo_id": "nzoSpawn"},
        },
    )
    nzstat = {"status": True, "location": location, "name": nzb_name, "failed": False}
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value=nzstat):
        details = recovery_classify.classify_details(row)
        assert recovery_classify.classify(row) == recovery_classify.COMPLETE
    assert details["verdict"] == recovery_classify.COMPLETE
    assert details["location"] == location
    assert details["name"] == nzb_name
    assert details["failed"] is False


def test_dict_probe_with_location_classifies_complete_and_keeps_folder():
    """Richer injectable probes (historycheck-shaped dicts) are accepted
    without breaking the string-returning test seam."""
    location = "/downloads/Spawn.344"
    nzb_name = "Spawn.344.cbz"
    row = _insert_journal("S1dict|sab|n", journal.SNATCHED, issueid="S1dict", provider="sab", downloader_type="nzb")
    probes = _probe({"status": True, "location": location, "name": nzb_name, "failed": False})
    details = recovery_classify.classify_details(row, probes=probes)
    assert details["verdict"] == recovery_classify.COMPLETE
    assert details["location"] == location
    assert details["name"] == nzb_name
    assert recovery_classify.classify(row, probes=probes) == recovery_classify.COMPLETE


def test_sab_connection_error_during_historycheck_is_unreachable_not_gone(monkeypatch):
    import requests

    monkeypatch.setattr(runtime.current().config, "SAB_VERIFY", False, raising=False)
    monkeypatch.setattr(runtime.current().config, "SAB_VERSION", "4.5.0", raising=False)
    monkeypatch.setattr(runtime.current().config, "SAB_MOVING_DELAY", 0, raising=False)
    monkeypatch.setattr(runtime.current().config, "SAB_CATEGORY", None, raising=False)
    monkeypatch.setattr(runtime.current().config, "SAB_HOST", "http://sab.local:8080", raising=False)
    row = _insert_journal(
        "S2down|sab|n",
        journal.SNATCHED,
        issueid="S2down",
        provider="sab",
        downloader_type="nzb",
        payload={"comicid": "C2", "download_info": {"nzo_id": "nzoY"}},
    )
    with patch("comicarr.app.downloads.sabnzbd.requests.get", side_effect=requests.ConnectionError("sab down")):
        assert recovery_classify.classify(row) == recovery_classify.UNKNOWN


def test_sab_real_historycheck_status_false_is_absent_then_gone():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="S2", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="S2", PROVIDER="sab"))
    row = _insert_journal(
        "S2|sab|n",
        journal.SNATCHED,
        issueid="S2",
        provider="sab",
        downloader_type="nzb",
        payload={"comicid": "C2", "download_info": {"nzo_id": "nzoY"}},
    )
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": False}):
        assert recovery_classify.classify(row) == recovery_classify.GONE


def test_sab_failed_no_auto_handling_is_not_complete():
    """Restart recovery must not treat failed_no_auto_handling as a successful
    historycheck (COMPLETE would enqueue post-processing and leave the row open
    until PP accidentally terminalizes)."""
    row = _insert_journal(
        "S2fail|sab|n",
        journal.SNATCHED,
        issueid="S2fail",
        provider="sab",
        downloader_type="nzb",
        payload={"comicid": "C2", "download_info": {"nzo_id": "nzoFail"}},
    )
    nzstat = {"status": "failed_no_auto_handling", "failed": True, "name": "x"}
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value=nzstat):
        details = recovery_classify.classify_details(row)
        assert details["raw_state"] == "failed_no_auto_handling"
        assert details["verdict"] != recovery_classify.COMPLETE
        assert details["verdict"] != recovery_classify.STILL
        assert details["verdict"] != recovery_classify.UNKNOWN


# ---------------------------------------------------------------------------
# has_library_placement — the import-evidence cross-check (#734). A done-signal
# proves the DOWNLOAD finished; only the library row (Location / a
# Downloaded/Post-Processed status written by successful placement) proves the
# IMPORT happened.
# ---------------------------------------------------------------------------


def test_placement_false_when_no_library_row_exists():
    row = _insert_journal("P1|nzb.su|n", journal.SNATCHED, issueid="P1", provider="nzb.su", downloader_type="nzb")
    assert recovery_classify.has_library_placement(row) is False


def test_placement_false_for_snatched_issue_without_location():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="P2", Status="Snatched", Location=None))
    row = _insert_journal("P2|nzb.su|n", journal.SNATCHED, issueid="P2", provider="nzb.su", downloader_type="nzb")
    assert recovery_classify.has_library_placement(row) is False


def test_placement_true_when_issue_has_location():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="P3", Status="Snatched", Location="Spawn 344 (2024).cbz"))
    row = _insert_journal("P3|nzb.su|n", journal.SNATCHED, issueid="P3", provider="nzb.su", downloader_type="nzb")
    assert recovery_classify.has_library_placement(row) is True


def test_placement_true_when_issue_status_downloaded_or_post_processed():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="P4", Status="Downloaded"))
        conn.execute(issues.insert().values(IssueID="P5", Status="Post-Processed"))
    row4 = _insert_journal("P4|nzb.su|n", journal.SNATCHED, issueid="P4", provider="nzb.su", downloader_type="nzb")
    row5 = _insert_journal("P5|nzb.su|n", journal.SNATCHED, issueid="P5", provider="nzb.su", downloader_type="nzb")
    assert recovery_classify.has_library_placement(row4) is True
    assert recovery_classify.has_library_placement(row5) is True


def test_placement_true_for_annual_with_location():
    with get_engine().begin() as conn:
        conn.execute(annuals.insert().values(IssueID="P6", Status="Snatched", Location="Ann 2024.cbz"))
    row = _insert_journal("P6|nzb.su|n", journal.SNATCHED, issueid="P6", provider="nzb.su", downloader_type="nzb")
    assert recovery_classify.has_library_placement(row) is True


def test_placement_for_story_arc_obligation_uses_storyarcs_row():
    from comicarr.app.core.tables import storyarcs

    with get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(IssueArcID="P7", StoryArc="Arc", Status="Downloaded"))
    placed = _insert_journal(
        "P7|nzb.su|n",
        journal.SNATCHED,
        issueid="P7",
        provider="nzb.su",
        downloader_type="nzb",
        payload={"mode": "story_arc"},
    )
    assert recovery_classify.has_library_placement(placed) is True
    unplaced = _insert_journal(
        "P8|nzb.su|n",
        journal.SNATCHED,
        issueid="P8",
        provider="nzb.su",
        downloader_type="nzb",
        payload={"mode": "story_arc"},
    )
    assert recovery_classify.has_library_placement(unplaced) is False


# ---------------------------------------------------------------------------
# false_terminal_reopen_candidate — the #742 backfill's evidence check. A
# terminal `post_processed` row is reopenable ONLY when the library still
# tracks the obligation, shows NO placement evidence, and carries no
# operator-intent status. Anything unverifiable stays terminal.
# ---------------------------------------------------------------------------


def _terminal_row(release_key, issueid, payload=None):
    return _insert_journal(
        release_key,
        journal.POST_PROCESSED,
        issueid=issueid,
        provider="nzb.su",
        downloader_type="nzb",
        payload=payload,
    )


def test_reopen_candidate_true_for_snatched_issue_without_location():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="R1", Status="Snatched", Location=None))
    row = _terminal_row("R1|nzb.su", "R1")
    assert recovery_classify.false_terminal_reopen_candidate(row) is True


def test_reopen_candidate_false_with_placement_evidence():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="R2", Status="Snatched", Location="Placed.cbz"))
        conn.execute(issues.insert().values(IssueID="R3", Status="Downloaded", Location=None))
    assert recovery_classify.false_terminal_reopen_candidate(_terminal_row("R2|nzb.su", "R2")) is False
    assert recovery_classify.false_terminal_reopen_candidate(_terminal_row("R3|nzb.su", "R3")) is False


def test_reopen_candidate_false_without_library_row():
    row = _terminal_row("R4|nzb.su", "R4")
    assert recovery_classify.false_terminal_reopen_candidate(row) is False


def test_reopen_candidate_false_for_oneoff_and_missing_issueid():
    oneoff = _terminal_row("oneoff|nzb.su|x|d", "900001")
    assert recovery_classify.false_terminal_reopen_candidate(oneoff) is False
    orphan = _terminal_row("R5|nzb.su", None)
    assert recovery_classify.false_terminal_reopen_candidate(orphan) is False


def test_reopen_candidate_false_for_operator_intent_status():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="R6", Status="Ignored", Location=None))
        conn.execute(issues.insert().values(IssueID="R7", Status="Skipped", Location=None))
        conn.execute(issues.insert().values(IssueID="R8", Status="Archived", Location=None))
    for issueid in ("R6", "R7", "R8"):
        row = _terminal_row("%s|nzb.su" % issueid, issueid)
        assert recovery_classify.false_terminal_reopen_candidate(row) is False


def test_reopen_candidate_false_for_non_terminal_stage():
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="R9", Status="Snatched", Location=None))
    row = _insert_journal("R9|nzb.su", journal.SNATCHED, issueid="R9", provider="nzb.su", downloader_type="nzb")
    assert recovery_classify.false_terminal_reopen_candidate(row) is False


def test_reopen_candidate_story_arc_scoped_to_storyarcs_row():
    from comicarr.app.core.tables import storyarcs

    with get_engine().begin() as conn:
        conn.execute(storyarcs.insert().values(IssueArcID="R10", StoryArc="Arc", Status="Wanted", Location=None))
        conn.execute(storyarcs.insert().values(IssueArcID="R11", StoryArc="Arc", Status="Downloaded"))
    reopenable = _terminal_row("R10|nzb.su", "R10", payload={"mode": "story_arc"})
    assert recovery_classify.false_terminal_reopen_candidate(reopenable) is True
    placed = _terminal_row("R11|nzb.su", "R11", payload={"mode": "story_arc"})
    assert recovery_classify.false_terminal_reopen_candidate(placed) is False


# ---------------------------------------------------------------------------
# Regression: the issues done-signal must recognise the status post-processing
# actually writes to the issues table ('Downloaded'), not the snatched-table
# status ('Post-Processed').
# ---------------------------------------------------------------------------


def _imported_oneoff(issueid="1099554", provider="nzbgeek", status="Downloaded", location="v30.cbz"):
    """A synthetic-HIGHCOUNT one-off whose file post-processing already placed.

    Mirrors what postprocessor writes on success: 'Downloaded' + Location onto
    issues (the 'Post-Processed' half of that same write goes to *snatched*).
    The nzblog row is left PRESENT so nzblog-absence cannot supply the
    done-signal, and the stage stays `snatched` so stage-rank cannot either —
    isolating the issues test as the only remaining signal.
    """
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID=issueid, Status=status, Location=location))
        conn.execute(nzblog.insert().values(IssueID=issueid, PROVIDER=provider))
    return _insert_journal(
        "oneoff|%s|One-Punch.Man.v30.2025.Digital.LuCaZ|One-Punch.Man.v30.2025.Digital.LuCaZ" % provider,
        journal.SNATCHED,
        issueid=issueid,
        provider=provider,
        downloader_type="nzb",
    )


def test_oneoff_issue_downloaded_is_a_done_signal():
    """An imported one-off must read as done.

    The issues row is the done-signal checked first, ahead of the nzblog
    fallback, while the stage is still `snatched`.
    """
    row = _imported_oneoff()
    assert recovery_classify.has_done_signal(row) is True
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.COMPLETE


def test_issue_post_processed_status_still_a_done_signal():
    """The pre-existing 'Post-Processed' acceptance must not regress."""
    row = _imported_oneoff(status="Post-Processed", location=None)
    assert recovery_classify.has_done_signal(row) is True


# --- controls: these must STILL NOT be done-signals -------------------------


@pytest.mark.parametrize("status", ["Wanted", "Snatched", "Failed"])
def test_oneoff_issue_not_placed_is_not_a_done_signal(status):
    """Widening the accepted statuses must not turn an in-flight or failed
    one-off into "done" — otherwise the fix is indistinguishable from
    deleting the check.

    Probed as "absent" rather than "still": absent is the only verdict that
    reaches the done-signal cross-check at all, so GONE here is the exact
    mirror of the happy path's COMPLETE. A "still" probe returns STILL before
    has_done_signal is consulted, and so would pass even if this status were
    wrongly read as placed.
    """
    row = _imported_oneoff(status=status, location=None)
    assert recovery_classify.has_done_signal(row) is False
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.GONE


def test_oneoff_with_no_issues_row_is_not_a_done_signal():
    """No library row at all ⇒ no placement evidence ⇒ not done."""
    row = _insert_journal(
        "oneoff|nzbgeek|missing|missing",
        journal.SNATCHED,
        issueid="900555",
        provider="nzbgeek",
        downloader_type="nzb",
    )
    assert recovery_classify.has_done_signal(row) is False


# --- annuals: completion is written to a DIFFERENT table --------------------


def _imported_annual(issueid="1099556", provider="nzbgeek", status="Downloaded"):
    """An imported annual, written exactly as snatch_record.foundsearch writes one.

    mode='want_ann' upserts Status onto *annuals*, never onto *issues*, so an
    issues-only done-signal lookup cannot see this row. The nzblog row is
    left present and the stage left at `snatched` so neither of the other
    two done-signals can fire, isolating the library lookup as the only one
    available.
    """
    with get_engine().begin() as conn:
        conn.execute(annuals.insert().values(IssueID=issueid, Status=status))
        conn.execute(nzblog.insert().values(IssueID=issueid, PROVIDER=provider))
    return _insert_journal(
        "annual|%s|Saga.Annual.2025.Digital.LuCaZ|Saga.Annual.2025.Digital.LuCaZ" % provider,
        journal.SNATCHED,
        issueid=issueid,
        provider=provider,
        downloader_type="nzb",
    )


def test_imported_annual_is_a_done_signal():
    """An annual that imported cleanly must not be re-classified GONE.

    Before the library lookup walked annuals, the row's completion was
    invisible: every restart re-probed it, found the history evicted, and
    failed it — while the library plainly showed the annual Downloaded.
    """
    row = _imported_annual()
    assert recovery_classify.has_done_signal(row) is True
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.COMPLETE


@pytest.mark.parametrize("status", ["Wanted", "Snatched", "Failed"])
def test_annual_not_placed_is_not_a_done_signal(status):
    """Reading annuals must not make every annual look done."""
    row = _imported_annual(status=status)
    assert recovery_classify.has_done_signal(row) is False
    assert recovery_classify.classify(row, probes=_probe("absent")) == recovery_classify.GONE


# ---------------------------------------------------------------------------
# #832 — missing NZBID is unprobeable, not a transient NZBGet outage
# ---------------------------------------------------------------------------


def _warn_messages(mock_warn):
    return [str(call.args[0]) if call.args else str(call) for call in mock_warn.call_args_list]


def test_nzbget_missing_nzbid_is_unprobeable_not_unreachable():
    """A journal row with no NZBID cannot be asked about; that is not a
    reachability failure. The built-in probe must return unprobeable and
    must not call historycheck at all."""
    row = _insert_journal(
        "oneoff|nzbgeek||0db5cc8c289a08a0",
        journal.SNATCHED,
        issueid="900010",
        provider="nzbgeek",
        downloader_type="nzbget",
        payload={"download_info": {}},
    )
    with patch("comicarr.app.downloads.nzbget.NZBGet.historycheck") as hist:
        assert recovery_classify._nzbget_history(row) == "unprobeable"
        hist.assert_not_called()


def test_nzbget_api_failure_is_still_unreachable():
    """Genuine NZBGet historycheck failures stay transient unreachable."""
    row = _insert_journal(
        "N3|nzbget|n",
        journal.SNATCHED,
        issueid="N3",
        provider="nzbgeek",
        downloader_type="nzbget",
        payload={"NZBID": 42, "download_info": {"NZBID": 42}},
    )
    with patch("comicarr.app.downloads.nzbget.NZBGet.historycheck", side_effect=RuntimeError("connection refused")):
        assert recovery_classify._nzbget_history(row) == "unreachable"
        assert recovery_classify.classify(row) == recovery_classify.UNKNOWN


def test_unprobeable_with_done_signal_is_complete_not_unknown():
    """Unprobeable still receives the history-eviction / done-signal guard.
    A row we cannot ask the client about, but whose library already proves
    completion, closes as COMPLETE instead of looping as UNKNOWN."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="N1", Status="Post-Processed"))
    row = _insert_journal(
        "N1|nzbget|n",
        journal.SNATCHED,
        issueid="N1",
        provider="nzbgeek",
        downloader_type="nzbget",
        payload={},
    )
    with patch("comicarr.app.downloads.nzbget.NZBGet.historycheck") as hist:
        details = recovery_classify.classify_details(row)
        assert details["verdict"] == recovery_classify.COMPLETE
        assert details["raw_state"] == "unprobeable"
        hist.assert_not_called()


def test_unprobeable_without_done_signal_is_unknown_not_gone():
    """Cannot probe ≠ absent-from-a-reachable-client. Without a done-signal
    the row stays UNKNOWN (not GONE) and the log does not accuse NZBGet."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="N2", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="N2", PROVIDER="nzbgeek"))
    row = _insert_journal(
        "N2|nzbget|n",
        journal.SNATCHED,
        issueid="N2",
        provider="nzbgeek",
        downloader_type="nzbget",
        payload={},
    )
    before = _journal_row("N2|nzbget|n")
    with (
        patch("comicarr.app.downloads.nzbget.NZBGet.historycheck") as hist,
        patch.object(recovery_classify.logger, "warn") as warn,
    ):
        details = recovery_classify.classify_details(row)
        hist.assert_not_called()
    assert details["verdict"] == recovery_classify.UNKNOWN
    assert details["raw_state"] == "unprobeable"
    assert _journal_row("N2|nzbget|n") == before
    messages = " ".join(_warn_messages(warn))
    assert "no NZBID to probe" in messages
    assert "no client id to probe" in messages
    assert "downloader API unreachable" not in messages


def test_unprobeable_probe_seam_hits_done_signal_not_gone():
    """Injectable unprobeable follows the same classify path as the built-in
    missing-NZBID probe: done-signal → COMPLETE; otherwise UNKNOWN, never GONE."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="N4", Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID="N4", PROVIDER="sab"))
        conn.execute(issues.insert().values(IssueID="N5", Status="Post-Processed"))
    open_row = _insert_journal("N4|sab|n", journal.SNATCHED, issueid="N4", provider="sab", downloader_type="nzb")
    done_row = _insert_journal("N5|sab|n", journal.SNATCHED, issueid="N5", provider="sab", downloader_type="nzb")
    assert recovery_classify.classify(open_row, probes=_probe("unprobeable")) == recovery_classify.UNKNOWN
    assert recovery_classify.classify(done_row, probes=_probe("unprobeable")) == recovery_classify.COMPLETE
    assert recovery_classify.classify(open_row, probes=_probe("absent")) == recovery_classify.GONE


def test_nzbget_oneoff_missing_nzbid_is_unknown_without_accusing_client():
    """Synthetic one-off, empty nzbname, no NZBID, and no library row.
    nzblog-absence is advisory only for one-offs, so there is no done-signal;
    the row stays UNKNOWN and must not be labelled a transient outage."""
    oneoff_key = "oneoff|nzbgeek||0db5cc8c289a08a0"
    row = _insert_journal(
        oneoff_key,
        journal.SNATCHED,
        issueid="900011",
        provider="nzbgeek",
        downloader_type="nzbget",
        payload={},
    )
    assert recovery_classify.has_done_signal(row) is False
    with patch.object(recovery_classify.logger, "warn") as warn:
        assert recovery_classify.classify(row) == recovery_classify.UNKNOWN
    messages = " ".join(_warn_messages(warn))
    assert "no NZBID to probe" in messages
    assert "no client id to probe" in messages
    assert "downloader API unreachable" not in messages


def test_unprobeable_imported_oneoff_is_complete_via_builtin_probe():
    """#832 + #831 observed production shape: synthetic one-off, no NZBID,
    issues.Status=Downloaded + Location. The unprobeable fall-through now
    sees `_library_status_done` and classifies COMPLETE instead of looping
    UNKNOWN as a fake NZBGet outage."""
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID="1099555", Status="Downloaded", Location="v30.cbz"))
        conn.execute(nzblog.insert().values(IssueID="1099555", PROVIDER="nzbgeek"))
    row = _insert_journal(
        "oneoff|nzbgeek|One-Punch.Man.v30.2025.Digital.LuCaZ|hash832",
        journal.SNATCHED,
        issueid="1099555",
        provider="nzbgeek",
        downloader_type="nzbget",
        payload={},
    )
    assert recovery_classify.has_done_signal(row) is True
    with patch("comicarr.app.downloads.nzbget.NZBGet.historycheck") as hist:
        details = recovery_classify.classify_details(row)
        hist.assert_not_called()
    assert details["verdict"] == recovery_classify.COMPLETE
    assert details["raw_state"] == "unprobeable"


def _sab_probe_row(issueid="SAB1"):
    with get_engine().begin() as conn:
        conn.execute(issues.insert().values(IssueID=issueid, Status="Snatched"))
        conn.execute(nzblog.insert().values(IssueID=issueid, PROVIDER="sab"))
    return _insert_journal(
        "%s|sab|n" % issueid,
        journal.SNATCHED,
        issueid=issueid,
        provider="sab",
        downloader_type="nzb",
        payload={"comicid": "C1", "download_info": {"nzo_id": "nzo-%s" % issueid}},
    )


@pytest.mark.parametrize(
    ("case_id", "nzstat", "raw_state", "verdict"),
    [
        ("true", {"status": True, "location": "/dl", "name": "x"}, "complete", recovery_classify.COMPLETE),
        ("false", {"status": False}, "absent", recovery_classify.GONE),
        ("removed", {"status": "nzb removed"}, "absent", recovery_classify.GONE),
        ("repairing", {"status": "unhandled status of: Repairing"}, "still", recovery_classify.STILL),
        ("notfound", {"status": "file not found"}, "unplaced", recovery_classify.UNKNOWN),
        ("failed", {"status": "failed_in_sab"}, "absent", recovery_classify.GONE),
        ("noauto", {"status": "failed_no_auto_handling"}, "failed_no_auto_handling", recovery_classify.GONE),
        ("doublepp", {"status": "double-pp"}, "unreachable", recovery_classify.UNKNOWN),
        ("paused", {"status": "queue_paused"}, "still", recovery_classify.STILL),
        ("mystery", {"status": "mystery-shape"}, "unreachable", recovery_classify.UNKNOWN),
    ],
)
def test_sab_historycheck_status_maps_to_raw_state(case_id, nzstat, raw_state, verdict):
    row = _sab_probe_row("map-%s" % case_id)
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value=nzstat):
        details = recovery_classify.classify_details(row)
    assert details["raw_state"] == raw_state
    assert details["verdict"] == verdict


def test_sab_queue_hit_is_still_without_calling_historycheck():
    row = _sab_probe_row("QSTILL")
    with (
        patch("comicarr.app.downloads.sabnzbd.SABnzbd.queuecheck", return_value=True),
        patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck") as hist,
    ):
        details = recovery_classify.classify_details(row)
        hist.assert_not_called()
    assert details["raw_state"] == "still"
    assert details["verdict"] == recovery_classify.STILL


def test_sab_recovery_bypasses_category_filter():
    """Startup recovery must see NZOs that SAB's change_cat moved out of SAB_CATEGORY."""
    row = _sab_probe_row("CATBYPASS")
    with (
        patch("comicarr.app.downloads.sabnzbd.SABnzbd.queuecheck", return_value=False) as queue,
        patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": "nzb removed"}) as hist,
    ):
        recovery_classify.classify_details(row)
    assert queue.call_args.kwargs.get("ignore_category") is True
    assert hist.call_args.kwargs.get("ignore_category") is True


def test_file_not_found_quarantines_for_manual_review(monkeypatch):
    """SAB/NZBGet finished but the path is gone: Import, do not GONE/rewant."""
    import queue as queue_module

    from comicarr.app.downloads import recovery

    pp = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "pp_queue", pp, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", queue_module.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "snatched_queue", queue_module.Queue(), raising=False)
    row = _sab_probe_row("FNFMR")
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": "file not found"}):
        details = recovery_classify.classify_details(row)
        action = recovery._resolve_row(row)
    assert details["raw_state"] == "unplaced"
    assert details["verdict"] == recovery_classify.UNKNOWN
    assert action == "file-not-found-manual-review"
    assert pp.empty()
    with get_engine().begin() as conn:
        stored = (
            conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == row["release_key"]))
            .mappings()
            .first()
        )
    assert stored["stage"] == journal.MANUAL_REVIEW
    assert stored["fail_reason"] == "done_signal_without_library_placement"


def test_failed_no_auto_handling_is_terminal_gone(monkeypatch):
    """PR 1047's handling-off status must drain, not sit as unreachable."""
    import queue as queue_module

    from comicarr.app.downloads import recovery

    pp = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "pp_queue", pp, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", queue_module.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "snatched_queue", queue_module.Queue(), raising=False)
    row = _sab_probe_row("NOAUTO")
    with patch(
        "comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": "failed_no_auto_handling"}
    ):
        details = recovery_classify.classify_details(row)
        action = recovery._resolve_row(row)
    assert details["raw_state"] == "failed_no_auto_handling"
    assert details["verdict"] == recovery_classify.GONE
    assert action == "failed-no-auto-handling"
    assert pp.empty()


def test_nzb_removed_does_not_enqueue_pp(monkeypatch):
    """historycheck 'nzb removed' used to map to complete. It must stay off pp_queue."""
    import queue as queue_module

    from comicarr.app.downloads import recovery

    pp = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "pp_queue", pp, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", queue_module.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "snatched_queue", queue_module.Queue(), raising=False)
    row = _sab_probe_row("GONEPP")
    with patch("comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": "nzb removed"}):
        details = recovery_classify.classify_details(row)
        action = recovery._resolve_row(row)
    assert details["verdict"] == recovery_classify.GONE
    assert action == "gone-failed"
    assert pp.empty()


def test_unhandled_repairing_does_not_enqueue_pp(monkeypatch):
    import queue as queue_module

    from comicarr.app.downloads import recovery

    pp = queue_module.Queue()
    nzb = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "pp_queue", pp, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", nzb, raising=False)
    monkeypatch.setattr(runtime.current(), "snatched_queue", queue_module.Queue(), raising=False)
    row = _sab_probe_row("REPAIR")
    with patch(
        "comicarr.app.downloads.sabnzbd.SABnzbd.historycheck", return_value={"status": "unhandled status of: Repairing"}
    ):
        details = recovery_classify.classify_details(row)
        action = recovery._resolve_row(row)
    assert details["verdict"] == recovery_classify.STILL
    assert action == "still-reenqueued"
    assert pp.empty()
    assert nzb.qsize() == 1


def test_ddl_queued_is_still():
    with get_engine().begin() as conn:
        conn.execute(ddl_info.insert().values(ID="ddl-q", issueid="Q1", status="Queued"))
    row = _insert_journal(
        "Q1|DDL|q",
        journal.SNATCHED,
        issueid="Q1",
        provider="DDL",
        downloader_type="ddl",
        payload={"ddl": True, "download_info": {"provider": "DDL", "id": "ddl-q"}},
    )
    assert recovery_classify.classify(row) == recovery_classify.STILL
