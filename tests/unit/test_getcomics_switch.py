#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The Settings switch for direct downloads turns on GetComics, the source it is about."""

import configparser
from types import SimpleNamespace

import pytest

from comicarr.app.config import ini as config_module
from comicarr.app.core import runtime
from comicarr.app.downloads.getcomics import GC
from comicarr.app.search.providers import effective_provider_plan
from comicarr.app.system import service as system_service


def _start(tmp_path, monkeypatch, ddl=""):
    (tmp_path / "secure").mkdir(exist_ok=True)
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[General]\nconfig_version = 19\nsecure_dir = %s\n[DDL]\n%s\n" % (tmp_path / "secure", ddl), encoding="utf-8"
    )
    monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(config_module.lifecycle, "queue_schedule", lambda *_args, **_kwargs: None)
    cfg = config_module.Config(str(ini))
    monkeypatch.setattr(cfg, "provider_sequence", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime.current(), "config", cfg, raising=False)
    cfg.read()
    return cfg


def _sources(cfg):
    return [provider.name for provider in effective_provider_plan(cfg)]


@pytest.mark.parametrize(
    "saved, sources",
    [
        pytest.param(
            "enable_ddl = True\nenable_getcomics = False", ["DDL(GetComics)"], id="switch-on-before-the-update"
        ),
        pytest.param("enable_ddl = True", ["DDL(GetComics)"], id="old-mylar3-file-without-the-second-setting"),
        pytest.param(
            "enable_ddl = True\nenable_getcomics = False\nenable_external_server = True",
            ["DDL(External)"],
            id="only-the-external-server-on-purpose",
        ),
        pytest.param("enable_ddl = False\nenable_getcomics = False", [], id="switch-off"),
    ],
)
def test_direct_downloads_have_a_source_after_a_start(tmp_path, monkeypatch, saved, sources):
    assert _sources(_start(tmp_path, monkeypatch, saved)) == sources


def test_the_switch_works_both_ways_without_a_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(system_service, "_reconfigure_schedulers", lambda _ctx: None)
    monkeypatch.setattr(system_service, "recheck_connections", lambda _ctx: None)
    cfg = _start(tmp_path, monkeypatch)
    ctx = SimpleNamespace(config=cfg, scheduler=None)
    assert _sources(cfg) == []

    assert system_service.update_config(ctx, {"enable_ddl": True}) == {"success": True}
    assert _sources(cfg) == ["DDL(GetComics)"]

    assert system_service.update_config(ctx, {"enable_ddl": False}) == {"success": True}
    assert _sources(cfg) == []


def test_the_page_folder_is_made_when_the_switch_came_after_the_start(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CACHE_DIR=str(tmp_path / "cache")), raising=False)
    gc = GC.__new__(GC)
    gc.headers = {}
    gc.cookie_receipt = lambda: None
    gc.session = SimpleNamespace(get=lambda *_args, **_kwargs: SimpleNamespace(status_code=200, content=b"page"))

    gc.loadsite("11", "https://getcomics.example/post")

    assert (tmp_path / "cache" / "html_cache" / "getcomics-11.html").read_bytes() == b"page"


def test_an_indexer_in_use_keeps_its_place_before_getcomics(tmp_path, monkeypatch):
    cfg = _start(tmp_path, monkeypatch, "enable_ddl = True\nenable_getcomics = False")
    cfg.NEWZNAB = True
    cfg.EXTRA_NEWZNABS = [("Indexer", "https://indexer.example", "0", "key", "7030", "1", 1)]
    cfg.PROVIDER_ORDER = "0, Indexer"

    assert _sources(cfg) == ["Indexer", "DDL(GetComics)"]
    assert cfg._calculate_provider_order()[1] == "0, Indexer, 1, DDL(GetComics)"
