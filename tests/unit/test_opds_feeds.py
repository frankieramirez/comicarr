#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""OPDS feeds a reader app can walk: auth challenge, route links, paging (#1148)."""

import io
import os
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit
from xml.etree import ElementTree

import bcrypt
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from comicarr.app.core import db, encrypted, runtime, security
from comicarr.app.core.tables import annuals, comics, issues, metadata, snatched, storyarcs
from comicarr.app.opds import router as opds_router
from comicarr.app.series import service as series_service
from tests.query_count import count_statements

ATOM = "{http://www.w3.org/2005/Atom}"
AUTH = ("reader", "secret")
PAGE_SIZE = 2


def _png():
    # Smallest valid PNG: one transparent pixel.
    return bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
    )


def _cbz(path, pages=2):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in range(1, pages + 1):
            zf.writestr("%03d.png" % n, _png())
    path.write_bytes(buf.getvalue())


@pytest.fixture
def opds(monkeypatch, tmp_path):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    metadata.create_all(engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    monkeypatch.setattr(series_service, "_havetotals_cache", None)

    library = tmp_path / "comics"
    series_dir = library / "Star Wars (1977)"
    series_dir.mkdir(parents=True)
    grabbag = tmp_path / "grabbag"
    grabbag.mkdir()
    _cbz(grabbag / "One Shot.cbz")

    config = SimpleNamespace(
        OPDS_ENABLE=True,
        OPDS_PAGESIZE=PAGE_SIZE,
        OPDS_METAINFO=False,
        OPDS_USERNAME=AUTH[0],
        OPDS_PASSWORD=AUTH[1],
        HTTP_USERNAME=None,
        HTTP_PASSWORD=None,
        HTTP_ROOT="/",
        ANNUALS_ON=False,
        DESTINATION_DIR=str(library),
        COMIC_DIR=str(library),
        GRABBAG_DIR=str(grabbag),
        STORYARC_LOCATION=None,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(runtime.current(), "opds_page_counts", {}, raising=False)

    with engine.begin() as conn:
        for comic_id, name, publisher in (("2914", "Star Wars", "DC & Vertigo"), ("5000", "Other", "Image")):
            conn.execute(
                comics.insert(),
                {
                    "ComicID": comic_id,
                    "ComicName": name,
                    "ComicSortName": name,
                    "ComicYear": "1977",
                    "ComicPublisher": publisher,
                    "ComicLocation": str(series_dir),
                    "LatestIssue": "3",
                    "intLatestIssue": 3000,
                    "LatestDate": "1977-09-01",
                    "ComicPublished": "1977 - 1986",
                    "LastUpdated": "2026-11-01",
                    "Have": 3,
                    "Total": 3,
                    "Status": "Active",
                },
            )
        for n in (1, 2, 3):
            filename = "Star Wars 00%d.cbz" % n
            _cbz(series_dir / filename)
            conn.execute(
                issues.insert(),
                {
                    "IssueID": "i%d" % n,
                    "ComicID": "2914",
                    "ComicName": "Star Wars",
                    "Issue_Number": str(n),
                    "Int_IssueNumber": n * 1000,
                    "IssueName": "Part %d" % n,
                    "IssueDate": "1977-0%d-01" % n,
                    "ReleaseDate": "1977-0%d-01" % n,
                    "Location": filename,
                    "Status": "Downloaded",
                },
            )

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from comicarr.app.core.context import AppContext, get_context
    from comicarr.app.opds.router import router

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_context] = lambda: AppContext(config=config)
    monkeypatch.setattr(security, "_OPDS_LIMITER", security.LoginRateLimiter())
    monkeypatch.setattr(security, "_opds_verified", set())
    with TestClient(app) as client:
        yield client


def _feed(client, href):
    response = client.get(href, auth=AUTH)
    assert response.status_code == 200, (href, response.status_code, response.text[:300])
    return response.text, ElementTree.fromstring(response.content)


def _links(element, rel=None):
    return [link.get("href") for link in element.findall(ATOM + "link") if rel is None or link.get("rel") == rel]


def _entry_href(feed, title_prefix):
    for entry in feed.findall(ATOM + "entry"):
        if entry.findtext(ATOM + "title").startswith(title_prefix):
            return _links(entry)[0]
    raise AssertionError("no entry titled %r" % title_prefix)


def test_unauthenticated_request_gets_basic_challenge(opds):
    for auth in (None, ("reader", "wrong")):
        response = opds.get("/opds/", auth=auth)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"].startswith("Basic ")


def test_wrong_passwords_lock_the_feed_but_not_the_web_login(opds):
    from comicarr.app.system.service import login_rate_limiter

    for _ in range(5):
        assert opds.get("/opds/", auth=("reader", "wrong")).status_code == 401

    assert opds.get("/opds/", auth=AUTH).status_code == 429
    assert not login_rate_limiter().is_locked_out("testclient")


def test_a_disabled_feed_does_not_check_credentials(opds):
    runtime.current().config.OPDS_ENABLE = False

    assert opds.get("/opds/", auth=("reader", "wrong")).status_code == 404
    assert opds.get("/opds/", auth=AUTH).status_code == 404


LOGIN = ("librarian", "correct horse")


def _hashed(password):
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()


@pytest.fixture
def bcrypt_checks(opds, monkeypatch):
    """Sign in with the web login, whose password is a bcrypt hash; list each password bcrypt checked."""
    config = runtime.current().config
    config.OPDS_USERNAME = config.OPDS_PASSWORD = None
    config.HTTP_USERNAME, config.HTTP_PASSWORD = LOGIN[0], _hashed(LOGIN[1])
    checked = []
    verify = encrypted.verify_password

    def counted(password, hashed):
        checked.append(password)
        return verify(password, hashed)

    monkeypatch.setattr(encrypted, "verify_password", counted)
    return checked


def test_reading_a_comic_checks_the_password_hash_once(opds, bcrypt_checks):
    for url in ("/opds/", "/opds/comics/2914", "/opds/stream/i1?page=0", "/opds/stream/i1?page=1", "/opds/issues/i1"):
        assert opds.get(url, auth=LOGIN).status_code == 200

    assert bcrypt_checks == [LOGIN[1]]


def test_wrong_passwords_are_checked_every_time_and_lock_out_a_signed_in_reader(opds, bcrypt_checks):
    assert opds.get("/opds/", auth=LOGIN).status_code == 200
    for _ in range(5):
        assert opds.get("/opds/", auth=(LOGIN[0], "wrong")).status_code == 401

    assert bcrypt_checks == [LOGIN[1]] + ["wrong"] * 5
    assert opds.get("/opds/", auth=LOGIN).status_code == 429


def test_a_remembered_sign_in_clears_earlier_failures(opds, bcrypt_checks):
    for _ in range(3):
        assert opds.get("/opds/", auth=LOGIN).status_code == 200
        for _ in range(4):
            assert opds.get("/opds/", auth=(LOGIN[0], "wrong")).status_code == 401
    assert opds.get("/opds/", auth=LOGIN).status_code == 200


def test_a_changed_login_applies_to_the_next_request(opds, bcrypt_checks):
    config = runtime.current().config
    assert opds.get("/opds/", auth=LOGIN).status_code == 200

    config.HTTP_PASSWORD = _hashed("new password")
    assert opds.get("/opds/", auth=LOGIN).status_code == 401
    assert opds.get("/opds/", auth=(LOGIN[0], "new password")).status_code == 200

    config.HTTP_USERNAME = "renamed"
    assert opds.get("/opds/", auth=(LOGIN[0], "new password")).status_code == 401
    assert opds.get("/opds/", auth=("renamed", "new password")).status_code == 200

    config.OPDS_ENABLE = False
    assert opds.get("/opds/", auth=("renamed", "new password")).status_code == 404


def test_two_accounts_do_not_share_a_remembered_sign_in(opds, bcrypt_checks):
    config = runtime.current().config
    config.OPDS_USERNAME, config.OPDS_PASSWORD = "reader", _hashed("reader password")

    for _ in range(2):
        assert opds.get("/opds/", auth=LOGIN).status_code == 200
        assert opds.get("/opds/", auth=("reader", "reader password")).status_code == 200
    assert bcrypt_checks == [LOGIN[1], "reader password"]
    assert opds.get("/opds/", auth=("reader", LOGIN[1])).status_code == 401
    assert opds.get("/opds/", auth=(LOGIN[0], "reader password")).status_code == 401


def test_a_remembered_sign_in_is_deleted_after_five_minutes_even_while_in_use(opds, bcrypt_checks, monkeypatch):
    timers = []

    class Timer:
        def __init__(self, seconds, function, args):
            timers.append((seconds, lambda: function(*args)))

        def start(self):
            pass

    monkeypatch.setattr(security, "threading", SimpleNamespace(Timer=Timer))
    for _ in range(3):
        assert opds.get("/opds/", auth=LOGIN).status_code == 200
    [(seconds, expire)] = timers
    assert seconds == 300

    expire()
    assert not security._opds_verified
    assert opds.get("/opds/", auth=LOGIN).status_code == 200
    assert len(bcrypt_checks) == len(timers) == 2


def test_an_idle_server_forgets_a_sign_in_by_itself(opds, bcrypt_checks, monkeypatch):
    timers = []

    class Timer(threading.Timer):
        def start(self):
            timers.append(self)
            super().start()

    monkeypatch.setattr(security, "_OPDS_VERIFIED_SECONDS", 0.2)
    monkeypatch.setattr(security, "threading", SimpleNamespace(Timer=Timer))
    assert opds.get("/opds/", auth=LOGIN).status_code == 200
    # On a busy machine it can have run out before the answer is here.
    [timer] = timers
    assert timer.daemon
    timer.join(10)
    assert not security._opds_verified


def test_a_remembered_sign_in_holds_no_password(opds, bcrypt_checks):
    assert opds.get("/opds/", auth=LOGIN).status_code == 200

    [kept] = security._opds_verified
    assert len(kept) == 64
    assert LOGIN[1].encode() not in kept


def test_reader_walks_root_to_issue_file_through_registered_routes(opds):
    raw, root = _feed(opds, "/opds/")
    assert "cmd=" not in raw
    assert "&amp;amp;" not in raw

    raw, publishers = _feed(opds, _entry_href(root, "Publishers"))
    publisher_href = _entry_href(publishers, "DC & Vertigo")
    assert publisher_href == "/opds/publishers/DC%20%26%20Vertigo"

    _, publisher = _feed(opds, publisher_href)
    assert publisher.findtext(ATOM + "id") == "publisher:DC & Vertigo"
    comic_href = _entry_href(publisher, "Star Wars")

    raw, comic = _feed(opds, comic_href)
    assert "cmd=" not in raw and "&amp;amp;" not in raw
    issue_entry = comic.findall(ATOM + "entry")[0]
    acquisition = [
        link.get("href")
        for link in issue_entry.findall(ATOM + "link")
        if link.get("rel") == "http://opds-spec.org/acquisition"
    ][0]
    download = opds.get(acquisition, auth=AUTH)
    assert download.status_code == 200
    assert download.content[:2] == b"PK"

    stream = [
        link.get("href")
        for link in issue_entry.findall(ATOM + "link")
        if link.get("rel") == "http://vaemendis.net/opds-pse/stream"
    ][0]
    assert parse_qs(urlsplit(stream).query)["page"] == ["{pageNumber}"]
    page = opds.get(stream.replace("{pageNumber}", "0"), auth=AUTH)
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("image/")


def test_root_counts_groups_including_null_and_all_read_list_rows(opds):
    from comicarr.app.core.tables import readlist, storyarcs
    from tests.query_count import count_statements

    engine = db.get_engine()
    with engine.begin() as conn:
        conn.execute(
            comics.insert(),
            [
                {"ComicID": str(n), "ComicName": "Extra", "ComicPublisher": publisher, "LatestDate": "2026-01-01"}
                for n, publisher in enumerate(("Image", None, None))
            ],
        )
        conn.execute(storyarcs.insert(), [{"CV_ArcID": key} for key in ("arc", "arc", None, None)])
        conn.execute(readlist.insert(), [{"IssueID": "i1", "Status": "Read"}, {"IssueID": "i2", "Status": None}])

    with count_statements(engine) as sql:
        _, root = _feed(opds, "/opds/")

    assert _entry_href(root, "Publishers (3)") == "/opds/publishers"
    assert _entry_href(root, "Story Arcs (2)") == "/opds/storyarcs"
    assert _entry_href(root, "Read List (2)") == "/opds/readlist"
    assert sql.count == 3  # navigation counts, title totals, owned volumes


def test_root_omits_empty_story_arc_and_read_list_sections(opds):
    _, root = _feed(opds, "/opds/")
    ids = {entry.findtext(ATOM + "id") for entry in root.findall(ATOM + "entry")}
    assert {"StoryArcs", "ReadList"}.isdisjoint(ids)


@pytest.mark.parametrize("entry_title", ["All Titles", "Recent Additions", "One-Offs"])
def test_root_navigation_entries_resolve(opds, entry_title):
    _, root = _feed(opds, "/opds/")
    _, feed = _feed(opds, _entry_href(root, entry_title))
    assert feed.findtext(ATOM + "title").startswith("Comicarr OPDS - ")


def test_comic_feed_pages_with_next_and_previous_links(opds):
    _, first = _feed(opds, "/opds/comics/2914")
    assert len(first.findall(ATOM + "entry")) == PAGE_SIZE
    (next_href,) = _links(first, "next")
    assert next_href == "/opds/comics/2914?index=%d" % PAGE_SIZE

    _, second = _feed(opds, next_href)
    assert len(second.findall(ATOM + "entry")) == 1
    assert _links(second, "next") == []
    assert _links(second, "previous") == ["/opds/comics/2914"]


def test_the_arc_folder_lists_every_arc_with_a_file_and_the_count_its_own_feed_has(opds, tmp_path):
    def row(arc, name, issue_id, date, **values):
        # A new arc's rows have no status and no file. Only a new arc's StoryArcID is its ComicVine ID.
        row = {"StoryArcID": arc, "CV_ArcID": "cv-" + name, "StoryArc": name, "IssueID": issue_id, "IssueDate": date}
        return {**row, "Status": None, "Location": None, "Manual": None, **values}

    _cbz(tmp_path / "comics" / "Star Wars (1977)" / "Annual 1.cbz")
    _cbz(tmp_path / "copy.cbz")
    engine = db.get_engine()
    with engine.begin() as conn:
        conn.execute(annuals.insert(), {"IssueID": "a1", "ComicID": "2914", "Location": "Annual 1.cbz"})
        conn.execute(issues.insert(), {"IssueID": "wanted", "ComicID": "2914", "Status": "Wanted"})
        conn.execute(
            storyarcs.insert(),
            [
                row("b", "Tie", "i1", "1977-01-01"),
                row("a", "Tie", "i2", "1977-02-01", Status="Wanted"),
                row("a", "Tie", "a1", "1977-05-01", Status="Skipped"),
                row("a", "Tie", "wanted", "1999-01-01", Status="Wanted"),
                row("a", "Tie", "i3", "1977-03-01", Manual="deleted"),
                row("AI_1", "Made by AI", "i3", None, CV_ArcID=None, Manual="ai", Status="Downloaded"),
                row("AI_1", "Made by AI", "", None, CV_ArcID=None, Manual="ai", Status="Added"),
                row("C1", "Copied arc", "elsewhere", "2020-01-01", Location=str(tmp_path / "copy.cbz")),
                row("none", "Nothing yet", "wanted", "1999-01-01"),
                row("gone", "Taken out", "i1", "1977-01-01", Manual="deleted"),
            ],
        )

    with count_statements(engine) as sql:
        _, first = _feed(opds, "/opds/storyarcs")
    assert sql.count == 1
    assert _links(first, "next") == ["/opds/storyarcs?index=2"]
    _, second = _feed(opds, _links(first, "next")[0])
    assert _links(second, "previous") == ["/opds/storyarcs"]
    assert _links(second, "next") == []
    listed = [entry for feed in (first, second) for entry in feed.findall(ATOM + "entry")]
    assert [tuple(entry.findtext(ATOM + name) for name in ("id", "title", "updated")) for entry in listed] == [
        ("storyarc:C1", "Copied arc (1)", "2020-01-01"),
        ("storyarc:AI_1", "Made by AI (1)", "0000-00-00"),
        ("storyarc:a", "Tie (2)", "1977-05-01"),
        ("storyarc:b", "Tie (1)", "1977-01-01"),
    ]
    for entry in listed:
        _, arc = _feed(opds, entry.find(ATOM + "link").get("href"))
        assert "(%d)" % len(arc.findall(ATOM + "entry")) in entry.findtext(ATOM + "title")


def test_all_titles_paging_links_resolve(opds, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "OPDS_PAGESIZE", 1)
    _, first = _feed(opds, "/opds/titles")
    (next_href,) = _links(first, "next")
    _, second = _feed(opds, next_href)
    assert _links(second, "previous") == ["/opds/titles"]


def test_one_off_entry_downloads_from_grabbag(opds):
    _, root = _feed(opds, "/opds/")
    _, oneoffs = _feed(opds, _entry_href(root, "One-Offs"))
    href = [link.get("href") for link in oneoffs.find(ATOM + "entry").findall(ATOM + "link")][0]
    assert href == "/opds/oneoffs/One%20Shot.cbz"
    assert opds.get(href, auth=AUTH).content[:2] == b"PK"
    assert opds.get("/opds/oneoffs/..%2Fcomics", auth=AUTH).status_code in (400, 404)


def test_links_keep_http_root_prefix(opds, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "HTTP_ROOT", "/comicarr/")
    raw, _ = _feed(opds, "/opds/")
    assert 'href="/comicarr/opds/publishers"' in raw


def test_issue_download_marks_it_read_on_the_reading_list(opds, monkeypatch):
    from comicarr.app.storyarcs import readinglist

    marked = []

    class _Readinglist:
        def markasRead(self, IssueID):
            marked.append(IssueID)

    monkeypatch.setattr(readinglist, "Readinglist", _Readinglist)
    response = opds.get("/opds/issues/i1", auth=AUTH)
    assert response.status_code == 200
    assert marked == ["i1"]


@pytest.fixture
def opened(opds, monkeypatch):
    """List the name of each comic a feed opens."""
    names = []
    open_archive = opds_router.open_archive

    def counted(path):
        names.append(os.path.basename(path))
        return open_archive(path)

    monkeypatch.setattr(opds_router, "open_archive", counted)
    return names


def _comic_file(n):
    return os.path.join(runtime.current().config.COMIC_DIR, "Star Wars (1977)", "Star Wars 00%d.cbz" % n)


def _page_counts(feed):
    return [
        link.get("{http://vaemendis.net/opds-pse/ns}count")
        for link in feed.iter(ATOM + "link")
        if "stream" in link.get("rel")
    ]


def test_a_feed_opens_a_comic_only_the_first_time_it_lists_it(opds, opened):
    first, feed = _feed(opds, "/opds/comics/2914")
    assert opened == ["Star Wars 003.cbz", "Star Wars 002.cbz"]
    assert _page_counts(feed) == ["2", "2"]

    again, _ = _feed(opds, "/opds/comics/2914")
    assert again == first
    assert len(opened) == 2


@pytest.mark.parametrize("keep_modified_time", [False, True])
def test_a_replaced_comic_gets_its_new_page_count(opds, opened, keep_modified_time):
    _feed(opds, "/opds/comics/2914")
    before = os.stat(_comic_file(3))
    _cbz(Path(_comic_file(3)), pages=5)
    if keep_modified_time:
        os.utime(_comic_file(3), ns=(before.st_atime_ns, before.st_mtime_ns))

    _, feed = _feed(opds, "/opds/comics/2914")
    assert _page_counts(feed) == ["5", "2"]
    assert opened[2:] == ["Star Wars 003.cbz"]


def test_a_comic_that_could_not_be_read_is_tried_again(opds, monkeypatch):
    def unplugged(path):
        raise OSError("Input/output error")

    with monkeypatch.context() as patch:
        patch.setattr(opds_router, "open_archive", unplugged)
        _, feed = _feed(opds, "/opds/comics/2914")
        assert _page_counts(feed) == ["0", "0"]

    _, feed = _feed(opds, "/opds/comics/2914")
    assert _page_counts(feed) == ["2", "2"]


def test_a_zip_named_cbr_shows_its_pages(opds):
    os.rename(_comic_file(3), _comic_file(3)[:-4] + ".cbr")
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "i3").values(Location="Star Wars 003.cbr"))

    _, feed = _feed(opds, "/opds/comics/2914")
    assert _page_counts(feed) == ["2", "2"]
    assert opds.get("/opds/stream/i3?page=1", auth=AUTH).content == _png()


def test_remembered_page_counts_are_bounded(opds, monkeypatch):
    monkeypatch.setattr(opds_router, "_MAX_PAGE_COUNTS", 2)
    for index in (0, 2, 0):
        _, feed = _feed(opds, "/opds/comics/2914?index=%d" % index)
        assert set(_page_counts(feed)) == {"2"}
        assert len(runtime.current().opds_page_counts) <= 2


def test_feeds_never_read_the_pages_of_the_comics_they_list(opds, monkeypatch):
    with open(_comic_file(3), "wb") as f:
        f.write(b"not a zip archive")
    plain, _ = _feed(opds, "/opds/comics/2914")
    runtime.current().opds_page_counts.clear()

    read = []
    monkeypatch.setattr(zipfile.ZipFile, "read", lambda self, name, pwd=None: read.append(name))
    monkeypatch.setattr(runtime.current().config, "OPDS_METAINFO", True)
    monkeypatch.setattr(runtime.current().config, "CACHE_DIR", ".", raising=False)
    text, feed = _feed(opds, "/opds/comics/2914")
    assert read == []
    assert _page_counts(feed) == ["0", "2"]
    assert text == plain


def _titles(feed):
    return [entry.findtext(ATOM + "title") for entry in feed.findall(ATOM + "entry")]


def _rename_series(**values):
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "2914").values(**values))


def _search(client, text):
    """Search the way a reading app does: root, description, template, results."""
    _, root = _feed(client, "/opds/")
    (description,) = _links(root, "search")
    response = client.get(description, auth=AUTH)
    assert response.headers["content-type"].startswith("application/opensearchdescription+xml")
    url = ElementTree.fromstring(response.content).find("{http://a9.com/-/spec/opensearch/1.1/}Url")
    assert url.get("type").startswith("application/atom+xml")
    return _feed(client, url.get("template").replace("{searchTerms}", quote(text)))[1]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Star Wars", "star wars"),
        ("Star Wars", "WARS 1977"),
        ("Spider-Man", "spiderman"),
        ("Spider-Man", "spider man"),
        ("S.H.I.E.L.D.", "shield"),
        ("Marvel's Voices", "marvel\u2019s voices"),
        ("Batman & Robin", "batman and robin"),
        ("Pokémon", "pokemon"),
        ("進撃の巨人", "巨人"),
        ('50% <Off> & "More"', '50% <off> & "more"'),
    ],
)
def test_search_finds_a_series_by_what_people_type(opds, name, text):
    _rename_series(ComicName=name)

    assert _titles(_search(opds, text)) == ["%s (1977) (comicID: 2914)" % name]


def test_search_finds_the_other_names_of_a_series(opds):
    _rename_series(ComicName="Shingeki no Kyojin", AlternateSearch="Attack on Titan##AoT")

    assert _titles(_search(opds, "attack on titan")) == ["Shingeki no Kyojin (1977) (comicID: 2914)"]


def test_search_answers_valid_xml_for_any_text(opds):
    assert _titles(_search(opds, "\x00\x0b<zzz>&%_")) == []


def test_search_lists_the_exact_name_first(opds):
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().values(ComicName="A Saga of Kings", ComicSortName="A"))
    _rename_series(ComicName="Saga", ComicSortName="Saga")

    assert _titles(_search(opds, "saga"))[0].startswith("Saga (")


def test_search_leaves_out_series_without_files(opds):
    _rename_series(Have=0)

    assert _titles(_search(opds, "star wars")) == []


def test_search_result_pages_keep_the_search(opds, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "OPDS_PAGESIZE", 1)
    feed = _search(opds, "1977 #+?")
    seen = _titles(feed)
    _, second = _feed(opds, _links(feed, "next")[0])

    assert sorted(seen + _titles(second)) == ["Other (1977) (comicID: 5000)", "Star Wars (1977) (comicID: 2914)"]
    assert _links(second, "next") == []
    assert _titles(_feed(opds, _links(second, "previous")[0])[1]) == seen


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/opds"),
        ("GET", "/opds/opensearch.xml"),
        ("GET", "/opds/search?q=star"),
        ("HEAD", "/opds/issues/i1"),
    ],
)
def test_new_addresses_need_the_same_sign_in(opds, method, path):
    for auth in (None, ("reader", "wrong")):
        answer = opds.request(method, path, auth=auth, follow_redirects=False)
        assert answer.status_code == 401
        assert answer.headers["WWW-Authenticate"].startswith("Basic ")
    runtime.current().config.OPDS_ENABLE = False
    assert opds.request(method, path, auth=AUTH, follow_redirects=False).status_code == 404


def test_the_search_address_keeps_http_root(opds, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "HTTP_ROOT", "/comicarr/")

    assert 'template="/comicarr/opds/search?q={searchTerms}"' in opds.get("/opds/opensearch.xml", auth=AUTH).text


def test_the_address_works_without_the_last_slash(opds):
    answer = opds.get("/opds", auth=AUTH, follow_redirects=False)

    assert answer.status_code == 200
    assert ElementTree.fromstring(answer.content).tag == ATOM + "feed"


@pytest.mark.parametrize("size", [0, -5])
def test_a_page_size_below_one_does_not_loop(opds, monkeypatch, size):
    monkeypatch.setattr(runtime.current().config, "OPDS_PAGESIZE", size)
    _, first = _feed(opds, "/opds/titles")
    _, second = _feed(opds, _links(first, "next")[0])

    assert _titles(first) + _titles(second) == ["Other (1977) (comicID: 5000)", "Star Wars (1977) (comicID: 2914)"]


def test_asking_for_an_issue_with_head_does_not_mark_it_read(opds, monkeypatch):
    marked = []
    monkeypatch.setattr("comicarr.app.opds.router.mark_issue_read", lambda *args: marked.append(args))
    head = opds.head("/opds/issues/i1", auth=AUTH)

    assert head.status_code == 200 and head.content == b"" and marked == []
    got = opds.get("/opds/issues/i1", auth=AUTH)
    assert head.headers["content-length"] == str(len(got.content))
    assert head.headers["content-disposition"] == got.headers["content-disposition"]
    assert len(marked) == 1


# Adding a series stores the text "None" for an issue that has no title.
@pytest.mark.parametrize("name", [None, "", "None"])
def test_an_issue_without_a_title_is_listed_by_its_number(opds, monkeypatch, name):
    monkeypatch.setattr(runtime.current().config, "OPDS_PAGESIZE", 10)
    monkeypatch.setattr(runtime.current().config, "ANNUALS_ON", True)
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "i1").values(IssueName=name))
        conn.execute(
            annuals.insert(),
            {
                "IssueID": "a1",
                "ComicID": "2914",
                "ComicName": "Star Wars",
                "Issue_Number": "1",
                "IssueName": name,
                "ReleaseDate": "1977-05-01",
                "Location": "Star Wars 001.cbz",
            },
        )
        conn.execute(
            snatched.insert(),
            [
                {"IssueID": "i%d" % n, "ComicID": "2914", "Status": "Downloaded", "DateAdded": "2026-11-0%d" % (4 - n)}
                for n in (1, 2)
            ],
        )

    assert _titles(_feed(opds, "/opds/comics/2914")[1]) == [
        "Star Wars (1977) #3 - Part 3",
        "Star Wars (1977) #2 - Part 2",
        "Star Wars (1977) #1",
        "Annual 1",
    ]
    assert _titles(_feed(opds, "/opds/recent")[1]) == [
        "001: Star Wars #1 (In stores 1977-01-01)",
        "002: Star Wars #2 - Part 2 (In stores 1977-02-01)",
        "003: Star Wars #3 - Part 3 (In stores 1977-03-01)",
    ]


def _set_dates(**dates):
    with db.get_engine().begin() as conn:
        for issue_id, date in dates.items():
            conn.execute(issues.update().where(issues.c.IssueID == issue_id).values(DateAdded=date))


def _add_downloads(*rows):
    with db.get_engine().begin() as conn:
        conn.execute(
            snatched.insert(),
            [
                {"IssueID": issue_id, "ComicID": "2914", "Status": "Post-Processed", "DateAdded": date}
                for issue_id, date in rows
            ],
        )


def _recent(client):
    """The numbers and names listed on every page of Recent Additions."""
    href, titles = "/opds/recent", []
    while href:
        _, feed = _feed(client, href)
        titles += [title.split(" (")[0].split(" - ")[0] for title in _titles(feed)]
        href = next(iter(_links(feed, "next")), None)
    return titles


def test_recent_additions_list_an_imported_library_the_newest_first(opds):
    _set_dates(i1="2026-11-02", i2=None, i3="2026-11-02 08:00:00")
    with db.get_engine().begin() as conn:
        # Not in the library: a wanted issue, and one whose file is gone from its row.
        for issue_id, status, location in (("i4", "Wanted", "Star Wars 001.cbz"), ("i5", "Downloaded", "")):
            conn.execute(
                issues.insert(),
                {"IssueID": issue_id, "ComicID": "2914", "ComicName": "Star Wars", "Issue_Number": "9"}
                | {"Status": status, "Location": location, "DateAdded": "2026-12-01"},
            )

    assert _recent(opds) == ["001: Star Wars #3", "002: Star Wars #1", "003: Star Wars #2"]


def test_recent_additions_sort_downloads_and_imported_files_by_day(opds):
    _set_dates(i1="2026-11-05", i2="2026-11-03", i3="2026-12-01")
    _add_downloads(("i3", "2026-11-03 10:00:00"))  # Its download counts, not the day its row was added.

    assert _recent(opds) == ["001: Star Wars #1", "002: Star Wars #3", "003: Star Wars #2"]


def test_imported_files_never_push_a_download_off_the_recent_additions(opds, monkeypatch):
    monkeypatch.setattr(opds_router, "_MOST_RECENTS", 2)
    _set_dates(i1="2026-11-05", i2="2026-11-04", i3="2026-11-01")
    _add_downloads(("i3", "2026-11-02 10:00:00"))
    assert _recent(opds) == ["001: Star Wars #1", "002: Star Wars #3"]

    _add_downloads(("i2", "2026-11-01 10:00:00"))
    with count_statements(db.get_engine()) as statements:
        assert _recent(opds) == ["001: Star Wars #3", "002: Star Wars #2"]
    assert not [statement for statement in statements.statements if "coalesce" in statement.lower()]


def test_the_recent_additions_sort_missing_dates_alike_in_every_database(opds, monkeypatch):
    from sqlalchemy.dialects import mysql, postgresql

    asked = []
    select_all = db.select_all
    monkeypatch.setattr(db, "select_all", lambda stmt: asked.append(stmt) or select_all(stmt))
    _feed(opds, "/opds/recent")

    for dialect in (mysql.dialect(), postgresql.dialect()):
        ordered = [sql for sql in (str(stmt.compile(dialect=dialect)) for stmt in asked) if "ORDER BY" in sql]
        assert len(ordered) == 2
        for sql in ordered:
            # PostgreSQL would list a NULL first.
            assert sql.count(" DESC") == sql.count(") DESC") > 0
