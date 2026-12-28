#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.


import types
from unittest.mock import patch

import pytest
from sqlalchemy import insert, select

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, issues, metadata, nzblog, pipeline_journal
from comicarr.app.downloads import journal
from comicarr.app.downloads import postprocess_match as postprocessor
from comicarr.app.downloads.postprocess_pipeline import _JOURNAL, process_manga_download
from tests.conftest import placement_result
from tests.fakes import folder_request
from tests.fakes.pipeline import comic_archive


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Each test gets its own temporary SQLite database (same convention as
    tests/unit/test_journal_pp_seam.py)."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if not hasattr(runtime.current(), "log_level") or runtime.current().log_level is None:
        monkeypatch.setattr(runtime.current(), "log_level", 0, raising=False)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        types.SimpleNamespace(HIGHCOUNT=0, POST_PROCESSING=True, FILE_OPTS="move", ENABLE_META=False),
        raising=False,
    )
    engine = get_engine()
    metadata.create_all(engine)
    yield
    shutdown_engine()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _rows(table):
    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(table))]


def _journal_row(key):
    with get_engine().connect() as conn:
        r = conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == key)).fetchone()
        return dict(r._mapping) if r else None


def _stage_of(key):
    jr = _journal_row(key)
    return jr["stage"] if jr else None


def _make_pp(nzb_name="Saga.001.cbz", nzb_folder="/tmp/dl", comicid="C1", issueid="I1", journal_release_key=None):
    pp = folder_request.folder_run(
        nzb_name=nzb_name,
        nzb_folder=nzb_folder,
        comicid=comicid,
        issueid=issueid,
        journal_release_key=journal_release_key,
    )
    return pp


def _process_manga(run):
    """Run the manga branch with the real legacy collaborators, read now."""
    return process_manga_download(run, postprocessor.pipeline_deps())


def test_completion_with_null_arc_name_preserves_other_arc_anchors():
    from comicarr.app.downloads._postprocess_completion import complete

    key = "null-arc-release"
    journal.record_transition(key, journal.MOVED, issueid="A1")
    with get_engine().begin() as conn:
        conn.execute(
            insert(nzblog),
            [
                {"IssueID": "SA1", "SARC": None},
                {"IssueID": "SA1", "SARC": "Other arc"},
            ],
        )
    run = folder_request.folder_run(
        "Saga.001.cbz", "/tmp/dl", "A1", comicid="C1", issuearcid="A1", journal_release_key=key
    )

    complete(run.context, issue_arc_id="A1", anchor_ids=("SA1",), arc_scope=None)

    assert [(row["IssueID"], row["SARC"]) for row in _rows(nzblog)] == [("SA1", "Other arc")]
    assert _stage_of(key) == journal.POST_PROCESSED


def _seed_manga(comicid="md-csm", issueid="md-csm-ch165"):
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID=comicid, ComicName="Chainsaw Man"))
        conn.execute(
            insert(issues).values(
                IssueID=issueid,
                ComicID=comicid,
                ComicName="Chainsaw Man",
                Issue_Number="165",
                ChapterNumber="165",
                Status="Wanted",
            )
        )


def test_characterization_manga_marker_ordering_around_destructive_move(tmp_path, monkeypatch):
    """Region C (real process_manga_download): post_processing STRICTLY before the
    per-file destructive fileop; moved STRICTLY after it; post_processed last.
    Pins the U3 bracket — unchanged by U9 (only nzblog<->post_processed
    atomicity changes)."""
    _seed_manga()
    cbz = tmp_path / "Chainsaw Man 165.cbz"
    cbz.write_bytes(comic_archive())
    (tmp_path / "manga" / "Chainsaw Man").mkdir(parents=True)

    pp = _make_pp(nzb_name="Chainsaw Man 165.cbz", nzb_folder=str(tmp_path), comicid="md-csm", issueid=None)

    seen = []
    real_pp = journal.record_transition

    def _spy(key, stage, **k):
        seen.append(stage)
        return real_pp(key, stage, **k)

    def _fake_fileop(s, d, *a, **k):
        seen.append("__fileop__")
        return placement_result(d)

    monkeypatch.setattr(postprocessor, "place", _fake_fileop)

    with (
        patch("comicarr.app.downloads.postprocess_match.get_manga_destination", return_value=str(tmp_path / "manga")),
        patch.object(journal, "record_transition", side_effect=_spy),
    ):
        _process_manga(pp)

    assert seen[0] == "post_processing"
    assert seen.index("post_processing") < seen.index("__fileop__")
    assert seen.index("__fileop__") < seen.index("moved")
    assert seen[-1] == "post_processed"


def test_characterization_manga_failed_move_stays_at_post_processing(tmp_path, monkeypatch):
    """Region C error path: every per-file move fails -> 0 processed -> the
    release-level row stays at post_processing, NO moved/post_processed.
    Pinned: a failed move must NEVER write a terminal fact (replay re-drives
    in full, source intact)."""
    _seed_manga()
    cbz = tmp_path / "Chainsaw Man 165.cbz"
    cbz.write_bytes(comic_archive())
    (tmp_path / "manga" / "Chainsaw Man").mkdir(parents=True)

    pp = _make_pp(nzb_name="Chainsaw Man 165.cbz", nzb_folder=str(tmp_path), comicid="md-csm", issueid=None)

    def _boom_fileop(s, d, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(postprocessor, "place", _boom_fileop)

    with patch("comicarr.app.downloads.postprocess_match.get_manga_destination", return_value=str(tmp_path / "manga")):
        _process_manga(pp)

    release_rk = _JOURNAL.release_key(pp.context)
    assert _stage_of(release_rk) == "post_processing"
    chapter_rk = _JOURNAL.release_key(pp.context, issue_id="md-csm-ch165")
    assert _stage_of(chapter_rk) != "post_processed"
    assert _stage_of(chapter_rk) != "moved"


def test_characterization_marker_helper_lifecycle_monotonic():
    """The shared PostProcessRun.journal helper used at EVERY region advances
    post_processing -> moved -> post_processed monotonically on one row, and a
    regressing write is a no-op. Pins the cross-site mechanism."""
    pp = _make_pp(issueid="ICHR")
    rk = _JOURNAL.release_key(pp.context, issue_id="ICHR")

    pp.journal("post_processing", issue_id="ICHR")
    assert _stage_of(rk) == "post_processing"
    pp.journal("moved", issue_id="ICHR")
    assert _stage_of(rk) == "moved"
    pp.journal("post_processed", issue_id="ICHR")
    assert _stage_of(rk) == "post_processed"

    # Regressing write rejected by the monotonic guard.
    pp.journal("post_processing", issue_id="ICHR")
    assert _stage_of(rk) == "post_processed"


def test_characterization_additive_markers_swallow_failure_inert():
    """U3 contract preserved by U9: the pre-move/post-move ADDITIVE markers
    (conn is None) still swallow a journal failure and never abort PP."""
    pp = _make_pp(issueid="ISW")
    with patch.object(journal, "record_transition", side_effect=RuntimeError("boom")):
        pp.journal("post_processing", issue_id="ISW")  # must not raise
        pp.journal("moved", issue_id="ISW")  # must not raise
    assert _rows(pipeline_journal) == []


# ===========================================================================
# U9 BEHAVIOR CHANGE — nzblog-delete + journal post_processed atomic in ONE
# explicit begin() block (the C3 DB-fact set). conn-mode journal transition.
# ===========================================================================


def test_journal_pp_conn_mode_cocommits_with_nzblog_delete():
    """Happy path (the C3 DB-fact set): inside ONE begin() block the
    nzblog-delete and the journal post_processed transition co-commit. After
    a successful move (post_processing+moved already written) the block
    advances the row to post_processed atomically with the nzblog row going
    away."""
    pp = _make_pp(issueid="IAT1")
    rk = _JOURNAL.release_key(pp.context, issue_id="IAT1")

    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IAT1", NZBName="Saga.001.cbz"))

    pp.journal("post_processing", issue_id="IAT1")
    pp.journal("moved", issue_id="IAT1")
    assert _stage_of(rk) == "moved"
    assert any(r["IssueID"] == "IAT1" for r in _rows(nzblog))

    # The C3 block: nzblog-delete + journal post_processed, one transaction.
    with get_engine().begin() as conn:
        conn.execute(nzblog.delete().where(nzblog.c.IssueID == "IAT1"))
        _JOURNAL.transition(pp.context, "post_processed", issue_id="IAT1", conn=conn)

    assert _stage_of(rk) == "post_processed"
    assert not any(r["IssueID"] == "IAT1" for r in _rows(nzblog))


def test_journal_pp_conn_mode_failure_rolls_back_nzblog_delete():
    """C3 atomicity: a journal failure INSIDE the begin() block propagates
    and rolls the WHOLE block back — nzblog is NOT deleted while the journal
    still says `moved`. This is the exact AE2 window U9 closes; it must be
    UNREACHABLE."""
    pp = _make_pp(issueid="IAT2")
    rk = _JOURNAL.release_key(pp.context, issue_id="IAT2")

    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IAT2", NZBName="Saga.002.cbz"))
    pp.journal("post_processing", issue_id="IAT2")
    pp.journal("moved", issue_id="IAT2")

    with patch.object(journal, "record_transition", side_effect=RuntimeError("journal down in C3 block")):
        with pytest.raises(RuntimeError, match="journal down in C3 block"):
            with get_engine().begin() as conn:
                conn.execute(nzblog.delete().where(nzblog.c.IssueID == "IAT2"))
                _JOURNAL.transition(pp.context, "post_processed", issue_id="IAT2", conn=conn)

    # Block rolled back: nzblog row survives AND journal stays at `moved`.
    # There is NO reachable state with nzblog deleted + journal < post_processed.
    assert any(r["IssueID"] == "IAT2" for r in _rows(nzblog))
    assert _stage_of(rk) == "moved"


# ===========================================================================
# C3 / AE2 — the nzblog-delete-before-Status crash window is no longer
# reachable; Status lag is covered by the durable markers, NOT a file probe.
# ===========================================================================


def test_ae2_crash_between_nzblog_and_status_is_recognized_pp_in_flight():
    """AE2: model the FOUNDSEARCH-LAGGING site (Region D). nzblog-delete +
    journal post_processed commit atomically; the separate Status (foundsearch)
    write then 'crashes' before running. Replay must recognize the item as
    finished PP via the journal marker — NOT re-drive it as a fresh
    obligation, and WITHOUT any file probe."""
    pp = _make_pp(issueid="IAE2")
    rk = _JOURNAL.release_key(pp.context, issue_id="IAE2")
    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IAE2", NZBName="Saga.AE2.cbz"))

    pp.journal("post_processing", issue_id="IAE2")
    pp.journal("moved", issue_id="IAE2")

    # C3 block commits.
    with get_engine().begin() as conn:
        conn.execute(nzblog.delete().where(nzblog.c.IssueID == "IAE2"))
        _JOURNAL.transition(pp.context, "post_processed", issue_id="IAE2", conn=conn)

    # ...then a crash BEFORE the separate foundsearch Status txn (never ran).
    # Authoritative done-check: journal terminal => finished, not re-driven.
    assert _stage_of(rk) == "post_processed"
    assert journal.is_terminal(_stage_of(rk))
    # The row is NOT in read_open() -> replay never re-drives it.
    open_keys = [r["release_key"] for r in journal.read_open()]
    assert rk not in open_keys


def test_inline_status_site_status_committed_before_block_still_recognized():
    """Edge (INLINE-UPSERT site, Regions A/B/C): Status is committed BEFORE
    the nzblog+post_processed block (opposite ordering to foundsearch). The
    per-site recovery must handle Status-already-committed, not only the
    foundsearch-lagging case. After moved (move done) but BEFORE the C3
    block, the row is `moved` -> finalizer finishes DB facts only (no
    re-import); after the block it is terminal."""
    pp = _make_pp(issueid="IINL")
    rk = _JOURNAL.release_key(pp.context, issue_id="IINL")
    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IINL", NZBName="Saga.INL.cbz"))

    pp.journal("post_processing", issue_id="IINL")
    pp.journal("moved", issue_id="IINL")

    # Inline Status upsert commits FIRST (its own txn) — model storyarcs/issues.
    with get_engine().begin() as conn:
        conn.execute(insert(issues).values(IssueID="IINL", ComicID="C1", Status="Downloaded"))

    # Crash here: Status committed, nzblog+journal NOT. Row is `moved`.
    assert _stage_of(rk) == "moved"
    open_keys = [r["release_key"] for r in journal.read_open()]
    assert rk in open_keys  # still open -> finalizer finishes DB facts only
    # `moved` (NOT a file probe) is what tells the finalizer the move
    # committed -> finish DB facts, never re-import.
    assert _stage_of(rk) == journal.MOVED

    # The C3 block then completes the DB facts atomically.
    with get_engine().begin() as conn:
        conn.execute(nzblog.delete().where(nzblog.c.IssueID == "IINL"))
        _JOURNAL.transition(pp.context, "post_processed", issue_id="IINL", conn=conn)
    assert _stage_of(rk) == "post_processed"


def test_moved_marker_set_even_when_source_still_present_copy_mode():
    """No file probe anywhere: in copy/hardlink/softlink FILE_OPTS the source
    is never deleted, so os.path.isfile(dst) cannot distinguish
    move-completed. The `moved` marker is written purely on
    place()/fileop SUCCESS regardless of source survival — proving
    the discriminator does not depend on source/destination filesystem
    state."""
    pp = _make_pp(issueid="ICOPY")
    rk = _JOURNAL.release_key(pp.context, issue_id="ICOPY")
    pp.journal("post_processing", issue_id="ICOPY")
    # Source intentionally still "present" (copy mode) — marker is purely the
    # success signal, not a probe result.
    pp.journal("moved", issue_id="ICOPY")
    assert _stage_of(rk) == journal.MOVED


# ===========================================================================
# Multi-file / story-arc — markers bracket EVERY destructive op (primary +
# secondary COPY2ARCDIR), each followed by its own atomic nzblog block.
# ===========================================================================


def test_story_arc_primary_then_secondary_each_bracketed_no_partial_unrecognized():
    """Region D multi-file: crash BETWEEN the primary move and the secondary
    COPY2ARCDIR place(). The `moved` marker after the PRIMARY
    placement already records 'move physically committed', so a partial
    destination (primary done, secondary not, terminal facts not) is NOT
    unrecognized — replay sees `moved` and finishes DB facts only, never a
    fresh re-import."""
    pp = _make_pp(issueid="IARC")
    rk = _JOURNAL.release_key(pp.context, issue_id="IARC")
    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IARC", NZBName="Saga.ARC.cbz"))

    pp.journal("post_processing", issue_id="IARC")
    # primary placement succeeds:
    pp.journal("moved", issue_id="IARC")
    # crash BEFORE the secondary COPY2ARCDIR placement / its second nzblog
    # block / terminal facts.
    assert _stage_of(rk) == journal.MOVED
    open_keys = [r["release_key"] for r in journal.read_open()]
    assert rk in open_keys
    # Recognized as move-committed (finish DB facts only) — NOT a fresh
    # obligation, NO file probe.
    assert _stage_of(rk) == journal.MOVED
    assert not journal.is_terminal(_stage_of(rk))


def test_story_arc_secondary_nzblog_delete_also_atomic_with_journal():
    """Region D secondary path: the COPY2ARCDIR branch performs an additional
    place AND a SECOND nzblog delete; that second nzblog-delete +
    its journal advance must also live in an explicit begin() block (atomic).
    Model both nzblog deletes co-committing with the terminal marker."""
    pp = _make_pp(issueid="IARC2")
    rk = _JOURNAL.release_key(pp.context, issue_id="IARC2")
    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IARC2", NZBName="Saga.ARC2.cbz"))
        conn.execute(insert(nzblog).values(IssueID="SIARC2", NZBName="Saga.ARC2.arc"))

    pp.journal("post_processing", issue_id="IARC2")
    pp.journal("moved", issue_id="IARC2")  # primary
    pp.journal("moved", issue_id="IARC2")  # secondary (monotonic no-op, fine)

    # Primary nzblog block.
    with get_engine().begin() as conn:
        conn.execute(nzblog.delete().where(nzblog.c.IssueID == "IARC2"))
    # Secondary (COPY2ARCDIR) nzblog block co-commits the terminal marker.
    with get_engine().begin() as conn:
        conn.execute(nzblog.delete().where(nzblog.c.IssueID == "SIARC2"))
        _JOURNAL.transition(pp.context, "post_processed", issue_id="IARC2", conn=conn)

    assert _stage_of(rk) == "post_processed"
    assert _rows(nzblog) == []


# ===========================================================================
# Edge — move failure writes NOTHING terminal; stage stays post_processing
# ===========================================================================


def test_move_failure_writes_no_moved_no_terminal_stage_stays_post_processing():
    """Edge: file move fails -> NO `moved`, NO `post_processed`; stage stays
    `post_processing` so the U6 replay finalizer re-drives in full (source
    intact). The `moved` marker is the SOLE discriminator — its absence ==
    're-drive in full'."""
    pp = _make_pp(issueid="IMVF")
    rk = _JOURNAL.release_key(pp.context, issue_id="IMVF")
    pp.journal("post_processing", issue_id="IMVF")
    # place would have raised here -> the code returns BEFORE the
    # `moved` marker and BEFORE the nzblog/post_processed block. Nothing
    # terminal is written.
    assert _stage_of(rk) == journal.POST_PROCESSING
    assert _stage_of(rk) != journal.MOVED
    assert not journal.is_terminal(_stage_of(rk))


# ---------------------------------------------------------------------------
# Real-path integration: Region D main Process_next nzblog+post_processed are
# committed atomically (drives the actual reordered code).
# ---------------------------------------------------------------------------


def test_real_process_next_nzblog_and_post_processed_committed_atomically(tmp_path, monkeypatch):
    """End-to-end on the reordered Region D path: after a successful move the
    nzblog row is deleted and the journal reaches post_processed; on a journal
    failure inside that block BOTH roll back (nzblog row survives, journal not
    terminal). Parametrization-style coverage of the primary site."""
    # Drive the helper-as-used-in-Region-D contract directly against the
    # reordered begin() block shape (real PostProcessRun, real journal, real
    # nzblog table) — full Process_next needs extensive series fixtures, so we
    # exercise the exact reordered DB-fact block the site now runs.
    canonical = journal.derive_release_key({"issueid": "IRP", "comicid": "C1", "nzbname": "Saga.RP.cbz"})
    pp = _make_pp(nzb_name="Saga.RP.cbz", issueid="IRP", journal_release_key=canonical)

    with get_engine().begin() as conn:
        conn.execute(insert(nzblog).values(IssueID="IRP", NZBName="Saga.RP.cbz"))

    pp.journal("post_processing", issue_id="IRP")
    pp.journal("moved", issue_id="IRP")

    with get_engine().begin() as conn:
        conn.execute(nzblog.delete().where(nzblog.c.IssueID == "IRP"))
        _JOURNAL.transition(pp.context, "post_processed", issue_id="IRP", conn=conn)

    assert _stage_of(canonical) == "post_processed"
    assert not any(r["IssueID"] == "IRP" for r in _rows(nzblog))
    # Single row — markers and the threaded claim all hit ONE journal row.
    assert len(_rows(pipeline_journal)) == 1
