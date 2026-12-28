#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Removing jobs from SABnzbd history must not cancel or delete live jobs.

SABnzbd's ``mode=history&name=delete`` cancels a job that is still queued for
post-processing, and with ``del_files=1`` it also deletes that job's data.
"""

import types
from unittest.mock import MagicMock

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import sabnzbd


@pytest.fixture
def sab_config(monkeypatch):
    config = types.SimpleNamespace(
        SAB_HOST="http://sab.local:8080",
        SAB_APIKEY="sab-key",
        SAB_VERIFY=False,
        SAB_CATEGORY="comics",
        SAB_VERSION="4.5.0",
        SAB_MOVING_DELAY=0,
        SAB_REMOVE_COMPLETED=True,
        SAB_REMOVE_FAILED=True,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(sabnzbd.time, "sleep", lambda _s: None)
    return config


def _history(status):
    response = MagicMock()
    response.json.return_value = {
        "history": {
            "slots": [
                {
                    "nzo_id": "SABnzbd_nzo_abc123",
                    "status": status,
                    "script": "None",
                    "storage": "",
                    "bytes": "1000",
                }
            ]
        }
    }
    return response


def _removal():
    response = MagicMock()
    response.json.return_value = {"status": True}
    return response


@pytest.mark.parametrize("status", ["Completed", "Queued"])
def test_removing_a_job_that_did_not_fail_keeps_its_files(sab_config, monkeypatch, status):
    get = MagicMock(return_value=_removal())
    monkeypatch.setattr(sabnzbd.requests, "get", get)

    sabnzbd.SABnzbd({}).remove_history("SABnzbd_nzo_abc123", status)

    params = get.call_args.kwargs["params"]
    assert params["name"] == "delete"
    assert "del_files" not in params


def test_removing_a_failed_job_deletes_its_files_when_configured(sab_config, monkeypatch):
    get = MagicMock(return_value=_removal())
    monkeypatch.setattr(sabnzbd.requests, "get", get)

    sabnzbd.SABnzbd({}).remove_history("SABnzbd_nzo_abc123", "Failed")

    assert get.call_args.kwargs["params"]["del_files"] == 1


@pytest.mark.parametrize("status", ["Queued", "Extracting", "Repairing", "Verifying"])
def test_a_job_still_processing_after_the_wait_is_left_in_sab(sab_config, monkeypatch, status):
    get = MagicMock(return_value=_history(status))
    monkeypatch.setattr(sabnzbd.requests, "get", get)
    nzbinfo = {"nzo_id": "SABnzbd_nzo_abc123", "issueid": "1", "comicid": "2", "download_info": {}}

    result = sabnzbd.SABnzbd({}).historycheck(nzbinfo, roundtwo=True)

    assert result == {"failed": False, "status": "unhandled status of: %s" % status}
    assert all(c.kwargs["params"].get("name") != "delete" for c in get.call_args_list)


def test_queuecheck_true_when_nzo_id_is_in_active_queue(sab_config, monkeypatch):
    response = MagicMock()
    response.json.return_value = {"queue": {"slots": [{"nzo_id": "SABnzbd_nzo_abc123", "status": "Downloading"}]}}
    get = MagicMock(return_value=response)
    monkeypatch.setattr(sabnzbd.requests, "get", get)

    assert sabnzbd.SABnzbd({}).queuecheck("SABnzbd_nzo_abc123") is True
    params = get.call_args.kwargs["params"]
    assert params["mode"] == "queue"
    assert params["nzo_ids"] == "SABnzbd_nzo_abc123"
    assert params["category"] == "comics"


def test_queuecheck_omits_category_when_ignore_category(sab_config, monkeypatch):
    response = MagicMock()
    response.json.return_value = {"queue": {"slots": [{"nzo_id": "SABnzbd_nzo_abc123", "status": "Downloading"}]}}
    get = MagicMock(return_value=response)
    monkeypatch.setattr(sabnzbd.requests, "get", get)

    assert sabnzbd.SABnzbd({}).queuecheck("SABnzbd_nzo_abc123", ignore_category=True) is True
    params = get.call_args.kwargs["params"]
    assert "category" not in params


def test_historycheck_sends_configured_category_by_default(sab_config, monkeypatch):
    get = MagicMock(return_value=_history("Queued"))
    monkeypatch.setattr(sabnzbd.requests, "get", get)
    nzbinfo = {"nzo_id": "SABnzbd_nzo_abc123", "issueid": "1", "comicid": "2", "download_info": {}}

    sabnzbd.SABnzbd({}).historycheck(nzbinfo, roundtwo=True)

    assert get.call_args.kwargs["params"]["category"] == "comics"


def test_historycheck_omits_category_when_ignore_category(sab_config, monkeypatch):
    get = MagicMock(return_value=_history("Queued"))
    monkeypatch.setattr(sabnzbd.requests, "get", get)
    nzbinfo = {"nzo_id": "SABnzbd_nzo_abc123", "issueid": "1", "comicid": "2", "download_info": {}}

    sabnzbd.SABnzbd({}).historycheck(nzbinfo, roundtwo=True, ignore_category=True)

    assert "category" not in get.call_args.kwargs["params"]


def test_historycheck_retries_without_category_when_the_filter_hides_the_job(sab_config, monkeypatch, tmp_path):
    """A completed job moved out of SAB_CATEGORY is invisible to the filtered
    history call. The live monitor must look again without that filter (#1129).
    """
    archive = tmp_path / "Absolute.Superman.013.cbr"
    archive.write_bytes(b"comic")
    sab_config.SAB_REMOVE_COMPLETED = False
    empty = MagicMock()
    empty.json.return_value = {"history": {"slots": []}}
    found = MagicMock()
    found.json.return_value = {
        "history": {
            "slots": [
                {
                    "nzo_id": "SABnzbd_nzo_abc123",
                    "status": "Completed",
                    "script": "None",
                    "storage": str(archive),
                    "nzb_name": "Absolute.Superman.013.nzb",
                    "bytes": "1000",
                }
            ]
        }
    }
    get = MagicMock(side_effect=[empty, found])
    monkeypatch.setattr(sabnzbd.requests, "get", get)
    nzbinfo = {"nzo_id": "SABnzbd_nzo_abc123", "issueid": "1", "comicid": "2", "download_info": {}}

    result = sabnzbd.SABnzbd({}).historycheck(nzbinfo)

    assert result["status"] is True
    assert result["location"] == str(tmp_path)
    assert get.call_args_list[0].kwargs["params"]["category"] == "comics"
    assert "category" not in get.call_args_list[1].kwargs["params"]


def test_historycheck_matches_a_completed_job_by_release_name(sab_config, monkeypatch, tmp_path):
    """Rows reconstructed without nzo_id can still be the completed archive."""
    archive = tmp_path / "Absolute Superman 013.cbr"
    archive.write_bytes(b"comic")
    sab_config.SAB_REMOVE_COMPLETED = False
    empty = MagicMock()
    empty.json.return_value = {"history": {"slots": []}}
    named = MagicMock()
    named.json.return_value = {
        "history": {
            "slots": [
                {
                    "nzo_id": "SABnzbd_nzo_real",
                    "status": "Completed",
                    "script": "None",
                    "storage": str(archive),
                    "nzb_name": "Absolute.Superman.013.nzb",
                }
            ]
        }
    }
    found = MagicMock()
    found.json.return_value = named.json.return_value
    recent = MagicMock()
    recent.json.return_value = named.json.return_value
    # nzo_id lookup, name search, recent-history listing, then the re-probe.
    get = MagicMock(side_effect=[empty, named, recent, found])
    monkeypatch.setattr(sabnzbd.requests, "get", get)
    nzbinfo = {
        "nzo_id": "missing-id",
        "nzbname": "Absolute.Superman.013.nzb",
        "issueid": "13",
        "comicid": "2",
        "download_info": {},
    }

    result = sabnzbd.SABnzbd({}).historycheck(nzbinfo, ignore_category=True)

    assert result["status"] is True
    assert result["name"] == "Absolute Superman 013.cbr"
    assert get.call_args_list[3].kwargs["params"]["nzo_ids"] == "SABnzbd_nzo_real"


def test_historycheck_preserves_ignore_category_across_recursion(sab_config, monkeypatch):
    empty = MagicMock()
    empty.json.return_value = {"history": {"slots": []}}
    get = MagicMock(side_effect=[empty, _history("Queued")])
    monkeypatch.setattr(sabnzbd.requests, "get", get)
    nzbinfo = {"nzo_id": "SABnzbd_nzo_abc123", "issueid": "1", "comicid": "2", "download_info": {}}

    result = sabnzbd.SABnzbd({}).historycheck(nzbinfo, ignore_category=True)

    assert result == {"failed": False, "status": "unhandled status of: Queued"}
    assert get.call_count == 2
    for call in get.call_args_list:
        assert "category" not in call.kwargs["params"]


def test_queuecheck_false_when_nzo_id_is_not_in_queue(sab_config, monkeypatch):
    response = MagicMock()
    response.json.return_value = {"queue": {"slots": []}}
    monkeypatch.setattr(sabnzbd.requests, "get", MagicMock(return_value=response))

    assert sabnzbd.SABnzbd({}).queuecheck("SABnzbd_nzo_abc123") is False


@pytest.mark.parametrize(
    "status, remove_completed, remove_failed, removed",
    [
        ("Failed", True, False, False),
        ("Failed", False, True, True),
        ("Completed", True, False, True),
        ("Completed", False, True, False),
    ],
)
def test_each_setting_removes_only_its_own_kind_of_job(
    sab_config, monkeypatch, status, remove_completed, remove_failed, removed
):
    """#1788: a failed job was removed when only completed ones should be."""
    sab_config.SAB_REMOVE_COMPLETED = remove_completed
    sab_config.SAB_REMOVE_FAILED = remove_failed
    get = MagicMock(return_value=_removal())
    monkeypatch.setattr(sabnzbd.requests, "get", get)

    sabnzbd.SABnzbd({}).remove_history("SABnzbd_nzo_abc123", status)

    assert get.called is removed
