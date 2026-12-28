#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Bulk and group tagging keep going when one issue fails.

One corrupt archive, or a temporary directory that is already gone, used to
raise out of the loop and leave every later issue in the batch untagged.
"""

from types import SimpleNamespace

import pytest

from comicarr.app.activity import producers
from comicarr.app.core import runtime
from comicarr.app.metadata import service as metadata_service
from comicarr.app.metadata import tagging
from tests.fakes import pipeline
from tests.fakes.rar import rar_archive

COMIC = {"ComicID": "100", "ComicName": "Example", "ComicYear": "2020"}
ISSUES = [{"IssueID": "1"}, {"IssueID": "2"}, {"IssueID": "3"}]


@pytest.fixture
def tagged(monkeypatch):
    calls = {"tagged": [], "rescanned": []}

    def fake_tag(issueid, comicid=None, group=False):
        calls["tagged"].append(issueid)
        if issueid == "2":
            raise ValueError("corrupt archive")
        return True

    monkeypatch.setattr(metadata_service, "_do_manual_metatag", fake_tag)
    monkeypatch.setattr(metadata_service.series_rescan, "rescan_series", calls["rescanned"].append)
    return calls


@pytest.mark.parametrize("worker", ["_thread_bulk_meta", "_thread_group_meta"])
def test_one_failing_issue_does_not_stop_the_batch(tagged, worker):
    getattr(metadata_service, worker)(COMIC, ISSUES)

    assert tagged["tagged"] == ["1", "2", "3"]
    assert tagged["rescanned"] == ["100"]


def test_failures_are_counted(tagged):
    assert metadata_service._tag_each_issue(COMIC, ISSUES) == 1


def test_a_run_stops_when_comicvine_reached_its_limit(tagged, monkeypatch):
    """#1818"""
    monkeypatch.setattr(metadata_service.cv, "limit_reached_since", lambda _started: len(tagged["tagged"]) == 1)

    assert metadata_service._tag_each_issue(COMIC, ISSUES) == 2
    assert tagged["tagged"] == ["1"]


def test_cache_dir_already_gone_is_not_an_error(tmp_path):
    metadata_service._remove_empty_cache_dir("[TEST]", str(tmp_path / "missing"))


def test_empty_cache_dir_is_removed(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    metadata_service._remove_empty_cache_dir("[TEST]", str(cache_dir))

    assert not cache_dir.exists()


def test_cache_dir_with_files_is_kept(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "page.jpg").write_bytes(b"x")

    metadata_service._remove_empty_cache_dir("[TEST]", str(cache_dir))

    assert (cache_dir / "page.jpg").exists()


def test_corrupt_archive_keeps_the_original(tmp_path, monkeypatch):
    """The tagger returns "corrupt" for an archive it can't read; the file must survive."""
    from unittest.mock import MagicMock

    from comicarr.app.core import runtime
    from comicarr.app.metadata import tagging

    original = tmp_path / "Example 001 (2020).cbr"
    original.write_bytes(b"not really a rar")
    issue = {
        "ComicVersion": None,
        "ComicLocation": str(tmp_path),
        "ComicYear": "2020",
        "AgeRating": None,
        "ComicID": "100",
        "ComicName": "Example",
        "IssueID": "1",
        "Location": original.name,
    }
    rescanned = []
    monkeypatch.setattr(metadata_service.db, "raw_select_one", lambda *a, **k: issue)
    monkeypatch.setattr(metadata_service, "cmtag_series_arguments", lambda *a, **k: {})
    monkeypatch.setattr(tagging, "run", lambda *a, **k: "corrupt")
    monkeypatch.setattr(metadata_service.series_rescan, "rescan_series", rescanned.append)
    monkeypatch.setattr(runtime.current(), "config", MagicMock(MULTIPLE_DEST_DIRS=None), raising=False)

    metadata_service._do_manual_metatag("1", comicid="100")

    assert original.exists()
    assert rescanned == []


@pytest.mark.parametrize("multiple_dest_dirs", [None, "None"], ids=["unset", "string-None"])
def test_failed_copy_keeps_the_original(tmp_path, monkeypatch, multiple_dest_dirs):
    """The tagged copy can't be placed in the library and there is no secondary folder."""
    from unittest.mock import MagicMock

    from comicarr.app.core import runtime
    from comicarr.app.metadata import tagging

    original = tmp_path / "Example 001 (2020).cbr"
    original.write_bytes(b"rar")
    cache_dir = tmp_path / "comicarr_cache"
    cache_dir.mkdir()
    tagged = cache_dir / "Example 001 (2020).cbz"  # never created: the copy fails with ENOENT
    issue = {
        "ComicVersion": None,
        "ComicLocation": str(tmp_path),
        "ComicYear": "2020",
        "AgeRating": None,
        "ComicID": "100",
        "ComicName": "Example",
        "IssueID": "1",
        "Location": original.name,
    }
    rescanned = []
    monkeypatch.setattr(metadata_service.db, "raw_select_one", lambda *a, **k: issue)
    monkeypatch.setattr(metadata_service, "cmtag_series_arguments", lambda *a, **k: {})
    monkeypatch.setattr(tagging, "run", lambda *a, **k: str(tagged))
    monkeypatch.setattr(metadata_service.series_rescan, "rescan_series", rescanned.append)
    config = MagicMock(MULTIPLE_DEST_DIRS=multiple_dest_dirs)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)

    metadata_service._do_manual_metatag("1", comicid="100")

    assert original.exists()
    assert not (tmp_path / tagged.name).exists()
    assert rescanned == []


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (rar_archive({"page01.jpg": b"one"}), "rar_named_cbz"),
        (pipeline.comic_archive().replace(b"page", b"pagE", 1), "bad_archive"),
    ],
    ids=["rar-named-cbz", "bad-checksum"],
)
def test_the_activity_names_why_a_file_was_not_tagged(tmp_path, monkeypatch, content, reason):
    original = tmp_path / "Example 001 (2020).cbz"
    original.write_bytes(content)
    cache = tmp_path / "cache"
    cache.mkdir()
    config = SimpleNamespace(
        CACHE_DIR=str(cache),
        CBR2CBZ_ONLY=False,
        COMICVINE_API="key",
        CT_CBZ_OVERWRITE=False,
        CT_TAG_CBL=False,
        CT_TAG_CR=True,
        FILE_OPTS="move",
    )
    issue = dict.fromkeys(("ComicVersion", "AgeRating"), None) | COMIC
    issue |= {"IssueID": "1", "ComicLocation": str(tmp_path), "Location": original.name}
    events = []
    monkeypatch.setattr(metadata_service.db, "raw_select_one", lambda *a, **k: issue)
    monkeypatch.setattr(metadata_service, "cmtag_series_arguments", lambda *a, **k: {})
    monkeypatch.setattr(producers, "emit_tag_activity", lambda status, **k: events.append((status, k["reason_code"])))
    monkeypatch.setattr(tagging, "sendnotify", lambda *a: None)
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)

    assert metadata_service._do_manual_metatag("1") is False

    assert events == [("failed", reason)]
    assert original.read_bytes() == content
    assert list(cache.iterdir()) == []
