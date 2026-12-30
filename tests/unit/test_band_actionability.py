#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""#541 — band actionability predicate and clause-2 reconciliation."""

import os
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

from comicarr.app.activity import queries

# The reason registry and the reconciliation entry points have no public
# counterpart on the Attention seam: ``record`` composes them and the boot sweep
# in recovery.py is a permanent internal hook (ADR-0003). These unit tests pin
# that private policy directly at its owner, as the phantom-cleanup tests below
# already do; the deleted activity.reasons / activity.reconcile modules only
# re-exported the same objects.
from comicarr.app.attention import _policy as reasons
from comicarr.app.attention import _reconciliation as band_reconcile
from comicarr.app.attention import read
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import (
    annuals,
    comics,
    failed,
    issues,
    metadata,
    nzblog,
    pipeline_journal,
    snatched,
    storyarcs,
)


@pytest.fixture
def activity_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    engine = db.get_engine()
    metadata.create_all(engine)
    yield engine
    db.shutdown_engine()


def _journal(**overrides):
    base = {
        "release_key": "rk-1",
        "issueid": "iss-1",
        "provider": "DDL",
        "stage": "failed",
        "stage_rank": 60,
        "updated_date": "2026-07-10 12:00:00",
        "status": None,
        "fail_reason": "postprocess_error:OperationalError",
        "nzbname": "Saga.cbz",
    }
    base.update(overrides)
    return base


def test_registry_covers_exactly_thirty_eight_bases():
    assert len(reasons.KNOWN_BASE_TOKENS) == 38
    assert len(reasons.REASON_PHRASES) == 27
    assert len(reasons.NON_ACTIONABLE_FLAT) == 10
    assert len(reasons.NON_ACTIONABLE_COMPOSITE) == 1
    # Every exclusion has a reconciliation obligation; no admitted token is excluded.
    for token in reasons.NON_ACTIONABLE_FLAT | reasons.NON_ACTIONABLE_COMPOSITE:
        assert token in reasons.RECONCILIATION
        assert token not in reasons.REASON_PHRASES
    for token in reasons.REASON_PHRASES:
        assert token not in reasons.RECONCILIATION


def test_is_actionable_fail_open_and_exclusions():
    assert reasons.is_actionable(None) is True
    assert reasons.is_actionable("") is True
    assert reasons.is_actionable("brand_new_writer_token") is True
    assert reasons.is_actionable("postprocess_error:ValueError") is True
    assert reasons.is_actionable("download_gone") is False
    assert reasons.is_actionable("ddl-worker-rejected") is False
    assert reasons.is_actionable("ddl_stalled") is False
    assert reasons.is_actionable("immutable_payload_conflict:issueid") is False
    assert reasons.is_actionable("immutable_payload_conflict") is False


def test_band_excludes_non_actionable_and_admits_null(activity_db):
    with activity_db.begin() as conn:
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(release_key="in-actionable", fail_reason="postprocess_error:X"),
                _journal(release_key="out-gone", fail_reason="download_gone"),
                _journal(release_key="out-hyphen", fail_reason="ddl-worker-rejected"),
                _journal(
                    release_key="out-composite",
                    fail_reason="immutable_payload_conflict:provider",
                    stage="manual_review",
                ),
                _journal(release_key="in-null", fail_reason=None),
                _journal(release_key="in-unknown", fail_reason="never_seen_before"),
                _journal(release_key="resolved-gone", fail_reason="download_gone", status="retried"),
            ],
        )

    view = read()
    keys = {member.release_key for group in view.groups for member in group.members}
    assert keys == {"in-actionable", "in-null", "in-unknown"}
    assert view.member_total == 3


def test_band_and_count_stay_consistent(activity_db):
    """Members and counts come from one admission predicate — including actionability."""
    with activity_db.begin() as conn:
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(release_key="a", fail_reason="download_gone"),
                _journal(
                    release_key="b",
                    stage="manual_review",
                    stage_rank=55,
                    fail_reason="downloaded_invalid_artifact_command:PostProcessCommandError",
                ),
                _journal(
                    release_key="c",
                    stage="manual_review",
                    stage_rank=55,
                    fail_reason="postprocess_error:ValueError",
                ),
            ],
        )
    view = read()
    keys = [member.release_key for group in view.groups for member in group.members]
    assert view.member_total == len(keys)
    assert set(keys) == {"b", "c"}
    # Status open-work counts use the same predicate via attention_members.
    counts = queries.get_open_work_counts()
    assert counts["attention_members"] == 2


def test_reconcile_blocklist_and_rewant(activity_db):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [{"IssueID": "iss-9", "ComicID": "c1", "ComicName": "Saga", "Status": "Snatched"}],
        )

    result = band_reconcile.reconcile_excluded(
        "download_gone",
        issueid="iss-9",
        provider="DDL",
        nzbname="Saga.cbz",
        release_id="ddl-42",
        comicid="c1",
        comicname="Saga",
        issue_number="1",
    )
    assert result == "blocklisted_and_rewanted"

    issue = db.select_one(select(issues).where(issues.c.IssueID == "iss-9"))
    assert issue["Status"] == "Wanted"
    assert issue["AcquisitionIntent"] == "wanted"

    block = db.select_one(
        select(failed).where(
            failed.c.ID == "ddl-42",
            failed.c.Provider == "DDL",
            failed.c.NZBName == "Saga.cbz",
        )
    )
    assert block is not None
    assert block["Status"] == "Failed"
    assert block["IssueID"] == "iss-9"


def test_reconcile_rewant_only(activity_db):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [{"IssueID": "iss-7", "ComicID": "c1", "ComicName": "Saga", "Status": "Snatched"}],
        )

    result = band_reconcile.reconcile_excluded(
        "ddl-worker-rejected",
        issueid="iss-7",
        provider="DDL",
        nzbname="x.cbz",
        release_id="ddl-1",
    )
    assert result == "rewanted"
    issue = db.select_one(select(issues).where(issues.c.IssueID == "iss-7"))
    assert issue["Status"] == "Wanted"
    # No blocklist for attempt-dead tokens.
    assert db.select_one(select(failed)) is None


def test_rewant_statuses_are_the_in_flight_fulfillment_states():
    from comicarr.app.acquisition.models import Fulfillment

    assert {status.lower() for status in band_reconcile.REWANT_FROM_STATUSES} == {
        state.value for state in Fulfillment if state.is_in_flight
    }


@pytest.mark.parametrize("status", ["Skipped", "Ignored", "Archived", "Downloaded", "Failed", "Wanted"])
def test_reconcile_keeps_a_status_that_is_not_in_flight_and_still_blocklists(activity_db, status):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [{"IssueID": "iss-9", "ComicID": "c1", "ComicName": "Saga", "Status": status}],
        )

    result = band_reconcile.reconcile_excluded(
        "download_gone",
        issueid="iss-9",
        provider="DDL",
        nzbname="Saga.cbz",
        release_id="ddl-42",
    )

    assert result == "blocklisted_status_kept"
    issue = db.select_one(select(issues).where(issues.c.IssueID == "iss-9"))
    assert issue["Status"] == status
    assert issue["AcquisitionIntent"] is None
    assert db.select_one(select(failed).where(failed.c.ID == "ddl-42"))["Status"] == "Failed"


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("torrent_hash_not_in_client", "status_kept"),
        ("legacy_downloading_without_correlation", "status_kept"),
        ("immutable_payload_conflict:hash", "logged_status_kept"),
    ],
)
def test_reconcile_reports_a_kept_status_for_every_rewant_obligation(activity_db, reason, expected):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [{"IssueID": "iss-7", "ComicID": "c1", "ComicName": "Saga", "Status": "Skipped"}],
        )

    assert band_reconcile.reconcile_excluded(reason, issueid="iss-7") == expected
    assert db.select_one(select(issues).where(issues.c.IssueID == "iss-7"))["Status"] == "Skipped"


def test_reconcile_rewants_a_reserved_issue(activity_db):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [{"IssueID": "iss-7", "ComicID": "c1", "ComicName": "Saga", "Status": "Reserved"}],
        )

    assert band_reconcile.reconcile_excluded("ddl_stalled", issueid="iss-7") == "rewanted"
    assert db.select_one(select(issues).where(issues.c.IssueID == "iss-7"))["Status"] == "Wanted"


def test_reconcile_reports_a_missing_library_row_as_rewant_failed(activity_db):
    assert band_reconcile.reconcile_excluded("ddl_stalled", issueid="iss-none") == "rewant_failed"


def test_startup_pass_does_not_undo_a_status_set_after_the_first_pass(activity_db):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [{"IssueID": "iss-a", "ComicID": "c1", "ComicName": "A", "Status": "Snatched"}],
        )
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(
                    release_key="gone-1",
                    issueid="iss-a",
                    fail_reason="download_gone",
                    nzbname="a.cbz",
                    provider="DDL",
                    payload_json='{"ddl_id":"d1","filename":"a.cbz","provider":"DDL"}',
                )
            ],
        )

    first = band_reconcile.reconcile_existing_excluded_rows()
    assert first["results"] == {"blocklisted_and_rewanted": 1}
    assert db.select_one(select(issues).where(issues.c.IssueID == "iss-a"))["Status"] == "Wanted"

    for chosen in ("Skipped", "Ignored", "Archived"):
        with activity_db.begin() as conn:
            conn.execute(issues.update().where(issues.c.IssueID == "iss-a").values(Status=chosen))
        again = band_reconcile.reconcile_existing_excluded_rows()
        assert again["results"] == {"blocklisted_status_kept": 1}
        assert db.select_one(select(issues).where(issues.c.IssueID == "iss-a"))["Status"] == chosen
    assert db.select_one(select(failed).where(failed.c.ID == "d1")) is not None


def _seed_grabs(engine, stage):
    """One issue at Snatched with a failed grab and another grab at ``stage``."""
    from comicarr.app.downloads import journal

    with engine.begin() as conn:
        conn.execute(insert(issues), [{"IssueID": "iss-a", "ComicID": "c1", "ComicName": "A", "Status": "Snatched"}])
        for row in (
            _journal(
                release_key="iss-a|torrents",
                issueid="iss-a",
                provider="torrents",
                fail_reason="torrent_hash_not_in_client",
            ),
            _journal(
                release_key="iss-a|nzbgeek",
                issueid="iss-a",
                provider="nzbgeek",
                fail_reason=None,
                stage=stage,
                stage_rank=journal.stage_rank(stage),
            ),
        ):
            conn.execute(insert(pipeline_journal), [row])


def _status_a():
    return db.select_one(select(issues).where(issues.c.IssueID == "iss-a"))["Status"]


@pytest.mark.parametrize("stage", ["reserved", "snatched", "downloaded", "post_processing", "moved"])
def test_startup_pass_keeps_snatched_while_another_grab_is_open(activity_db, stage):
    _seed_grabs(activity_db, stage)

    assert band_reconcile.reconcile_existing_excluded_rows()["results"] == {"status_kept": 1}
    assert _status_a() == "Snatched"


@pytest.mark.parametrize("stage", ["failed", "manual_review", "post_processed", "cancelled"])
def test_startup_pass_rewants_when_the_other_grab_is_closed(activity_db, stage):
    _seed_grabs(activity_db, stage)

    assert band_reconcile.reconcile_existing_excluded_rows()["results"] == {"rewanted": 1}
    assert _status_a() == "Wanted"


@pytest.mark.parametrize(
    ("table", "id_column", "mode"), [(annuals, "IssueID", "want_ann"), (storyarcs, "IssueArcID", "story_arc")]
)
def test_startup_pass_keeps_an_annual_or_arc_with_another_open_grab(activity_db, table, id_column, mode):
    with activity_db.begin() as conn:
        conn.execute(insert(table), [{id_column: "x-1", "ComicID": "c1", "Status": "Snatched"}])
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(
                    release_key="x-1|torrents",
                    issueid="x-1",
                    fail_reason="torrent_invalid_hash",
                    payload_json='{"mode": "%s"}' % mode,
                )
            ],
        )
        conn.execute(
            insert(pipeline_journal),
            [_journal(release_key="x-1|nzbgeek", issueid="x-1", stage="snatched", stage_rank=10, fail_reason=None)],
        )

    assert band_reconcile.reconcile_existing_excluded_rows()["results"] == {"status_kept": 1}
    assert db.select_one(select(table).where(table.c[id_column] == "x-1"))["Status"] == "Snatched"


@pytest.mark.parametrize("id_only_in_payload", ["failed", "open"])
def test_startup_pass_matches_grabs_by_the_issue_id_in_the_payload(activity_db, id_only_in_payload):
    _seed_grabs(activity_db, "snatched")
    key = {"failed": "iss-a|torrents", "open": "iss-a|nzbgeek"}[id_only_in_payload]
    with activity_db.begin() as conn:
        conn.execute(
            pipeline_journal.update()
            .where(pipeline_journal.c.release_key == key)
            .values(issueid=None, payload_json='{"issueid": "iss-a"}')
        )

    assert band_reconcile.reconcile_existing_excluded_rows()["results"] == {"status_kept": 1}
    assert _status_a() == "Snatched"


def test_reconcile_noop_for_admitted_and_already_done():
    assert band_reconcile.reconcile_excluded("postprocess_error:X") == "noop"
    assert band_reconcile.reconcile_excluded("download_failed_researching") == "none"


def test_reconcile_existing_excluded_rows(activity_db):
    with activity_db.begin() as conn:
        conn.execute(
            insert(issues),
            [
                {"IssueID": "iss-a", "ComicID": "c1", "ComicName": "A", "Status": "Snatched"},
                {"IssueID": "iss-b", "ComicID": "c1", "ComicName": "B", "Status": "Snatched"},
            ],
        )
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(
                    release_key="gone-1",
                    issueid="iss-a",
                    fail_reason="download_gone",
                    nzbname="a.cbz",
                    provider="DDL",
                    payload_json='{"ddl_id":"d1","filename":"a.cbz","provider":"DDL"}',
                ),
                _journal(
                    release_key="keep",
                    issueid="iss-b",
                    fail_reason="postprocess_error:X",
                    payload_json=None,
                ),
            ],
        )

    summary = band_reconcile.reconcile_existing_excluded_rows()
    assert summary["acted"] == 1
    assert summary["skipped_actionable"] == 1
    issue = db.select_one(select(issues).where(issues.c.IssueID == "iss-a"))
    assert issue["Status"] == "Wanted"
    # Actionable row's issue stays Snatched (operator still needs to act).
    other = db.select_one(select(issues).where(issues.c.IssueID == "iss-b"))
    assert other["Status"] == "Snatched"


def _placed_library_file(tmp_path, name="Saga v01.cbz"):
    """Create a real series root + issue file so placement evidence is genuine."""
    series = tmp_path / "library" / "Saga"
    series.mkdir(parents=True, exist_ok=True)
    issue_file = series / name
    issue_file.write_bytes(b"x")
    return str(series), str(issue_file)


def _seed_parked_row(conn, *, status, location, release_key="done-1", issueid="iss-done", series_dir=None):
    conn.execute(insert(comics), [{"ComicID": "c1", "ComicLocation": series_dir}])
    conn.execute(
        insert(issues),
        [{"IssueID": issueid, "ComicID": "c1", "ComicName": "Saga", "Status": status, "Location": location}],
    )
    conn.execute(insert(nzblog), [{"IssueID": issueid, "NZBName": "Saga.cbz", "PROVIDER": "DDL", "ID": "n1"}])
    conn.execute(
        insert(pipeline_journal),
        [
            _journal(
                release_key=release_key,
                issueid=issueid,
                stage="manual_review",
                stage_rank=55,
                fail_reason="recovered_postprocess_error:TypeError",
            )
        ],
    )


def test_reconcile_closes_parked_row_whose_work_is_already_done(activity_db, tmp_path):
    """An ACTIONABLE parked row is closed when its work is provably finished.

    `manual_review` is terminal, so replay never revisits it; without this the
    row asks an operator for an action that cannot change anything, forever.
    """
    series_dir, issue_file = _placed_library_file(tmp_path)
    with activity_db.begin() as conn:
        _seed_parked_row(conn, status="Downloaded", location=issue_file, series_dir=series_dir)

    summary = band_reconcile.reconcile_existing_excluded_rows()

    row = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    # Stamped resolved WITHOUT regressing the forward-only lattice: manual_review
    # (55) outranks post_processed (50), so a stage advance would be a silent no-op.
    assert row["status"] == "imported"
    assert row["stage"] == "manual_review"
    # Anchor cleared -- the same end state a successful operator Import reaches.
    assert db.select_one(select(nzblog).where(nzblog.c.IssueID == "iss-done")) is None
    assert summary["closed_fulfilled"] == 1
    assert summary["skipped_actionable"] == 0


def test_reconcile_keeps_parked_row_when_file_is_missing(activity_db, tmp_path):
    """Control: `Downloaded` alone is not evidence. No file -> stays in the band."""
    series_dir, issue_file = _placed_library_file(tmp_path)
    os.remove(issue_file)
    with activity_db.begin() as conn:
        _seed_parked_row(conn, status="Downloaded", location=issue_file, series_dir=series_dir)

    summary = band_reconcile.reconcile_existing_excluded_rows()

    assert summary["closed_fulfilled"] == 0
    assert summary["skipped_actionable"] == 1
    row = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert row["status"] is None
    assert db.select_one(select(nzblog).where(nzblog.c.IssueID == "iss-done")) is not None


def test_reconcile_keeps_parked_row_when_issue_not_downloaded(activity_db, tmp_path):
    """Control: a real file under a still-`Snatched` issue is not fulfilment."""
    series_dir, issue_file = _placed_library_file(tmp_path)
    with activity_db.begin() as conn:
        _seed_parked_row(conn, status="Snatched", location=issue_file, series_dir=series_dir)

    summary = band_reconcile.reconcile_existing_excluded_rows()

    assert summary["closed_fulfilled"] == 0
    assert summary["skipped_actionable"] == 1
    row = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert row["status"] is None


def test_failed_stamp_leaves_the_nzblog_anchor_in_place(activity_db, tmp_path, monkeypatch):
    """A stamp that does not land must not take the anchor with it.

    `stamp_resolution` returns False without raising when the row is gone, is
    off a band stage, or is already resolved. Deleting the anchor first let the
    begin() block commit that deletion beside an unresolved journal row --
    leaving the obligation open with nothing left to reconstruct it from,
    which is worse than not having tried.
    """
    from comicarr.app.downloads import recovery

    series_dir, issue_file = _placed_library_file(tmp_path)
    with activity_db.begin() as conn:
        _seed_parked_row(conn, status="Downloaded", location=issue_file, series_dir=series_dir)

    monkeypatch.setattr(recovery.journal, "stamp_resolution", lambda *a, **k: False)

    row = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert recovery.close_fulfilled_band_row(row) is False

    assert db.select_one(select(nzblog).where(nzblog.c.IssueID == "iss-done")) is not None, (
        "anchor deleted although the resolution never landed"
    )
    after = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert after["status"] is None


def test_open_sibling_on_the_same_anchor_keeps_it(activity_db, tmp_path):
    """One nzblog row can back two obligations; closing one must not strand the other.

    The fulfilment gate is issue-wide, but nzblog is unique on
    (IssueID, PROVIDER). A DDL release_key carries a discriminant, so a DDL
    sibling for the same issue and provider is a separate journal row sharing
    one anchor. Deleting it here would leave that sibling anchorless, and a
    missing anchor reads downstream as a done-signal -- so the sibling would be
    marked done although nothing ever ran for it.
    """
    from comicarr.app.downloads import recovery

    series_dir, issue_file = _placed_library_file(tmp_path)
    with activity_db.begin() as conn:
        _seed_parked_row(conn, status="Downloaded", location=issue_file, series_dir=series_dir)
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(
                    release_key="done-1|ddl|sibling",
                    issueid="iss-done",
                    provider="DDL",
                    stage="snatched",
                    stage_rank=20,
                )
            ],
        )

    row = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert recovery.close_fulfilled_band_row(row) is True

    # The parked row still closes -- that is the point of the change.
    closed = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert closed["status"] == "imported"
    # But the shared anchor survives for the still-open sibling.
    assert db.select_one(select(nzblog).where(nzblog.c.IssueID == "iss-done")) is not None, (
        "deleted the anchor a still-open sibling depends on"
    )


def test_terminal_sibling_does_not_keep_the_anchor(activity_db, tmp_path):
    """Control: only an OPEN sibling holds the anchor. A terminal one is done with it."""
    from comicarr.app.downloads import recovery

    series_dir, issue_file = _placed_library_file(tmp_path)
    with activity_db.begin() as conn:
        _seed_parked_row(conn, status="Downloaded", location=issue_file, series_dir=series_dir)
        conn.execute(
            insert(pipeline_journal),
            [
                _journal(
                    release_key="done-1|ddl|sibling",
                    issueid="iss-done",
                    provider="DDL",
                    stage="post_processed",
                    stage_rank=50,
                )
            ],
        )

    row = db.select_one(select(pipeline_journal).where(pipeline_journal.c.release_key == "done-1"))
    assert recovery.close_fulfilled_band_row(row) is True
    assert db.select_one(select(nzblog).where(nzblog.c.IssueID == "iss-done")) is None


def test_cleanup_phantom_issue_rows_copies_then_deletes(activity_db):
    from comicarr.app.attention._reconciliation import PHANTOM_BACKUP_TABLE, cleanup_phantom_issue_rows

    with activity_db.begin() as conn:
        conn.execute(insert(annuals), [{"IssueID": "A1", "ComicID": "c1", "Status": "Snatched"}])
        conn.execute(insert(storyarcs), [{"IssueArcID": "SA1", "StoryArc": "Arc", "Status": "Snatched"}])
        conn.execute(
            insert(issues),
            [
                {"IssueID": "A1", "ComicID": None, "Status": "Wanted", "AcquisitionIntent": "wanted"},
                {"IssueID": "SA1", "ComicID": None, "Status": "Wanted", "AcquisitionIntent": "wanted"},
                {"IssueID": "real", "ComicID": "c1", "Status": "Wanted", "AcquisitionIntent": "wanted"},
            ],
        )

    first = cleanup_phantom_issue_rows()
    assert first == {"copied": 2, "deleted": 2}
    assert db.select_one(select(issues).where(issues.c.IssueID == "A1")) is None
    assert db.select_one(select(issues).where(issues.c.IssueID == "SA1")) is None
    assert db.select_one(select(issues).where(issues.c.IssueID == "real")) is not None
    backed = db.raw_select_all("SELECT IssueID FROM %s ORDER BY IssueID" % PHANTOM_BACKUP_TABLE)
    assert [row["IssueID"] for row in backed] == ["A1", "SA1"]

    second = cleanup_phantom_issue_rows()
    assert second == {"copied": 0, "deleted": 0}
    # Backup table still holds the first copy after the no-op pass.
    leftover = db.raw_select_all("SELECT IssueID FROM %s ORDER BY IssueID" % PHANTOM_BACKUP_TABLE)
    assert [row["IssueID"] for row in leftover] == ["A1", "SA1"]


def test_reconcile_existing_excluded_rows_does_not_run_phantom_cleanup(activity_db):
    with activity_db.begin() as conn:
        conn.execute(insert(annuals), [{"IssueID": "A9", "ComicID": "c1", "Status": "Snatched"}])
        conn.execute(
            insert(issues),
            [{"IssueID": "A9", "ComicID": None, "Status": "Wanted"}],
        )

    summary = band_reconcile.reconcile_existing_excluded_rows()
    assert "phantom_cleanup" not in summary
    assert db.select_one(select(issues).where(issues.c.IssueID == "A9")) is not None
    annual = db.select_one(select(annuals).where(annuals.c.IssueID == "A9"))
    assert annual["Status"] == "Snatched"


def test_cleanup_phantom_issue_rows_skips_referenced_ids(activity_db):
    from comicarr.app.attention._reconciliation import cleanup_phantom_issue_rows

    with activity_db.begin() as conn:
        conn.execute(insert(annuals), [{"IssueID": "A1", "ComicID": "c1", "Status": "Snatched"}])
        conn.execute(insert(storyarcs), [{"IssueArcID": "SA1", "StoryArc": "Arc", "Status": "Snatched"}])
        conn.execute(
            insert(issues),
            [
                {"IssueID": "A1", "ComicID": None, "Status": "Wanted"},
                {"IssueID": "SA1", "ComicID": None, "Status": "Wanted"},
            ],
        )
        conn.execute(insert(snatched), [{"IssueID": "A1", "Status": "Snatched", "Provider": "nzbgeek"}])

    result = cleanup_phantom_issue_rows()
    assert result == {"copied": 1, "deleted": 1}
    assert db.select_one(select(issues).where(issues.c.IssueID == "A1")) is not None
    assert db.select_one(select(issues).where(issues.c.IssueID == "SA1")) is None
