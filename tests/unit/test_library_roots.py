#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

import configparser
import os
from types import SimpleNamespace

import pytest

from comicarr.app.common import library_roots
from comicarr.app.config import ini as config_module
from comicarr.app.core import runtime


def _config(tmp_path, **overrides):
    values = {
        "DESTINATION_DIR": str(tmp_path / "Comics"),
        "MANGA_DESTINATION_DIR": None,
        "COMIC_DIR": None,
        "MANGA_DIR": None,
        "MULTIPLE_DEST_DIRS": None,
        "NEWCOM_DIR": None,
        "ADDITIONAL_LIBRARY_ROOTS": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_additional_roots_are_one_absolute_path_per_line(tmp_path):
    magazines = str(tmp_path / "Magazines")
    kids = str(tmp_path / "Kids")
    config = _config(tmp_path, ADDITIONAL_LIBRARY_ROOTS="%s\n\n  %s  \nrelative/path\n" % (magazines, kids))

    assert library_roots.additional_library_roots(config) == [magazines, kids]
    assert library_roots.configured_library_roots(config) == [str(tmp_path / "Comics"), magazines, kids]


def test_series_folder_must_sit_strictly_below_an_allowed_root(tmp_path):
    magazines = tmp_path / "Magazines"
    (magazines / "Wizard").mkdir(parents=True)
    (tmp_path / "Magazines-old").mkdir()
    config = _config(tmp_path, ADDITIONAL_LIBRARY_ROOTS=str(magazines))

    assert library_roots.is_strict_library_descendant(str(magazines / "Wizard"), config)
    assert library_roots.is_strict_library_descendant(str(tmp_path / "Comics" / "Saga (2012)"), config)
    assert not library_roots.is_strict_library_descendant(str(magazines), config)
    assert not library_roots.is_strict_library_descendant(str(tmp_path / "Magazines-old" / "Wizard"), config)
    assert not library_roots.is_strict_library_descendant(str(magazines / ".." / "elsewhere"), config)
    assert not library_roots.is_strict_library_descendant(os.sep, config)
    assert not library_roots.is_strict_library_descendant(str(tmp_path / "Unlisted" / "Wizard"), config)


def test_symlink_escaping_an_allowed_root_is_refused(tmp_path):
    magazines = tmp_path / "Magazines"
    magazines.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, magazines / "escape")
    config = _config(tmp_path, ADDITIONAL_LIBRARY_ROOTS=str(magazines))

    assert not library_roots.is_strict_library_descendant(str(magazines / "escape"), config)


def test_strict_check_rejects_nested_roots_and_aliases_in_either_order(tmp_path):
    outer = tmp_path / "Library"
    inner = outer / "Manga"
    inner.mkdir(parents=True)
    alias = outer / "alias"
    alias.symlink_to(inner, target_is_directory=True)

    for first, second in ((outer, inner), (inner, outer)):
        config = _config(tmp_path, DESTINATION_DIR=str(first), MANGA_DESTINATION_DIR=str(second))
        assert not library_roots.is_strict_library_descendant(inner, config)
        assert not library_roots.is_strict_library_descendant(alias, config)
        assert library_roots.is_strict_library_descendant(inner / "Series", config)


def test_a_root_that_resolves_to_the_filesystem_root_authorizes_nothing(tmp_path):
    config = _config(tmp_path, ADDITIONAL_LIBRARY_ROOTS=os.sep)

    assert not library_roots.is_strict_library_descendant(str(tmp_path / "anything"), config)


def test_additional_roots_survive_an_ini_write_and_reload(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    secure_dir = tmp_path / "secure"
    secure_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ini = data_dir / "config.ini"
    ini.write_text(
        "[General]\nsecure_dir = %s\nconfig_version = 19\nminimal_ini = False\nencrypt_passwords = False\n"
        % secure_dir,
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir), raising=False)
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(runtime.current(), "config", None, raising=False)
    monkeypatch.setattr(
        "comicarr.app.system.maintenance.Maintenance.backup_files", lambda self, **kwargs: True, raising=False
    )

    def load():
        monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
        cfg = config_module.Config(str(ini))
        cfg.configure = MagicMock()
        cfg.provider_sequence = MagicMock()
        return cfg.read(startup=False)

    roots = "/srv/Magazines\n/srv/Kids 50% Off"
    assert load().writeconfig_values({"additional_library_roots": roots}) is True

    reloaded = load()
    assert reloaded.ADDITIONAL_LIBRARY_ROOTS == roots
    assert library_roots.additional_library_roots(reloaded) == ["/srv/Magazines", "/srv/Kids 50% Off"]


def test_files_are_served_from_library_roots_and_the_arc_and_grab_bag_folders_only(tmp_path):
    for folder in ("Comics/Saga", "Magazines/Wizard", "Arcs", "Elsewhere"):
        (tmp_path / folder).mkdir(parents=True)
    config = _config(
        tmp_path,
        ADDITIONAL_LIBRARY_ROOTS=str(tmp_path / "Magazines"),
        STORYARC_LOCATION=str(tmp_path / "Arcs"),
        GRABBAG_DIR=None,
    )

    assert library_roots.is_servable_library_file(str(tmp_path / "Comics/Saga/Saga 001.cbz"), config)
    assert library_roots.is_servable_library_file(str(tmp_path / "Magazines/Wizard/Wizard 001.cbz"), config)
    assert library_roots.is_servable_library_file(str(tmp_path / "Arcs/Event 001.cbz"), config)
    assert not library_roots.is_servable_library_file(str(tmp_path / "Elsewhere/secret.cbz"), config)
    assert not library_roots.is_servable_library_file("/etc/passwd", _config(tmp_path, ADDITIONAL_LIBRARY_ROOTS=os.sep))


def _startup_config(tmp_path, monkeypatch, settings):
    ctx = runtime.new_bootstrap()
    ctx.data_dir = str(tmp_path / "data")
    ctx.prog_dir = str(tmp_path)
    monkeypatch.setattr(runtime, "current", lambda: ctx)
    monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
    monkeypatch.setattr(config_module, "record_startup_argument", lambda level: None)
    monkeypatch.setattr(config_module.logger, "initLogger", lambda **kwargs: None)
    ini = tmp_path / "config.ini"
    ini.write_text(
        f"""[General]
config_version = 19
minimal_ini = False
encrypt_passwords = False
secure_dir = {tmp_path / "secure"}
cleanup_cache = True
{settings}
""",
        encoding="utf-8",
    )
    ctx.config = config_module.Config(str(ini))
    return ctx.config.read(startup=True)


@pytest.mark.parametrize("location", ["comics/", "link", "comics/subfolder"])
def test_startup_skips_ddl_inside_or_aliasing_the_library(tmp_path, monkeypatch, location):
    library = tmp_path / "comics"
    (library / "subfolder").mkdir(parents=True)
    (tmp_path / "link").symlink_to(library, target_is_directory=True)
    book = library / "subfolder" / "book.cbz"
    book.write_bytes(b"library")

    _startup_config(
        tmp_path,
        monkeypatch,
        f"""destination_dir = {library}
cleanup_strays = True
[DDL]
ddl_location = {tmp_path}/{location}""",
    )

    assert book.read_bytes() == b"library"


def test_startup_prunes_library_trees_and_cleans_unrelated_cache_and_ddl_files(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    ddl = tmp_path / "ddl"
    comics = cache / "mylar_parent" / "comics"
    manga = ddl / "manga"
    extra = cache / "extra"
    outside = tmp_path / "outside"
    for folder in (comics, manga, extra, outside):
        folder.mkdir(parents=True)
        (folder / "book.cbz").write_bytes(b"library")
    (cache / "link").symlink_to(outside, target_is_directory=True)
    stale = [cache / "stale.cbz", ddl / "stale.zip", comics.parent / "stale.nzb"]
    for item in stale:
        item.touch()
    (cache / "mylar_old").mkdir()
    (cache / "mylar_old" / "old.txt").touch()

    _startup_config(
        tmp_path,
        monkeypatch,
        f"""cache_dir = {cache}
destination_dir = {comics}
manga_destination_dir = {manga}
additional_library_roots = {extra}
cleanup_strays = True
[DDL]
ddl_location = {ddl}""",
    )

    for folder in (comics, manga, extra, outside):
        assert (folder / "book.cbz").read_bytes() == b"library"
    assert not any(item.exists() for item in stale)
    assert not (cache / "mylar_old").exists()


def test_startup_cleans_one_cache_file_and_leaves_archives_when_strays_off(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "book.cbz").touch()
    (cache / "old.torrent").touch()
    messages = []
    monkeypatch.setattr(config_module.logger, "fdebug", messages.append)

    _startup_config(tmp_path, monkeypatch, f"cache_dir = {cache}\ncleanup_strays = False")

    assert (cache / "book.cbz").is_file()
    assert not (cache / "old.torrent").exists()
    assert "[Cache Cleanup] Items removed: 1" in messages


@pytest.mark.parametrize(
    "key", ["manga_destination_dir", "magazine_destination_dir", "multiple_dest_dirs", "additional_library_roots"]
)
def test_startup_disables_an_inbox_overlapping_a_library_root(tmp_path, monkeypatch, key):
    library = tmp_path / "books"
    library.mkdir()
    cfg = _startup_config(tmp_path, monkeypatch, f"{key} = {library}\n[Import]\nimport_dir = {library}/")
    assert cfg.IMPORT_DIR is None


@pytest.mark.parametrize(("additional", "with_inbox"), [(False, True), (True, True), (True, False)])
def test_cleanup_protects_completed_downloads_even_if_the_inbox_is_disabled(
    tmp_path, monkeypatch, additional, with_inbox
):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    book = inbox / "user.cbz"
    book.write_bytes(b"unprocessed")
    cfg = _startup_config(
        tmp_path,
        monkeypatch,
        f"""destination_dir = {tmp_path / "library"}
cleanup_strays = True
[DDL]
ddl_location = {inbox}
[Import]
import_dir = {inbox if with_inbox else ""}
[PostProcess]
check_folder = {tmp_path / "primary" if additional else inbox}
additional_check_folders = {inbox if additional else ""}""",
    )
    assert not cfg.IMPORT_DIR
    assert book.read_bytes() == b"unprocessed"
