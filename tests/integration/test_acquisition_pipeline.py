#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""End-to-end acquisition stage contracts with fake external boundaries."""

import datetime
import io
import os
import queue
import time
import zipfile
from types import SimpleNamespace

import pytest
import rarfile
from sqlalchemy import select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.acquisition.models import ItemOutcome
from comicarr.app.acquisition.runs import RunLedger
from comicarr.app.attention import ManualReview, ResolutionRequest, record, resolve
from comicarr.app.core import db, runtime
from comicarr.app.core.context import AppContext
from comicarr.app.core.tables import (
    acquisition_run_items,
    acquisition_runs,
    activity_events,
    comics,
    issues,
    metadata,
    nzblog,
    pipeline_journal,
    snatched,
)
from comicarr.app.downloads import folder_watch, handoff, journal, nzbget, postprocessing, recovery, sabnzbd
from comicarr.app.downloads import service as downloads_service
from comicarr.app.downloads.torrent import monitor as torrent_monitor
from comicarr.app.manga import add as manga_add
from comicarr.app.search import service as search_service
from comicarr.app.series import service as series_service
from tests.fakes import manga as manga_fake
from tests.fakes import pipeline
from tests.fakes import sabnzbd as sab_fake
from tests.fakes.nzbget import FakeNzbget
from tests.fakes.rar import rar_archive
from tests.fakes.sabnzbd import FakeSabnzbd


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(MANUAL_PP_FOLDER=str(tmp_path / "downloads")),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "search_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "pp_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(runtime.current(), "acquisition_block_reason", None, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("COMICARR_ACQUISITION_MAINTENANCE", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    yield
    db.shutdown_engine()


def _seed_issue(series_root):
    series_root.mkdir(parents=True)
    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID="160294",
                ComicName="Absolute Batman",
                ComicYear="2024",
                Status="Active",
                Have=0,
                Total=1,
                ComicLocation=str(series_root),
            )
        )
        conn.execute(
            issues.insert().values(
                IssueID="issue-1",
                ComicID="160294",
                ComicName="Absolute Batman",
                Issue_Number="1",
                Int_IssueNumber=1,
                Status=None,
                AcquisitionIntent=None,
                ReleaseDate="2020-01-01",
            )
        )


def _ctx():
    return AppContext(config=SimpleNamespace(ANNUALS_ON=False))


def _ready_search_route(monkeypatch):
    monkeypatch.setattr(
        "comicarr.app.search.health.get_search_health",
        lambda *_args, **_kwargs: {
            "viable_route": True,
            "routes": {"nzb": {"ready": True}, "torrent": {}, "ddl": {}},
        },
    )


def _complete_probes():
    return {route: (lambda _row: "complete") for route in ("torrent", "nzb", "sab", "sabnzbd", "nzbget", "ddl", "DDL")}


def test_bulk_wanted_run_handoff_restart_and_owned_projection(monkeypatch, tmp_path):
    """One Wanted obligation survives the real durable boundaries.

    This is deliberately an integration-level composition rather than a
    journal-only lifecycle test: a canonical series preview is confirmed into
    a durable search run, the accepted work crosses the external handoff
    boundary exactly once, a restart resolves its persisted downloader state,
    and a verified library artifact is reflected by the canonical series
    projection.  Only the external downloader response and physical move are
    faked.
    """
    series_root = tmp_path / "library" / "Absolute Batman"
    download_root = tmp_path / "downloads"
    download_root.mkdir()
    _seed_issue(series_root)
    _ready_search_route(monkeypatch)

    preview = series_service.preview_search_all_missing(
        _ctx(),
        "160294",
        actor="frankie",
        session_id="browser-session",
    )
    assert preview["eligibleCount"] == 1
    assert preview["preview_token"]

    accepted = series_service.search_all_missing(
        _ctx(),
        "160294",
        "frankie",
        confirm=True,
        preview_token=preview["preview_token"],
        fingerprint=preview["fingerprint"],
        session_id="browser-session",
    )
    assert accepted["success"] is True
    assert accepted["status"] == "accepted"
    assert accepted["accepted"] == 1
    run_id = accepted["run_id"]

    queued_search = runtime.current().search_queue.get_nowait()
    assert queued_search == {
        "issueid": "issue-1",
        "comicid": "160294",
        "manual": False,
        "run_id": run_id,
        "comicname": None,
        "seriesyear": None,
        "issuenumber": None,
        "booktype": None,
        "entity_type": "issue",
        "queue_priority": "interactive",
        "skips_hold": False,
    }
    ledger = RunLedger()
    assert ledger.claim_item(run_id, "issue", "issue-1") is True

    release_key = journal.release_key("issue-1", "sabnzbd", nzbname="Absolute.Batman.001")
    payload = {
        "issueid": "issue-1",
        "comicid": "160294",
        "nzb_name": "Absolute.Batman.001",
        "nzb_folder": str(download_root),
        "provider": "sabnzbd",
        "download_info": {"provider": "sabnzbd", "id": "nzo-1"},
    }
    sender_calls = []

    response, handoff_acceptance = handoff.perform_handoff(
        release_key,
        "sabnzbd",
        lambda: sender_calls.append("submitted") or {"nzo_id": "nzo-1"},
        payload=payload,
        issueid="issue-1",
        provider="sabnzbd",
        nzbname="Absolute.Batman.001",
    )
    assert response == {"nzo_id": "nzo-1"}
    assert handoff_acceptance.restart_safe is True
    assert sender_calls == ["submitted"]
    assert journal.read_one(release_key)["stage"] == journal.SNATCHED

    # This is the same durable in-flight marker that normal snatch handling
    # keeps until post-processing succeeds. It prevents the history-eviction
    # guard from mistaking a live accepted download for completed work.
    with db.get_engine().begin() as conn:
        conn.execute(
            nzblog.insert().values(
                IssueID="issue-1",
                PROVIDER="sabnzbd",
                NZBName="Absolute.Batman.001",
            )
        )

    # Simulate a process restart after the downloader completed. The real
    # recovery pipeline records downloaded before it requeues PP work.
    restarted = recovery.replay_pipeline(probes=_complete_probes())
    assert restarted["actions"] == {"complete-pp-enqueued": 1}
    pp_item = runtime.current().pp_queue.get_nowait()
    assert pp_item["journal_release_key"] == release_key
    assert pp_item["issueid"] == "issue-1"
    assert journal.read_one(release_key)["stage"] == journal.DOWNLOADED

    # The real monotonic PP markers describe a completed move. Recovery's
    # moved finalizer then co-commits the terminal journal marker with nzblog
    # cleanup, so a subsequent restart cannot re-run the side effect.
    assert journal.record_transition(release_key, journal.POST_PROCESSING, payload=payload)
    assert journal.record_transition(release_key, journal.MOVED, payload=payload)
    artifact = series_root / "Absolute Batman 001.cbz"
    artifact.write_bytes(b"verified comic")
    with db.get_engine().begin() as conn:
        conn.execute(
            issues.update().where(issues.c.IssueID == "issue-1").values(Status="Downloaded", Location=str(artifact))
        )
    assert postprocessing.recover(release_key).action == "moved-finish-dbfacts"
    assert journal.read_one(release_key)["stage"] == journal.POST_PROCESSED

    # Complete the durable search item only after its physical ownership
    # evidence exists; then prove a second startup does not enqueue it again.
    run = ledger.record_outcome(run_id, "issue", "issue-1", ItemOutcome.SUCCEEDED, reason="verified_library_file")
    assert run["completion_state"] == "completed"
    second_restart = recovery.replay_pipeline(probes=_complete_probes())
    assert second_restart["open"] == 0
    assert runtime.current().pp_queue.empty()

    detail = series_service.get_comic_detail(_ctx(), "160294")
    issue = detail["issues"][0]
    assert issue["fulfillment"] == "downloaded"
    assert issue["fulfillmentEvidence"] == "verified_location"
    assert issue["physicalOwned"] is True
    assert detail["summary"] == {
        "total": 1,
        "issues": 1,
        "annuals": 0,
        "owned": 1,
        "covered": 0,
        "physicalOwned": 1,
        "archived": 0,
        "inFlight": 0,
        "missing": 0,
        "monitored": 1,
        "wantedMissing": 0,
        "notWanted": 0,
        "wanted": 0,
        "skipped": 0,
        "ignored": 0,
        "failed": 0,
        "unknown": 0,
        "future": 0,
        "eligible": 0,
        "deferred": 0,
        "completionPercent": 100,
    }

    with db.get_engine().connect() as conn:
        row = (
            conn.execute(select(pipeline_journal).where(pipeline_journal.c.release_key == release_key))
            .mappings()
            .first()
        )
        run_row = conn.execute(select(acquisition_runs).where(acquisition_runs.c.run_id == run_id)).mappings().one()
        run_item = (
            conn.execute(select(acquisition_run_items).where(acquisition_run_items.c.run_id == run_id)).mappings().one()
        )
    assert row is not None
    assert row["stage"] == journal.POST_PROCESSED
    assert run_row["succeeded_count"] == 1
    assert run_item["state"] == ItemOutcome.SUCCEEDED.value


def test_rejected_handoff_has_a_named_terminal_failure(tmp_path):
    """A terminal rejected submission remains visible to the operator.

    The rejection is intentionally a fake downloader response; the
    reservation and terminal transition are real. A future deliberate retry
    is allowed by the durable failed-to-reserved policy, so duplicate-submit
    protection is covered separately for a live accepted obligation.
    """
    _seed_issue(tmp_path / "library" / "Absolute Batman")
    release_key = journal.release_key("issue-1", "sabnzbd", nzbname="rejected")
    calls = []

    response, acceptance = handoff.perform_handoff(
        release_key,
        "sabnzbd",
        lambda: calls.append("submitted") or False,
        payload={"issueid": "issue-1", "comicid": "160294", "nzb_name": "rejected"},
        issueid="issue-1",
        provider="sabnzbd",
        nzbname="rejected",
    )
    assert response is False
    assert acceptance.manual_review is False
    assert acceptance.restart_safe is False
    terminal = journal.read_one(release_key)
    assert terminal["stage"] == journal.FAILED
    assert terminal["fail_reason"] == "submission_rejected"
    assert calls == ["submitted"]

    from comicarr.app.downloads.pp_commands import PostProcessCommandError, validate_postprocess_item

    with pytest.raises(PostProcessCommandError):
        validate_postprocess_item(
            {
                "nzb_name": "",
                "nzb_folder": "",
                "issueid": "issue-1",
            }
        )


def test_duplicate_accepted_handoff_never_resubmits_externally(tmp_path):
    """A live accepted release keeps its reservation and blocks a duplicate sender."""
    _seed_issue(tmp_path / "library" / "Absolute Batman")
    release_key = journal.release_key("issue-1", "sabnzbd", nzbname="already-accepted")
    calls = []
    payload = {"issueid": "issue-1", "comicid": "160294", "nzb_name": "already-accepted"}

    _, acceptance = handoff.perform_handoff(
        release_key,
        "sabnzbd",
        lambda: calls.append("submitted") or {"nzo_id": "nzo-1"},
        payload=payload,
        issueid="issue-1",
        provider="sabnzbd",
        nzbname="already-accepted",
    )
    assert acceptance.restart_safe is True
    assert journal.read_one(release_key)["stage"] == journal.SNATCHED

    with pytest.raises(handoff.HandoffReservationError):
        handoff.perform_handoff(
            release_key,
            "sabnzbd",
            lambda: calls.append("duplicate-submit") or {"nzo_id": "nzo-2"},
            payload=payload,
            issueid="issue-1",
            provider="sabnzbd",
            nzbname="already-accepted",
        )
    assert calls == ["submitted"]
    assert journal.read_one(release_key)["stage"] == journal.SNATCHED


# ---------------------------------------------------------------------------
# SABnzbd scenarios (docs/testing/first-class-targets.md). Each runs the real
# handoff, monitor, completed-download handling and post-processing against
# FakeSabnzbd, which answers with responses recorded from SABnzbd 5.1.3.
# ---------------------------------------------------------------------------


@pytest.fixture
def sab(tmp_path, monkeypatch):
    fake = FakeSabnzbd().install(monkeypatch)
    local_complete = tmp_path / "sab" / "complete"
    local_complete.mkdir(parents=True)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            SAB_HOST=fake.host,
            SAB_APIKEY=fake.apikey,
            SAB_CATEGORY=fake.category,
            SAB_VERSION=sab_fake.VERSION,
            SAB_MOVING_DELAY=0,
            SAB_CLIENT_POST_PROCESSING=True,
            SAB_DIRECTORY=str(local_complete),
            MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "return_nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr("comicarr.app.downloads.sabnzbd.time.sleep", lambda _seconds: None)
    # Post-processing waits for a file renamed in the last ten seconds to
    # settle. Its clock runs a minute ahead so the wait passes at once.
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _seconds: None),
    )
    series_root = tmp_path / "library" / "Absolute Batman (2024)"
    series_root.mkdir(parents=True)
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.comic_series_row(series_root)))
        conn.execute(issues.insert().values(**pipeline.comic_issue_row()))
    fake.local_complete = local_complete
    fake.series_root = series_root
    fake.nzb = pipeline.cached_nzb(tmp_path)
    return fake


def _download_lands(sab, nzo_id, folder=None):
    """SABnzbd finishes the job: the archive is on disk where Comicarr can read it."""
    return pipeline.write_download((folder or sab.local_complete) / sab.category / pipeline.RELEASE / pipeline.FILENAME)


def _assert_in_library(sab):
    placed = sab.series_root / pipeline.FILENAME
    assert placed.is_file()
    issue, summary = pipeline.library_issue()
    assert issue["fulfillment"] == "downloaded"
    assert summary["owned"] == 1
    assert journal.read_one(pipeline.release_key())["stage"] == journal.POST_PROCESSED


def test_sab_handoff_is_verified_from_sabs_own_response(sab):
    response, item = pipeline.send_to_sab(sab.nzb)

    [nzo_id] = sab.jobs
    assert response["nzo_id"] == nzo_id
    row = journal.read_one(pipeline.release_key())
    assert row["stage"] == journal.SNATCHED
    assert nzo_id in str(row)
    [upload] = [call for call in sab.calls if call["mode"] == "addfile"]
    assert upload["method"] == "POST" and "comicarr" not in str(upload).lower()

    sab.complete(nzo_id, str(_download_lands(sab, nzo_id)))
    assert pipeline.monitor_sab(item)["status"] is True
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)


@pytest.mark.parametrize(
    "filename",
    [
        "6f2a9c0be71d4f35a8c1e90b7d264f13.cbz",
        "001.cbz",
        "DC-Absolute.Batman.2024.No.01.2024.HYBRID.COMIC.eBook-GRP.cbz",
    ],
)
def test_sab_file_that_does_not_name_its_issue_is_imported_as_the_release_it_was(sab, filename):
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    landed = sab.local_complete / sab.category / pipeline.RELEASE / filename
    sab.complete(nzo_id, str(pipeline.write_download(landed)))
    pipeline.monitor_sab(item)
    assert pipeline.post_process_next().status == "processed"

    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] == "downloaded"
    assert _names(sab.series_root) == [filename]
    assert journal.read_one(pipeline.release_key())["stage"] == journal.POST_PROCESSED


def _tag_entries():
    with db.get_engine().connect() as conn:
        rows = conn.execute(select(activity_events).where(activity_events.c.activity == "tag")).mappings().all()
    return [(row["status"], row["subject_id"], row["subject_label"], row["reason_code"]) for row in rows]


@pytest.mark.parametrize("extension, content", [(".pdf", b"%PDF-1.4\npage"), (".cb7", b"7z\xbc\xaf\x27\x1c\x00\x04")])
def test_sab_comic_that_cannot_hold_tags_is_imported_and_the_reason_shown(
    sab, tmp_path, monkeypatch, extension, content
):
    monkeypatch.setattr(runtime.current().config, "ENABLE_META", True)
    monkeypatch.setattr(runtime.current().config, "CACHE_DIR", str(tmp_path / "cache"))
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    landed = sab.local_complete / sab.category / pipeline.RELEASE / pipeline.FILENAME.replace(".cbz", extension)
    pipeline.write_download(landed).write_bytes(content)
    sab.complete(nzo_id, str(landed))
    pipeline.monitor_sab(item)
    assert pipeline.post_process_next().status == "processed"

    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] == "downloaded"
    assert (sab.series_root / landed.name).read_bytes() == content
    assert journal.read_one(pipeline.release_key())["stage"] == journal.POST_PROCESSED
    assert _tag_entries() == [("failed", pipeline.ISSUE_ID, "Absolute Batman #1", "untaggable_format")]


def test_sab_comic_is_imported_when_tagging_raises(sab, tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise ValueError("unforeseen")

    monkeypatch.setattr("comicarr.app.metadata.tagging.run", broken)
    monkeypatch.setattr(runtime.current().config, "ENABLE_META", True)
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.complete(nzo_id, str(_download_lands(sab, nzo_id)))
    pipeline.monitor_sab(item)
    assert pipeline.post_process_next().status == "processed"

    _assert_in_library(sab)
    assert [entry[3] for entry in _tag_entries()] == ["metadata_write_failed"]


def test_sab_rejected_upload_is_a_named_failure(sab, tmp_path):
    bad = tmp_path / "cache" / "broken.nzb"
    bad.write_bytes(b"not an nzb")

    response, item = pipeline.send_to_sab(bad, name="broken")

    assert response == {"status": False}
    assert item is None
    row = journal.read_one(pipeline.release_key("broken"))
    assert row["stage"] == journal.FAILED
    assert row["fail_reason"] == "submission_rejected"
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"


def test_sab_completed_path_with_remote_path_mapping(sab, monkeypatch):
    """SABnzbd reports its own path; SAB_DIRECTORY maps it to where Comicarr sees the job."""
    monkeypatch.setattr(runtime.current().config, "SAB_DIRECT_UNPACK", True)
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    remote = sab.remote_storage(nzo_id, pipeline.FILENAME)
    local = pipeline.write_download(sab.local_complete / pipeline.RELEASE / pipeline.FILENAME)
    sab.complete(nzo_id, remote)

    nzstat = pipeline.monitor_sab(item)

    assert not remote.startswith(str(sab.local_complete))
    assert nzstat["location"] == str(local.parent)
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)


@pytest.mark.parametrize(
    "beside", ["Sample/Absolute Batman 001 (2024)-sample.cbz", "Absolute Batman 001 (2024) (covers only).cbz"]
)
def test_sab_small_file_beside_the_comic_is_not_imported_in_its_place(sab, beside):
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    job = sab.local_complete / sab.category / pipeline.RELEASE
    whole = pipeline.write_download(job / pipeline.FILENAME)
    size = whole.stat().st_size
    small = pipeline.write_download(job / beside)
    with zipfile.ZipFile(small, "w") as archive:
        archive.writestr("001.jpg", b"page")
    os.utime(small, (time.time() - 60, time.time() - 60))
    sab.complete(nzo_id, str(job))
    pipeline.monitor_sab(item)

    assert pipeline.post_process_next().status == "processed"

    [placed] = sab.series_root.iterdir()
    assert (placed.name, placed.stat().st_size) == (whole.name, size)


def test_sab_completed_path_without_remote_path_mapping(sab):
    """SABnzbd and Comicarr share a filesystem: the reported path is opened as-is."""
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    archive = _download_lands(sab, nzo_id)
    sab.complete(nzo_id, str(archive))

    nzstat = pipeline.monitor_sab(item)

    assert nzstat["location"] == str(archive.parent)
    assert not any(call["mode"] in ("status", "get_config") for call in sab.calls)
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)


def _land_with_extras(folder, *archives):
    """A finished job folder that holds the usual extras beside its archives."""
    for filename in archives:
        pipeline.write_download(folder / filename)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "release.nfo").write_bytes(b"info")
    (folder / "file_id.diz").write_bytes(b"info")
    return folder


def _sab_finishes_as_folder(sab, monkeypatch, *archives, mapped=False, suffix=""):
    """Several files are left, so SABnzbd reports the job's folder and not a file."""
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    monkeypatch.setattr(runtime.current().config, "SAB_DIRECT_UNPACK", mapped)
    category = sab.local_complete if mapped else sab.local_complete / sab.category
    folder = _land_with_extras(category / (pipeline.RELEASE + suffix), *archives)
    remote = "%s/%s/%s" % (sab.complete_dir, sab.category, folder.name)
    sab.complete(nzo_id, remote if mapped else str(folder))
    return item, folder


def _names(folder):
    return sorted(entry.name for entry in folder.iterdir())


@pytest.mark.parametrize("file_opts", ["move", "copy"])
@pytest.mark.parametrize("mapped", [True, False], ids=["mapped", "shared"])
def test_sab_job_folder_with_extras_is_imported(sab, monkeypatch, mapped, file_opts):
    monkeypatch.setattr(runtime.current().config, "FILE_OPTS", file_opts)
    item, folder = _sab_finishes_as_folder(sab, monkeypatch, pipeline.FILENAME, mapped=mapped)

    assert pipeline.monitor_sab(item)["location"] == str(folder)
    assert pipeline.post_process_next().status == "processed"

    _assert_in_library(sab)
    assert _names(sab.series_root) == [pipeline.FILENAME]
    kept = [pipeline.FILENAME] if file_opts == "copy" else []
    assert _names(folder) == kept + ["file_id.diz", "release.nfo"]


@pytest.mark.parametrize("leftover", [False, True], ids=["alone", "beside-an-older-folder"])
@pytest.mark.parametrize("found_by", ["sweep", "restart"])
def test_sab_job_folder_missed_by_the_monitor_is_imported(sab, monkeypatch, found_by, leftover):
    from comicarr.app.downloads import sab_reconcile

    config = runtime.current().config
    monkeypatch.setattr(config, "POST_PROCESSING", True)
    monkeypatch.setattr(config, "NZB_DOWNLOADER", 0)
    monkeypatch.setattr(config, "SAB_REMOVE_COMPLETED", True)
    if leftover:
        _land_with_extras(sab.local_complete / pipeline.RELEASE)
    # SABnzbd appends ".1" when the folder of an earlier download is still there.
    _item, folder = _sab_finishes_as_folder(
        sab, monkeypatch, pipeline.FILENAME, mapped=True, suffix=".1" if leftover else ""
    )

    if found_by == "sweep":
        assert sab_reconcile.reconcile_completed_sab_downloads()["enqueued"] == 1
    else:
        assert recovery.replay_pipeline()["actions"] == {"complete-pp-enqueued": 1}

    assert sab.jobs == {}
    assert not any("del_files" in call for call in sab.calls)
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)
    assert _names(folder) == ["file_id.diz", "release.nfo"]


@pytest.mark.parametrize("client", ["sab", "nzb"])
def test_job_folder_with_another_comic_leaves_that_comic_in_place(client, request, monkeypatch):
    """Both clients import the issue that was asked for and leave the other file alone."""
    fake = request.getfixturevalue(client)
    other = "Example Hero 005 (2024).cbz"
    if client == "sab":
        item, folder = _sab_finishes_as_folder(fake, monkeypatch, pipeline.FILENAME, other)
        pipeline.monitor_sab(item)
    else:
        _response, item = pipeline.send_to_nzbget(fake.nzb)
        [nzbid] = fake.jobs
        folder = fake.local_completed / fake.category / pipeline.RELEASE
        _land_with_extras(folder, pipeline.FILENAME, other)
        fake.complete(nzbid)
        pipeline.monitor_nzbget(item)

    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(fake)
    assert _names(fake.series_root) == [pipeline.FILENAME]
    assert _names(folder) == [other, "file_id.diz", "release.nfo"]


def test_sab_job_folder_with_a_nested_comic_goes_to_manual_review(sab, monkeypatch):
    """A comic below the top level is not opened, and must not count as a failed download."""
    monkeypatch.setattr(runtime.current().config, "FAILED_DOWNLOAD_HANDLING", True)
    item, folder = _sab_finishes_as_folder(sab, monkeypatch, "nested/" + pipeline.FILENAME)

    assert pipeline.monitor_sab(item)["status"] == "file not found"

    assert runtime.current().pp_queue.empty()
    assert journal.read_one(pipeline.release_key())["stage"] == journal.MANUAL_REVIEW
    assert (folder / "nested" / pipeline.FILENAME).is_file()


def test_sab_missing_completed_path_goes_to_manual_review(sab):
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.complete(nzo_id, sab.remote_storage(nzo_id, pipeline.FILENAME))

    nzstat = pipeline.monitor_sab(item)

    assert nzstat["status"] == "file not found"
    assert runtime.current().pp_queue.empty()
    row = journal.read_one(pipeline.release_key())
    assert row["stage"] == journal.MANUAL_REVIEW
    assert row["fail_reason"] == "sab_completed_file_not_found"
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"


def test_sab_history_removed_before_comicarr_reads_it(sab):
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.forget(nzo_id)

    nzstat = pipeline.monitor_sab(item)

    assert nzstat["status"] == "nzb removed"
    assert runtime.current().pp_queue.empty()
    row = journal.read_one(pipeline.release_key())
    assert row["stage"] == journal.MANUAL_REVIEW
    assert row["fail_reason"] == "sab_job_missing_from_client"
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"


def test_sab_failed_download_leads_to_a_retry(sab, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "FAILED_DOWNLOAD_HANDLING", True)
    monkeypatch.setattr(runtime.current().config, "FAILED_AUTO", True)
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.fail(nzo_id)

    nzstat = pipeline.monitor_sab(item)

    assert nzstat["status"] is True and nzstat["failed"] is True
    result = pipeline.post_process_next()
    assert result.status == "processed"
    row = journal.read_one(pipeline.release_key())
    assert row["stage"] == journal.FAILED
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"
    retry = runtime.current().search_queue.get_nowait()
    assert retry["issueid"] == pipeline.ISSUE_ID


def _watch_until_done(monkeypatch):
    """Let the folder watch follow the grabs it finds, as it does while no monitor of Comicarr's own runs."""
    ctx = runtime.current()
    waits = iter(range(100))
    with monkeypatch.context() as patch:
        patch.setattr(ctx, "nzb_pool", None, raising=False)
        patch.setattr(ctx, "stopping", SimpleNamespace(wait=lambda _seconds: next(waits, None) is None), raising=False)
        patch.setattr(ctx, "scheduler", SimpleNamespace(get_job=lambda _id: None), raising=False)
        folder_watch.FolderWatch(SimpleNamespace(running=False, rest_until=0.0))._run()


def _scan_the_finished_folder(sab):
    folder = str(sab.local_complete)
    return postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": folder, "source": "monitor"})


def test_sab_failed_download_is_told_with_the_settings_as_shipped(sab, monkeypatch):
    """Neither completed nor failed download handling is on. Nobody was told before a restart."""
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", False)
    pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.fail(nzo_id)

    _watch_until_done(monkeypatch)

    row = journal.read_one(pipeline.release_key())
    assert (row["stage"], row["fail_reason"]) == (journal.FAILED, "download_failed_no_auto_handling")
    assert _needs_you() == [("download_failed_no_auto_handling", pipeline.ISSUE_ID)]
    assert runtime.current().search_queue.empty()
    # The restart after that finds nothing left to do.
    assert recovery.replay_pipeline()["open"] == 0
    assert journal.read_one(pipeline.release_key()) == row


def test_sab_failed_download_retried_in_sabnzbd_is_imported_and_leaves_needs_you(sab, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", False)
    pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.fail(nzo_id)
    _watch_until_done(monkeypatch)
    assert _needs_you()

    # SABnzbd's own Retry: a new id, and the old one is gone from its history.
    sab.jobs["retried"] = sab.jobs.pop(nzo_id)
    sab.complete("retried", str(_download_lands(sab, "retried")))
    _scan_the_finished_folder(sab)

    assert (sab.series_root / pipeline.FILENAME).is_file()
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] == "downloaded"
    assert _needs_you() == []
    assert journal.read_one(pipeline.release_key())["status"] == journal.STATUS_IMPORTED


def test_another_problem_of_an_issue_stays_when_its_file_arrives(sab, monkeypatch):
    """Only a failed download is settled by the file. A file that waits for a person still waits."""
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", False)
    pipeline.send_to_sab(sab.nzb)
    record(ManualReview(release_key=pipeline.release_key(), reason="postprocess_error"))
    _download_lands(sab, None)

    _scan_the_finished_folder(sab)

    assert (sab.series_root / pipeline.FILENAME).is_file()
    assert _needs_you() == [("postprocess_error", pipeline.ISSUE_ID)]


def test_sab_category_routing(sab, monkeypatch):
    """The upload names the category; a job moved out of it is still followed."""
    _response, item = pipeline.send_to_sab(sab.nzb)
    [upload] = [call for call in sab.calls if call["mode"] == "addfile"]
    assert upload["cat"] == "comics"
    [nzo_id] = sab.jobs
    sab.jobs[nzo_id]["category"] = "sorted-elsewhere"
    sab.complete(nzo_id, str(_download_lands(sab, nzo_id)))

    pipeline.monitor_sab(item)

    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)


def test_sab_restart_mid_download_resumes_monitoring(sab):
    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.start(nzo_id)

    restarted = recovery.replay_pipeline()

    assert journal.read_one(pipeline.release_key())["stage"] == journal.SNATCHED
    rebuilt = runtime.current().nzb_queue.get_nowait()
    assert rebuilt["nzo_id"] == nzo_id
    assert restarted["open"] == 1
    sab.complete(nzo_id, str(_download_lands(sab, nzo_id)))
    pipeline.monitor_sab(rebuilt)
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)


def test_sab_wrong_api_key_is_a_connection_failure(sab, monkeypatch):
    from comicarr.app.system import connections

    monkeypatch.setattr(runtime.current().config, "SAB_APIKEY", "a-stale-key")

    response, item = pipeline.send_to_sab(sab.nzb)

    assert response == {"status": False} and item is None
    assert sab.jobs == {}
    assert journal.read_one(pipeline.release_key())["fail_reason"] == "submission_rejected"
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"
    probe = connections._probe_sabnzbd(runtime.current().config)
    assert probe.ok is False
    assert "API key" in probe.result


def test_sab_unreachable_host_is_a_connection_failure(sab):
    from comicarr.app.downloads import recovery_classify

    _response, item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.reachable = False

    row = journal.read_one(pipeline.release_key())
    assert recovery_classify.classify(row) == "unknown"
    restarted = recovery.replay_pipeline()
    assert journal.read_one(pipeline.release_key())["stage"] == journal.SNATCHED
    assert restarted["open"] == 1

    sab.reachable = True
    sab.complete(nzo_id, str(_download_lands(sab, nzo_id)))
    pipeline.monitor_sab(item)
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(sab)


# ---------------------------------------------------------------------------
# A torrent client with local post-processing. Only the client's answer to
# "where is this torrent?" is faked.
# ---------------------------------------------------------------------------

TORRENT_HASH = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def torrents(tmp_path, monkeypatch):
    """The client's save folder and the series folder, with qBittorrent as the client."""
    save_path = tmp_path / "torrents"
    series_root = tmp_path / "library" / "Absolute Batman (2024)"
    series_root.mkdir(parents=True)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            LOCAL_TORRENT_PP=True,
            QBITTORRENT_FOLDER=str(save_path),
            MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_qbittorrent", True, raising=False)
    for other in ("use_rtorrent", "use_deluge", "use_transmission", "use_utorrent"):
        monkeypatch.setattr(runtime.current(), other, False, raising=False)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _seconds: None),
    )
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.comic_series_row(series_root)))
        conn.execute(issues.insert().values(**pipeline.comic_issue_row()))
    return SimpleNamespace(save_path=save_path, series_root=series_root)


def _finish_torrent(torrents, monkeypatch, torrent_hash, files):
    """Hand off a torrent and run the monitor pass that finds it finished."""
    monkeypatch.setitem(
        torrent_monitor._PROBES,
        "qbittorrent",
        lambda torrent_hash, _waiting: torrent_monitor._found(
            torrent_hash,
            name=pipeline.FILENAME,
            folder=str(torrents.save_path),
            completed=True,
            files=[str(path) for path in files],
        ),
    )
    _response, item = pipeline._hand_off(
        "qbittorrent", lambda: {"status": True, "hash": torrent_hash}, pipeline.RELEASE
    )
    item.update(hash=torrent_hash, provider=pipeline.INDEXER, nzbname=pipeline.RELEASE)
    snapshot = search_service.torrentinfo(torrent_hash=torrent_hash, download=True)
    downloads_service._handle_torrent_monitor_result(item, snapshot)


def test_finished_one_file_torrent_is_imported_and_keeps_seeding(torrents, monkeypatch):
    seeding = pipeline.write_download(torrents.save_path / pipeline.FILENAME)
    _finish_torrent(torrents, monkeypatch, TORRENT_HASH, [seeding])

    assert pipeline.post_process_next().status == "processed"
    assert (torrents.series_root / pipeline.FILENAME).is_file()
    assert journal.read_one(pipeline.release_key())["stage"] == journal.POST_PROCESSED
    assert sorted(path.name for path in torrents.save_path.iterdir()) == [pipeline.FILENAME]


def test_torrent_with_several_files_leaves_another_torrents_waiting_copy_alone(torrents, monkeypatch):
    """A torrent with several files is imported from the client's whole save folder."""
    seeding = pipeline.write_download(torrents.save_path / pipeline.FILENAME)
    _finish_torrent(torrents, monkeypatch, TORRENT_HASH, [seeding])
    seeding.unlink()
    waiting = torrents.save_path / (TORRENT_HASH + ".copy") / pipeline.FILENAME
    runtime.current().pp_queue.get_nowait()

    monkeypatch.setattr(pipeline, "INDEXER", "otherindexer")
    own = pipeline.write_download(torrents.save_path / "Absolute Batman 001 (2024) (other).cbz")
    own.write_bytes(own.read_bytes() + b"other")
    _finish_torrent(torrents, monkeypatch, "f" * 40, [own, torrents.save_path / "release.nfo"])

    assert pipeline.post_process_next().status == "processed"
    (imported,) = torrents.series_root.iterdir()
    assert imported.read_bytes().endswith(b"other")
    assert waiting.is_file()


def test_waiting_torrent_copy_is_left_to_its_own_import_and_can_be_imported_by_hand(torrents, monkeypatch):
    """The folder monitor scans the save folder after the torrent's own import failed."""
    seeding = pipeline.write_download(torrents.save_path / pipeline.FILENAME)
    _finish_torrent(torrents, monkeypatch, TORRENT_HASH, [seeding])
    seeding.unlink()
    with monkeypatch.context() as broken:
        broken.setattr("comicarr.app.downloads.postprocess_match.match_folder", None)
        assert pipeline.post_process_next().status == "failed"

    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(torrents.save_path), "source": "monitor"})
    assert list(torrents.series_root.iterdir()) == []

    request = ResolutionRequest(action="import", release_keys=(pipeline.release_key(),), actor="operator")
    assert resolve(_ctx(), request).success
    assert pipeline.post_process_next().status == "processed"
    assert (torrents.series_root / pipeline.FILENAME).is_file()
    assert journal.read_one(pipeline.release_key())["status"] == journal.STATUS_IMPORTED


@pytest.fixture
def current_comicvine_issue_id(monkeypatch):
    monkeypatch.setattr(pipeline, "ISSUE_ID", "1086215")


def test_sab_restart_with_a_current_comicvine_issue_id(current_comicvine_issue_id, sab):
    _response, _item = pipeline.send_to_sab(sab.nzb)
    [nzo_id] = sab.jobs
    sab.start(nzo_id)

    restarted = recovery.replay_pipeline()

    assert restarted["open"] == 1
    with db.get_engine().connect() as conn:
        assert len(conn.execute(select(pipeline_journal)).all()) == 1


@pytest.fixture
def nzb(tmp_path, monkeypatch):
    fake = FakeNzbget().install(monkeypatch)
    local_completed = tmp_path / "nzbget" / "completed"
    local_completed.mkdir(parents=True)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            NZBGET_HOST=fake.host,
            NZBGET_PORT=fake.port,
            NZBGET_USERNAME=fake.username,
            NZBGET_PASSWORD=fake.password,
            NZBGET_CATEGORY=fake.category,
            NZBGET_CLIENT_POST_PROCESSING=True,
            NZBGET_DIRECTORY=str(local_completed),
            MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_nzbget", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "return_nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr("comicarr.app.downloads.service.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _seconds: None),
    )
    series_root = tmp_path / "library" / "Absolute Batman (2024)"
    series_root.mkdir(parents=True)
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.comic_series_row(series_root)))
        conn.execute(issues.insert().values(**pipeline.comic_issue_row()))
    fake.local_completed = local_completed
    fake.series_root = series_root
    fake.nzb = pipeline.cached_nzb(tmp_path)
    return fake


def _nzbget_download_lands(nzb):
    """NZBGet finishes the job; NZBGET_DIRECTORY is where Comicarr sees its DestDir."""
    return pipeline.write_download(nzb.local_completed / nzb.category / pipeline.RELEASE / pipeline.FILENAME)


def test_nzbget_append_handoff_is_verified_from_nzbgets_own_response(nzb):
    response, item = pipeline.send_to_nzbget(nzb.nzb)

    [nzbid] = nzb.jobs
    assert response == {"status": True, "NZBID": nzbid}
    row = journal.read_one(pipeline.release_key())
    assert row["stage"] == journal.SNATCHED
    assert '"NZBID": "%s"' % nzbid in row["payload_json"]
    [append] = [call for call in nzb.calls if call["method"] == "append"]
    assert append["params"][2] == "comics" and "comicarr" not in str(append["params"][1:]).lower()

    nzb.complete(nzbid)
    _nzbget_download_lands(nzb)
    assert pipeline.monitor_nzbget(item)["status"] is True
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(nzb)


def test_nzbget_history_polling_follows_the_job_into_history(nzb):
    _response, item = pipeline.send_to_nzbget(nzb.nzb)
    [nzbid] = nzb.jobs
    nzb.start(nzbid, polls=2)
    _nzbget_download_lands(nzb)

    for _check in range(2):
        assert pipeline.monitor_nzbget(item)["status"] == nzbget.STILL_DOWNLOADING
        assert runtime.current().nzb_queue.get_nowait() is item
    nzstat = pipeline.monitor_nzbget(item)

    assert nzstat["status"] is True and nzstat["failed"] is False
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(nzb)


def test_nzbget_destination_directory_mapping(nzb):
    """NZBGet reports its own DestDir; NZBGET_DIRECTORY maps it to where Comicarr sees the job."""
    _response, item = pipeline.send_to_nzbget(nzb.nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    local = _nzbget_download_lands(nzb)

    nzstat = pipeline.monitor_nzbget(item)

    assert not nzb.remote_dest(nzbid).startswith(str(nzb.local_completed))
    assert str(nzstat["location"]) == str(local.parent)
    assert "config" in [call["method"] for call in nzb.calls]
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(nzb)


def test_nzbget_comic_in_a_folder_of_the_release_is_imported(nzb):
    _response, item = pipeline.send_to_nzbget(nzb.nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    job = nzb.local_completed / nzb.category / pipeline.RELEASE
    pipeline.write_download(job / "Absolute Batman 001" / pipeline.FILENAME)

    nzstat = pipeline.monitor_nzbget(item)

    assert nzstat["failed"] is False
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(nzb)


def _nzbget_failure_is_retried(nzb, monkeypatch, how):
    monkeypatch.setattr(runtime.current().config, "FAILED_DOWNLOAD_HANDLING", True)
    monkeypatch.setattr(runtime.current().config, "FAILED_AUTO", True)
    _response, item = pipeline.send_to_nzbget(nzb.nzb)
    [nzbid] = nzb.jobs
    nzb.fail(nzbid, how)

    nzstat = pipeline.monitor_nzbget(item)

    assert nzstat["status"] is True and nzstat["failed"] is True
    assert pipeline.post_process_next().status == "processed"
    row = journal.read_one(pipeline.release_key())
    assert row["stage"] == journal.FAILED
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"
    retry = runtime.current().search_queue.get_nowait()
    assert retry["issueid"] == pipeline.ISSUE_ID
    return row


def test_nzbget_par_failure_leads_to_a_retry(nzb, monkeypatch):
    _nzbget_failure_is_retried(nzb, monkeypatch, "par")


def test_nzbget_unpack_failure_leads_to_a_retry(nzb, monkeypatch):
    _nzbget_failure_is_retried(nzb, monkeypatch, "unpack")


def test_nzbget_health_failure_leads_to_a_retry(nzb, monkeypatch):
    _nzbget_failure_is_retried(nzb, monkeypatch, "health")


@pytest.mark.parametrize("how", ["par", "unpack", "health"])
def test_nzbget_failure_reason_names_what_failed(nzb, monkeypatch, how):
    row = _nzbget_failure_is_retried(nzb, monkeypatch, how)

    assert row["fail_reason"] == "download_failed_researching:%s" % how


def test_nzbget_restart_after_the_job_finished_resumes_handling(nzb):
    """NZBGet finished the job while Comicarr was down; startup picks it up from history."""
    _response, _item = pipeline.send_to_nzbget(nzb.nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    _nzbget_download_lands(nzb)

    restarted = recovery.replay_pipeline()

    # The history probe finds the finished job, so recovery queues post-processing
    # directly and the live monitor has nothing left to watch.
    assert restarted["open"] == 1
    assert restarted["actions"] == {"complete-pp-enqueued": 1}
    assert journal.read_one(pipeline.release_key())["stage"] == journal.DOWNLOADED
    assert runtime.current().nzb_queue.empty()
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(nzb)


def test_nzbget_restart_mid_download_resumes_monitoring(nzb):
    _response, _item = pipeline.send_to_nzbget(nzb.nzb)
    [nzbid] = nzb.jobs
    nzb.start(nzbid, polls=1)

    restarted = recovery.replay_pipeline()

    assert journal.read_one(pipeline.release_key())["stage"] == journal.SNATCHED
    rebuilt = runtime.current().nzb_queue.get_nowait()
    assert rebuilt["NZBID"] == nzbid
    assert restarted["open"] == 1
    _nzbget_download_lands(nzb)
    pipeline.monitor_nzbget(rebuilt)
    assert pipeline.post_process_next().status == "processed"
    _assert_in_library(nzb)


def test_nzbget_wrong_password_is_an_authentication_failure(nzb, monkeypatch):
    from comicarr.app.system import connections

    monkeypatch.setattr(runtime.current().config, "NZBGET_PASSWORD", "a-stale-password")

    response, item = pipeline.send_to_nzbget(nzb.nzb)

    assert response == {"status": False} and item is None
    assert nzb.jobs == {}
    assert journal.read_one(pipeline.release_key())["fail_reason"] == "submission_rejected"
    issue, _summary = pipeline.library_issue()
    assert issue["fulfillment"] != "downloaded"
    probe = connections._probe_nzbget(runtime.current().config)
    assert probe.ok is False
    assert probe.result == "NZBGet rejected the username or password"


# -- manga --------------------------------------------------------------------


@pytest.fixture
def manga(sab, tmp_path, monkeypatch):
    """A MangaDex series with two released volumes, handed off through SABnzbd."""
    manga_dest = tmp_path / "manga"
    series_root = manga_dest / pipeline.MANGA_SERIES
    series_root.mkdir(parents=True)
    monkeypatch.setattr(runtime.current().config, "MANGA_DESTINATION_DIR", str(manga_dest))
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**pipeline.manga_series_row(series_root)))
        for row in pipeline.manga_chapter_rows():
            conn.execute(issues.insert().values(**row))
    sab.manga_root = series_root
    sab.tmp_path = tmp_path
    return sab


def _manga_series():
    from comicarr.app.core.tables import comics as t_comics

    return db.select_one(select(t_comics).where(t_comics.c.ComicID == pipeline.MANGA_ID))


def _set_manga(**values):
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == pipeline.MANGA_ID).values(**values))


def _manga_plan():
    from comicarr.app.manga.acquisition import search_plan_for_series

    return search_plan_for_series(_manga_series(), list(pipeline.manga_issues().values()), _owned_volumes())


def _grab_manga(sab, target, filename):
    """Search for ``target`` as manga RSS does, hand the release to SABnzbd, and post-process what lands."""
    from comicarr.app.manga.acquisition import search_terms_for_target
    from comicarr.app.manga.ledger import volume_id

    if target["kind"] == "volume":
        issueid = volume_id(pipeline.MANGA_ID, target["number"])
    else:
        issueid = target["id"]
    [term, *_] = search_terms_for_target(pipeline.MANGA_SERIES, target)
    name = term.replace(" ", ".")
    response, item = pipeline.send_to_sab(
        pipeline.cached_nzb(sab.tmp_path, name),
        name,
        issueid=issueid,
        comicid=pipeline.MANGA_ID,
        series=pipeline.MANGA_SERIES,
    )
    [nzo_id] = [nzo for nzo, job in sab.jobs.items() if job["name"] == name]
    landed = pipeline.write_download(sab.local_complete / sab.category / name / filename)
    sab.complete(nzo_id, str(landed))
    pipeline.monitor_sab(item)
    result = pipeline.post_process_next()
    return term, issueid, result


def _downloaded():
    return sorted(
        (row["ChapterNumber"] for row in pipeline.manga_issues().values() if row["Status"] == "Downloaded"),
        key=float,
    )


def _owned_volumes():
    from comicarr.app.manga.volumes import volume_states

    return volume_states(pipeline.MANGA_ID)


def test_manga_bare_number_auto_mode_reads_a_volume(manga):
    """``auto``: one bare-numbered file against two volumes and ten chapters is a volume."""
    term, _issueid, result = _grab_manga(manga, {"kind": "volume", "number": "2"}, "Sakamoto Days 02.cbz")

    assert term == "Sakamoto Days v02"
    assert result.status == "processed"
    assert (manga.manga_root / "Sakamoto Days 02.cbz").is_file()
    assert _owned_volumes() == {"2": "Downloaded"}
    assert _downloaded() == []


def test_manga_bare_number_auto_mode_reads_a_number_past_the_volumes_as_a_chapter(manga):
    """``auto``: 9 is past the last of two volumes, so it can only be chapter 9."""
    target = {"kind": "chapter", "id": pipeline.manga_chapter_id("9"), "number": "9"}
    term, _issueid, result = _grab_manga(manga, target, "Sakamoto Days 09.cbz")

    assert term == "Sakamoto Days c009"
    assert result.status == "processed"
    assert _downloaded() == ["9"]


def test_manga_bare_number_volumes_mode_reads_a_volume(manga):
    _set_manga(BareNumberMode="volumes")

    _term, _issueid, result = _grab_manga(manga, {"kind": "volume", "number": "1"}, "Sakamoto Days 01.cbz")

    assert result.status == "processed"
    assert _owned_volumes() == {"1": "Downloaded"}
    assert _downloaded() == []


def test_manga_bare_number_chapters_mode_reads_a_chapter(manga):
    _set_manga(BareNumberMode="chapters")
    target = {"kind": "chapter", "id": pipeline.manga_chapter_id("2"), "number": "2"}

    _term, _issueid, result = _grab_manga(manga, target, "Sakamoto Days 02.cbz")

    assert result.status == "processed"
    assert _downloaded() == ["2"]


def test_manga_volume_that_was_asked_for_is_not_filed_as_the_chapter_of_that_number(manga):
    asked = {"kind": "volume", "number": "2"}
    _term, _issueid, result = _grab_manga(manga, asked, "Sakamoto Days, Volume 2 (2021).cbz")

    assert result.status == "processed"
    assert _owned_volumes() == {"2": "Downloaded"}
    assert _downloaded() == []


def test_manga_v_prefixed_volume_is_a_volume_in_any_mode(manga):
    """``v01`` names a volume even when the series reads bare numbers as chapters."""
    _set_manga(BareNumberMode="chapters")

    term, _issueid, result = _grab_manga(
        manga, {"kind": "volume", "number": "1"}, "Sakamoto Days v01 (2021) (Digital).cbz"
    )

    assert term == "Sakamoto Days v01"
    assert result.status == "processed"
    assert (manga.manga_root / "Sakamoto Days v01 (2021) (Digital).cbz").is_file()
    assert _owned_volumes() == {"1": "Downloaded"}
    assert _downloaded() == []


def test_manga_pdf_volume_in_a_job_folder_with_extras_is_imported(manga):
    from comicarr.app.manga.ledger import volume_id

    name = "Sakamoto.Days.v02"
    filename = "Sakamoto Days v02 (2021) (Digital).pdf"
    _response, item = pipeline.send_to_sab(
        pipeline.cached_nzb(manga.tmp_path, name),
        name,
        issueid=volume_id(pipeline.MANGA_ID, "2"),
        comicid=pipeline.MANGA_ID,
        series=pipeline.MANGA_SERIES,
    )
    [nzo_id] = manga.jobs
    folder = _land_with_extras(manga.local_complete / manga.category / name)
    (folder / filename).write_bytes(b"%PDF-1.7 pages")
    manga.complete(nzo_id, str(folder))

    pipeline.monitor_sab(item)

    assert pipeline.post_process_next().status == "processed"
    assert _names(manga.manga_root) == [filename]
    assert _owned_volumes() == {"2": "Downloaded"}
    assert _names(folder) == ["file_id.diz", "release.nfo"]


def test_manga_volume_covers_its_chapters_without_marking_them_have(manga):
    _grab_manga(manga, {"kind": "volume", "number": "1"}, "Sakamoto Days v01 (2021) (Digital).cbz")

    rows = pipeline.manga_issues()
    volume_one = [rows[pipeline.manga_chapter_id(chapter)] for chapter in pipeline.MANGA_VOLUMES["1"]]
    assert all(row["Status"] != "Downloaded" for row in volume_one)
    chapters, _summary = _manga_detail()
    covered = {row["chapterNumber"] for row in chapters if row.get("covered")}
    assert covered == set(pipeline.MANGA_VOLUMES["1"])


def test_manga_volume_grab_is_recorded_as_snatched(manga):
    from comicarr.app.manga.ledger import volume_id

    name = "Sakamoto.Days.v02"
    before = pipeline.manga_issues()
    _response, item = pipeline.send_to_sab(
        pipeline.cached_nzb(manga.tmp_path, name),
        name,
        issueid=volume_id(pipeline.MANGA_ID, "2"),
        comicid=pipeline.MANGA_ID,
        series=pipeline.MANGA_SERIES,
    )

    assert item["snatch_error"] is None
    with db.get_engine().connect() as conn:
        [history] = [dict(row._mapping) for row in conn.execute(select(snatched))]
    assert history["IssueID"] == volume_id(pipeline.MANGA_ID, "2")
    assert history["Status"] == "Snatched"
    assert history["Issue_Number"] == "Volume 2"
    # Volumes are not issues: the grab neither adds an issue row nor marks a chapter.
    assert pipeline.manga_issues() == before
    assert _owned_volumes() == {"2": "Snatched"}


def test_manga_blended_frontier_searches_volumes_then_chapters_beyond(manga):
    from comicarr.app.manga.acquisition import search_terms_for_target

    plan = _manga_plan()
    assert [(target["kind"], target["number"]) for target in plan] == [
        ("volume", "1"),
        ("volume", "2"),
        ("chapter", "9"),
        ("chapter", "10"),
    ]
    assert [search_terms_for_target(pipeline.MANGA_SERIES, target)[0] for target in plan] == [
        "Sakamoto Days v01",
        "Sakamoto Days v02",
        "Sakamoto Days c009",
        "Sakamoto Days c010",
    ]

    _term, _issueid, result = _grab_manga(manga, plan[2], "Sakamoto Days c009 (2021) (Digital).cbz")

    assert result.status == "processed"
    assert _downloaded() == ["9"]
    assert [(target["kind"], target["number"]) for target in _manga_plan()] == [
        ("volume", "1"),
        ("volume", "2"),
        ("chapter", "10"),
    ]


def test_manga_downloaded_volume_leaves_the_blended_frontier(manga):
    _grab_manga(manga, {"kind": "volume", "number": "1"}, "Sakamoto Days v01 (2021) (Digital).cbz")

    assert ("volume", "1") not in [(target["kind"], target["number"]) for target in _manga_plan()]


def _volume_file(number):
    return "%s v%02d (2021) (Digital).cbz" % (pipeline.MANGA_SERIES, number)


def _import_folder(manga, files, issueid=None):
    """Post-process a finished download folder for the series, as a torrent or an API import asks for it."""
    folder = manga.local_complete / manga.category / "Example.Release"
    for name, data in files.items():
        pipeline.write_download(folder / name).write_bytes(data)
    result = postprocessing.run(
        {
            "nzb_name": folder.name,
            "nzb_folder": str(folder),
            "failed": False,
            "issueid": issueid,
            "comicid": pipeline.MANGA_ID,
            "apicall": True,
            "ddl": False,
            "journal_release_key": "example|indexer",
        }
    )
    return folder, result


def _cut_short(data):
    return data[: len(data) // 2]


def _bad_crc(data):
    return data.replace(b"page", b"pagf", 1)


@pytest.mark.parametrize("damage", [_cut_short, _bad_crc])
def test_manga_zip_that_fails_the_check_is_not_imported(manga, damage):
    folder, result = _import_folder(manga, {_volume_file(1): damage(pipeline.comic_archive())})

    assert result.status == "processed"
    assert list(manga.manga_root.iterdir()) == []
    assert _owned_volumes() == {}
    assert (folder / _volume_file(1)).is_file()
    # The import names no volume or chapter, so its claim stays open like any import that placed nothing.
    assert journal.read_one("example|indexer")["stage"] == journal.POST_PROCESSING


@pytest.mark.parametrize("damage", [_cut_short, _bad_crc])
def test_manga_good_files_beside_a_failed_zip_are_still_imported(manga, damage):
    folder, _result = _import_folder(
        manga, {_volume_file(1): damage(pipeline.comic_archive()), _volume_file(2): pipeline.comic_archive()}
    )

    assert [path.name for path in manga.manga_root.iterdir()] == [_volume_file(2)]
    assert _owned_volumes() == {"2": "Downloaded"}
    assert [path.name for path in folder.iterdir()] == [_volume_file(1)]
    assert journal.read_one("example|indexer")["stage"] == journal.POST_PROCESSED


def test_manga_zip_check_covers_every_file_of_a_usenet_job(manga, monkeypatch):
    """The client monitor tests the largest archive of a job only."""
    write_download = pipeline.write_download

    def job_lands(path):
        smaller = write_download(path.parent / _volume_file(2))
        smaller.write_bytes(_cut_short(smaller.read_bytes()))
        return write_download(path)

    monkeypatch.setattr(pipeline, "write_download", job_lands)
    _term, _issueid, result = _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))

    assert result.status == "processed"
    assert [path.name for path in manga.manga_root.iterdir()] == [_volume_file(1)]
    assert _owned_volumes() == {"1": "Downloaded"}
    job = manga.local_complete / manga.category
    assert [path.name for path in job.rglob("*.cbz")] == [_volume_file(2)]


def _cbr(number):
    return _volume_file(number).replace(".cbz", ".cbr")


@pytest.mark.parametrize("damage", [_cut_short, _bad_crc, lambda _data: downloads_service.magic_numbers["RAR"]])
def test_manga_rar_that_fails_the_check_is_not_imported(manga, damage):
    """#1695"""
    good = rar_archive({"001.jpg": b"page one", "002.jpg": b"page two"})
    folder, _result = _import_folder(manga, {_cbr(1): damage(good), _cbr(2): good})

    assert [path.name for path in manga.manga_root.iterdir()] == [_cbr(2)]
    assert _owned_volumes() == {"2": "Downloaded"}
    assert [path.name for path in folder.iterdir()] == [_cbr(1)]


@pytest.mark.parametrize("error", [rarfile.RarCannotExec("Cannot find working tool"), OSError(5, "I/O error")])
def test_manga_rar_that_cannot_be_tested_here_is_not_called_damaged(manga, monkeypatch, error):
    """A compressed RAR is tested with an external tool, and with none a good one can't be read either."""

    def refuse(*_args):
        raise error

    monkeypatch.setattr(downloads_service, "find_damage", refuse)
    _import_folder(manga, {_cbr(1): rar_archive({"001.jpg": b"page one"})})

    assert [path.name for path in manga.manga_root.iterdir()] == [_cbr(1)]
    assert _owned_volumes() == {"1": "Downloaded"}


def test_manga_file_that_cannot_be_opened_now_is_not_called_damaged(manga, monkeypatch):
    """Without an answer the import goes on as it did before the check."""

    def refuse(path, *args, **kwargs):
        raise PermissionError(path)

    monkeypatch.setattr("comicarr.app.downloads.postprocess_pipeline.open", refuse, raising=False)
    _import_folder(manga, {_volume_file(1): pipeline.comic_archive()})

    assert _owned_volumes() == {"1": "Downloaded"}


def _chapter_file(number):
    return "%s c%03d (2021) (Digital).cbz" % (pipeline.MANGA_SERIES, number)


def _job_lands(monkeypatch, files, reported):
    """The next grab lands ``files`` in its job folder, and SABnzbd reports the ``reported`` one."""
    write_download = pipeline.write_download

    def lands(path):
        for name, data in files.items():
            write_download(path.parent / name).write_bytes(data)
        return path.parent / reported

    monkeypatch.setattr(pipeline, "write_download", lands)


def _job_files(manga):
    return sorted(path.name for path in (manga.local_complete / manga.category).rglob("*.cbz"))


def _library_files(manga):
    return sorted(path.name for path in manga.manga_root.iterdir())


def _grab_row():
    """The journal row of the one grab the test made."""
    [row] = db.select_all(select(pipeline_journal))
    return row


def _needs_you():
    from comicarr.app import attention

    return [(group.base_reason, member.issue_id) for group in attention.read().groups for member in group.members]


def _redrive(times):
    """What the periodic check does with a download whose import stopped."""
    from comicarr.app.downloads import inflight_sweep

    now = datetime.datetime.now()
    for _ in range(times):
        now += datetime.timedelta(hours=3)
        inflight_sweep.sweep(now=now)


def _zeroed_start(data):
    return bytes(512) + data[512:]


def _missing_start(data):
    return data[16:]


def _empty_file(_data):
    return b""


def _empty_zip(_data):
    buffer = io.BytesIO()
    zipfile.ZipFile(buffer, "w").close()
    return buffer.getvalue()


def _web_page(_data):
    return b"<!DOCTYPE html><html><body>File not found</body></html>"


@pytest.mark.parametrize("content", [_zeroed_start, _missing_start, _empty_file, _empty_zip, _web_page])
def test_manga_cbz_that_zipfile_cannot_read_is_not_imported(manga, monkeypatch, content):
    """In the same job, a ZIP behind other bytes, a RAR named .cbz and the same content named .cbr are imported."""
    good = pipeline.comic_archive()
    _job_lands(
        monkeypatch,
        {
            _chapter_file(9): content(good),
            _volume_file(1): b"other bytes in front" + good,
            _volume_file(2): good,
            _volume_file(3): rar_archive({"001.jpg": b"page one"}),
            _volume_file(4).replace(".cbz", ".cbr"): content(good),
        },
        reported=_volume_file(2),
    )
    _term, _issueid, result = _grab_manga(manga, {"kind": "volume", "number": "2"}, _volume_file(2))

    assert result.status == "processed"
    assert _library_files(manga) == [
        _volume_file(1),
        _volume_file(2),
        _volume_file(3),
        _volume_file(4).replace(".cbz", ".cbr"),
    ]
    assert _job_files(manga) == [_chapter_file(9)]
    assert _downloaded() == []


NEEDS_YOU = "done_signal_without_library_placement"


@pytest.mark.parametrize("file_opts", ["move", "copy"])
def test_manga_download_goes_to_needs_you_when_the_grabbed_volume_failed_the_check(manga, monkeypatch, file_opts):
    monkeypatch.setattr(runtime.current().config, "FILE_OPTS", file_opts)
    _job_lands(
        monkeypatch,
        {_volume_file(1): _cut_short(pipeline.comic_archive()), _volume_file(2): pipeline.comic_archive()},
        reported=_volume_file(2),
    )
    _term, issueid, _result = _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))
    row = _grab_row()
    placed = (manga.manga_root / _volume_file(2)).stat()
    history = len(db.select_all(select(snatched)))

    # The good file is imported, and the download is not closed under its id.
    assert _library_files(manga) == [_volume_file(2)]
    assert _owned_volumes() == {"1": "Snatched", "2": "Downloaded"}
    assert (row["stage"], row["issueid"]) == (journal.MANUAL_REVIEW, issueid)
    assert _needs_you() == [(NEEDS_YOU, issueid)]

    _redrive(4)
    recovery.replay_pipeline()

    # Nothing is tried again, so the good file is not placed a second time.
    again = (manga.manga_root / _volume_file(2)).stat()
    assert (again.st_ino, again.st_mtime_ns) == (placed.st_ino, placed.st_mtime_ns)
    assert len(db.select_all(select(snatched))) == history
    assert _owned_volumes() == {"1": "Snatched", "2": "Downloaded"}
    assert _volume_file(1) in _job_files(manga)
    assert _needs_you() == [(NEEDS_YOU, issueid)]


def test_manga_download_goes_to_needs_you_when_the_grabbed_chapter_failed_the_check(manga, monkeypatch):
    _job_lands(
        monkeypatch,
        {_chapter_file(9): _cut_short(pipeline.comic_archive()), _chapter_file(10): pipeline.comic_archive()},
        reported=_chapter_file(10),
    )
    target = {"kind": "chapter", "id": pipeline.manga_chapter_id("9"), "number": "9"}
    _term, issueid, _result = _grab_manga(manga, target, _chapter_file(9))
    row = _grab_row()

    assert _downloaded() == ["10"]
    assert (row["stage"], row["issueid"]) == (journal.MANUAL_REVIEW, issueid)
    assert _needs_you() == [(NEEDS_YOU, issueid)]


def test_manga_download_goes_to_needs_you_when_its_only_file_failed_the_check(manga):
    from comicarr.app.manga.ledger import volume_id

    issueid = volume_id(pipeline.MANGA_ID, "1")
    folder, _result = _import_folder(manga, {_volume_file(1): _cut_short(pipeline.comic_archive())}, issueid=issueid)

    assert _library_files(manga) == []
    assert [path.name for path in folder.iterdir()] == [_volume_file(1)]
    assert journal.read_one("example|indexer")["stage"] == journal.MANUAL_REVIEW
    assert _needs_you() == [(NEEDS_YOU, issueid)]


@pytest.fixture
def stuck_volume(manga):
    """Volume 1, whose download ended under Needs you with a damaged file (#1803)."""
    from comicarr.app.manga.volumes import SNATCHED, record_volume

    identity = record_volume(pipeline.MANGA_ID, "1", SNATCHED)
    _import_folder(manga, {_volume_file(1): _cut_short(pipeline.comic_archive())}, issueid=identity)
    assert _needs_you() == [(NEEDS_YOU, identity)]
    return identity


def _press(action):
    return resolve(_ctx(), ResolutionRequest(action=action, release_keys=("example|indexer",), actor="operator"))


def test_search_again_searches_for_a_manga_volume(stuck_volume, monkeypatch):
    from comicarr.app.search import engine, routes
    from comicarr.app.search import service as search_service
    from comicarr.app.search.commands import SearchCommand

    for module in (search_service, routes):
        monkeypatch.setattr(module, "route_health", lambda *args, **kwargs: {"success": True})
    monkeypatch.setattr(engine, "search_providers_available", lambda config: True)
    monkeypatch.setattr(runtime.current(), "search_queue", queue.Queue())
    searched = []
    monkeypatch.setattr(
        engine,
        "search_init",
        lambda *args, **kwargs: searched.append((args[0], args[7], kwargs)) or ({"status": False}, None),
    )

    assert _press("search_again").success
    assert _needs_you() == []
    assert _owned_volumes() == {"1": ""}

    command = SearchCommand.from_mapping(runtime.current().search_queue.get_nowait())
    search_service._process_search_command(command)
    [(series, identity, asked)] = searched
    assert (series, identity) == (pipeline.MANGA_SERIES, stuck_volume)
    assert (asked["volume_number"], asked["chapter_number"], asked["content_type"]) == ("1", None, "manga")


def test_stop_wanting_a_manga_volume_ends_its_searches_until_it_is_wanted_again(stuck_volume):
    from comicarr.app.search import engine
    from comicarr.app.series import service as series_service

    def planned():
        return [target["number"] for target in _manga_plan() if target["kind"] == "volume"]

    assert _press("stop_wanting").success
    assert _owned_volumes() == {"1": "Ignored"}
    assert _needs_you() == []
    assert "1" not in planned()
    assert engine._manga_volume_source(stuck_volume)["Status"] == "Ignored"

    assert series_service.want_manga_volume(pipeline.MANGA_ID, "1") == {"success": True}
    assert "1" in planned()
    assert series_service.want_manga_volume(pipeline.MANGA_ID, "99")["code"] == "volume_not_found"


def test_neither_button_gives_up_a_volume_whose_file_is_here(stuck_volume):
    from comicarr.app.manga.volumes import DOWNLOADED, record_volume

    record_volume(pipeline.MANGA_ID, "1", DOWNLOADED, location=_volume_file(1))

    assert _press("stop_wanting").success
    assert _owned_volumes() == {"1": "Downloaded"}


def _scan_folder(manga, *names, **values):
    """Let the Folder Monitor find ``names`` in the finished downloads, with nothing else known about them."""
    folder = manga.local_complete / "monitored"
    for name in names:
        pipeline.write_download(folder / name)
    _set_manga(LatestDate="2021-01-10", intLatestIssue=10000, **values)
    result = postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(folder), "source": "monitor"})
    assert result.status == "processed", result
    return folder


@pytest.mark.parametrize("tagged", [True, False])
def test_folder_monitor_imports_a_manga_volume_as_a_volume(manga, monkeypatch, tagged):
    """A volume file was looked up as the chapter with the same number (#1851)."""
    monkeypatch.setattr(runtime.current().config, "FILE_OPTS", "copy")
    if not tagged:
        with db.get_engine().begin() as conn:
            conn.execute(issues.update().values(VolumeNumber=None))
    chapters = {key: row["Status"] for key, row in pipeline.manga_issues().items()}
    name = "%s v02 (2026) (Digital) (Group).cbz" % pipeline.MANGA_SERIES

    _scan_folder(manga, name)

    assert _owned_volumes() == {"2": "Downloaded"}
    assert _library_files(manga) == [name]
    assert {key: row["Status"] for key, row in pipeline.manga_issues().items()} == chapters
    assert _needs_you() == []
    assert journal.read_open() == []

    # The next scan finds the same file and leaves it.
    placed = (manga.manga_root / name).stat()
    assert (_scan_folder(manga) / name).is_file()
    again = (manga.manga_root / name).stat()
    assert (again.st_ino, again.st_mtime_ns) == (placed.st_ino, placed.st_mtime_ns)


def test_folder_monitor_knows_a_manga_volume_by_an_alternate_name(manga):
    name = "Another Name - Digital Colored Comics v001 (JK).cbz"

    _scan_folder(manga, name, AlternateSearch="Another Name - Digital Colored Comics")

    assert _owned_volumes() == {"1": "Downloaded"}


def test_folder_monitor_still_imports_a_manga_chapter_next_to_a_volume(manga):
    _scan_folder(manga, _volume_file(1), _chapter_file(10))

    assert _owned_volumes() == {"1": "Downloaded"}
    assert _downloaded() == ["10"]


def test_manga_download_goes_to_needs_you_when_no_file_belongs_to_the_series(manga):
    """A file of another book stays in the download, where Import can still reach it (#1783)."""
    from comicarr.app.manga.ledger import volume_id

    issueid = volume_id(pipeline.MANGA_ID, "1")
    folder, _result = _import_folder(manga, {"Bonus Artbook.cbz": pipeline.comic_archive()}, issueid=issueid)

    assert _library_files(manga) == []
    assert [path.name for path in folder.iterdir()] == ["Bonus Artbook.cbz"]
    assert _owned_volumes() == {}
    assert journal.read_one("example|indexer")["stage"] == journal.MANUAL_REVIEW
    assert _needs_you() == [(NEEDS_YOU, issueid)]


def test_manga_download_closes_under_the_grabbed_volume_when_a_later_file_is_good_too(manga, monkeypatch):
    _job_lands(
        monkeypatch,
        {
            _volume_file(1): pipeline.comic_archive(),
            _volume_file(2): _cut_short(pipeline.comic_archive()),
            _volume_file(3): pipeline.comic_archive(),
        },
        reported=_volume_file(1),
    )
    _term, issueid, _result = _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))
    row = _grab_row()

    assert (row["stage"], row["issueid"]) == (journal.POST_PROCESSED, issueid)
    assert _owned_volumes() == {"1": "Downloaded", "3": "Downloaded"}
    assert _job_files(manga) == [_volume_file(2)]
    assert _needs_you() == []


def test_manga_download_closes_when_the_grabbed_volume_was_placed_before_a_stop(manga, monkeypatch):
    """The process stops after the grabbed volume is placed; a file that fails the check and a good one are left."""
    _job_lands(
        monkeypatch,
        {
            _volume_file(1): pipeline.comic_archive(),
            _volume_file(2): _cut_short(pipeline.comic_archive()),
            _volume_file(3): pipeline.comic_archive(),
        },
        reported=_volume_file(1),
    )
    check = downloads_service.check_file_condition

    def stop_at_the_second_file(path):
        if os.path.basename(path) == _volume_file(2) and _owned_volumes() == {"1": "Downloaded"}:
            raise KeyboardInterrupt
        return check(path)

    monkeypatch.setattr(downloads_service, "check_file_condition", stop_at_the_second_file)
    with pytest.raises(KeyboardInterrupt):
        _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))
    monkeypatch.setattr(downloads_service, "check_file_condition", check)
    open_row = _grab_row()
    assert open_row["stage"] == journal.POST_PROCESSING

    for _ in range(5):
        recovery.replay_pipeline()
    row = _grab_row()

    # Closed under the grabbed volume's id, not under the id of the file imported last.
    assert (row["stage"], row["issueid"]) == (journal.POST_PROCESSED, open_row["issueid"])
    assert _needs_you() == []
    assert _owned_volumes() == {"1": "Downloaded", "3": "Downloaded"}
    assert _job_files(manga) == [_volume_file(2)]
    assert db.select_all(select(nzblog)) == []


@pytest.mark.parametrize("beside", [[], [10]], ids=["alone", "beside_a_good_file"])
def test_manga_import_closes_when_the_chapter_is_in_the_library_and_the_file_fails_the_check(manga, beside):
    target = {"kind": "chapter", "id": pipeline.manga_chapter_id("9"), "number": "9"}
    _grab_manga(manga, target, _chapter_file(9))
    assert _downloaded() == ["9"]

    folder, _result = _import_folder(
        manga,
        {_chapter_file(9): _cut_short(pipeline.comic_archive())}
        | {_chapter_file(number): pipeline.comic_archive() for number in beside},
        issueid=target["id"],
    )

    # Closed under the chapter's own id: closing it under chapter 10's would set it back to Wanted.
    row = journal.read_one("example|indexer")
    assert (row["stage"], row["issueid"]) == (journal.POST_PROCESSED, target["id"])
    assert _downloaded() == ["9", *map(str, beside)]
    assert [path.name for path in folder.iterdir()] == [_chapter_file(9)]


def _import_damaged_volume_1(manga):
    from comicarr.app.manga.ledger import volume_id

    issueid = volume_id(pipeline.MANGA_ID, "1")
    _import_folder(manga, {_volume_file(1): _cut_short(pipeline.comic_archive())}, issueid=issueid)
    return issueid


def test_manga_download_goes_to_needs_you_when_the_file_of_the_recorded_volume_is_gone(manga):
    _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))
    (manga.manga_root / _volume_file(1)).unlink()

    issueid = _import_damaged_volume_1(manga)

    assert _owned_volumes() == {"1": "Downloaded"}
    assert journal.read_one("example|indexer")["stage"] == journal.MANUAL_REVIEW
    assert _needs_you() == [(NEEDS_YOU, issueid)]


@pytest.mark.parametrize("subfolder", ["", "Volumes"])
def test_manga_import_closes_when_the_file_of_the_recorded_volume_is_there(manga, subfolder):
    from comicarr.app.manga.rescan import rescan_manga_series

    _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))
    if subfolder:
        (manga.manga_root / subfolder).mkdir()
        (manga.manga_root / _volume_file(1)).rename(manga.manga_root / subfolder / _volume_file(1))
        rescan_manga_series(_manga_series())

    issueid = _import_damaged_volume_1(manga)

    row = journal.read_one("example|indexer")
    assert (row["stage"], row["issueid"]) == (journal.POST_PROCESSED, issueid)
    assert _needs_you() == []


@pytest.mark.parametrize("kind", ["volume", "chapter"])
def test_manga_import_closes_when_the_file_was_left_in_the_old_series_folder(manga, kind):
    from comicarr.app.manga.ledger import volume_id
    from comicarr.app.series import location

    chapter = {"kind": "chapter", "id": pipeline.manga_chapter_id("9"), "number": "9"}
    # The move keeps the old folder on record because the chapter's file stays there; it doesn't look at volumes.
    _grab_manga(manga, chapter, _chapter_file(9))
    _grab_manga(manga, {"kind": "volume", "number": "1"}, _volume_file(1))
    issueid, name = {
        "volume": (volume_id(pipeline.MANGA_ID, "1"), _volume_file(1)),
        "chapter": (chapter["id"], _chapter_file(9)),
    }[kind]
    library = manga.tmp_path / "library"
    runtime.current().config.ADDITIONAL_LIBRARY_ROOTS = str(library)
    location.change_series_location(None, pipeline.MANGA_ID, str(library / "Sakamoto Days"))

    _import_folder(manga, {name: _cut_short(pipeline.comic_archive())}, issueid=issueid)

    row = journal.read_one("example|indexer")
    assert (row["stage"], row["issueid"]) == (journal.POST_PROCESSED, issueid)
    assert _needs_you() == []


def test_manga_cbz_check_ignores_the_case_of_the_extension(manga):
    name = _volume_file(1).replace(".cbz", ".CBZ")
    folder, _result = _import_folder(manga, {name: _web_page(b"")})

    assert _library_files(manga) == []
    assert _owned_volumes() == {}
    assert [path.name for path in folder.iterdir()] == [name]


def _manga_detail():
    detail = series_service.get_comic_detail(_ctx(), pipeline.MANGA_ID)
    return detail["issues"], detail["summary"]


# ---------------------------------------------------------------------------
# Manga added from recorded answers. Each scenario adds its series through
# the real importer against FakeMangaDex and FakeMyAnimeList, which answer with responses recorded from
# both services (tests/fixtures/mangadex/, tests/fixtures/myanimelist/), then
# runs the handoff, monitor and post-processing against FakeSabnzbd.
# ---------------------------------------------------------------------------

MD_COMIC_ID = "md-" + manga_fake.MANGADEX_ID
MAL_COMIC_ID = "mal-" + manga_fake.MAL_ID


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    from comicarr.app.manga import mangadex

    sab = FakeSabnzbd().install(monkeypatch)
    mangadex_api = manga_fake.FakeMangaDex().install(monkeypatch)
    mal_api = manga_fake.FakeMyAnimeList().install(monkeypatch)
    local_complete = tmp_path / "sab" / "complete"
    local_complete.mkdir(parents=True)
    library = tmp_path / "manga"
    library.mkdir()
    monkeypatch.setattr(
        runtime.current(),
        "config",
        pipeline.default_config(
            MANGADEX_ENABLED=True,
            MAL_ENABLED=True,
            MAL_CLIENT_ID=mal_api.client_id,
            MANGA_DESTINATION_DIR=str(library),
            CREATE_FOLDERS=True,
            CACHE_DIR=str(tmp_path / "cache"),
            SAB_HOST=sab.host,
            SAB_APIKEY=sab.apikey,
            SAB_CATEGORY=sab.category,
            SAB_VERSION=sab_fake.VERSION,
            SAB_MOVING_DELAY=0,
            SAB_CLIENT_POST_PROCESSING=True,
            SAB_DIRECTORY=str(local_complete),
            MANUAL_PP_FOLDER=str(tmp_path / "downloads"),
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_nzbget", False, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "return_nzb_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "comic_sort", series_service.ComicSort(sequence="startup"), raising=False)
    monkeypatch.setattr("comicarr.app.manga.mangadex._rate_limit", lambda: None)
    monkeypatch.setattr("comicarr.app.manga.myanimelist._rate_limit", lambda: None)
    monkeypatch.setattr("comicarr.app.downloads.sabnzbd.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _seconds: None),
    )
    mangadex.clear_cache()
    return SimpleNamespace(
        sab=sab, mangadex=mangadex_api, mal=mal_api, local_complete=local_complete, library=library, tmp=tmp_path
    )


def _grab_chapter(recorded, comic_id, number, source="Digital", want=True):
    """A search result for one chapter goes to SABnzbd, finishes, and is post-processed."""
    if want:
        pipeline.want_recorded_chapter(comic_id, number)
    _response, item = pipeline.send_recorded_chapter(recorded.tmp, comic_id, number, source)
    [nzo_id] = [nzo for nzo, job in recorded.sab.jobs.items() if job["state"] == "Queued"]
    name, filename = pipeline.recorded_release(number, source)
    archive = pipeline.write_download(recorded.local_complete / recorded.sab.category / name / filename)
    recorded.sab.complete(nzo_id, str(archive))
    assert pipeline.monitor_sab(item)["status"] is True
    return pipeline.post_process_next()


def _assert_chapter_in_library(comic_id, number):
    series = pipeline.series_row(comic_id)
    _name, filename = pipeline.recorded_release(number)
    placed = os.path.join(series["ComicLocation"], filename)
    assert os.path.isfile(placed)
    chapter = pipeline.chapters_by_number(comic_id)[str(number)]
    assert chapter["Status"] == "Downloaded"
    assert chapter["Location"] == filename
    key = pipeline.recorded_release_key(comic_id, number)
    assert journal.read_one(key)["stage"] == journal.POST_PROCESSED
    return placed


def _add_events(comic_id):
    from comicarr.app.activity import service as activity_service

    timeline = activity_service.get_timeline(scope_type="series", scope_id=comic_id)
    events = timeline["results"]
    return [event for event in events if event.get("activity") == "add"]


def test_mangadex_ledger_sync_heals_an_empty_ledger(recorded):
    """A series row left with no chapters is rebuilt from MangaDex, then a chapter lands."""
    from comicarr.app.manga import sync

    with db.get_engine().begin() as conn:
        conn.execute(
            comics.insert().values(
                ComicID=MD_COMIC_ID, ComicName=pipeline.RECORDED_SERIES, Status="Active", ContentType="manga"
            )
        )
    assert [row["ComicID"] for row in sync.empty_ledger_series()] == [MD_COMIC_ID]

    assert sync.heal_empty_ledgers() == 1

    assert sync.empty_ledger_series() == []
    chapters = pipeline.chapters_by_number(MD_COMIC_ID)
    assert sorted(chapters, key=float) == recorded.mangadex.chapter_numbers()
    assert {row["VolumeNumber"] for row in chapters.values()} == {"1"}
    assert pipeline.series_row(MD_COMIC_ID)["Total"] == 11
    assert _grab_chapter(recorded, MD_COMIC_ID, 3).status == "processed"
    _assert_chapter_in_library(MD_COMIC_ID, 3)


def test_mal_sourced_series_reaches_the_library(recorded):
    """MAL supplies the metadata, MangaDex the chapters, and a chapter grab lands in the series."""
    result = manga_add.add_myanimelist(MAL_COMIC_ID)

    assert result["status"] == "complete"
    series = pipeline.series_row(MAL_COMIC_ID)
    assert series["MetadataSource"] == "mal"
    assert series["MalID"] == manga_fake.MAL_ID
    assert series["MangaDexID"] == manga_fake.MANGADEX_ID
    assert len(pipeline.chapters_by_number(MAL_COMIC_ID)) == 11
    assert any(call["path"] == "/v2/manga/%s" % manga_fake.MAL_ID for call in recorded.mal.calls)
    assert _grab_chapter(recorded, MAL_COMIC_ID, 5).status == "processed"
    _assert_chapter_in_library(MAL_COMIC_ID, 5)


def test_manga_chapter_is_placed_in_its_series_folder(recorded):
    assert manga_add.add_mangadex(MD_COMIC_ID)["status"] == "complete"

    assert _grab_chapter(recorded, MD_COMIC_ID, 3).status == "processed"

    placed = _assert_chapter_in_library(MD_COMIC_ID, 3)
    assert os.path.dirname(placed) == str(recorded.library / "Shino-chan Cant Say Her Name (2011)")
    others = {
        number: row["Status"] for number, row in pipeline.chapters_by_number(MD_COMIC_ID).items() if number != "3"
    }
    assert set(others.values()) == {"Skipped"}
    assert not (recorded.local_complete / recorded.sab.category / pipeline.recorded_release(3)[0]).exists()


def test_manga_duplicate_guard_refuses_the_same_work_from_mal(recorded):
    """A MangaDex series whose MAL link is 49017 blocks adding MAL 49017 a second time."""
    assert manga_add.add_mangadex(MD_COMIC_ID)["status"] == "complete"

    refused = manga_add.add_myanimelist(MAL_COMIC_ID)

    assert refused["status"] == "duplicate"
    assert refused["comicid"] == MD_COMIC_ID
    assert pipeline.series_row(MAL_COMIC_ID) is None
    assert pipeline.chapters_by_number(MAL_COMIC_ID) == {}
    [event] = [event for event in _add_events(MAL_COMIC_ID) if event.get("status") == "failed"]
    assert MD_COMIC_ID in str(event.get("reason_detail"))
    assert _grab_chapter(recorded, MD_COMIC_ID, 3).status == "processed"
    _assert_chapter_in_library(MD_COMIC_ID, 3)


def test_manga_second_release_of_an_owned_chapter_is_not_sent(recorded):
    """Once a chapter is in the library, another release of it never reaches the client."""
    assert manga_add.add_mangadex(MD_COMIC_ID)["status"] == "complete"
    assert _grab_chapter(recorded, MD_COMIC_ID, 3).status == "processed"
    placed = _assert_chapter_in_library(MD_COMIC_ID, 3)
    jobs_before = dict(recorded.sab.jobs)

    with pytest.raises(handoff.HandoffReservationError, match="library still holds this issue"):
        pipeline.send_recorded_chapter(recorded.tmp, MD_COMIC_ID, 3, "Scan")

    assert recorded.sab.jobs == jobs_before
    assert [call for call in recorded.sab.calls if call["mode"] == "addfile"][1:] == []
    assert [name for name in os.listdir(os.path.dirname(placed)) if " c003 " in name] == [os.path.basename(placed)]
    assert pipeline.chapters_by_number(MD_COMIC_ID)["3"]["Status"] == "Downloaded"


def test_manga_rss_grabs_and_places_a_wanted_chapter(recorded, monkeypatch):
    """The scheduled manga RSS pass matches an rssdb row, hands it to SABnzbd, and it lands."""
    from comicarr.app.core.tables import rssdb
    from comicarr.app.search.rss_feeds import mangaCheck
    from tests.fakes.newznab import FakeNewznab

    indexer = FakeNewznab().install(monkeypatch)
    monkeypatch.setattr(runtime.current().config, "NEWZNAB", True)
    monkeypatch.setattr(runtime.current().config, "EXTRA_NEWZNABS", [indexer.config_entry()])
    monkeypatch.setattr(runtime.current().config, "ENABLE_RSS", True)
    assert manga_add.add_mangadex(MD_COMIC_ID)["status"] == "complete"
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == MD_COMIC_ID).values(MonitorMode="chapters"))
    issue_id = pipeline.want_recorded_chapter(MD_COMIC_ID, 3)
    name, filename = pipeline.recorded_release(3)
    title = filename[: -len(".cbz")]
    link = indexer.publish("shino-c003", title, filename)
    with db.get_engine().begin() as conn:
        conn.execute(
            rssdb.insert().values(
                Title=title, Link=link, Pubdate="Fri, 13 Nov 2026 10:00:00 +0000", Site=indexer.name, Size="4096"
            )
        )

    mangaCheck()

    [nzo_id] = recorded.sab.jobs
    job = recorded.sab.jobs[nzo_id]
    assert job["category"] == recorded.sab.category
    item = runtime.current().nzb_queue.get_nowait()
    assert item["issueid"] == issue_id
    archive = pipeline.write_download(recorded.local_complete / recorded.sab.category / job["name"] / filename)
    recorded.sab.complete(nzo_id, str(archive))
    assert pipeline.monitor_sab(item)["status"] is True
    assert pipeline.post_process_next().status == "processed"
    series = pipeline.series_row(MD_COMIC_ID)
    assert os.path.isfile(os.path.join(series["ComicLocation"], filename))
    assert pipeline.chapters_by_number(MD_COMIC_ID)["3"]["Status"] == "Downloaded"


@pytest.mark.parametrize(
    "mode, title",
    [
        ("chapters", "Shino-chan Cant Say Her Name c003 (2011) (Digital) (Fake-Scans)"),
        ("volumes", "Shino-chan Cant Say Her Name v01 (2011) (Digital) (Fake-Scans)"),
    ],
    ids=["skipped-chapter", "volume-without-a-row"],
)
def test_manga_rss_grabs_what_was_never_marked_wanted(recorded, monkeypatch, mode, title):
    """The pass follows the series' monitor mode: a new chapter is Skipped and a new volume has no row of its own."""
    from comicarr.app.core.tables import manga_volumes, rssdb
    from comicarr.app.search.rss_feeds import mangaCheck
    from tests.fakes.newznab import FakeNewznab

    indexer = FakeNewznab().install(monkeypatch)
    monkeypatch.setattr(runtime.current().config, "NEWZNAB", True)
    monkeypatch.setattr(runtime.current().config, "EXTRA_NEWZNABS", [indexer.config_entry()])
    monkeypatch.setattr(runtime.current().config, "ENABLE_RSS", True)
    assert manga_add.add_mangadex(MD_COMIC_ID)["status"] == "complete"
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == MD_COMIC_ID).values(MonitorMode=mode))
        conn.execute(
            rssdb.insert().values(
                Title=title,
                Link=indexer.publish("shino", title, "%s.cbz" % title),
                Pubdate="Fri, 13 Nov 2026 10:00:00 +0000",
                Site=indexer.name,
                Size="4096",
            )
        )
    assert pipeline.chapters_by_number(MD_COMIC_ID)["3"]["Status"] == "Skipped"
    assert db.select_all(select(manga_volumes)) == []

    mangaCheck()

    assert len(recorded.sab.jobs) == 1


@pytest.mark.parametrize(
    ("series", "title"),
    [
        ("Night Harbor", "Night.Harbor.001.2024.Digital.Zone-Empire"),
        ("Night Harbor", "Night_Harbor_001_2024_Digital_Zone-Empire"),
        ("Orbit-Men: Zero Hour", "Orbit.Men.Zero.Hour.001.2024.Digital.Zone-Empire"),
        ("World's Edge", "Worlds.Edge.001.2024.Digital.Zone-Empire"),
        ("Dr. Vex, Inc.", "Dr. Vex, Inc. 001 (2024) (Digital) (Zone-Empire)"),
        ("Fox/Heron", "Fox-Heron 001 (2024) (Digital) (Zone-Empire)"),
        ("What Now?", "What Now 001 (2024) (Digital) (Zone-Empire)"),
    ],
)
def test_the_rss_scan_grabs_a_wanted_issue_however_its_name_is_written(recorded, monkeypatch, tmp_path, series, title):
    """The whole job: read the feed, store it, match it with Wanted, hand it to SABnzbd. The site has no /rss page."""
    from comicarr.app.core.tables import provider_searches
    from comicarr.app.search.rss import run_feed_check
    from tests.fakes.newznab import FakeNewznab

    indexer = FakeNewznab().install(monkeypatch)
    ctx = runtime.current()
    vars(ctx.config).update(
        NEWZNAB=True,
        EXTRA_NEWZNABS=[indexer.config_entry()],
        ENABLE_RSS=True,
        NZB_DOWNLOADER=0,
        IGNORE_SEARCH_WORDS=[],
    )
    monkeypatch.setattr(ctx, "sched_rss_last", None, raising=False)
    monkeypatch.setattr(ctx, "rss_status", None, raising=False)
    monkeypatch.setattr(ctx, "provider_blocklist", [], raising=False)
    monkeypatch.setattr(ctx, "use_blackhole", False, raising=False)
    _ready_search_route(monkeypatch)
    with db.get_engine().begin() as conn:
        # Saving the settings writes this row.
        conn.execute(
            provider_searches.insert().values(
                id=1, provider=indexer.name, type="newznab", lastrun=0, active=False, hits=0
            )
        )
        conn.execute(comics.insert().values({**pipeline.comic_series_row(tmp_path / "library"), "ComicName": series}))
        conn.execute(
            issues.insert().values({**pipeline.comic_issue_row(), "ComicName": series, "DateAdded": "2024-10-01"})
        )
    indexer.publish("wanted", title, title + ".cbz")
    indexer.publish("other", "Harbor.Lights.001.2024.Digital.Zone-Empire", "other.cbz")

    assert run_feed_check(True) is True

    assert len(recorded.sab.jobs) == 1
    assert ctx.nzb_queue.get_nowait()["issueid"] == pipeline.ISSUE_ID
    assert [call["id"] for call in indexer.calls if call.get("t") == "get"] == ["wanted"]


def test_the_rss_scan_does_not_ask_for_a_release_that_is_gone_every_time(recorded, monkeypatch, tmp_path):
    """The feed table is never emptied. A stored release that is gone rests for an hour, then longer, up to a day."""
    import itertools

    from comicarr.app.core.tables import provider_searches, rssdb
    from comicarr.app.search import backlog, rss_feeds
    from comicarr.app.search.rss import run_feed_check
    from tests.fakes.newznab import FakeNewznab

    title = "Night.Harbor.001.2024.Digital.Zone-Empire"
    indexer = FakeNewznab().install(monkeypatch)
    ctx = runtime.current()
    vars(ctx.config).update(
        NEWZNAB=True,
        EXTRA_NEWZNABS=[indexer.config_entry()],
        ENABLE_RSS=True,
        NZB_DOWNLOADER=0,
        IGNORE_SEARCH_WORDS=[],
    )
    monkeypatch.setattr(rss_feeds, "_dead_links", {})
    monkeypatch.setattr(ctx, "sched_rss_last", None, raising=False)
    monkeypatch.setattr(ctx, "rss_status", None, raising=False)
    monkeypatch.setattr(ctx, "provider_blocklist", [], raising=False)
    monkeypatch.setattr(ctx, "use_blackhole", False, raising=False)
    _ready_search_route(monkeypatch)
    ticks = itertools.count()
    monkeypatch.setattr(backlog, "_now_iso", lambda: "2024-11-01T%02d:%02d:00" % divmod(next(ticks), 60))
    with db.get_engine().begin() as conn:
        conn.execute(
            provider_searches.insert().values(
                id=1, provider=indexer.name, type="newznab", lastrun=0, active=False, hits=0
            )
        )
        conn.execute(
            comics.insert().values({**pipeline.comic_series_row(tmp_path / "library"), "ComicName": "Night Harbor"})
        )
        conn.execute(
            issues.insert().values(
                {**pipeline.comic_issue_row(), "ComicName": "Night Harbor", "DateAdded": "2024-10-01"}
            )
        )
        conn.execute(
            rssdb.insert().values(
                Title=title,
                Link=indexer.url + "/api?t=get&id=gone",
                Pubdate="Fri, 01 Nov 2024 10:00:00 +0000",
                Site=indexer.name,
                Size="52428800",
                Issue_Number="1",
                ComicName="Night Harbor",
            )
        )

    def asked_so_far():
        return len([call for call in indexer.calls if call.get("t") == "get"])

    def asked():
        run_feed_check(True)
        return asked_so_far()

    assert [asked(), asked(), asked()] == [1, 1, 1]

    clock = rss_feeds.time.monotonic()
    monkeypatch.setattr(rss_feeds, "time", SimpleNamespace(monotonic=lambda: clock))
    hours = []
    for hour in range(1, 73):
        clock += 3600
        before = asked_so_far()
        if asked() > before:
            hours.append(hour)
    assert hours == [1, 3, 7, 15, 31, 55]


def test_manga_add_failure_is_narrated_in_activity(recorded, monkeypatch):
    """An add MangaDex cannot answer tells the operator why, through the activity channel."""
    from comicarr.app.search.service import add_manga

    monkeypatch.setattr(runtime.current(), "add_list", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "issue_watch_list", queue.Queue(), raising=False)
    monkeypatch.setattr(runtime.current(), "mass_add_pool", None, raising=False)
    missing = "md-" + manga_fake.MISSING_MANGADEX_ID

    queued = add_manga(AppContext(config=runtime.current().config), manga_fake.MISSING_MANGADEX_ID)
    # An idle worker unpublishes itself as it retires (#1322), so it may be
    # gone already; a None pool means it has finished.
    worker = runtime.current().mass_add_pool
    if worker is not None:
        worker.join(timeout=30)

    assert queued["success"] is True and queued["comicid"] == missing
    assert worker is None or not worker.is_alive()
    assert runtime.current().mass_add_pool is None
    [event] = [event for event in _add_events(missing) if event.get("status") == "failed"]
    assert "MangaDex details fetch failed" in str(event.get("reason_detail"))
    assert any(call["path"] == "/manga/%s" % manga_fake.MISSING_MANGADEX_ID for call in recorded.mangadex.calls)
    assert pipeline.chapters_by_number(missing) == {}


@pytest.mark.parametrize("state", ["Paused", "Checking", "Propagating", "Fetching"])
def test_a_job_that_waits_in_the_sabnzbd_queue_is_watched_to_its_end(recorded, state):
    """Such a job is in SABnzbd's queue and not in its history, and that is not a removed job."""
    from comicarr.app.manga import sync

    with db.get_engine().begin() as conn:
        series = {"ComicName": pipeline.RECORDED_SERIES, "Status": "Active", "ContentType": "manga"}
        conn.execute(comics.insert().values(ComicID=MD_COMIC_ID, **series))
    assert sync.heal_empty_ledgers() == 1
    pipeline.want_recorded_chapter(MD_COMIC_ID, 3)
    _response, item = pipeline.send_recorded_chapter(recorded.tmp, MD_COMIC_ID, 3)
    [nzo_id] = recorded.sab.jobs

    for _ in range(2):
        recorded.sab.jobs[nzo_id]["state"] = state
        assert pipeline.monitor_sab(item)["status"] == "unhandled status of: " + state
        assert journal.read_one(pipeline.recorded_release_key(MD_COMIC_ID, 3))["stage"] == journal.SNATCHED
        assert runtime.current().return_nzb_queue.get_nowait() is item
    name, filename = pipeline.recorded_release(3)
    archive = pipeline.write_download(recorded.local_complete / recorded.sab.category / name / filename)
    recorded.sab.complete(nzo_id, str(archive))

    assert pipeline.monitor_sab(item)["status"] is True
    assert pipeline.post_process_next().status == "processed"
    _assert_chapter_in_library(MD_COMIC_ID, 3)


def test_a_job_that_waited_out_a_sabnzbd_pause_is_watched_to_its_end(recorded, monkeypatch):
    """SABnzbd's history does not list a job that still downloads, and that is not a removed job."""
    from comicarr.app.manga import sync

    with db.get_engine().begin() as conn:
        series = {"ComicName": pipeline.RECORDED_SERIES, "Status": "Active", "ContentType": "manga"}
        conn.execute(comics.insert().values(ComicID=MD_COMIC_ID, **series))
    assert sync.heal_empty_ledgers() == 1
    pipeline.want_recorded_chapter(MD_COMIC_ID, 3)
    _response, item = pipeline.send_recorded_chapter(recorded.tmp, MD_COMIC_ID, 3)
    [nzo_id] = recorded.sab.jobs
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "use_sabnzbd", True, raising=False)
    while not ctx.nzb_queue.empty():
        ctx.nzb_queue.get_nowait()

    recorded.sab.paused = True
    assert pipeline.monitor_sab(item)["status"] == "queue_paused"
    assert ctx.return_nzb_queue.qsize() == 1
    recorded.sab.paused = False
    recorded.sab.start(nzo_id)
    waits = []

    def stopped_within(_seconds):
        waits.append(1)
        if len(waits) == 4:
            name, filename = pipeline.recorded_release(3)
            archive = pipeline.write_download(recorded.local_complete / recorded.sab.category / name / filename)
            recorded.sab.complete(nzo_id, str(archive))
            ctx.nzb_queue.put("exit")
        assert len(waits) < 50
        return False

    monkeypatch.setattr(downloads_service, "pacing", SimpleNamespace(stopped_within=stopped_within))
    monkeypatch.setattr(sabnzbd, "pacing", SimpleNamespace(stopped_within=stopped_within))
    downloads_service.nzb_monitor(ctx.nzb_queue)

    assert journal.read_one(pipeline.recorded_release_key(MD_COMIC_ID, 3))["stage"] != journal.MANUAL_REVIEW
    assert pipeline.post_process_next().status == "processed"
    _assert_chapter_in_library(MD_COMIC_ID, 3)
