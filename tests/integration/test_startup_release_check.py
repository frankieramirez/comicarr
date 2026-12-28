#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The real process asks GitHub for the latest release at startup, without waiting for the answer."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BOOT_LIMIT_SECONDS = 90
DEAD_PROXY = "http://127.0.0.1:9"

# Comicarr.py with GitHub's address replaced by a local server.
LAUNCH = """
import runpy, sys
from comicarr.app.system import versioncheck
versioncheck._GITHUB_RELEASES_LATEST = sys.argv.pop(1)
sys.argv[0] = "Comicarr.py"
runpy.run_path("Comicarr.py", run_name="__main__")
"""


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for(condition, process, log):
    deadline = time.monotonic() + BOOT_LIMIT_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        if condition():
            return
        time.sleep(0.1)
    raise AssertionError(log.read_text(encoding="utf-8", errors="replace")[-3000:])


def test_startup_checks_for_a_release_without_delaying_the_web_server(tmp_path):
    asked, web_server_up = [], threading.Event()

    class GitHub(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            web_server_up.wait(BOOT_LIMIT_SECONDS)
            body = json.dumps({"tag_name": "v999.0.0", "body": "Notes"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    github = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
    github.daemon_threads = True
    threading.Thread(target=github.serve_forever, daemon=True).start()

    port = _free_port()
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    for name in ("http_proxy", "https_proxy"):
        env[name] = env[name.upper()] = DEAD_PROXY
    env["no_proxy"] = env["NO_PROXY"] = "127.0.0.1"
    env.pop("DATABASE_URL", None)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    log = tmp_path / "stdout.log"
    args = ["--nolaunch", "--noweekly", "--datadir", str(tmp_path), "--port", str(port)]
    latest = "http://127.0.0.1:%d/releases/latest" % github.server_port
    with open(log, "wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-c", LAUNCH, latest, *args], cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT
        )

    def answers():
        try:
            return direct.open("http://127.0.0.1:%d/api/health" % port, timeout=5).status == 200
        except OSError:
            return False

    try:
        _wait_for(answers, process, log)
        _wait_for(lambda: asked, process, log)
        web_server_up.set()
        _wait_for(lambda: b"Latest release is 999.0.0" in log.read_bytes(), process, log)
        assert asked == ["/releases/latest"]
    finally:
        web_server_up.set()
        process.kill()
        process.wait(30)
        github.shutdown()
        github.server_close()
