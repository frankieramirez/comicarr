#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Migrating a Mylar3 config must not lose every setting to one unknown key.

`_BAD_DEFINITIONS` carried seven entries for NZBsu and DOGnzb -- providers
Mylar3 shipped built in and Comicarr removed. `migrate_mylar3_config` iterates
that dict independently of `_CONFIG_DEFINITIONS`, so a source config with an
`[NZBsu]` or `[DOGnzb]` section produced `values["NZBSU"]`, which has no
definition. `process_kwargs` then raised `KeyError` inside `writeconfig`, and
the caller at `migration.py:369` swallows it as "config migration failed (data
migration succeeded)" -- discarding all 400+ settings and leaving the user on
defaults with a single log line as the only trace.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from comicarr.app.config.ini import _BAD_DEFINITIONS, _CONFIG_DEFINITIONS
from comicarr.app.core import runtime

MYLAR3_CONFIG = """
[General]
annuals_on = True
search_delay = 4

[Import]
comic_dir = /comics

[NZBsu]
nzbsu = True
nzbsu_uid = someuid
nzbsu_apikey = deadbeef

[DOGnzb]
dognzb = True
dognzb_apikey = cafebabe

[Torrents]
enable_tpse = True
"""


class TestBadDefinitionsStayDefinable:
    """Every remapping target must be a key `process_kwargs` can actually define."""

    def test_no_bad_definition_targets_an_undefined_key(self):
        undefined = sorted(key for key in _BAD_DEFINITIONS if key not in _CONFIG_DEFINITIONS)

        assert undefined == [], (
            "_BAD_DEFINITIONS remaps onto keys config cannot define: %s. "
            "migrate_mylar3_config will hand these to writeconfig, process_kwargs "
            "will raise KeyError, and the entire config migration is discarded." % undefined
        )

    @pytest.mark.parametrize("definition", _BAD_DEFINITIONS.values())
    def test_every_bad_definition_is_a_2_tuple(self, definition):
        """The 4-tuple form was only ever used by the seven orphaned entries.

        `migration.py` reads `bad_def[0]` and `bad_def[1]` and ignores the rest,
        so a 4-tuple's declared type and default were never consulted anywhere.
        """
        assert len(definition) == 2, "unexpected _BAD_DEFINITIONS arity: %r" % (definition,)


class TestUndefinedKeysAreSkippedNotFatal:
    """Defence in depth: one unknown key must cost only that key."""

    def test_a_stray_key_costs_only_itself(self, tmp_path, monkeypatch):
        """Drives the real `migrate_mylar3_config` with a key nothing defines."""
        from comicarr.app.system import migration

        (tmp_path / "config.ini").write_text(MYLAR3_CONFIG + "\n[Bogus]\nnot_a_real_key = 1\n")

        captured = {}

        class FakeConfig:
            SECURE_DIR = str(tmp_path / ".secure")

            def writeconfig(self, values):
                # Stand in for process_kwargs, which raises on an undefined key.
                for key in values:
                    _CONFIG_DEFINITIONS[key]
                captured.update(values)
                return True

        monkeypatch.setattr(runtime.current(), "config", FakeConfig(), raising=False)
        monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path), raising=False)
        monkeypatch.setattr(migration.encrypted, "_get_fernet", lambda: object())

        migration.migrate_mylar3_config(str(tmp_path))

        assert captured, "config migration produced nothing — the write was discarded"
        assert captured["COMIC_DIR"] == "/comics"
        assert captured["ANNUALS_ON"] == "True"
        assert captured["ENABLE_PUBLIC"] == "True", "the enable_tpse remapping must survive"
        assert captured["SEARCH_DELAY"] == "240", "Mylar stores search_delay in minutes; 4 minutes is 240 seconds"
        assert all(key in _CONFIG_DEFINITIONS for key in captured)


@pytest.mark.parametrize("days, imported", [("1500", "0"), ("3500", "0"), ("2000", "2000")])
def test_the_default_retention_of_mylar3_is_not_imported_as_a_choice(tmp_path, monkeypatch, days, imported):
    from comicarr.app.system import migration

    (tmp_path / "config.ini").write_text("[Providers]\nusenet_retention = %s\n" % days)
    config = SimpleNamespace(SECURE_DIR=str(tmp_path / ".secure"), writeconfig=MagicMock())
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(migration.encrypted, "_get_fernet", lambda: object())

    migration.migrate_mylar3_config(str(tmp_path))

    config.writeconfig.assert_called_once_with({"USENET_RETENTION": imported})


class TestDefineHandlesOnly3Tuples:
    """`_CONFIG_DEFINITIONS` is uniformly 3-tuples, so `_define` need not branch."""

    def test_every_definition_is_a_3_tuple(self):
        wrong = {key: value for key, value in _CONFIG_DEFINITIONS.items() if len(value) != 3}

        assert wrong == {}, "_CONFIG_DEFINITIONS is no longer uniformly 3-tuples: %s" % wrong

    def test_define_unpacks_a_real_key(self):
        from comicarr.app.config.ini import Config

        key, definition_type, section, ini_key, default = Config._define(object.__new__(Config), "annuals_on")

        assert (key, definition_type, section, ini_key, default) == ("ANNUALS_ON", bool, "General", "annuals_on", False)


@pytest.mark.parametrize("raw", ["None", "none", "  None  ", None])
def test_unset_mylar3_setting_is_not_imported(raw):
    """#1255: Mylar3's literal "None" must not become a credential or password."""
    from comicarr.app.system.migration import _imported_value

    assert _imported_value(raw) is None


@pytest.mark.parametrize(("raw", "expected"), [(" secret ", "secret"), ("", ""), ("0", "0"), ("Nonesuch", "Nonesuch")])
def test_set_mylar3_setting_is_imported_trimmed(raw, expected):
    from comicarr.app.system.migration import _imported_value

    assert _imported_value(raw) == expected


def test_mylar3_config_version_is_not_imported():
    """#1254: Mylar3's own counter would re-run Comicarr's config migrations."""
    from comicarr.app.system.migration import _NOT_IMPORTED_KEYS

    assert {"CONFIG_VERSION", "MINIMAL_INI"} <= _NOT_IMPORTED_KEYS


@pytest.mark.parametrize("number", ["", "often", "7.5"])
def test_a_number_that_is_none_costs_only_itself(tmp_path, monkeypatch, number):
    from comicarr.app.system import migration
    from tests.unit.test_ignored_publishers_config import _load_config

    cfg, ini = _load_config(tmp_path, monkeypatch, "[General]\nconfig_version = 19\n")
    cfg.read(startup=False)
    monkeypatch.setattr(runtime.current(), "config", cfg, raising=False)
    monkeypatch.setattr(migration.encrypted, "_get_fernet", lambda: object())
    mylar3 = tmp_path / "mylar3"
    mylar3.mkdir()
    source = "[General]\nrefresh_cache = %s\n[Import]\ncomic_dir = /comics\n[SABnzbd]\nsab_priority = High\n" % number
    (mylar3 / "config.ini").write_text(source, encoding="utf-8")

    migration.migrate_mylar3_config(str(mylar3))

    assert (cfg.REFRESH_CACHE, cfg.COMIC_DIR, cfg.SAB_PRIORITY) == (7, "/comics", "High")
    assert "sab_priority = High" in ini.read_text(encoding="utf-8")
