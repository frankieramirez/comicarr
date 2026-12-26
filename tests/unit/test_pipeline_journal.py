#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

#  Tests for comicarr.app.downloads.journal — the U1 forward-only journal facade.

import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import annuals, comics, issues, metadata, pipeline_journal, storyarcs
from comicarr.app.downloads import handoff, journal


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Each test gets its own temporary SQLite database with the schema
    auto-created via SQLAlchemy metadata (same path dbcheck() uses)."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    if not hasattr(runtime.current(), "log_level") or runtime.current().log_level is None:
        monkeypatch.setattr(runtime.current(), "log_level", 0, raising=False)
    engine = get_engine()
    metadata.create_all(engine)
    yield
    shutdown_engine()


def _all_rows():
    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(pipeline_journal))]


def _row(key):
    with get_engine().connect() as conn:
        r = conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == key)).fetchone()
        return dict(r._mapping) if r else None


# ---------------------------------------------------------------------------
# Table auto-creation
# ---------------------------------------------------------------------------


def test_table_autocreated_on_fresh_db():
    from sqlalchemy import inspect

    tables = set(inspect(get_engine()).get_table_names())
    assert "pipeline_journal" in tables


def test_upsert_keys_registered():
    from comicarr.app.core.tables import UPSERT_KEYS

    assert UPSERT_KEYS.get("pipeline_journal") == ["release_key"]


# ---------------------------------------------------------------------------
# Happy path (AE1)
# ---------------------------------------------------------------------------


def test_snatched_then_downloaded_single_row_advances():
    key = journal.release_key("100", "nzb.su", nzbname="Batman_001.cbz")

    assert journal.record_transition(key, journal.SNATCHED) is True
    r1 = _row(key)
    assert r1["stage"] == "snatched"
    first_date = r1["updated_date"]

    assert journal.record_transition(key, journal.DOWNLOADED) is True
    rows = _all_rows()
    assert len(rows) == 1
    r2 = _row(key)
    assert r2["stage"] == "downloaded"
    assert r2["stage_rank"] == journal.STAGE_RANK["downloaded"]
    # updated_date advanced (or at minimum, not regressed)
    assert r2["updated_date"] >= first_date


def test_extra_fields_persisted():
    key = journal.release_key("7", "torznab", hash="abc")
    journal.record_transition(
        key,
        journal.SNATCHED,
        issueid="7",
        provider="torznab",
        downloader_type="torrent",
        hash="abc",
    )
    r = _row(key)
    assert r["issueid"] == "7"
    assert r["provider"] == "torznab"
    assert r["downloader_type"] == "torrent"
    assert r["hash"] == "abc"


# ---------------------------------------------------------------------------
# Monotonic guard (AE2/AE3)
# ---------------------------------------------------------------------------


def test_regression_against_post_processed_is_noop(capture_logs):
    key = journal.release_key("200", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.record_transition(key, journal.DOWNLOADED)
    journal.record_transition(key, journal.POST_PROCESSING)
    journal.record_transition(key, journal.MOVED)
    journal.record_transition(key, journal.POST_PROCESSED)

    before = _row(key)
    won = journal.record_transition(key, journal.DOWNLOADED)
    after = _row(key)

    assert won is False
    assert after["stage"] == "post_processed"
    assert after["stage_rank"] == before["stage_rank"]
    assert "no-op" in capture_logs.text


def test_transition_against_failed_terminal_is_noop(capture_logs):
    key = journal.release_key("201", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.mark_failed(key, "download gone")

    won = journal.record_transition(key, journal.DOWNLOADED)
    r = _row(key)

    assert won is False
    assert r["stage"] == "failed"
    assert r["fail_reason"] == "download gone"
    assert "no-op" in capture_logs.text


def test_terminal_rows_cannot_advance_to_another_terminal_stage():
    done = journal.release_key("terminal-done", "prov")
    journal.record_transition(done, journal.POST_PROCESSED)
    assert journal.mark_manual_review(done, "must-not-overwrite-success") is False
    assert journal.mark_failed(done, "must-not-overwrite-success") is False
    assert _row(done)["stage"] == journal.POST_PROCESSED

    review = journal.release_key("terminal-review", "prov")
    journal.mark_manual_review(review, "operator-needed")
    assert journal.mark_failed(review, "must-not-overwrite-review") is False
    assert _row(review)["stage"] == journal.MANUAL_REVIEW


def test_new_stages_advance_and_downloaded_against_moved_is_noop():
    key = journal.release_key("300", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.record_transition(key, journal.DOWNLOADED)
    assert journal.record_transition(key, journal.POST_PROCESSING) is True
    assert journal.record_transition(key, journal.MOVED) is True

    # downloaded against a moved row is a no-op
    assert journal.record_transition(key, journal.DOWNLOADED) is False
    assert _row(key)["stage"] == "moved"

    assert journal.record_transition(key, journal.POST_PROCESSED) is True
    assert _row(key)["stage"] == "post_processed"


def test_same_stage_rewrite_is_noop():
    key = journal.release_key("301", "prov")
    assert journal.record_transition(key, journal.SNATCHED) is True
    # rewriting the same stage is not an advance
    assert journal.record_transition(key, journal.SNATCHED) is False


# ---------------------------------------------------------------------------
# RE-SNATCH after terminal failed (regression fix for collapsed release_key)
# ---------------------------------------------------------------------------


def test_reservation_after_failed_resets_row_and_clears_attempt_identity(capture_logs):
    """A terminal `failed` row at issueid|provider must NOT permanently block
    a legitimate re-snatch of the same issue+provider (search.py re-serves
    Status in ['Wanted','Failed']). A fresh `snatched` write resets the row."""
    key = journal.release_key("400", "prov")

    assert journal.record_transition(key, journal.SNATCHED) is True
    assert journal.mark_failed(key, "torrent_hash_not_in_client") is True
    assert _row(key)["stage"] == "failed"

    payload = {"issueid": "400", "hash": "newgrab"}
    won = journal.record_transition(key, journal.RESERVED, payload=payload)

    assert won is True
    r = _row(key)
    assert r["stage"] == "reserved"
    assert r["stage_rank"] == journal.STAGE_RANK["reserved"]
    assert r["fail_reason"] is None
    assert journal.load_payload(r["payload_json"]) == payload
    assert len(_all_rows()) == 1
    assert "reset from terminal failed -> reserved" in capture_logs.text

    # The newly reserved row is a normal in-flight obligation: acceptance and
    # forward advance work.
    assert journal.record_transition(key, journal.SNATCHED, payload={"nzo_id": "new-client-id"}) is True
    assert journal.record_transition(key, journal.DOWNLOADED) is True
    assert _row(key)["stage"] == "downloaded"


def _complete_post_processed(key, issueid, provider):
    journal.record_transition(key, journal.SNATCHED, issueid=issueid, provider=provider)
    journal.record_transition(key, journal.DOWNLOADED)
    journal.record_transition(key, journal.POST_PROCESSING)
    journal.record_transition(key, journal.MOVED)
    journal.record_transition(key, journal.POST_PROCESSED)


def _seed_library_issue(tmp_path, *, issueid, status, with_file):
    series_dir = tmp_path / "library" / "Saga"
    series_dir.mkdir(parents=True, exist_ok=True)
    location = None
    if with_file:
        issue_file = series_dir / ("%s.cbz" % issueid)
        issue_file.write_bytes(b"x")
        location = str(issue_file)
    with get_engine().begin() as conn:
        conn.execute(comics.insert().values(ComicID="c1", ComicLocation=str(series_dir)))
        conn.execute(
            issues.insert().values(
                IssueID=issueid,
                ComicID="c1",
                ComicName="Saga",
                Status=status,
                Location=location,
            )
        )


def test_snatched_against_post_processed_still_noop_when_library_holds(tmp_path, capture_logs):
    """A post_processed row still blocks same-provider re-snatch while the
    library holds a verified Downloaded file."""
    key = journal.release_key("401", "prov")
    _seed_library_issue(tmp_path, issueid="401", status="Downloaded", with_file=True)
    _complete_post_processed(key, "401", "prov")

    won = journal.record_transition(key, journal.SNATCHED)

    assert won is False
    assert _row(key)["stage"] == "post_processed"
    assert "no-op" in capture_logs.text


def test_snatched_against_post_processed_resets_when_library_no_longer_holds(tmp_path, capture_logs):
    key = journal.release_key("123", "p")
    _seed_library_issue(tmp_path, issueid="123", status="Wanted", with_file=False)
    _complete_post_processed(key, "123", "p")

    won = journal.record_transition(key, journal.RESERVED)

    assert won is True
    row = _row(key)
    assert row["stage"] == "reserved"
    assert row["fail_reason"] is None
    assert row.get("status") is None
    assert "reset from terminal post_processed -> reserved" in capture_logs.text


def test_reserve_against_held_post_processed_names_the_blocker(tmp_path):
    key = journal.release_key("123", "p")
    _seed_library_issue(tmp_path, issueid="123", status="Downloaded", with_file=True)
    _complete_post_processed(key, "123", "p")

    with pytest.raises(handoff.HandoffReservationError, match="post_processed") as raised:
        handoff.reserve(key, "sabnzbd")

    assert _row(key)["stage"] == "post_processed"
    assert "post_processed" in str(raised.value)


def test_reserve_against_unheld_post_processed_wins(tmp_path):
    key = journal.release_key("123", "p")
    _seed_library_issue(tmp_path, issueid="123", status="Wanted", with_file=False)
    _complete_post_processed(key, "123", "p")

    handoff.reserve(key, "sabnzbd")
    row = _row(key)
    assert row["stage"] == "reserved"
    assert row["fail_reason"] is None
    assert row.get("status") is None


def test_snatched_against_post_processed_annual_still_blocks_when_held(tmp_path):
    series_dir = tmp_path / "library" / "Saga"
    series_dir.mkdir(parents=True)
    issue_file = series_dir / "A1.cbz"
    issue_file.write_bytes(b"x")
    with get_engine().begin() as conn:
        conn.execute(comics.insert().values(ComicID="c1", ComicLocation=str(series_dir)))
        conn.execute(
            annuals.insert().values(
                IssueID="A1",
                ComicID="c1",
                Status="Downloaded",
                Location=str(issue_file),
                Deleted=0,
            )
        )
    key = journal.release_key("A1", "prov")
    _complete_post_processed(key, "A1", "prov")

    assert journal.record_transition(key, journal.SNATCHED) is False
    assert _row(key)["stage"] == "post_processed"


def test_snatched_against_post_processed_story_arc_still_blocks_when_held(tmp_path):
    series_dir = tmp_path / "library" / "Saga"
    series_dir.mkdir(parents=True)
    issue_file = series_dir / "SA1.cbz"
    issue_file.write_bytes(b"x")
    with get_engine().begin() as conn:
        conn.execute(comics.insert().values(ComicID="c1", ComicLocation=str(series_dir)))
        conn.execute(
            storyarcs.insert().values(
                IssueArcID="SA1",
                StoryArc="Arc",
                ComicID="c1",
                Status="Downloaded",
                Location=str(issue_file),
            )
        )
    key = journal.release_key("SA1", "prov")
    _complete_post_processed(key, "SA1", "prov")

    assert journal.record_transition(key, journal.SNATCHED) is False
    assert _row(key)["stage"] == "post_processed"


def test_snatched_against_post_processed_without_library_row_stays_blocked():
    key = journal.release_key("ghost", "prov")
    _complete_post_processed(key, "ghost", "prov")

    assert journal.record_transition(key, journal.SNATCHED) is False
    assert _row(key)["stage"] == "post_processed"


def test_snatched_against_post_processed_honors_retained_locations(tmp_path):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    old_root.mkdir()
    new_root.mkdir()
    issue_file = old_root / "401.cbz"
    issue_file.write_bytes(b"x")
    with get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID="c1",
                ComicLocation=str(new_root),
                RetainedLocations=json.dumps([str(old_root)]),
            )
        )
        conn.execute(
            issues.insert().values(
                IssueID="401",
                ComicID="c1",
                ComicName="Saga",
                Status="Downloaded",
                Location=str(issue_file),
            )
        )
    key = journal.release_key("401", "prov")
    _complete_post_processed(key, "401", "prov")

    assert journal.record_transition(key, journal.SNATCHED) is False
    assert _row(key)["stage"] == "post_processed"


def test_downloaded_against_failed_still_noop(capture_logs):
    """The monotonic stale-replay guard is preserved for non-snatched stages:
    a `downloaded` write against a `failed` row remains a no-op."""
    key = journal.release_key("402", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.mark_failed(key, "gone")

    won = journal.record_transition(key, journal.DOWNLOADED)

    assert won is False
    assert _row(key)["stage"] == "failed"
    assert _row(key)["fail_reason"] == "gone"
    assert "no-op" in capture_logs.text


def test_two_concurrent_resnatch_writers_vs_one_failed_row_exactly_one_winner():
    """Two threads barrier-synchronized both re-snatch the SAME failed row.
    The `WHERE stage = FAILED` gate must yield exactly one True (the first
    reset wins; the loser's gated UPDATE matches 0 and falls to a no-op)."""
    key = journal.release_key("403", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.mark_failed(key, "gone")

    results = []
    errors = []
    barrier = threading.Barrier(2)

    def writer():
        try:
            barrier.wait()
            results.append(journal.record_transition(key, journal.RESERVED))
        except Exception as e:  # noqa: BLE001 - test must observe any leak
            errors.append(e)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=writer)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert errors == [], "error leaked from concurrent re-snatch: %s" % errors
    assert sorted(results) == [False, True], "exactly-one-winner broken: %s" % results
    assert len(_all_rows()) == 1
    assert _row(key)["stage"] == "reserved"
    assert _row(key)["fail_reason"] is None


# ---------------------------------------------------------------------------
# RE-SNATCH after terminal manual_review (#562 — the operator-exit wedge)
# ---------------------------------------------------------------------------


def test_unresolved_manual_review_still_blocks_a_resnatch(capture_logs):
    """An unresolved manual_review row is an OPEN obligation on the band.

    It means "the client may already have this, go look", so an automatic
    re-snatch must not reset it — that would both hide the band row and
    re-deliver a release the client may already hold.
    """
    key = journal.release_key("410", "prov")
    journal.record_transition(key, journal.SNATCHED)
    assert journal.mark_manual_review(key, "route_acceptance_missing_identity:qbittorrent") is True

    won = journal.record_transition(key, journal.RESERVED, payload={"issueid": "410"})

    assert won is False
    row = _row(key)
    assert row["stage"] == "manual_review"
    assert row["fail_reason"] == "route_acceptance_missing_identity:qbittorrent"
    assert "no-op" in capture_logs.text


@pytest.mark.parametrize("resolution", journal.RESOLVED_STATUSES)
def test_resolved_manual_review_no_longer_wedges_a_resnatch(resolution):
    """Once the operator has acted, the obligation is discharged and the next
    grab on the same issue+provider must proceed (#562).

    Before this, the row stayed terminal at manual_review forever, so the
    operator's own retry — which re-wants the issue and queues a search —
    raised HandoffReservationError at reservation for that issue+provider.
    """
    key = journal.release_key("411", "prov")
    journal.record_transition(key, journal.SNATCHED, payload={"issueid": "411", "hash": "oldgrab"})
    journal.mark_manual_review(key, "submission_outcome_unknown:NameError")
    assert journal.stamp_resolution(key, resolution) is True

    payload = {"issueid": "411", "hash": "newgrab"}
    won = journal.record_transition(key, journal.RESERVED, payload=payload)

    assert won is True
    row = _row(key)
    assert row["stage"] == "reserved"
    assert row["fail_reason"] is None
    assert row["status"] is None
    assert row["hash"] is None
    # The new attempt carries its own identity and inherits none of the old one.
    assert journal.load_payload(row["payload_json"]) == payload
    assert len(_all_rows()) == 1


def test_resolved_manual_review_resnatch_can_advance_normally():
    """The reset row is an ordinary in-flight obligation afterwards."""
    key = journal.release_key("412", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.mark_manual_review(key, "route_not_restart_safe:watchdir")
    journal.stamp_resolution(key, journal.STATUS_RETRIED)

    assert journal.record_transition(key, journal.RESERVED) is True
    assert journal.record_transition(key, journal.SNATCHED, payload={"nzo_id": "new-client-id"}) is True
    assert journal.record_transition(key, journal.DOWNLOADED) is True
    assert _row(key)["stage"] == "downloaded"


def test_downloaded_against_resolved_manual_review_still_noop(capture_logs):
    """Widening the gate is re-snatch-only: non-re-snatch stages stay no-ops."""
    key = journal.release_key("413", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.mark_manual_review(key, "submission_outcome_unknown:NameError")
    journal.stamp_resolution(key, journal.STATUS_RETRIED)

    assert journal.record_transition(key, journal.DOWNLOADED) is False
    assert _row(key)["stage"] == "manual_review"
    assert "no-op" in capture_logs.text


def test_two_concurrent_resnatch_writers_vs_one_resolved_manual_review_row():
    """Exactly-one-winner holds for the widened gate too."""
    key = journal.release_key("414", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.mark_manual_review(key, "submission_outcome_unknown:NameError")
    journal.stamp_resolution(key, journal.STATUS_RETRIED)

    results = []
    errors = []
    barrier = threading.Barrier(2)

    def writer():
        try:
            barrier.wait()
            results.append(journal.record_transition(key, journal.RESERVED))
        except Exception as e:  # noqa: BLE001 - test must observe any leak
            errors.append(e)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=writer)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert errors == [], "error leaked from concurrent re-snatch: %s" % errors
    assert sorted(results) == [False, True], "exactly-one-winner broken: %s" % results
    assert len(_all_rows()) == 1
    assert _row(key)["stage"] == "reserved"


def test_failed_retry_clears_old_acceptance_identity_before_new_acceptance():
    key = journal.release_key("retry-id", "nzb.su")
    journal.record_transition(
        key,
        journal.RESERVED,
        payload={"issueid": "retry-id", "provider": "nzb.su", "route": "sabnzbd"},
    )
    journal.record_transition(key, journal.SNATCHED, payload={"nzo_id": "old-id"})
    journal.mark_failed(key, "old attempt failed")

    assert journal.record_transition(
        key,
        journal.RESERVED,
        payload={"issueid": "retry-id", "provider": "nzb.su", "route": "nzbget"},
    )
    assert journal.record_transition(key, journal.SNATCHED, payload={"NZBID": "new-id"})

    row = _row(key)
    payload = journal.load_payload(row["payload_json"])
    assert row["stage"] == journal.SNATCHED
    assert payload["route"] == "nzbget"
    assert payload["NZBID"] == "new-id"
    assert "nzo_id" not in payload


def test_two_ddl_commands_for_same_issue_have_distinct_obligation_keys():
    first = journal.release_key("same-issue", "DDL", discriminant="ddl-command-1")
    second = journal.release_key("same-issue", "DDL", discriminant="ddl-command-2")
    assert first != second


# ---------------------------------------------------------------------------
# release_key derivation (AE3)
# ---------------------------------------------------------------------------


def test_standard_release_key_shape():
    # P0-1 single-derivation invariant: the NON-one-off key drops the
    # (non-reproducible) name/hash component and keys ONLY on
    # issueid|normalize(provider) so it is byte-identical at the snatch seam,
    # the downloaded seam, the PP claim and anchor reconstruction.
    assert journal.release_key("42", "nzb.su", nzbname="X.cbz") == "42|nzb.su"
    # name/hash do NOT change the key for a non-one-off.
    assert journal.release_key("42", "nzb.su", nzbname="DIFFERENT.cbz") == "42|nzb.su"
    assert journal.release_key("42", "torznab", hash="deadbeef") == "42|torznab"
    assert journal.release_key("42", "torznab", hash="other") == "42|torznab"


def test_provider_normalization_converges_seam_variants():
    # The snatch seam passes an [RSS]-stripped tmpprov; the downloaded seam
    # reads the raw download_info provider; anchor reconstruction reads
    # snatched.Provider. All must converge on ONE key.
    base = journal.release_key("99", "nzb.su")
    assert journal.release_key("99", "nzb.su [RSS]") == base
    assert journal.release_key("99", "  NZB.su  ") == base
    assert journal.release_key("99", "nzb.su[RSS]") == base


def test_provider_normalization_strips_type_label_suffix():
    # #745: the snatch seam writes search.py's tmpprov ("Name (newznab)"),
    # the downloaded seam writes the raw nzbprov ("Name"). Both must converge
    # on ONE token for the key AND the immutable-field conflict comparison.
    base = journal.release_key("99", "DrunkenSlug")
    assert journal.release_key("99", "DrunkenSlug (newznab)") == base
    assert journal.release_key("99", "DrunkenSlug (torznab)") == base
    assert journal.release_key("99", "DrunkenSlug (newznab) [RSS]") == base
    # A provider literally NAMED with a label converges with its own tmpprov.
    named = journal.release_key("99", "Foo (newznab)")
    assert journal.release_key("99", "Foo (newznab) (newznab)") == named
    assert named == journal.release_key("99", "Foo")
    # The label is only stripped as a trailing suffix, never mid-name.
    assert journal.normalize_provider("newznab mirror") == "newznab mirror"


@pytest.mark.parametrize("ending", ["[nzbhydra]", "[local]"])
def test_newznab_name_ending_does_not_quarantine_the_finished_download(ending):
    # #1699: search cuts the ending off the name before it labels it, while the
    # download monitor reports the configured name.
    key = journal.release_key("1699", "Indexer (newznab)")
    assert journal.release_key("1699", "Indexer %s" % ending) == key
    journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"issueid": "1699", "provider": "Indexer (newznab)"},
        issueid="1699",
        provider="Indexer (newznab)",
    )
    won = journal.record_transition(
        key,
        journal.DOWNLOADED,
        payload={"issueid": "1699", "provider": "Indexer %s" % ending},
        issueid="1699",
        provider="Indexer %s" % ending,
    )
    assert won is True
    row = _row(key)
    assert row["stage"] == journal.DOWNLOADED
    assert row["fail_reason"] is None


def test_labelled_snatch_then_bare_downloaded_does_not_quarantine():
    # #745 regression: snatch-time provider carries the "(newznab)" label,
    # completion-time provider is the bare name; the row must ADVANCE, not
    # quarantine with immutable_payload_conflict:provider.
    key = journal.release_key("1099461", "DrunkenSlug (newznab)")
    journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"issueid": "1099461", "provider": "DrunkenSlug (newznab)"},
        issueid="1099461",
        provider="DrunkenSlug (newznab)",
    )
    won = journal.record_transition(
        key,
        journal.DOWNLOADED,
        payload={"issueid": "1099461", "provider": "DrunkenSlug"},
        issueid="1099461",
        provider="DrunkenSlug",
    )
    assert won is True
    row = _row(key)
    assert row["stage"] == journal.DOWNLOADED
    assert row["fail_reason"] is None


@pytest.fixture
def issued_oneoffs(monkeypatch):
    """nzblog has handed out synthetic one-off IssueIDs 900000..900999."""
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(HIGHCOUNT=900999), raising=False)


def test_oneoff_release_key_reproducible_across_two_builds(issued_oneoffs):
    # Synthetic HIGHCOUNT issueid differs across restart, but a stable
    # discriminant (downloader id) reproduces the same key.
    k1 = journal.release_key(900001, "prov", nzbname="One.cbz", discriminant="dl-77")
    k2 = journal.release_key(900123, "prov", nzbname="One.cbz", discriminant="dl-77")
    assert k1 == k2
    assert k1.startswith("oneoff|")


def test_two_distinct_oneoffs_same_provider_empty_nzbname_differ(issued_oneoffs):
    k1 = journal.release_key(900001, "prov", nzbname="", discriminant="dl-1")
    k2 = journal.release_key(900002, "prov", nzbname="", discriminant="dl-2")
    assert k1 != k2


def test_oneoff_without_discriminant_logs_collision_warning(issued_oneoffs, capture_logs):
    journal.release_key(900001, "prov", nzbname="")
    assert "NO collision-resistant discriminant" in capture_logs.text


def test_derive_release_key_from_item_dict_disambiguates_oneoffs(issued_oneoffs):
    item_a = {"issueid": 900001, "provider": "prov", "nzbname": "", "comicid": "A"}
    item_b = {"issueid": 900002, "provider": "prov", "nzbname": "", "comicid": "B"}
    assert journal.derive_release_key(item_a) != journal.derive_release_key(item_b)


def test_real_issueid_above_the_floor_keys_on_issueid_and_provider(issued_oneoffs):
    """A current ComicVine IssueID is past 900000 but was never synthesised (#1261)."""
    assert not journal.is_synthetic_oneoff("1086215")
    by_indexer_id = journal.release_key("1086215", "prov", nzbname="X", discriminant="nzb-1")
    by_release_name = journal.release_key("1086215", "prov", nzbname="X", discriminant="X")
    assert by_indexer_id == by_release_name == "1086215|prov"


@pytest.mark.parametrize("highcount", [None, 0, 899999])
def test_nothing_is_synthetic_before_nzblog_issues_one(monkeypatch, highcount):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(HIGHCOUNT=highcount), raising=False)
    assert not journal.is_synthetic_oneoff(900000)
    assert journal.is_synthetic_oneoff(None)
    assert journal.is_synthetic_oneoff("  ")


def test_only_the_issued_window_is_synthetic(issued_oneoffs):
    assert journal.is_synthetic_oneoff(900000)
    assert journal.is_synthetic_oneoff("900999")
    assert not journal.is_synthetic_oneoff(901000)
    assert not journal.is_synthetic_oneoff("S900001")


# ---------------------------------------------------------------------------
# read_open
# ---------------------------------------------------------------------------


def test_read_open_excludes_terminal_rows():
    journal.record_transition(journal.release_key("1", "p"), journal.SNATCHED)
    journal.record_transition(journal.release_key("2", "p"), journal.DOWNLOADED)
    journal.record_transition(journal.release_key("3", "p"), journal.POST_PROCESSING)
    journal.record_transition(journal.release_key("4", "p"), journal.MOVED)
    journal.mark_done(journal.release_key("5", "p"))
    journal.mark_failed(journal.release_key("6", "p"), "gone")

    open_rows = journal.read_open()
    open_stages = sorted(r["stage"] for r in open_rows)
    assert open_stages == ["downloaded", "moved", "post_processing", "snatched"]
    keys = {r["release_key"] for r in open_rows}
    assert journal.release_key("5", "p") not in keys
    assert journal.release_key("6", "p") not in keys


def test_reserved_payload_is_redacted_and_merged_with_acceptance_identity():
    key = journal.release_key("safe-1", "nzb.su")

    assert journal.record_transition(
        key,
        journal.RESERVED,
        payload={
            "issueid": "safe-1",
            "comicid": "comic-1",
            "provider": "nzb.su",
            "nzbname": "Safe.001.cbz",
            "api_key": "must-not-land",
            "link": "https://example.invalid/download?token=secret",
            "download_info": {
                "provider": "nzb.su",
                "id": "provider-result-1",
                "cookie": "must-not-land",
            },
            "raw_response": {"authorization": "must-not-land"},
        },
        issueid="safe-1",
        provider="nzb.su",
        downloader_type="nzb",
    )
    assert journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"route": "sabnzbd", "nzo_id": "sab-job-1"},
    )

    payload = journal.load_payload(_row(key)["payload_json"])
    assert payload == {
        "issueid": "safe-1",
        "comicid": "comic-1",
        "provider": "nzb.su",
        "nzbname": "Safe.001.cbz",
        "download_info": {"provider": "nzb.su", "id": "provider-result-1"},
        "route": "sabnzbd",
        "nzo_id": "sab-job-1",
    }


def test_conflicting_immutable_payload_identity_is_quarantined():
    key = journal.release_key("safe-2", "nzb.su")
    journal.record_transition(
        key,
        journal.RESERVED,
        payload={"issueid": "safe-2", "provider": "nzb.su", "route": "sabnzbd"},
        issueid="safe-2",
        provider="nzb.su",
    )

    won = journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"issueid": "different-issue", "route": "sabnzbd", "nzo_id": "sab-job-2"},
    )

    assert won is False
    row = _row(key)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert row["status"] == "manual_review"
    assert row["fail_reason"] == "immutable_payload_conflict:issueid"


def _seed_conflict_row(issue_id, key):
    """Reserve `key` against `issue_id` so the next write conflicts on issueid."""
    with get_engine().begin() as conn:
        conn.execute(
            issues.insert().values(
                IssueID=issue_id,
                ComicID="comic-tx",
                ComicName="Saga",
                Issue_Number="1",
                Status="Snatched",
            )
        )
    journal.record_transition(
        key,
        journal.RESERVED,
        payload={"issueid": issue_id, "provider": "nzb.su", "route": "sabnzbd"},
        issueid=issue_id,
        provider="nzb.su",
    )


def _break_rewant(monkeypatch):
    """Make the clause-2 re-want UPDATE raise, leaving other writes intact.

    Re-want now uses ``update_obligation_intent`` (guarded UPDATE, never
    insert) instead of ``db.upsert_conn``. Returns the list of connections
    that writer was called with. Tests must assert it is non-empty: without
    that, a reconciliation path that stopped writing the obligation (or
    stopped running) would make the fault injection silently inert and the
    quarantine assertions vacuous.
    """
    from comicarr.app.series import queries as series_queries

    rewant_conns = []

    def fail_rewant(*_args, conn=None, **_kwargs):
        rewant_conns.append(conn)
        raise RuntimeError("rewant persistence failed")

    monkeypatch.setattr(series_queries, "update_obligation_intent", fail_rewant)
    return rewant_conns


def test_immutable_conflict_quarantine_survives_failing_reconciliation_hook(monkeypatch):
    """The quarantine is the safety property and must never be vetoed.

    Clause-2 reconciliation has a boot-time idempotent backstop
    (``reconcile_existing_excluded_rows``); the quarantine has none. If a
    reconciliation write failure could roll the quarantine back, the row would
    stay non-terminal and be blind-replayed — exactly what quarantining exists
    to prevent.
    """
    key = journal.release_key("safe-tx", "nzb.su")
    _seed_conflict_row("safe-tx", key)
    rewant_conns = _break_rewant(monkeypatch)

    won = journal.record_transition(
        key,
        journal.SNATCHED,
        payload={"issueid": "different-issue", "route": "sabnzbd", "nzo_id": "sab-job-tx"},
    )

    assert rewant_conns, "reconciliation never attempted the obligation write — fault injection inert"
    assert won is False
    row = _row(key)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert row["status"] == "manual_review"
    assert row["fail_reason"] == "immutable_payload_conflict:issueid"


def test_immutable_conflict_quarantine_commits_in_caller_transaction(monkeypatch):
    """Caller-supplied ``conn`` (post-processing) must still see the quarantine.

    ``postprocess_pipeline`` re-raises when ``conn is not None``, so a
    propagating reconciliation failure here would roll back the caller's
    transaction along with the quarantine UPDATE.
    """
    key = journal.release_key("safe-pp", "nzb.su")
    _seed_conflict_row("safe-pp", key)
    rewant_conns = _break_rewant(monkeypatch)

    with get_engine().begin() as conn:
        won = journal.record_transition(
            key,
            journal.SNATCHED,
            payload={"issueid": "different-issue", "route": "sabnzbd", "nzo_id": "sab-job-pp"},
            conn=conn,
        )

    assert rewant_conns, "reconciliation never attempted the obligation write — fault injection inert"
    assert all(seen is conn for seen in rewant_conns), "reconciliation must run on the caller-supplied transaction"
    assert won is False
    row = _row(key)
    assert row["stage"] == journal.MANUAL_REVIEW
    assert row["fail_reason"] == "immutable_payload_conflict:issueid"


def test_read_open_orders_oldest_updated_date_first():
    """P1 #4: read_open() must return rows oldest-`updated_date` first so the
    U6 inline-PP re-drive cap rotates (oldest obligations drain first) instead
    of deterministically skipping the SAME rows every restart (cap
    starvation). Insert open rows with distinct, deliberately out-of-order
    updated_date values and assert the returned order is ascending by date."""
    rows = [
        ("rk-c", "2026-05-17 03:00:00"),
        ("rk-a", "2026-05-17 01:00:00"),
        ("rk-d", "2026-05-17 04:00:00"),
        ("rk-b", "2026-05-17 02:00:00"),
    ]
    with get_engine().begin() as conn:
        for rkey, when in rows:
            conn.execute(
                pipeline_journal.insert().values(
                    release_key=rkey,
                    stage=journal.SNATCHED,
                    stage_rank=journal.stage_rank(journal.SNATCHED),
                    updated_date=when,
                )
            )

    open_rows = journal.read_open()
    assert [r["release_key"] for r in open_rows] == ["rk-a", "rk-b", "rk-c", "rk-d"]
    dates = [r["updated_date"] for r in open_rows]
    assert dates == sorted(dates)


# ---------------------------------------------------------------------------
# Atomic claim — concurrent downloaded -> post_processing
# ---------------------------------------------------------------------------


def test_concurrent_first_writers_absent_key_exactly_one_winner():
    """P1-2: two threads, the SAME ABSENT release_key, barrier-synchronized,
    both record_transition(...POST_PROCESSING...) in own-txn mode. SQLite
    DEFERRED begin() lets both run UPDATE(0)->SELECT(None)->INSERT; the
    loser's INSERT raises IntegrityError. The CAS contract must hold: exactly
    one True, one False, exactly one row (no propagated IntegrityError)."""
    key = journal.release_key("firstwriter", "prov")

    results = []
    errors = []
    barrier = threading.Barrier(2)

    def writer():
        try:
            barrier.wait()
            results.append(journal.record_transition(key, journal.POST_PROCESSING))
        except Exception as e:  # noqa: BLE001 - test must observe any leak
            errors.append(e)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=writer)
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)

    assert errors == [], "IntegrityError leaked instead of resolving the race: %s" % errors
    assert sorted(results) == [False, True], "CAS contract broken: %s" % results
    assert len(_all_rows()) == 1
    assert _row(key)["stage"] == "post_processing"


def test_concurrent_claim_exactly_one_winner():
    key = journal.release_key("claim1", "prov")
    journal.record_transition(key, journal.SNATCHED)
    journal.record_transition(key, journal.DOWNLOADED)

    results = []
    barrier = threading.Barrier(2)

    def claimer():
        barrier.wait()
        results.append(journal.record_transition(key, journal.POST_PROCESSING))

    t1 = threading.Thread(target=claimer)
    t2 = threading.Thread(target=claimer)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert sorted(results) == [False, True]
    assert _row(key)["stage"] == "post_processing"
    assert len(_all_rows()) == 1


# ---------------------------------------------------------------------------
# Error path — retry exhaustion surfaces
# ---------------------------------------------------------------------------


def test_transition_raises_after_retry_cap_exhausted():
    key = journal.release_key("err1", "prov")

    with patch("comicarr.app.downloads.journal.db.get_engine") as mock_engine:
        ctx = mock_engine.return_value.begin.return_value.__enter__
        ctx.return_value.execute.side_effect = OperationalError("database is locked", None, None)
        with pytest.raises(OperationalError):
            journal.record_transition(key, journal.SNATCHED)


def test_non_lock_db_error_raises_immediately():
    key = journal.release_key("err2", "prov")

    with patch("comicarr.app.downloads.journal.db.get_engine") as mock_engine:
        ctx = mock_engine.return_value.begin.return_value.__enter__
        ctx.return_value.execute.side_effect = OperationalError("no such table", None, None)
        with pytest.raises(OperationalError):
            journal.record_transition(key, journal.SNATCHED)


# ---------------------------------------------------------------------------
# Caller-supplied conn participates in the caller's transaction
# ---------------------------------------------------------------------------


def test_caller_conn_rolls_back_with_caller_txn():
    key = journal.release_key("txn1", "prov")
    try:
        with get_engine().begin() as conn:
            won = journal.record_transition(key, journal.SNATCHED, conn=conn)
            assert won is True
            raise RuntimeError("force rollback")
    except RuntimeError:
        pass
    # The journal write must have rolled back with the caller's txn.
    assert _row(key) is None


def test_caller_conn_commits_with_caller_txn():
    key = journal.release_key("txn2", "prov")
    with get_engine().begin() as conn:
        journal.record_transition(key, journal.SNATCHED, conn=conn)
    assert _row(key)["stage"] == "snatched"


def test_no_conn_is_its_own_transaction():
    key = journal.release_key("txn3", "prov")
    journal.record_transition(key, journal.SNATCHED)
    # Committed independently and immediately visible.
    assert _row(key)["stage"] == "snatched"


# ---------------------------------------------------------------------------
# payload_json round-trips
# ---------------------------------------------------------------------------


def test_payload_round_trips_torrent_item():
    key = journal.release_key("pl1", "torznab", hash="h1")
    payload = {"hash": "h1", "issueid": "555", "comicid": "999"}
    journal.record_transition(key, journal.SNATCHED, payload=payload)
    r = _row(key)
    assert journal.load_payload(r["payload_json"]) == payload


def test_payload_round_trips_nzb_pp_dict():
    key = journal.release_key("pl2", "sab")
    payload = {
        "nzb_name": "Saga_012.cbz",
        "nzb_folder": "/dl/Saga_012",
        "issueid": "888",
        "comicid": "777",
        "apicall": True,
    }
    journal.record_transition(key, journal.DOWNLOADED, payload=payload)
    r = _row(key)
    assert journal.load_payload(r["payload_json"]) == payload


def test_load_payload_handles_absent_and_corrupt():
    assert journal.load_payload(None) is None
    assert journal.load_payload("") is None
    assert journal.load_payload("{not valid json") is None


# ---------------------------------------------------------------------------
# Terminal predicate
# ---------------------------------------------------------------------------


def test_is_terminal_predicate():
    assert journal.is_terminal(journal.POST_PROCESSED) is True
    assert journal.is_terminal(journal.FAILED) is True
    assert journal.is_terminal(journal.SNATCHED) is False
    assert journal.is_terminal(journal.MOVED) is False


# ---------------------------------------------------------------------------
# #745 release_key provider-format migration
# ---------------------------------------------------------------------------


def test_key_migration_rewrites_labelled_provider_segment():
    # Pre-fix rows keyed with the "(newznab)"-labelled provider segment must
    # be rewritten so post-fix re-derivation (anchor reconstruction, the
    # downloaded-seam fallback) finds them again. Terminal rows included —
    # read_one on a terminal row is what stops a spurious re-drive.
    old_open = "42|drunkenslug (newznab)"
    old_terminal = "oneoff|drunkenslug (newznab)|Absolute.Flash.001|disc-1"
    journal.record_transition(old_open, journal.SNATCHED, issueid="42", provider="DrunkenSlug (newznab)")
    journal.record_transition(old_terminal, journal.SNATCHED, provider="DrunkenSlug (newznab)")
    journal.record_transition(old_terminal, journal.DOWNLOADED, provider="DrunkenSlug (newznab)")
    journal.record_transition(old_terminal, journal.POST_PROCESSED, provider="DrunkenSlug (newznab)")

    migrated = journal.migrate_release_key_provider_format()

    assert migrated == 2
    assert _row(old_open) is None
    assert _row(old_terminal) is None
    assert _row("42|drunkenslug")["stage"] == journal.SNATCHED
    assert _row("oneoff|drunkenslug|Absolute.Flash.001|disc-1")["stage"] == journal.POST_PROCESSED
    # New-form key now matches post-fix derivation.
    assert journal.release_key("42", "DrunkenSlug") == "42|drunkenslug"
    # Idempotent: a second pass is a no-op.
    assert journal.migrate_release_key_provider_format() == 0


def test_key_migration_leaves_collisions_alone(capture_logs):
    journal.record_transition("42|drunkenslug (newznab)", journal.SNATCHED, issueid="42", provider="DrunkenSlug")
    journal.record_transition("42|drunkenslug", journal.DOWNLOADED, issueid="42", provider="DrunkenSlug")

    assert journal.migrate_release_key_provider_format() == 0
    assert _row("42|drunkenslug (newznab)")["stage"] == journal.SNATCHED
    assert _row("42|drunkenslug")["stage"] == journal.DOWNLOADED
    assert "collision" in capture_logs.text


def test_key_migration_ignores_unlabelled_and_malformed_keys():
    journal.record_transition("42|nzb.su", journal.SNATCHED, issueid="42", provider="nzb.su")
    journal.record_transition("weird-key-no-pipe", journal.SNATCHED)

    assert journal.migrate_release_key_provider_format() == 0
    assert _row("42|nzb.su") is not None
    assert _row("weird-key-no-pipe") is not None
