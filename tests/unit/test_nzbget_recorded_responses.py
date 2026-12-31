#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""comicarr/app/downloads/nzbget.py against responses recorded from a real NZBGet.

These run Comicarr's NZBGet calls against ``FakeNzbget``, whose answers come
from ``tests/fixtures/nzbget/``, so a field NZBGet renamed or a status it
reports differently shows up here.
"""

import xmlrpc.client
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import nzbget, recovery_classify, retired_scripts
from comicarr.app.system import connections
from tests.fakes import pipeline
from tests.fakes.nzbget import FakeNzbget


@pytest.fixture
def nzb(monkeypatch, tmp_path):
    fake = FakeNzbget().install(monkeypatch)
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
        ),
        raising=False,
    )
    monkeypatch.setattr(runtime.current(), "use_nzbget", True, raising=False)
    monkeypatch.setattr(runtime.current(), "use_sabnzbd", False, raising=False)
    fake.nzb = pipeline.cached_nzb(tmp_path)
    return fake


def _send(nzb, path=None):
    return nzbget.NZBGet().sender(str(path or nzb.nzb))


def _monitor_item(nzbid):
    return {"NZBID": nzbid, "issueid": pipeline.ISSUE_ID, "comicid": pipeline.COMIC_ID, "download_info": {}}


def test_append_returns_the_nzbid_nzbget_assigned(nzb):
    response = _send(nzb)

    [nzbid] = nzb.jobs
    assert response == {"status": True, "NZBID": nzbid}
    [append] = [call for call in nzb.calls if call["method"] == "append"]
    assert append["params"][2] == "comics"
    assert nzb.jobs[nzbid]["name"] == pipeline.RELEASE


def test_processor_reports_the_job_once_it_reaches_history(nzb):
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.start(nzbid, polls=1)

    assert nzbget.NZBGet().processor(_monitor_item(nzbid))["status"] == nzbget.STILL_DOWNLOADING
    assert nzbget.NZBGet().processor(_monitor_item(nzbid))["status"] == "file not found"
    nzb.forget(nzbid)
    assert nzbget.NZBGet().historycheck(_monitor_item(nzbid)) == {"status": False}


def test_history_dest_dir_is_mapped_into_nzbget_directory(nzb, monkeypatch, tmp_path):
    local = tmp_path / "nzbget" / "completed"
    monkeypatch.setattr(runtime.current().config, "NZBGET_DIRECTORY", str(local))
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)

    found = nzbget.NZBGet().historycheck(_monitor_item(nzbid))

    assert nzb.remote_dest(nzbid) == "/config/completed/comics/%s" % pipeline.RELEASE
    assert found["status"] is True and found["failed"] is False
    assert str(found["location"]) == str(local / "comics" / pipeline.RELEASE)


def test_history_dest_dir_is_used_as_is_when_comicarr_can_see_it(nzb, tmp_path):
    shared = tmp_path / "shared"
    nzb.main_dir = str(shared)
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    folder = shared / "completed" / "comics" / pipeline.RELEASE
    folder.mkdir(parents=True)

    found = nzbget.NZBGet().historycheck(_monitor_item(nzbid))

    assert found["location"] == str(folder)
    assert found["name"] == pipeline.RELEASE


@pytest.mark.parametrize("script", ["ComicRN.py", "nzbToMylar.py"])
def test_a_download_whose_retired_script_failed_is_still_handled(nzb, tmp_path, monkeypatch, script):
    """#1615: the script cannot reach Comicarr, so its failure is not the download's."""
    monkeypatch.setattr(runtime.current(), "retired_scripts_seen", set(), raising=False)
    shared = tmp_path / "shared"
    nzb.main_dir = str(shared)
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    nzb.script_failed(nzbid, script)
    folder = shared / "completed" / "comics" / pipeline.RELEASE
    folder.mkdir(parents=True)

    found = nzbget.NZBGet().historycheck(_monitor_item(nzbid))

    assert found["status"] is True and found["failed"] is False
    assert found["location"] == str(folder)
    assert retired_scripts.seen() is True


def test_another_failed_script_still_hides_the_download(nzb, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "retired_scripts_seen", set(), raising=False)
    shared = tmp_path / "shared"
    nzb.main_dir = str(shared)
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    nzb.script_failed(nzbid, "MyOwnMover.py")
    (shared / "completed" / "comics" / pipeline.RELEASE).mkdir(parents=True)

    found = nzbget.NZBGet().historycheck(_monitor_item(nzbid))

    assert found == {"status": "file not found", "failed": False}
    assert retired_scripts.seen() is False


def _failed(nzb, how):
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.fail(nzbid, how)
    return nzbget.NZBGet().historycheck(_monitor_item(nzbid))


def test_par_failure_is_a_failed_download(nzb):
    found = _failed(nzb, "par")

    assert found["status"] is True and found["failed"] is True
    assert found["name"] == pipeline.RELEASE
    assert found["fail_cause"] == "par"


def test_unpack_failure_is_a_failed_download(nzb):
    found = _failed(nzb, "unpack")

    assert found["status"] is True and found["failed"] is True
    assert found["name"] == pipeline.RELEASE
    assert found["fail_cause"] == "unpack"


def test_health_failure_is_a_failed_download(nzb):
    found = _failed(nzb, "health")

    assert found["status"] is True and found["failed"] is True
    assert found["name"] == pipeline.RELEASE
    assert found["fail_cause"] == "health"


@pytest.mark.parametrize(
    ("status", "cause"),
    [
        ("FAILURE/PAR", "par"),
        ("FAILURE/UNPACK", "unpack"),
        ("FAILURE/HEALTH", "health"),
        ("FAILURE", None),
        ("SUCCESS/ALL", None),
        ("FAILURE/BAD:CAUSE", None),
        (None, None),
    ],
)
def test_failure_cause_names_what_nzbget_says_failed(status, cause):
    assert nzbget.failure_cause(status) == cause


def test_restart_probe_finds_a_finished_job_in_history(nzb, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.current().config, "NZBGET_DIRECTORY", str(tmp_path))
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)

    probed = recovery_classify._nzbget_history({"release_key": "k"}, payload={"NZBID": nzbid})

    assert probed["status"] is True and probed["failed"] is False
    assert probed["name"] == pipeline.RELEASE


def test_restart_probe_finds_the_job_from_the_saved_handoff(nzb, monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.current().config, "NZBGET_DIRECTORY", str(tmp_path))
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    # handoff.record_acceptance saves the identity the client returned with str().
    saved = {"route": "nzbget", "client": "nzbget", "NZBID": str(nzbid)}

    probed = recovery_classify._nzbget_history({"release_key": "k"}, payload=saved)

    assert probed["status"] is True


def test_wrong_password_upload_is_not_an_acceptance(nzb, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "NZBGET_PASSWORD", "a-stale-password")

    assert _send(nzb) == {"status": False}
    assert nzb.jobs == {}


def test_wrong_password_probe_is_reported_as_rejected(nzb, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "NZBGET_PASSWORD", "a-stale-password")

    probe = connections._probe_nzbget(runtime.current().config)

    assert probe.ok is False
    assert probe.result == "NZBGet rejected the username or password"
    with pytest.raises(xmlrpc.client.ProtocolError) as raised:
        nzbget.NZBGet().historycheck(_monitor_item(1))
    assert raised.value.errcode == 401


def test_right_password_probe_reports_the_version(nzb):
    probe = connections._probe_nzbget(runtime.current().config)

    assert probe.ok is True
    assert probe.version == "26.3"


class _QueueOnly:
    """An NZBGet whose queue keeps one job forever (paused or crawling)."""

    def __init__(self, status):
        self.status = status
        self.polls = 0

    def listgroups(self):
        self.polls += 1
        return [
            {
                "NZBID": 7,
                "Status": self.status,
                "NZBName": "job",
                "FileSizeMB": 10,
                "RemainingSizeMB": 5,
                "Health": 1000,
                "DestDir": "/tmp/job",
            }
        ]


def _stuck_processor(status):
    client = nzbget.NZBGet.__new__(nzbget.NZBGet)
    client.server = _QueueOnly(status)
    return client


@pytest.mark.parametrize("status", ["PAUSED", "DOWNLOADING"])
def test_an_unfinished_job_is_checked_once_and_handed_back(status):
    client = _stuck_processor(status)

    assert client.processor(_monitor_item(7)) == {
        "status": nzbget.STILL_DOWNLOADING,
        "failed": False,
        "unfinished": {"7"},
    }
    assert client.server.polls == 1


def test_monitor_requeues_a_still_downloading_job_at_the_back(monkeypatch):
    import queue as queue_module

    from comicarr.app.downloads import service as downloads_service

    nzb_queue = queue_module.Queue()
    monkeypatch.setattr(runtime.current(), "nzb_queue", nzb_queue, raising=False)
    monkeypatch.setattr("comicarr.app.downloads.service.pacing.stopped_within", lambda _seconds: False)
    item = _monitor_item(7)

    downloads_service._cdh_monitor_owned(nzb_queue, item, {"status": nzbget.STILL_DOWNLOADING, "failed": False})

    assert nzb_queue.get_nowait() is item


def test_a_host_without_a_protocol_refuses_the_hand_off(nzb, capture_logs):
    """#1904"""
    runtime.current().config.NZBGET_HOST = "nzbget.example"

    assert nzbget.submit(str(nzb.nzb)) == {"status": False}
    assert "must start with http:// or https://" in capture_logs.text


def _ended(nzb, tmp_path, status, *, announced=44, fetched=40):
    """What Comicarr makes of a job with this history status, its folder in place."""
    nzb.main_dir = str(tmp_path)
    _send(nzb)
    [nzbid] = nzb.jobs
    nzb.complete(nzbid)
    (tmp_path / "completed" / "comics" / pipeline.RELEASE).mkdir(parents=True)
    client = nzbget.NZBGet()
    [entry] = client.server.history(True)
    entry.update(Status=status, FileSizeMB=announced, DownloadedSizeMB=fetched)
    client.server = SimpleNamespace(history=lambda _hidden: [entry])
    return client.historycheck(_monitor_item(nzbid))


@pytest.mark.parametrize("status", ["SUCCESS/ALL", "SUCCESS/UNPACK", "SUCCESS/PAR", "SUCCESS/HEALTH"])
def test_repair_files_left_on_the_server_do_not_hide_a_good_download(nzb, tmp_path, status):
    """FileSizeMB counts every file of the NZB, DownloadedSizeMB only what NZBGet fetched."""
    found = _ended(nzb, tmp_path, status)

    assert found["status"] is True and found["failed"] is False
    assert found["location"] == str(tmp_path / "completed" / "comics" / pipeline.RELEASE)


@pytest.mark.parametrize(
    "status",
    ["WARNING/HEALTH", "WARNING/DAMAGED", "WARNING/REPAIRABLE", "WARNING/PASSWORD", "WARNING/SPACE", "WARNING/SCRIPT"]
    # Marked by hand: NZBGet checked nothing, so the size still has a say.
    + ["SUCCESS/GOOD", "SUCCESS/MARK"],
)
def test_what_nzbget_did_not_find_whole_is_still_refused(nzb, tmp_path, status):
    assert _ended(nzb, tmp_path, status) == {"status": "file not found", "failed": False}


def test_a_download_marked_good_by_hand_is_taken_at_its_full_size(nzb, tmp_path):
    assert _ended(nzb, tmp_path, "SUCCESS/GOOD", fetched=44)["status"] is True
