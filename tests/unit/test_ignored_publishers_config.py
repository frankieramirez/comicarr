#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""`[CV] ignored_publishers` must be written back as publisher names, not characters."""

import configparser
from unittest.mock import MagicMock

import pytest

from comicarr.app.config import ini as config_module
from comicarr.app.core import runtime
from comicarr.app.search.service import ignored_publisher_check


def _load_config(tmp_path, monkeypatch, body):
    secure_dir = tmp_path / "secure"
    secure_dir.mkdir(exist_ok=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    ini = data_dir / "config.ini"
    if "secure_dir" not in body.lower():
        body = body.replace("[General]", "[General]\nsecure_dir = %s" % secure_dir, 1)
    ini.write_text(body, encoding="utf-8")

    monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir), raising=False)
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.setattr(
        "comicarr.app.system.maintenance.Maintenance.backup_files",
        lambda self, **kwargs: True,
        raising=False,
    )

    cfg = config_module.Config(str(ini))
    cfg.configure = MagicMock()
    cfg.provider_sequence = MagicMock()
    return cfg, ini


def _on_disk(ini):
    parser = configparser.RawConfigParser()
    parser.read(ini, encoding="utf-8")
    return parser.get("CV", "ignored_publishers")


@pytest.mark.parametrize(
    ("source", "names"),
    [
        ("ignored_publishers = Example Verlag", ["Example Verlag"]),
        ("blacklisted_publishers = Example Verlag", ["Example Verlag"]),
        ("ignored_publishers = Example Verlag, Sample Press", ["Example Verlag", "Sample Press"]),
    ],
    ids=["one", "legacy-key", "two"],
)
def test_mylar3_import_keeps_ignored_publishers(tmp_path, monkeypatch, source, names):
    from comicarr.app.system import migration

    cfg, ini = _load_config(tmp_path, monkeypatch, "[General]\nconfig_version = 19\n")
    cfg.read(startup=False)
    monkeypatch.setattr(runtime.current(), "config", cfg, raising=False)
    monkeypatch.setattr(migration.encrypted, "_get_fernet", lambda: object())
    mylar3 = tmp_path / "mylar3"
    mylar3.mkdir()
    (mylar3 / "config.ini").write_text("[CV]\n%s\n" % source, encoding="utf-8")

    migration.migrate_mylar3_config(str(mylar3))

    assert _on_disk(ini) == ", ".join(names)
    assert cfg.IGNORED_PUBLISHERS == names
    assert ignored_publisher_check(names[-1])

    restarted, _ = _load_config(tmp_path, monkeypatch, ini.read_text(encoding="utf-8"))
    restarted.read(startup=False)
    assert restarted.IGNORED_PUBLISHERS == names


def test_config_upgrade_write_keeps_ignored_publishers(tmp_path, monkeypatch):
    """The upgrade write happens before read() turns the value into a list."""
    cfg, ini = _load_config(
        tmp_path,
        monkeypatch,
        "[General]\nconfig_version = 15\n\n[CV]\nignored_publishers = Example Verlag\n",
    )

    def stop():
        raise RuntimeError("stopped after the upgrade write")

    monkeypatch.setattr(cfg, "_absorb_legacy_torznab", stop)
    with pytest.raises(RuntimeError):
        cfg.read(startup=False)

    assert _on_disk(ini) == "Example Verlag"


def test_config_upgrade_start_keeps_ignored_publishers(tmp_path, monkeypatch):
    cfg, ini = _load_config(
        tmp_path,
        monkeypatch,
        "[General]\nconfig_version = 15\n\n[CV]\nignored_publishers = Example Verlag\n",
    )

    cfg.read(startup=False)

    assert cfg.IGNORED_PUBLISHERS == ["Example Verlag"]
    assert _on_disk(ini) == "Example Verlag"
