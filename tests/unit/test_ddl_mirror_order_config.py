#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A saved GetComics mirror order survives later saves and a restart."""

import configparser
from types import SimpleNamespace

from comicarr.app.config import ini as config_module
from comicarr.app.core import runtime
from comicarr.app.system import service as system_service

ORDER = ["main", "mega", "mediafire", "pixeldrain"]


def _start(tmp_path, monkeypatch, body):
    (tmp_path / "secure").mkdir(exist_ok=True)
    ini = tmp_path / "config.ini"
    if "secure_dir" not in body:
        body = body.replace("[General]", "[General]\nsecure_dir = %s" % (tmp_path / "secure"), 1)
    ini.write_text(body, encoding="utf-8")
    monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(
        "comicarr.app.system.maintenance.Maintenance.backup_files", lambda self, **kwargs: True, raising=False
    )
    cfg = config_module.Config(str(ini))
    monkeypatch.setattr(cfg, "provider_sequence", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime.current(), "config", cfg, raising=False)
    cfg.read(startup=False)
    return cfg, ini


def _on_disk(ini):
    parser = configparser.RawConfigParser()
    parser.read(ini, encoding="utf-8")
    return parser.get("DDL", "ddl_priority_order")


def test_a_saved_order_survives_another_save_and_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(system_service, "_reconfigure_schedulers", lambda _ctx: None)
    monkeypatch.setattr(system_service, "recheck_connections", lambda _ctx: None)
    cfg, ini = _start(tmp_path, monkeypatch, "[General]\nconfig_version = 19\n")
    ctx = SimpleNamespace(config=cfg, scheduler=None)

    assert system_service.update_config(ctx, {"ddl_priority_order": ", ".join(ORDER)}) == {"success": True}
    assert cfg.DDL_PRIORITY_ORDER == ORDER
    assert system_service.get_safe_config(ctx)["ddl_priority_order"] == ", ".join(ORDER)

    assert system_service.update_config(ctx, {"search_delay": 5}) == {"success": True}
    assert _on_disk(ini) == '["main", "mega", "mediafire", "pixeldrain"]'

    restarted, _ = _start(tmp_path, monkeypatch, ini.read_text(encoding="utf-8"))
    assert restarted.DDL_PRIORITY_ORDER == ORDER
