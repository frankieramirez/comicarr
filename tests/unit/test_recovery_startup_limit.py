#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A start waits a limited time for download clients; the in-flight sweep asks the rest."""

import json
import queue
import threading
import time
import types

import pytest
from sqlalchemy import insert, select

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.activity.service import cancel_in_flight
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, ddl_info, issues, metadata, nzblog, pipeline_journal
from comicarr.app.downloads import inflight_sweep, journal, recovery, recovery_classify

QUEUES = ("pp_queue", "snatched_queue", "nzb_queue", "ddl_queue")


@pytest.fixture(autouse=True)
def ctx(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config = types.SimpleNamespace(
        HIGHCOUNT=0,
        SAB_APIKEY="k",
        SAB_HOST="http://sab.invalid",
        MANUAL_PP_FOLDER=str(tmp_path),
        POST_PROCESSING=True,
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
    yield ctx
    shutdown_engine()


def _fresh(monkeypatch, folder):
    folder.mkdir()
    shutdown_engine()
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(folder))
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


def _stage(key):
    return journal.read_one(key)["stage"]


def _status(issueid):
    with get_engine().connect() as conn:
        return conn.execute(select(issues.c.Status).where(issues.c.IssueID == issueid)).scalar()


class Client:
    """A download client; ``answer`` cleared makes it silent."""

    def __init__(self, monkeypatch, reply="still"):
        self.asked = threading.Event()
        self.answer = threading.Event()
        self.answer.set()
        self.rows = []
        self.reply = reply
        for kind in ("nzb", "sabnzbd", "nzbget", "torrent"):
            monkeypatch.setitem(recovery_classify._DEFAULT_PROBES, kind, self)

    def __call__(self, row, **_kwargs):
        self.rows.append(row["release_key"])
        self.asked.set()
        assert self.answer.wait(20)
        return self.reply(row) if callable(self.reply) else self.reply


def _queued(name):
    return [item["journal_release_key"] for item in getattr(runtime.current(), name).queue]


def test_a_silent_client_is_waited_for_once_and_everything_else_is_settled(tmp_path, monkeypatch):
    client = Client(monkeypatch)
    client.answer.clear()
    ddl_probes = []
    monkeypatch.setitem(
        recovery_classify._DEFAULT_PROBES, "ddl", lambda row, **kw: ddl_probes.append(row["release_key"]) or "absent"
    )
    waiting = _add("1")
    torrent = _add("2", kind="torrent")
    reserved = _add("3", stage=journal.RESERVED)
    downloaded = _add("4", stage=journal.DOWNLOADED, folder=tmp_path / "four")
    direct = _add("5", kind="ddl", ddl=True, ddl_id="D5")
    with get_engine().begin() as conn:
        conn.execute(insert(ddl_info).values(ID="D5", issueid="5", status="Failed"))

    try:
        started = time.monotonic()
        summary = recovery.replay_pipeline(client_seconds=0.3)
        assert time.monotonic() - started < 10

        assert summary["actions"]["client-not-answered"] == 2
        assert client.rows == [waiting]
        assert (_stage(waiting), _stage(torrent)) == (journal.SNATCHED, journal.SNATCHED)
        assert _stage(reserved) == journal.MANUAL_REVIEW
        assert _queued("pp_queue") == [downloaded]
        assert ddl_probes == [direct] and _stage(direct) == journal.FAILED
    finally:
        client.answer.set()

    # The late answer was dropped; the sweep asks again and hands both to their monitors.
    assert _queued("nzb_queue") == _queued("snatched_queue") == []
    assert inflight_sweep.sweep()["rechecked"] == 2
    assert client.rows == [waiting, waiting, torrent]
    assert (_queued("nzb_queue"), _queued("snatched_queue")) == ([waiting], [torrent])


def test_a_flagged_download_that_changes_during_the_question_stays_flagged(monkeypatch):
    key = _add("1", kind="torrent", **{recovery.RECHECK_FLAG: True})
    note = [{"handoff_detail": "noted"}]

    def answer(_row):
        journal.record_transition(key, journal.SNATCHED, payload=note.pop() if note else {})
        return "still"

    Client(monkeypatch, answer)
    assert recovery.replay_pipeline(client_seconds=60)["actions"] == {"skip-changed": 1}
    assert _queued("snatched_queue") == []

    assert inflight_sweep.sweep()["rechecked"] == 1
    assert inflight_sweep.sweep()["rechecked"] == 0
    assert _queued("snatched_queue") == [key]


def _snapshot():
    with get_engine().connect() as conn:
        rows = conn.execute(select(pipeline_journal).order_by(pipeline_journal.c.release_key)).mappings().all()
        state = conn.execute(select(issues.c.IssueID, issues.c.Status).order_by(issues.c.IssueID)).all()
    journal_rows = [{k: v for k, v in row.items() if k != "updated_date"} for row in rows]
    for row in journal_rows:
        row["payload_json"] = {k: v for k, v in json.loads(row["payload_json"]).items() if k != recovery.RECHECK_FLAG}
    return (
        journal_rows,
        [tuple(row) for row in state],
        {name: sorted((dict(item) for item in getattr(runtime.current(), name).queue), key=str) for name in QUEUES},
    )


def test_every_client_answer_ends_in_the_same_state_with_and_without_the_limit(tmp_path, monkeypatch):
    answers = {
        "1|prov": "still",
        "2|prov": "absent",
        "3|prov": "unreachable",
        "4|prov": "unprobeable",
        "5|prov": {"status": True, "location": str(tmp_path / "five"), "name": "Book.5", "failed": False},
        "6|prov": {"status": "file not found"},
        "7|prov": "still",
    }

    def run(name, client_seconds, sweep=False):
        _fresh(monkeypatch, tmp_path / name)
        for issueid in "123456":
            _add(issueid, folder=tmp_path / "five" if issueid == "5" else None)
        _add("7", kind="torrent")
        _add("8", stage=journal.RESERVED)
        _add("9", stage=journal.DOWNLOADED, folder=tmp_path / "nine")
        client = Client(monkeypatch, lambda row: answers[row["release_key"]])
        recovery.replay_pipeline(client_seconds=client_seconds)
        if sweep:
            assert client.rows == []
            inflight_sweep.sweep()
        return _snapshot()

    unlimited = run("unlimited", None)
    assert run("limited", 60) == unlimited
    assert run("left-to-the-sweep", 0, sweep=True) == unlimited


@pytest.mark.parametrize(
    "reply, change, stage, status",
    [
        # Stop itself puts the issue back on the wanted list.
        ("absent", lambda key: cancel_in_flight("journal", release_key=key), journal.CANCELLED, "Wanted"),
        ("absent", lambda key: journal.record_transition(key, journal.DOWNLOADED), journal.DOWNLOADED, "Snatched"),
        ("complete", lambda key: journal.record_transition(key, journal.DOWNLOADED), journal.DOWNLOADED, "Snatched"),
    ],
)
def test_a_late_answer_does_not_touch_a_download_that_changed_meanwhile(
    tmp_path, monkeypatch, reply, change, stage, status
):
    key = _add("1", folder=tmp_path / "one")

    def answer(_row):
        change(key)
        return reply

    Client(monkeypatch, answer)
    recovery.recheck(journal.read_one(key))

    assert _stage(key) == stage
    # A late "not found" must not put the issue back on the wanted list.
    assert _status("1") == status
    assert _queued("pp_queue") == []


def test_a_finished_download_claimed_at_the_last_moment_is_not_queued_twice(tmp_path, monkeypatch):
    """The Retry button can win the row after the sweep has checked it."""
    Client(monkeypatch, {"status": True, "location": str(tmp_path), "name": "Book.1", "failed": False})
    key = _add("1", folder=tmp_path / "one")
    validate = recovery.validate_postprocess_item

    def lose_the_row(item, **kwargs):
        assert journal.record_transition(key, journal.DOWNLOADED)
        return validate(item, **kwargs)

    monkeypatch.setattr(recovery, "validate_postprocess_item", lose_the_row)
    recovery.recheck(journal.read_one(key))

    assert _queued("pp_queue") == []


def test_the_sweep_leaves_a_flagged_download_that_retry_already_queued(tmp_path, monkeypatch):
    client = Client(monkeypatch)
    key = _add("1", folder=tmp_path / "one")
    recovery.replay_pipeline(client_seconds=0)
    assert journal.record_transition(key, journal.DOWNLOADED)

    assert inflight_sweep.sweep()["rechecked"] == 0
    assert client.rows == _queued("pp_queue") == []
