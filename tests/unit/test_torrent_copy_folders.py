#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A walk of a download or library folder leaves the copies of one-file torrents to their own import."""

import os
from types import SimpleNamespace

import pytest

from comicarr.app.common.filesystem import torrent_copy_folder
from comicarr.app.core import runtime
from comicarr.app.downloads.pp_commands import safe_walk
from comicarr.app.imports import importinbox
from comicarr.app.library.filechecker import FileChecker
from comicarr.app.manga import mangasync
from comicarr.app.manga.rescan import list_manga_files
from comicarr.app.series import comicsync


def _safe_walk(folder):
    return {name for _root, _dirs, files in safe_walk(folder) for name in files}


def _file_checker(folder):
    return {found["filename"] for found in FileChecker(pp_mode=True).traverse_directories(str(folder))}


def _import_inbox(folder):
    groups = importinbox._collect_file_groups(str(folder)).values()
    return {os.path.basename(path) for group in groups for path in group["files"]}


def _comic_scan(folder):
    return {os.path.basename(path) for paths in comicsync._collect_series_files(str(folder)).values() for path in paths}


def _manga_scan(folder):
    return {
        os.path.basename(path) for found in mangasync._collect_series_files(str(folder)).values() for path, _ in found
    }


def _manga_rescan(folder):
    return {os.path.basename(path) for path in list_manga_files(str(folder))}


@pytest.fixture(params=[_safe_walk, _file_checker, _import_inbox, _comic_scan, _manga_scan, _manga_rescan])
def walk(request, monkeypatch, files_have_settled):
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(ENABLE_TORRENTS=False, IGNORE_SEARCH_WORDS=[], FOLDER_FORMAT="$Series ($Year)"),
        raising=False,
    )
    return request.param


def _comic(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"comic")


@pytest.mark.parametrize("torrent_hash", ["0123456789abcdef0123456789abcdef01234567", "AB" * 20, b"AB" * 20])
def test_copy_folder_is_walked_only_when_it_is_the_folder_asked_for(tmp_path, walk, torrent_hash):
    copy_folder = tmp_path / "Release" / torrent_copy_folder(torrent_hash)
    _comic(copy_folder, "copy.cbz")
    _comic(tmp_path / "Release", "own.cbz")

    assert walk(tmp_path) == {"own.cbz"}
    assert walk(copy_folder) == {"copy.cbz"}


@pytest.mark.parametrize("name", ["a" * 40, "a" * 39 + ".copy", "g" * 40 + ".copy", "a" * 40 + ".copy.1", "Saga.copy"])
def test_other_folders_are_walked_as_before(tmp_path, walk, name):
    _comic(tmp_path / name, "comic.cbz")

    assert walk(tmp_path) == {"comic.cbz"}
    assert os.listdir(tmp_path) == [name]
