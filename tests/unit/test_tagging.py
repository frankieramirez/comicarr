#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

"""cmtag.run against real archives, with ComicVine faked (#1414)."""

import json
import os
import xml.etree.ElementTree as ET
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from comicarr.app.activity import producers
from comicarr.app.core import runtime
from comicarr.app.core.tables import comics, issues, metadata
from comicarr.app.metadata import comicinfo
from comicarr.app.metadata import tagging as cmtag
from tests.fakes.rar import rar_archive

ISSUE = {
    "id": 4242,
    "name": "Chapter One",
    "issue_number": "001",
    "cover_date": "2012-03-01",
    "volume": {"id": 43, "name": "Saga"},
    "description": "<p>The war.</p>",
    "site_detail_url": "https://comicvine.example/issue/4000-4242/",
    "person_credits": [
        {"name": "Brian K. Vaughan", "role": "writer"},
        {"name": "Fiona Staples", "role": "artist, cover"},
    ],
    "character_credits": [{"name": "Alana"}, {"name": "Marko"}],
    "team_credits": [],
    "location_credits": [],
    "story_arc_credits": [],
}


CR_TAG = "<ComicInfo><Series>Mine</Series></ComicInfo>"


def _config(tmp_path, **overrides):
    values = dict(
        CACHE_DIR=str(tmp_path / "cache"),
        FILE_OPTS="copy",
        CBR2CBZ_ONLY=False,
        COMICVINE_API="key",
        CT_TAG_CR=True,
        CT_TAG_CBL=False,
        CT_CBZ_OVERWRITE=False,
        CT_NOTES_FORMAT="Issue ID",
        CMTAG_VOLUME=True,
        CMTAG_START_YEAR_AS_VOLUME=False,
        SETDEFAULTVOLUME=False,
        ENFORCE_PERMS=False,
    )
    values.update(overrides)
    (tmp_path / "cache").mkdir(exist_ok=True)
    return SimpleNamespace(**values)


def _cbz(path, comicinfo_xml=None, comment=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("page01.jpg", b"one")
        archive.writestr("page02.jpg", b"two")
        if comicinfo_xml is not None:
            archive.writestr("ComicInfo.xml", comicinfo_xml)
        if comment is not None:
            archive.comment = comment
    return path


def _tags(path):
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("ComicInfo.xml"))
    return {element.tag: (element.text or "").strip() for element in root}


def _run(
    tmp_path, source, *, issueid="4242", issue=ISSUE, manga_volume=None, comversion="v2012", manual=False, **config
):
    fetches = []

    def comicvine_issue(requested):
        fetches.append(requested)
        return (issue, "Image") if issue else (None, None)

    with (
        patch.object(runtime.current(), "config", _config(tmp_path, **config)),
        patch.object(cmtag, "comicvine_issue", side_effect=comicvine_issue),
        patch.object(cmtag, "manga_volume_for_issue", return_value=manga_volume),
        patch.object(cmtag, "sendnotify"),
    ):
        result = cmtag.run(
            str(source.parent),
            issueid=issueid,
            comversion=comversion,
            filename=str(source),
            readingorder=[("Saga Arc", 3)],
            agerating="Mature",
            manualmeta=manual,
        )
    return result, fetches


def test_a_comicvine_issue_is_tagged_from_comicvine_and_comicarr(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz")

    result, fetches = _run(tmp_path, source)

    assert fetches == ["4242"]
    assert result.startswith(str(tmp_path / "cache")) and result.endswith("Saga 001.cbz")
    tags = _tags(result)
    assert tags["Series"] == "Saga"
    assert tags["Number"] == "1"
    assert tags["Title"] == "Chapter One"
    assert tags["Volume"] == "2012"
    assert tags["Publisher"] == "Image"
    assert (tags["Year"], tags["Month"], tags["Day"]) == ("2012", "3", "1")
    assert tags["Writer"] == "Brian K. Vaughan"
    assert tags["Penciller"] == "Fiona Staples" and tags["CoverArtist"] == "Fiona Staples"
    assert tags["Characters"] == "Alana, Marko"
    assert tags["StoryArc"] == "Saga Arc" and tags["StoryArcNumber"] == "3"
    assert tags["AgeRating"] == "Mature"
    assert tags["Notes"].endswith("[Issue ID 4242]")
    with zipfile.ZipFile(result) as archive:
        assert archive.namelist() == ["page01.jpg", "page02.jpg", "ComicInfo.xml"]
    with zipfile.ZipFile(source) as archive:
        assert "ComicInfo.xml" not in archive.namelist(), "the library file itself is not touched"


def test_existing_cbz_tags_are_kept_unless_overwrite_is_on(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz", comicinfo_xml=CR_TAG)

    kept, kept_fetches = _run(tmp_path, source)
    replaced, replaced_fetches = _run(tmp_path, source, CT_CBZ_OVERWRITE=True)

    assert _tags(kept) == {"Series": "Mine"}
    assert _tags(replaced)["Series"] == "Saga"
    assert kept_fetches == [], "ComicVine is not asked about tags that stay"
    assert replaced_fetches == ["4242"], "overwriting still asks ComicVine for fresh values"


CBL_COMMENT = json.dumps({"ComicBookInfo/1.0": {"series": "Mine"}}).encode()


@pytest.mark.parametrize(
    "name, xml, comment, config",
    [
        ("Saga 001.cbz", CR_TAG, None, {"CT_TAG_CBL": True}),
        ("Saga 001.cbz", None, CBL_COMMENT, {"CT_TAG_CBL": True}),
        ("Saga 001.cbz", None, CBL_COMMENT, {}),
        ("Saga 001.cbz", CR_TAG, b"scanned by someone", {"CT_TAG_CBL": True}),
        # Only a lowercase .cbz keeps its tags; every other name is overwritten.
        ("Saga 001.CBZ", CR_TAG, None, {}),
        ("Saga 001.cbr", CR_TAG, None, {}),
    ],
)
def test_comicvine_is_asked_when_any_selected_tag_will_be_written(tmp_path, name, xml, comment, config):
    source = _cbz(tmp_path / "library" / name, comicinfo_xml=xml, comment=comment)

    result, fetches = _run(tmp_path, source, **config)

    assert fetches == ["4242"]
    with zipfile.ZipFile(result) as archive:
        written = archive.comment + archive.read("ComicInfo.xml")
    assert b"Saga" in written


def test_kept_tags_leave_the_archive_byte_for_byte_and_ask_nothing(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz", comicinfo_xml=CR_TAG, comment=CBL_COMMENT)

    result, fetches = _run(tmp_path, source, CT_TAG_CBL=True)

    assert fetches == []
    with open(result, "rb") as tagged:
        assert tagged.read() == source.read_bytes()


def _files(tmp_path):
    return {
        path: (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
        for path in tmp_path.rglob("*")
        if path.is_file()
    }


def test_retagging_a_file_that_keeps_its_tags_copies_nothing(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz", comicinfo_xml=CR_TAG, comment=CBL_COMMENT)
    before = _files(tmp_path)

    with patch.object(cmtag.shutil, "copy", side_effect=AssertionError("the comic was copied")):
        result, fetches = _run(tmp_path, source, manual=True, CT_TAG_CBL=True)

    assert (result, fetches) == (str(source), [])
    assert _files(tmp_path) == before
    assert list((tmp_path / "cache").iterdir()) == []


@pytest.mark.parametrize(
    "name, xml, config",
    [
        ("Saga 001.cbz", None, {}),
        ("Saga 001.cbz", CR_TAG, {"CT_TAG_CBL": True}),
        ("Saga 001.cbz", CR_TAG, {"CT_CBZ_OVERWRITE": True}),
        ("Saga 001.CBZ", CR_TAG, {}),
        ("Saga 001.cbz", CR_TAG, {"CBR2CBZ_ONLY": True}),
    ],
)
def test_retagging_works_on_a_copy_whenever_something_may_be_written(tmp_path, name, xml, config):
    source = _cbz(tmp_path / "library" / name, comicinfo_xml=xml)
    before = source.read_bytes()

    result, _ = _run(tmp_path, source, manual=True, **config)

    assert result.startswith(str(tmp_path / "cache"))
    assert source.read_bytes() == before


def test_retagging_a_tagged_file_fails_as_before_when_it_is_no_comic(tmp_path):
    pageless = tmp_path / "library" / "Saga 001.cbz"
    pageless.parent.mkdir()
    with zipfile.ZipFile(pageless, "w") as archive:
        archive.writestr("ComicInfo.xml", CR_TAG)
    truncated = _cbz(tmp_path / "library" / "Saga 002.cbz", comicinfo_xml=CR_TAG)
    truncated.write_bytes(truncated.read_bytes()[:-30])

    assert _run(tmp_path, pageless, manual=True)[0] == "fail"
    assert _run(tmp_path, truncated, manual=True)[0] == "file not found||Saga 002.cbz"


def test_kept_tags_still_fail_without_an_api_key(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz", comicinfo_xml=CR_TAG)

    result, _ = _run(tmp_path, source, issue=None, COMICVINE_API=None)

    assert result == "fail"


def test_overwriting_keeps_fields_comicarr_does_not_manage(tmp_path):
    original = "<ComicInfo><Series>Mine</Series><GTIN>9781607066019</GTIN><Writer>Old Name</Writer></ComicInfo>"
    source = _cbz(tmp_path / "library" / "Saga 001.cbz", comicinfo_xml=original)

    result, _ = _run(tmp_path, source, CT_CBZ_OVERWRITE=True)

    tags = _tags(result)
    assert tags["GTIN"] == "9781607066019"
    assert tags["Writer"] == "Old Name, Brian K. Vaughan"


def test_a_manga_volume_is_tagged_as_a_volume_with_no_issue_number(tmp_path):
    source = _cbz(tmp_path / "library" / "One-Punch Man v07.cbz")

    result, _ = _run(tmp_path, source, manga_volume="7")

    tags = _tags(result)
    assert tags["Volume"] == "7"
    assert "Number" not in tags, "ComicVine numbers the volume; the tag must not"


@pytest.mark.parametrize("issueid", ["md-csm-ch165", None])
def test_an_issue_without_a_comicvine_id_is_tagged_locally(tmp_path, issueid):
    source = _cbz(tmp_path / "library" / "Chainsaw Man 165.cbz")

    result, fetches = _run(tmp_path, source, issueid=issueid)

    assert fetches == []
    tags = _tags(result)
    assert tags["Volume"] == "2012"
    assert "Series" not in tags


def _run_chapter(tmp_path, chapter, title=None, comicinfo_xml=None, volume="2", **config):
    """The tags of a MangaDex chapter's file, with its row as the library stores it."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(comics.insert().values(ComicID="md-csm", ComicName="Chainsaw Man", ContentType="manga"))
        conn.execute(
            issues.insert().values(
                IssueID="md-csm-ch1",
                ComicID="md-csm",
                Issue_Number=chapter,
                ChapterNumber=chapter,
                VolumeNumber=volume,
                IssueName=title,
                IssueDate="2037-12-31",
            )
        )
    source = _cbz(tmp_path / "library" / "Chainsaw Man c001.cbz", comicinfo_xml=comicinfo_xml)
    with (
        patch.object(runtime.current(), "config", _config(tmp_path, **config)),
        patch("comicarr.app.core.db.get_engine", lambda: engine),
        patch.object(cmtag, "comicvine_issue", side_effect=AssertionError("ComicVine does not know this chapter")),
    ):
        return cmtag.run(str(source.parent), issueid="md-csm-ch1", filename=str(source))


@pytest.mark.parametrize(
    ("chapter", "title", "expected"),
    [
        ("1", 'The "Dog" & <Saw>', {"Number": "1", "Title": 'The "Dog" & <Saw>'}),
        ("10.5", "犬と\x02\nチェンソー", {"Number": "10.5", "Title": "犬と チェンソー"}),
        ("0", "Chapter 0", {"Number": "0"}),
        ("012", None, {"Number": "12"}),
    ],
)
def test_a_mangadex_chapter_gets_its_number_and_title(tmp_path, chapter, title, expected):
    tags = _tags(_run_chapter(tmp_path, chapter, title))

    assert tags.pop("Pages") == ""
    assert tags == expected, "nothing else is known for certain"


@pytest.mark.parametrize("chapter", ["Extra", "", None, "1-2"])
def test_a_chapter_without_a_plain_number_is_tagged_as_before(tmp_path, chapter):
    tags = _tags(_run_chapter(tmp_path, chapter, "Side Story", volume=None))

    assert tags == {"Pages": ""}


def test_a_mangadex_chapter_keeps_the_tags_it_came_with(tmp_path):
    result = _run_chapter(tmp_path, "1", "Dog & Chainsaw", comicinfo_xml=CR_TAG)

    assert _tags(result) == {"Series": "Mine"}


def test_a_mangadex_chapter_gets_its_number_in_the_zip_comment_too(tmp_path):
    result = _run_chapter(tmp_path, "7", "Dog & Chainsaw", CT_TAG_CR=False, CT_TAG_CBL=True)

    with zipfile.ZipFile(result) as archive:
        block = json.loads(archive.comment)[comicinfo.CBL_KEY]
    assert (block["issue"], block["title"]) == ("7", "Dog & Chainsaw")


def test_comicvine_failure_leaves_the_file_untagged(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz")

    result, _ = _run(tmp_path, source, issue=None)

    assert (result, result.reason_code) == ("fail", "comicvine_no_details")


def test_a_file_that_is_not_an_archive_is_reported_as_not_found(tmp_path):
    source = tmp_path / "library" / "Saga 001.cbz"
    source.parent.mkdir()
    source.write_bytes(b"not a zip")

    result, _ = _run(tmp_path, source)

    assert result == "file not found||Saga 001.cbz"
    assert _temporary_copies(tmp_path) == []


@pytest.mark.parametrize("file_opts", ["copy", "move"])
@pytest.mark.parametrize("name", ["Saga 001.pdf", "Saga 001.cb7", "Saga 001.cbz", "Saga 001.cbr"])
@pytest.mark.parametrize("content", [b"%PDF-1.4\npage", b"7z\xbc\xaf\x27\x1c\x00\x04page"], ids=["pdf", "7z"])
def test_a_pdf_or_7z_is_left_untagged_and_does_not_stop_an_import(tmp_path, content, name, file_opts):
    source = tmp_path / "library" / name
    source.parent.mkdir()
    source.write_bytes(content)

    result, fetches = _run(tmp_path, source, FILE_OPTS=file_opts)

    assert (result, result.reason_code, fetches) == ("fail", "untaggable_format", [])
    assert source.read_bytes() == content
    assert _temporary_copies(tmp_path) == []


@pytest.mark.parametrize("name", ["Saga 001.cbz", "Saga 001.cbr"])
def test_an_archive_without_a_known_page_is_left_untagged(tmp_path, name):
    source = tmp_path / "library" / name
    source.parent.mkdir()
    if name.endswith(".cbr"):
        source.write_bytes(rar_archive({"page01.tif": b"one"}))
    else:
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("page01.tif", b"one")
    before = source.read_bytes()

    result, _ = _run(tmp_path, source)

    assert (result, result.reason_code) == ("fail", "no_pages")
    assert source.read_bytes() == before
    assert _temporary_copies(tmp_path) == []


@pytest.mark.parametrize(
    "error, reason",
    [
        (comicinfo.rarfile.RarCannotExec("Cannot find working tool"), "rar_not_unpacked"),
        (OSError(28, "No space left on device"), "metadata_write_failed"),
    ],
)
def test_a_rar_that_cannot_be_converted_here_is_not_called_damaged(tmp_path, rar, monkeypatch, error, reason):
    def read(_archive, _member):
        raise error

    monkeypatch.setattr(rar, "read", read)
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(b"rar")

    result, _ = _run(tmp_path, source)

    assert (result, result.reason_code) == ("fail", reason)
    assert source.read_bytes() == b"rar"
    assert _temporary_copies(tmp_path) == []


def test_a_rar_that_lists_only_some_pages_keeps_them_all(tmp_path):
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    content = rar_archive({"page01.jpg": b"one", "page02.jpg": b"two"})
    # The damage hides page 2 from the list, though it is still in the file.
    content = content.replace(b"page02.jpg", b"page\x002.jpg")
    source.write_bytes(content)

    result, _ = _run(tmp_path, source)

    assert (result, result.reason_code) == ("fail", "bad_archive")
    assert source.read_bytes() == content
    assert _temporary_copies(tmp_path) == []


def test_a_zip_python_cannot_unpack_is_not_called_damaged(tmp_path, monkeypatch):
    def testzip(_archive):
        raise NotImplementedError("That compression method is not supported")

    monkeypatch.setattr(zipfile.ZipFile, "testzip", testzip)
    source = _cbz(tmp_path / "library" / "Saga 001.cbz")

    result, _ = _run(tmp_path, source)

    assert (result, result.detail) == ("fail", "That compression method is not supported")
    assert _temporary_copies(tmp_path) == []


def test_an_untagged_one_off_is_named_by_its_file(monkeypatch):
    recorded = []
    monkeypatch.setattr(producers, "_issue_subject", lambda _issueid: None)
    monkeypatch.setattr(producers, "record_activity", lambda *args, **kwargs: recorded.append((args, kwargs)))
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(CBR2CBZ_ONLY=False))

    cmtag.record_untagged(cmtag.NotTagged("fail", "untaggable_format"), "4242", "/downloads/Saga 001.pdf")

    [(args, kwargs)] = recorded
    assert args == ("tag", "failed", "issue", "4242", "Saga 001.pdf")
    assert kwargs["reason_code"] == "untaggable_format"


def test_comicbooklover_tags_go_in_the_zip_comment(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz")

    result, _ = _run(tmp_path, source, CT_TAG_CR=False, CT_TAG_CBL=True)

    with zipfile.ZipFile(result) as archive:
        assert "ComicInfo.xml" not in archive.namelist()
        block = json.loads(archive.comment)["ComicBookInfo/1.0"]
    assert block["series"] == "Saga"
    assert block["publicationYear"] == 2012
    assert {"person": "Brian K. Vaughan", "role": "Writer"} in block["credits"]


def test_no_tag_style_selected_fails(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz")

    result, _ = _run(tmp_path, source, CT_TAG_CR=False)

    assert result == "fail"


class _FakeRar:
    """A rarfile.RarFile stand-in: the test host has no rar tool to build one."""

    members = {"page01.jpg": b"one", "page02.jpg": b"two"}
    packed = {}  # Sizes inside the rar, for the members it shrank.
    fail = False

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def strerror(self):
        return None

    def is_solid(self):
        return False

    def needs_password(self):
        return False

    def infolist(self):
        return [
            SimpleNamespace(
                filename=name,
                is_dir=lambda: False,
                file_size=len(data),
                compress_size=self.packed.get(name, len(data)),
            )
            for name, data in self.members.items()
        ]

    def read(self, member):
        if self.fail:
            raise comicinfo.rarfile.BadRarFile("CRC error")
        return self.members[member.filename]


@pytest.fixture
def rar(monkeypatch):
    monkeypatch.setattr(comicinfo, "archive_kind", lambda path: "rar" if path.endswith(".cbr") else "zip")
    monkeypatch.setattr(comicinfo.rarfile, "RarFile", _FakeRar)
    _FakeRar.fail = False
    return _FakeRar


def test_a_cbr_becomes_a_tagged_cbz(tmp_path, rar):
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(b"rar")

    result, _ = _run(tmp_path, source)

    assert result.endswith("Saga 001.cbz")
    assert _tags(result)["Series"] == "Saga"
    assert source.exists(), "the library .cbr stays until the caller places the .cbz"


def test_conversion_only_converts_and_writes_no_tags(tmp_path, rar):
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(b"rar")

    result, fetches = _run(tmp_path, source, CBR2CBZ_ONLY=True)

    assert result.endswith("Saga 001.cbz")
    assert fetches == []
    with zipfile.ZipFile(result) as archive:
        assert archive.namelist() == ["page01.jpg", "page02.jpg"]


def test_a_converted_cbr_stores_its_pages_and_deflates_the_rest(tmp_path, rar, monkeypatch):
    page = os.urandom(5000)
    text = b"scanned by someone " * 200
    monkeypatch.setattr(rar, "members", {"page01.jpg": page, "scan.nfo": text})
    monkeypatch.setattr(rar, "packed", {"page01.jpg": 4990, "scan.nfo": 90})
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(b"rar")

    result, _ = _run(tmp_path, source)

    with zipfile.ZipFile(result) as archive:
        assert archive.namelist() == ["page01.jpg", "scan.nfo", "ComicInfo.xml"]
        assert archive.read("page01.jpg") == page and archive.read("scan.nfo") == text
        assert archive.getinfo("page01.jpg").compress_type == zipfile.ZIP_STORED
        assert archive.getinfo("scan.nfo").compress_type == zipfile.ZIP_DEFLATED


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2])
def test_writing_tags_keeps_every_member_and_never_deflates_a_page_again(tmp_path, method):
    path = tmp_path / "Saga 001.cbz"
    drawn = b"\0" * 4000 + os.urandom(1000)
    members = {
        "Saga 001/": b"",
        "Saga 001/page é 01.jpg": os.urandom(5000),
        "Saga 001\\page02.jpg": os.urandom(70000),
        "Saga 001/line art.png": drawn,
        "empty.txt": b"",
        "comicinfo.xml": CR_TAG.encode(),
    }
    with zipfile.ZipFile(path, "w", method) as archive:
        for name, data in members.items():
            member = zipfile.ZipInfo(name, (2012, 3, 1, 10, 20, 30))
            member.compress_type = method
            member.external_attr = 0o640 << 16
            member.comment = b"kept"
            archive.writestr(member, data)
        archive.comment = b"scanned by someone"
        before = [(m.filename, m.date_time, m.CRC, m.file_size, m.external_attr, m.comment) for m in archive.infolist()]

    comicinfo.write_tags(str(path), comicinfo=b"<ComicInfo/>")

    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert archive.comment == b"scanned by someone"
        *kept, tag = archive.infolist()
        assert [(m.filename, m.date_time, m.CRC, m.file_size, m.external_attr, m.comment) for m in kept] == before[:-1]
        assert all(archive.read(m) == members[m.filename] for m in kept)
        assert (tag.filename, archive.read(tag)) == ("ComicInfo.xml", b"<ComicInfo/>")
        assert archive.getinfo("Saga 001/page é 01.jpg").compress_type == zipfile.ZIP_STORED
        assert archive.getinfo("Saga 001\\page02.jpg").compress_type == zipfile.ZIP_STORED
        assert archive.getinfo("Saga 001/line art.png").compress_type == method, "it would grow if stored"


def test_a_member_with_zip64_sizes_keeps_its_compression(tmp_path):
    """Storing it would leave the old size in its header, which other zip readers reject."""
    path = tmp_path / "Saga 001.cbz"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("page01.jpg", os.urandom(5000))

    with patch.object(zipfile, "ZIP64_LIMIT", 4000):
        comicinfo.write_tags(str(path), comicinfo=b"<ComicInfo/>")

    with zipfile.ZipFile(path) as archive:
        assert archive.getinfo("page01.jpg").compress_type == zipfile.ZIP_DEFLATED


def test_a_disk_that_fills_up_leaves_the_cbr_as_it_is(tmp_path, rar, monkeypatch):
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(b"rar")
    write = zipfile.ZipFile.writestr

    def second_page_does_not_fit(archive, name, *args, **kwargs):
        if name == "page02.jpg":
            raise OSError(28, "No space left on device")
        return write(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", second_page_does_not_fit)

    with pytest.raises(OSError, match="No space left"):
        comicinfo.rar_to_cbz(str(source))

    assert [path.name for path in source.parent.iterdir()] == ["Saga 001.cbr"]
    assert source.read_bytes() == b"rar"


def test_an_unreadable_cbr_is_corrupt(tmp_path, rar):
    rar.fail = True
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(b"rar")

    result, _ = _run(tmp_path, source)

    assert result == "corrupt"


def _temporary_copies(tmp_path):
    return list((tmp_path / "cache").iterdir())


@pytest.mark.parametrize("conversion_only", [False, True])
@pytest.mark.parametrize("file_opts", ["copy", "move"])
@pytest.mark.parametrize("name", ["Saga 001.cbz", "Saga 001.CBZ"])
def test_a_rar_named_cbz_is_left_as_it_is(tmp_path, caplog, name, file_opts, conversion_only):
    source = tmp_path / "library" / name
    source.parent.mkdir()
    source.write_bytes(rar_archive({"page01.jpg": b"one", "page02.jpg": b"two"}))
    before = source.read_bytes()

    result, fetches = _run(tmp_path, source, CBR2CBZ_ONLY=conversion_only, FILE_OPTS=file_opts)

    assert (result, fetches) == ("fail", [])
    assert "RAR archive named .cbz" in caplog.text
    assert [path.name for path in source.parent.iterdir()] == [name]
    assert source.read_bytes() == before
    assert _temporary_copies(tmp_path) == []


def test_the_same_rar_named_cbr_is_tagged(tmp_path):
    source = tmp_path / "library" / "Saga 001.cbr"
    source.parent.mkdir()
    source.write_bytes(rar_archive({"page01.jpg": b"one", "page02.jpg": b"two"}))

    result, _ = _run(tmp_path, source)

    assert _tags(result)["Series"] == "Saga"
    with zipfile.ZipFile(result) as archive:
        assert archive.read("page02.jpg") == b"two"


def _bad_checksum(path):
    _cbz(path)
    path.write_bytes(path.read_bytes().replace(b"one", b"0ne", 1))


def _bad_compressed_data(path):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("page01.jpg", b"page" * 500)
    data = bytearray(path.read_bytes())
    start = data.index(b"page01.jpg") + len(b"page01.jpg")
    data[start : start + 4] = b"\xff" * 4
    path.write_bytes(data)


@pytest.mark.parametrize("damage", [_bad_checksum, _bad_compressed_data])
@pytest.mark.parametrize("file_opts", ["copy", "move"])
def test_a_damaged_cbz_is_corrupt_and_left_as_it_is(tmp_path, damage, file_opts):
    source = tmp_path / "library" / "Saga 001.cbz"
    source.parent.mkdir()
    damage(source)
    before = source.read_bytes()

    result, fetches = _run(tmp_path, source, FILE_OPTS=file_opts)

    assert (result, fetches) == ("corrupt", [])
    assert [path.name for path in source.parent.iterdir()] == ["Saga 001.cbz"]
    assert source.read_bytes() == before
    assert _temporary_copies(tmp_path) == []


def test_the_tagged_copy_keeps_the_library_file_mode(tmp_path):
    source = _cbz(tmp_path / "library" / "Saga 001.cbz")
    source.chmod(0o644)

    result, _ = _run(tmp_path, source)

    assert cmtag.current_file_mode(result) == 0o644
