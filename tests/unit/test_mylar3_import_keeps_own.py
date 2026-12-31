#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A Mylar3 import leaves the way into Comicarr alone and never passes off a bad source as an empty library."""

import base64
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.system import migration, service

OWN_KEY = "b" * 32
MYLAR_KEY = "a" * 32


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path / "own"), raising=False)


def _mylar_secret(value):
    """A secret as Mylar3 stores it with encrypt_passwords on."""
    return "^~$z$" + base64.b64encode(value.encode() + b"saltsalt").decode()


def _source(folder, api_key=None, api_enabled=True):
    folder.mkdir(parents=True)
    (folder / "config.ini").write_text(
        "[General]\nencrypt_passwords = True\nsecure_dir = /gone/.secure\nannuals_on = True\n"
        "[Interface]\nhttp_port = 8091\nhttp_host = 192.0.2.10\nhttp_root = /mylar\nenable_https = True\n"
        "https_cert = /gone/server.crt\nhttps_key = /gone/server.key\n"
        "http_username = mylaruser\nhttp_password = %s\nauthentication = 1\n"
        "[Client]\nnzb_downloader = 0\n[SABnzbd]\nsab_host = http://127.0.0.1:1\nsab_apikey = %s\n"
        "[API]\napi_enabled = %s\napi_key = %s\n"
        % (_mylar_secret("mylarpass"), _mylar_secret("sabkey"), api_enabled, _mylar_secret(api_key or MYLAR_KEY))
    )
    with closing(sqlite3.connect(folder / "mylar.db")) as conn, conn:
        conn.execute("CREATE TABLE comics (ComicID TEXT, ComicName TEXT)")
        conn.execute("CREATE TABLE issues (IssueID TEXT, ComicID TEXT)")
        conn.execute("INSERT INTO comics VALUES ('1', 'Saga')")
    return folder


def _own_install(folder):
    folder.mkdir()
    (folder / "config.ini").write_text(
        "[Interface]\nhttp_port = 8095\nhttp_username = owner\nhttp_password = $2b$04$own\n[API]\napi_key = %s\n"
        % OWN_KEY
    )
    return folder


def _run(data_dir, code, *args):
    """Run ``code`` in a process that started like the app does, and return the JSON it prints last."""
    script = """
import json, sys
from comicarr.app.acquisition.maintenance import MaintenanceController, get_reconciliation_status, set_reconciliation_state
from comicarr.app.core import lifecycle, runtime
from comicarr.app.system import migration, service
ctx = runtime.current()
ctx.data_dir, ctx.config_file, ctx.db_file = sys.argv[1:4]
lifecycle.queue_schedule = lambda *a, **k: None
lifecycle.initialize(ctx.config_file)
KEYS = ("HTTP_PORT", "HTTP_HOST", "HTTP_ROOT", "ENABLE_HTTPS", "HTTPS_CERT", "HTTPS_KEY", "HTTP_USERNAME", "HTTP_PASSWORD")
def held():
    return {key: getattr(ctx.config, key) for key in KEYS}
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    env.pop("DATABASE_URL", None)
    paths = [str(data_dir), str(data_dir / "config.ini"), str(data_dir / "comicarr.db")]
    done = subprocess.run(
        [sys.executable, "-c", script + code, *paths, *args], env=env, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_import_keeps_the_own_address_and_login_and_its_passwords_work_at_once(tmp_path):
    data_dir = _own_install(tmp_path / "data")

    first = _run(
        data_dir,
        """
before = held()
assert migration.Mylar3Migration(sys.argv[4]).execute() is True
c = ctx.config
print(json.dumps({"before": before, "after": held(), "sab": c.SAB_APIKEY, "use_sab": ctx.use_sabnzbd,
                  "annuals": c.ANNUALS_ON, "api": c.API_KEY, "secure": c.SECURE_DIR}))
""",
        str(_source(tmp_path / "mylar3")),
    )
    restarted = _run(data_dir, "print(json.dumps({'after': held(), 'sab': ctx.config.SAB_APIKEY}))")

    assert first["after"] == first["before"] == restarted["after"]
    assert first["before"]["HTTP_PORT"] == 8095 and first["before"]["HTTP_USERNAME"] == "owner"
    assert first["secure"] == str(data_dir / ".secure")
    assert first["annuals"] is True
    assert first["sab"] == restarted["sab"] == "sabkey" and first["use_sab"] is True
    assert first["api"] == MYLAR_KEY
    stored = (data_dir / "config.ini").read_text()
    assert "sabkey" not in stored and MYLAR_KEY not in stored


def test_an_import_that_a_stop_cut_off_can_be_started_again(tmp_path):
    data_dir = _own_install(tmp_path / "data")
    source = str(_source(tmp_path / "mylar3"))
    _run(
        data_dir,
        """
from comicarr.app.core import db
from comicarr.app.core.tables import comics
MaintenanceController().acquire_fence("migration", "migration-1", "Mylar3 migration")
set_reconciliation_state("migrating", "x")
with db.get_engine().begin() as conn:
    conn.execute(comics.insert().values(ComicID="1", ComicName="Saga"))
print("{}")
""",
    )

    after = _run(
        data_dir,
        """
import threading
offered = service.get_startup_diagnostics(ctx, include_acquisition=False)["db_empty"]
state, blocked = get_reconciliation_status()["state"], ctx.acquisition_workers_blocked
result = service.start_migration(ctx, sys.argv[4])
[t.join(60) for t in threading.enumerate() if t.name == "MigrationThread"]
print(json.dumps({"offered": offered, "state": state, "blocked": blocked, "result": result.get("status"),
                  "end": get_reconciliation_status()["state"], "fence": MaintenanceController().status().active,
                  "offered_after": service.get_startup_diagnostics(ctx, include_acquisition=False)["db_empty"]}))
""",
        source,
    )

    assert after == {
        "offered": True,
        "state": "failed",
        "blocked": True,
        "result": "started",
        "end": "pending_preview",
        "fence": False,
        "offered_after": False,
    }


@pytest.mark.parametrize(
    "api_key, api_enabled, taken",
    [(MYLAR_KEY, True, True), (MYLAR_KEY, False, False), ("short", True, False)],
)
def test_only_an_api_key_that_mylar3_accepted_is_taken_over(tmp_path, monkeypatch, api_key, api_enabled, taken):
    captured = {}
    config = SimpleNamespace(SECURE_DIR=str(tmp_path / ".secure"), writeconfig=captured.update)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)

    migration.migrate_mylar3_config(str(_source(tmp_path / "mylar3", api_key, api_enabled)))

    assert captured["ANNUALS_ON"] == "True"
    assert ("API_KEY" in captured) is taken
    assert "API_ENABLED" not in captured


def _cut_off(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executemany("INSERT INTO issues VALUES (?, '1')", [("%0500d" % n,) for n in range(200)])
    path.write_bytes(path.read_bytes()[:9000])


@pytest.mark.parametrize(
    "spoil, code",
    [
        (lambda path: path.write_bytes(b""), "database_not_mylar"),
        (lambda path: path.write_bytes(b"\x07" * 9000), "database_unreadable"),
        (_cut_off, "database_unreadable"),
    ],
    ids=["empty", "noise", "cut off"],
)
def test_a_database_that_cannot_be_read_is_refused(tmp_path, spoil, code):
    source = _source(tmp_path / "mylar3")
    spoil(source / "mylar.db")

    preview = service.preview_migration(SimpleNamespace(), str(source))

    assert preview.get("code") == code
    assert preview["success"] is False and "mylar.db" in preview["error"]
    assert service.start_migration(SimpleNamespace(), str(source))["success"] is False


def test_a_locked_database_is_refused_after_one_wait(tmp_path, monkeypatch):
    source = _source(tmp_path / "mylar3")
    connect, opened = sqlite3.connect, []

    def impatient(*args, **kwargs):
        opened.append(args)
        return connect(*args, **{**kwargs, "timeout": 0})

    with closing(connect(source / "mylar.db", isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(migration.sqlite3, "connect", impatient)
        preview = service.preview_migration(SimpleNamespace(), str(source))

    assert preview.get("code") == "database_locked"
    assert len(opened) == 1


def test_the_database_one_folder_down_is_found(tmp_path):
    """linuxserver.io keeps Mylar3's data in config/mylar, and the README says to mount the whole directory."""
    _source(tmp_path / "config" / "mylar")

    found = migration.Mylar3Migration(str(tmp_path / "config"))

    assert found.validate()["series_count"] == 1
    assert found.real_path == str(tmp_path / "config" / "mylar")


def test_the_own_data_folder_is_refused_one_folder_down_too(tmp_path, monkeypatch):
    own = _source(tmp_path / "config" / "mylar")
    monkeypatch.setattr(runtime.current(), "data_dir", str(own), raising=False)

    result = migration.Mylar3Migration(str(tmp_path / "config")).validate()

    assert result == {"valid": False, "error": "Cannot migrate from own data directory"}
