#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""``verified_library_files`` answers exactly like the per-file check, with far fewer calls."""

import os
import unicodedata
from types import SimpleNamespace

import pytest

from comicarr.app.acquisition import evidence
from comicarr.app.series import service as series_service

NFC = unicodedata.normalize("NFC", "Pokémon 001.cbz")
NFD = unicodedata.normalize("NFD", "Pokémon 002.cbz")
NOT_UTF8 = os.fsdecode(b"Caf\xe9 001.cbz")


@pytest.fixture
def library(tmp_path):
    """A series folder holding every kind of entry, with other folders around it."""
    base = tmp_path.resolve()
    root = base / "Series"
    kept = base / "Kept"
    outside = base / "Other Series"
    for folder in (root / "Annuals", kept, outside, root / "folder.cbz", base / "Empty"):
        folder.mkdir(parents=True)
    names = [
        "001.cbz",
        "002.cbz",
        " spaced .cbz",
        "back\\slash.cbz",
        ".hidden.cbz",
        "Annuals/A1.cbz",
        NFC,
        NFD,
        NOT_UTF8,
    ]
    for name in names:
        try:
            (root / name).write_text("comic")
        except OSError:
            assert name == NOT_UTF8, "only macOS refuses a name, and only this one"
    (kept / "old.cbz").write_text("comic")
    (outside / "stolen.cbz").write_text("comic")
    os.link(outside / "stolen.cbz", root / "hardlink.cbz")
    (root / "inside-link.cbz").symlink_to("001.cbz")
    (root / "escape.cbz").symlink_to(outside / "stolen.cbz")
    (root / "dangling.cbz").symlink_to("gone.cbz")
    (root / "loop.cbz").symlink_to("loop.cbz")
    (root / "folder-link.cbz").symlink_to("Annuals")
    (root / "Inside").symlink_to("Annuals")
    (root / "Escape").symlink_to(outside)
    (outside / "into-series.cbz").symlink_to(root / "001.cbz")
    (base / "Series Link").symlink_to(root)
    return base


def _locations(base):
    root = base / "Series"
    relative = [
        "001.cbz",
        "002.cbz",
        "gone.cbz",
        "001.CBZ",
        " spaced .cbz",
        "spaced .cbz",
        "back\\slash.cbz",
        ".hidden.cbz",
        "hardlink.cbz",
        "inside-link.cbz",
        "escape.cbz",
        "dangling.cbz",
        "loop.cbz",
        "folder-link.cbz",
        "folder.cbz",
        "001.cbz/",
        "./001.cbz",
        "001.cbz/.",
        "001.cbz/..",
        "001.cbz/more.cbz",
        "Annuals/A1.cbz",
        "Annuals//A1.cbz",
        "Annuals/gone.cbz",
        "Annuals/../001.cbz",
        "Missing/../001.cbz",
        "001.cbz/../002.cbz",
        "Inside/A1.cbz",
        "Escape/stolen.cbz",
        "Escape/into-series.cbz",
        "Missing/001.cbz",
        "../Series/001.cbz",
        "../Kept/old.cbz",
        "../Other Series/stolen.cbz",
        "../Other Series/into-series.cbz",
        ".",
        "..",
        "/",
        NFC,
        NFD,
        unicodedata.normalize("NFD", NFC),
        unicodedata.normalize("NFC", NFD),
        NOT_UTF8,
        "\ud800.cbz",
        "nul\0.cbz",
        "x" * 300 + ".cbz",
        "~/001.cbz",
        "",
        None,
    ]
    absolute = [
        root,
        root / "001.cbz",
        root / "gone.cbz",
        root / "escape.cbz",
        root / "Annuals" / "A1.cbz",
        "%s/../Series/001.cbz" % root,
        base / "Series Link" / "001.cbz",
        base / "Series Link" / "gone.cbz",
        base / "Kept" / "old.cbz",
        base / "Kept" / "gone.cbz",
        base / "Other Series" / "stolen.cbz",
        base / "Other Series" / "into-series.cbz",
        base / "Missing" / "001.cbz",
    ]
    return relative + [str(path) for path in absolute]


SERIES_FOLDERS = [
    "Series",
    "Series Link",
    "Series/",
    "Kept/../Series",
    "Empty",
    "Missing",
    "Series/001.cbz",
    "Series/loop.cbz",
]


def _assert_same_answers(series_location, locations, retained):
    expected = {
        location for location in locations if evidence.has_verified_library_file(series_location, location, retained)
    }
    assert evidence.verified_library_files(series_location, locations, retained) == expected
    for location in locations:
        assert evidence.verified_library_files(series_location, [location], retained) == expected & {location}
    return expected


@pytest.mark.parametrize("listing", ["listed", "unknown types", "cut short", "refused"])
@pytest.mark.parametrize("retained", [(), ("Kept",), ("Missing", "Kept", "Other Series")])
@pytest.mark.parametrize("folder", [*SERIES_FOLDERS, None, ""])
def test_batch_check_answers_like_the_per_file_check(library, monkeypatch, folder, retained, listing):
    """Same answers whether the share lists fully, without file types, partly, or not at all."""
    scandir = os.scandir

    class Untyped:
        """An entry from a filesystem that reports no type: ``is_file`` has to ask."""

        def __init__(self, entry):
            self.name, self.path = entry.name, entry.path

        def is_file(self, *, follow_symlinks):
            assert follow_symlinks is False
            return evidence.stat.S_ISREG(os.lstat(self.path).st_mode)

    class UntypedListing:
        def __init__(self, path):
            self.entries = scandir(path)

        def __enter__(self):
            return map(Untyped, self.entries)

        def __exit__(self, *_):
            self.entries.close()

    def refuse(path):
        raise PermissionError(path)

    if listing == "unknown types":
        monkeypatch.setattr(evidence.os, "scandir", UntypedListing)
    elif listing == "cut short":
        monkeypatch.setattr(evidence, "_LISTED_ENTRIES_PER_FILE", 0.1)
        whole = SimpleNamespace(islice=lambda entries, stop: list(entries)[: int(stop)])
        monkeypatch.setattr(evidence, "itertools", whole)
    elif listing == "refused":
        monkeypatch.setattr(evidence.os, "scandir", refuse)

    series_location = "%s/%s" % (library, folder) if folder else folder
    expected = _assert_same_answers(
        series_location, _locations(library), ["%s/%s" % (library, name) for name in retained]
    )

    if folder in ("Series", "Series Link"):
        assert {"001.cbz", "hardlink.cbz", "inside-link.cbz", "Annuals/A1.cbz"} <= expected
        assert not {"escape.cbz", "gone.cbz", "folder.cbz", "Escape/stolen.cbz", "dangling.cbz"} & expected
        assert (str(library / "Kept" / "old.cbz") in expected) is ("Kept" in retained)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root ignores folder permissions")
@pytest.mark.parametrize("mode", [0o000, 0o100, 0o400, 0o500])
def test_folder_permissions_answer_like_the_per_file_check(library, mode):
    """A folder that lists its files but refuses to open them proves nothing."""
    root = library / "Series"
    root.chmod(mode)
    try:
        expected = _assert_same_answers(str(root), _locations(library), [])
    finally:
        root.chmod(0o700)
    assert ("001.cbz" in expected) is bool(mode & 0o100)


@pytest.mark.parametrize("location", ["~nobody-has-this-name", "~nobody-has-this-name/001.cbz"])
def test_unknown_home_folder_fails_like_the_per_file_check(library, location):
    with pytest.raises(RuntimeError):
        evidence.has_verified_library_file(str(library / "Series"), location)
    with pytest.raises(RuntimeError):
        evidence.verified_library_files(str(library / "Series"), [location])


def test_a_name_the_share_matches_but_does_not_list_is_still_proven(library, monkeypatch):
    """On a share that ignores case the listing lacks the stored name, but the file is there."""
    root = library / "Series"
    for number in range(8):
        (root / ("Issue %s.cbz" % number)).write_text("comic")
    lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda path, **kw: lstat(str(path).replace("ISSUE", "Issue"), **kw))
    monkeypatch.setattr(evidence.Path, "is_file", lambda path: os.path.isfile(str(path).replace("ISSUE", "Issue")))

    expected = _assert_same_answers(str(root), ["ISSUE %s.cbz" % number for number in range(8)], [])

    assert len(expected) == 8


@pytest.fixture
def file_calls(monkeypatch):
    """Count the calls a network share would have to answer."""
    calls = []

    def count(name):
        original = getattr(os, name)

        def counted(path, *args, **kwargs):
            calls.append((name, str(path)))
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, name, counted)

    for name in ("stat", "lstat", "scandir", "readlink"):
        count(name)
    return calls


def _project(root, count, retained=(), prefix=""):
    rows = [{"id": str(n), "status": "Downloaded", "location": "%sIssue %04d.cbz" % (prefix, n)} for n in range(count)]
    _, summary = series_service.project_issue_collection(
        rows, series_status="Active", series_location=str(root), retained_locations=retained
    )
    return summary["physicalOwned"]


def _fill(folder, count):
    folder.mkdir()
    for number in range(count):
        (folder / ("Issue %04d.cbz" % number)).write_text("comic")
    return folder


def test_series_page_file_calls_do_not_grow_with_the_series(tmp_path, file_calls):
    root = _fill(tmp_path / "Series", 300)
    new_root = _fill(tmp_path / "New", 0)

    def calls(*args, **kwargs):
        file_calls.clear()
        assert _project(*args, **kwargs) == args[1]
        return len(file_calls)

    assert calls(root, 300) == calls(root, 30)
    # Files left behind when the series moved: absolute paths in a retained folder.
    left_behind = {"retained": [str(root)], "prefix": "%s/" % root}
    assert calls(new_root, 300, **left_behind) == calls(new_root, 30, **left_behind)


def test_missing_files_cost_one_call_each(tmp_path, file_calls):
    root = _fill(tmp_path / "Series", 0)

    assert _project(root, 10) == 0
    few = len(file_calls)
    file_calls.clear()
    assert _project(root, 210) == 0

    assert len(file_calls) - few == 200


def test_a_few_files_in_a_huge_shared_folder_do_not_read_all_of_it(tmp_path, monkeypatch):
    root = _fill(tmp_path / "Everything", 60)
    monkeypatch.setattr(evidence, "_LISTED_ENTRIES_PER_FILE", 2)
    read = []
    islice = evidence.itertools.islice

    def counted(entries, stop):
        read.append(stop)
        return islice(entries, stop)

    monkeypatch.setattr(evidence, "itertools", SimpleNamespace(islice=counted))

    assert _project(root, 5) == 5
    assert _project(root, 1) == 1

    assert read == [10]
