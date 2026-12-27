#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The real process answers HTTP while every outside service accepts and never replies."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert

from comicarr.app.core.schema import upgrade_database
from comicarr.app.core.tables import pipeline_journal
from comicarr.app.downloads import journal

ROOT = Path(__file__).resolve().parents[2]
BOOT_LIMIT_SECONDS = 90


@pytest.fixture
def silent_service():
    """A listener whose backlog takes connections that nothing ever answers."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)
        yield "http://127.0.0.1:%d" % listener.getsockname()[1], listener


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _seed_open_downloads(database, count):
    """Unfinished SABnzbd downloads; each one unanswered holds a start for 30 seconds."""
    engine = create_engine("sqlite:///%s" % database)
    upgrade_database(engine)
    with engine.begin() as conn:
        for number in range(count):
            conn.execute(
                insert(pipeline_journal).values(
                    release_key="%s|prov" % number,
                    stage=journal.SNATCHED,
                    stage_rank=journal.stage_rank(journal.SNATCHED),
                    issueid=str(number),
                    provider="prov",
                    downloader_type="sabnzbd",
                    payload_json=json.dumps({"nzo_id": "SABnzbd_nzo_%s" % number, "route": "sabnzbd"}),
                    updated_date="2026-01-01 00:00:00",
                )
            )
    engine.dispose()


def test_the_web_server_starts_while_outside_services_hang(silent_service, tmp_path):
    silent, listener = silent_service
    port = _free_port()
    _seed_open_downloads(tmp_path / "comicarr.db", 4)
    (tmp_path / "config.ini").write_text(
        "[Client]\nnzb_downloader = 0\n\n[SABnzbd]\nsab_host = %s\nsab_apikey = %s\n" % (silent, "k" * 32),
        encoding="utf-8",
    )
    proxies = {name: silent for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY")}
    env = {**os.environ, **proxies, "PYTHONPATH": str(ROOT)}
    env.pop("DATABASE_URL", None)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    log = tmp_path / "stdout.log"
    with open(log, "wb") as output:
        process = subprocess.Popen(
            [
                sys.executable,
                "Comicarr.py",
                "--nolaunch",
                "--noweekly",
                "--datadir",
                str(tmp_path),
                "--port",
                str(port),
            ],
            cwd=ROOT,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        status = None
        deadline = time.monotonic() + BOOT_LIMIT_SECONDS
        while status is None and time.monotonic() < deadline and process.poll() is None:
            try:
                status = direct.open("http://127.0.0.1:%d/api/health" % port, timeout=5).status
            except OSError:
                time.sleep(0.1)
        assert status == 200, log.read_text(encoding="utf-8", errors="replace")[-3000:]

        assert log.read_text(encoding="utf-8", errors="replace").count("no answer from its download client yet") == 4

        # Both start-up requests were sent and are still waiting.
        asked = set()
        listener.settimeout(20)
        while asked != {"imprints", "sab"}:
            connection, _address = listener.accept()
            with connection:
                connection.settimeout(20)
                asked.add("sab" if b"mode=version" in connection.recv(4096) else "imprints")
    finally:
        process.kill()
        process.wait(30)
