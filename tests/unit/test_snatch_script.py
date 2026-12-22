#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The on-snatch script's environment is a contract with scripts operators already run."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import snatch_script

_SNATCH = {
    "nzbinfo": {"id": "abc", "nzbname": "Saga.001", "link": "http://x/abc", "nzbpath": "/tmp/abc.nzb"},
    "comicinfo": {
        "comicname": "Saga",
        "volume": "2012",
        "comicid": "4050-1",
        "issueid": None,
        "issuearcid": None,
        "issuenumber": 1,
        "seriesyear": "2012",
        "issuedate": "2012-03-14",
    },
    "provider": "newznab",
    "method": "nzb",
    "clientmode": "sabnzbd",
    "pack": False,
}


def _config(path):
    return SimpleNamespace(SNATCH_SCRIPT=str(path), SNATCH_SHELL_LOCATION=None)


@pytest.fixture
def script(tmp_path, monkeypatch):
    path = tmp_path / "snatched.sh"
    out = tmp_path / "env.txt"
    path.write_text("#!/bin/sh\nenv | grep ^comicarr_ | sort > %s\n" % out)
    monkeypatch.setattr(runtime.current(), "config", _config(path))
    return out


def test_the_script_receives_the_snatch(script):
    assert snatch_script.run_snatch_script(_SNATCH) is True

    seen = dict(line.split("=", 1) for line in script.read_text().splitlines())
    assert seen == {
        "comicarr_client": "sabnzbd",
        "comicarr_comicid": "4050-1",
        "comicarr_comicname": "Saga",
        "comicarr_comicvolume": "2012",
        "comicarr_issuearcid": "None",
        "comicarr_issuedate": "2012-03-14",
        "comicarr_issueid": "None",
        "comicarr_issuenumber": "1",
        "comicarr_method": "nzb",
        "comicarr_release_id": "abc",
        "comicarr_release_link": "http://x/abc",
        "comicarr_release_nzbname": "Saga.001",
        "comicarr_release_nzbpath": "/tmp/abc.nzb",
        "comicarr_release_pack": "False",
        "comicarr_release_provider": "newznab",
        "comicarr_seriesyear": "2012",
    }


def test_a_script_that_cannot_start_is_reported(monkeypatch, tmp_path):
    path = tmp_path / "snatched.sh"
    path.write_text("#!/no/such/shell\n")
    monkeypatch.setattr(runtime.current(), "config", _config(path))

    assert snatch_script.run_snatch_script(_SNATCH) is False
