#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Startup replay with ``background=True``: only the client questions leave the main thread."""

import json
import queue
import threading
import types

import pytest
from sqlalchemy import insert, select

from comicarr.app.acquisition.maintenance import MaintenanceController, ensure_acquisition_schema
from comicarr.app.activity.service import cancel_in_flight
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, ddl_info, issues, metadata, nzblog, pipeline_journal
from comicarr.app.core.workers import BackgroundWorkerRegistry
from comicarr.app.downloads import journal, recovery

QUEUES = ("pp_queue", "snatched_queue", "nzb_queue", "ddl_queue")


@pytest.fixture(autouse=True)
def ctx(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config = types.SimpleNamespace(
        HIGHCOUNT=0, SAB_APIKEY="k", SAB_HOST="http://sab.invalid", MANUAL_PP_FOLDER=str(tmp_path)
    )
    for field, value in {
        "config": config,
        "ddl_stuck_notified": set(),
        "acquisition_workers_blocked": False,
        "use_sabnzbd": True,
        "use_nzbget": False,
    }.items():
        monkeypatch.setattr(ctx, field, value)
    _fresh(monkeypatch, tmp_path / "db")
    monkeypatch.setattr(recovery, "_MAINTENANCE_RETRY_SECONDS", 0.05)
    yield ctx
    shutdown_engine()


def _fresh(monkeypatch, folder):
    folder.mkdir()
    shutdown_engine()
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(folder))
    monkeypatch.setattr(ctx, "background_workers", BackgroundWorkerRegistry())
    for name in QUEUES:
        monkeypatch.setattr(ctx, name, queue.Queue())
    metadata.create_all(get_engine())
    assert ensure_acquisition_schema(get_engine()).ready


def _add(issueid, stage=journal.SNATCHED, kind="nzb", folder=None, **payload):
    key = "%s|prov" % issueid
    payload = {"issueid": issueid, "nzbname": "Book.%s" % issueid, "provider": "prov", **payload}
    if folder is not None:
        folder.mkdir(exist_ok=True)
        payload["nzb_folder"] = str(folder)
    with get_engine().begin() as conn:
        conn.execute(insert(comics).values(ComicID="C%s" % issueid))
        conn.execute(insert(issues).values(IssueID=issueid, ComicID="C%s" % issueid, Status="Snatched"))
        conn.execute(insert(nzblog).values(IssueID=issueid, PROVIDER="prov", NZBName=payload["nzbname"]))
        conn.execute(
            insert(pipeline_journal).values(
                release_key=key,
                stage=stage,
                stage_rank=journal.stage_rank(stage),
                issueid=issueid,
                provider="prov",
                downloader_type=kind,
                hash="h%s" % issueid if kind == "torrent" else None,
                payload_json=json.dumps(payload),
                updated_date="2026-05-17 00:00:0%d" % (int(issueid) % 10),
            )
        )
    return key


def _join():
    for worker in runtime.current().background_workers.snapshot():
        worker.join(20)
        assert not worker.is_alive()


def _stage(key):
    return journal.read_one(key)["stage"]


def _status(issueid):
    with get_engine().connect() as conn:
        return conn.execute(select(issues.c.Status).where(issues.c.IssueID == issueid)).scalar()


class Client:
    """A download client that answers only once ``answer`` is set."""

    def __init__(self, reply="still"):
        self.asked = threading.Event()
        self.answer = threading.Event()
        self.rows = []
        self.reply = reply
        self.probes = {kind: self for kind in ("nzb", "sabnzbd", "nzbget", "torrent")}

    def __call__(self, row):
        self.rows.append(row["release_key"])
        self.asked.set()
        assert self.answer.wait(20)
        return self.reply(row) if callable(self.reply) else self.reply


def test_replay_returns_while_the_client_is_silent_with_everything_else_settled(tmp_path):
    client = Client()
    ddl_probes = []
    client.probes["ddl"] = lambda row: ddl_probes.append(row["release_key"]) or "absent"
    waiting = _add("1")
    torrent = _add("2", kind="torrent")
    reserved = _add("3", stage=journal.RESERVED)
    downloaded = _add("4", stage=journal.DOWNLOADED, folder=tmp_path / "four")
    direct = _add("5", kind="ddl", ddl=True, ddl_id="D5")
    with get_engine().begin() as conn:
        conn.execute(insert(ddl_info).values(ID="D5", issueid="5", status="Failed"))

    try:
        recovery.replay_pipeline(probes=client.probes, background=True)

        # What a new request could be mistaken for is settled before the server starts.
        assert _stage(reserved) == journal.MANUAL_REVIEW
        assert [item["journal_release_key"] for item in runtime.current().pp_queue.queue] == [downloaded]
        assert ddl_probes == [direct] and _stage(direct) == journal.FAILED
        assert client.asked.wait(10)
        assert client.rows == [waiting]
        assert (_stage(waiting), _stage(torrent)) == (journal.SNATCHED, journal.SNATCHED)
    finally:
        client.answer.set()
    _join()
    assert client.rows == [waiting, torrent]
    assert [item["journal_release_key"] for item in runtime.current().nzb_queue.queue] == [waiting]
    assert [item["journal_release_key"] for item in runtime.current().snatched_queue.queue] == [torrent]


def _snapshot():
    with get_engine().connect() as conn:
        rows = conn.execute(select(pipeline_journal).order_by(pipeline_journal.c.release_key)).mappings().all()
        state = conn.execute(select(issues.c.IssueID, issues.c.Status).order_by(issues.c.IssueID)).all()
    return (
        [{k: v for k, v in row.items() if k != "updated_date"} for row in rows],
        [tuple(row) for row in state],
        {name: sorted((dict(item) for item in getattr(runtime.current(), name).queue), key=str) for name in QUEUES},
    )


def test_background_replay_ends_in_the_same_state_as_a_synchronous_one(tmp_path, monkeypatch):
    answers = {
        "1|prov": "still",
        "2|prov": "absent",
        "3|prov": "unreachable",
        "4|prov": "unprobeable",
        "5|prov": {"status": True, "location": str(tmp_path / "five"), "name": "Book.5", "failed": False},
        "6|prov": {"status": "file not found"},
        "7|prov": "still",
    }

    def run(name, background):
        _fresh(monkeypatch, tmp_path / name)
        for issueid in "123456":
            _add(issueid, folder=tmp_path / "five" if issueid == "5" else None)
        _add("7", kind="torrent")
        _add("8", stage=journal.RESERVED)
        _add("9", stage=journal.DOWNLOADED, folder=tmp_path / "nine")
        client = Client(lambda row: answers[row["release_key"]])
        client.answer.set()
        summary = recovery.replay_pipeline(probes=client.probes, background=background)
        _join()
        return summary, _snapshot()

    assert run("async", True) == run("sync", False)


def test_a_download_cancelled_while_its_client_is_asked_stays_cancelled():
    client = Client("absent")
    key = _add("1")
    recovery.replay_pipeline(probes=client.probes, background=True)
    assert client.asked.wait(10)

    cancel_in_flight("journal", release_key=key)
    client.answer.set()
    _join()

    assert _stage(key) == journal.CANCELLED
    # The late "not found" must not put the issue back on the wanted list.
    assert _status("1") == "Snatched"


def test_an_issue_grabbed_again_while_its_old_download_is_asked_about_is_not_re_wanted():
    client = Client("absent")
    _add("1")
    recovery.replay_pipeline(probes=client.probes, background=True)
    assert client.asked.wait(10)

    assert journal.record_transition("1|other", journal.SNATCHED, issueid="1", provider="other")
    client.answer.set()
    _join()

    assert (_status("1"), _stage("1|other")) == ("Snatched", journal.SNATCHED)


def test_a_finished_download_another_worker_claimed_is_not_queued_twice(tmp_path):
    client = Client({"status": True, "location": str(tmp_path), "name": "Book.1", "failed": False})
    key = _add("1", folder=tmp_path / "one")
    recovery.replay_pipeline(probes=client.probes, background=True)
    assert client.asked.wait(10)

    assert journal.record_transition(key, journal.DOWNLOADED)
    client.answer.set()
    _join()

    assert runtime.current().pp_queue.empty()


def test_shutdown_does_not_wait_for_a_client_that_never_answers():
    client = Client("absent")
    first, second = _add("1"), _add("2")
    recovery.replay_pipeline(probes=client.probes, background=True)
    assert client.asked.wait(10)

    [worker] = runtime.current().background_workers.close()
    try:
        worker.join(5)

        assert not worker.is_alive()
        assert MaintenanceController().status().drained
    finally:
        client.answer.set()
    assert client.rows == [first]
    # The abandoned answer changes nothing; the next start asks again.
    assert (_stage(first), _stage(second)) == (journal.SNATCHED, journal.SNATCHED)
    assert _status("1") == "Snatched"


def test_a_finished_download_claimed_at_the_last_moment_is_not_queued_twice(tmp_path, monkeypatch):
    """The Retry button can win the row after the replay has checked it."""
    client = Client({"status": True, "location": str(tmp_path), "name": "Book.1", "failed": False})
    client.answer.set()
    key = _add("1", folder=tmp_path / "one")
    validate = recovery.validate_postprocess_item

    def lose_the_row(item, **kwargs):
        assert journal.record_transition(key, journal.DOWNLOADED)
        return validate(item, **kwargs)

    monkeypatch.setattr(recovery, "validate_postprocess_item", lose_the_row)
    recovery.replay_pipeline(probes=client.probes, background=True)
    _join()

    assert client.rows == [key]
    assert runtime.current().pp_queue.empty()


def test_background_rows_wait_for_maintenance_to_end():
    client = Client()
    client.answer.set()
    key = _add("1")
    controller = MaintenanceController()
    fence = controller.acquire_fence("operator", "run-1", "repair")

    recovery.replay_pipeline(probes=client.probes, background=True)
    assert not client.asked.wait(0.3)

    controller.release_fence("operator", "run-1", fence.epoch)
    _join()
    assert client.rows == [key]
    assert controller.status().drained


def test_maintenance_can_start_while_a_client_is_asked_and_the_answer_waits_for_it():
    client = Client("absent")
    key = _add("1")
    controller = MaintenanceController()
    recovery.replay_pipeline(probes=client.probes, background=True)
    assert client.asked.wait(10)

    # A Mylar3 migration is refused while any lease is open.
    assert controller.status().drained
    fence = controller.acquire_fence("operator", "run-1", "repair")
    client.answer.set()
    [worker] = runtime.current().background_workers.snapshot()
    worker.join(0.5)
    assert _stage(key) == journal.SNATCHED and _status("1") == "Snatched"

    controller.release_fence("operator", "run-1", fence.epoch)
    _join()
    assert _stage(key) == journal.FAILED
    # The answer that arrived during maintenance was dropped, not kept.
    assert client.rows == [key, key]
    assert controller.status().drained


def test_shutdown_does_not_wait_for_maintenance_to_end():
    client = Client()
    key = _add("1")
    MaintenanceController().acquire_fence("operator", "run-1", "repair")
    recovery.replay_pipeline(probes=client.probes, background=True)

    [worker] = runtime.current().background_workers.close()
    worker.join(10)

    assert not worker.is_alive()
    assert client.rows == [] and _stage(key) == journal.SNATCHED
