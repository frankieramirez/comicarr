#  Copyright (C) 2026 Comicarr contributors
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

"""ComicVine client behavior, pinned with recorded responses (#1415).

The HTTP session is faked; each test checks the URL Comicarr asks for and what
it makes of ComicVine's answer.
"""

import json
import re
from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.dom.minidom import parseString

import pytest

from comicarr.app.core import runtime
from comicarr.app.metadata import cv
from comicarr.app.search import mb

VOLUME_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<response><error>OK</error><number_of_total_results>1</number_of_total_results>
<results>
  <aliases>Saga Vol 1
Saga (2012)
</aliases>
  <count_of_issues>2</count_of_issues>
  <deck>Star-crossed lovers on the run.</deck>
  <description>&lt;p&gt;An ongoing series.&lt;/p&gt;</description>
  <first_issue><id>4000-1</id><name>Chapter One</name><issue_number>1</issue_number></first_issue>
  <image><icon_url>https://img.example/icon.jpg</icon_url><small_url>https://img.example/small.jpg</small_url><super_url>https://img.example/super.jpg</super_url><thumb_url>https://img.example/thumb.jpg</thumb_url></image>
  <issues>
    <issue><id>4000-1</id><name>Chapter One</name><issue_number>1</issue_number><site_detail_url>https://cv.example/issue/1</site_detail_url></issue>
    <issue><id>4000-2</id><name>Chapter Two</name><issue_number>2</issue_number><site_detail_url>https://cv.example/issue/2</site_detail_url></issue>
  </issues>
  <name>Saga</name>
  <publisher><id>4010-1</id><name>Image</name></publisher>
  <site_detail_url>https://cv.example/volume/43</site_detail_url>
  <start_year>2012</start_year>
</results></response>
"""


def _issues_page(total, issues):
    body = "".join(
        "<issue><cover_date>%s</cover_date><store_date>%s</store_date><id>%s</id>"
        "<image><small_url>https://img.example/%s-s.jpg</small_url><medium_url>https://img.example/%s-m.jpg</medium_url></image>"
        "<issue_number>%s</issue_number><name>%s</name></issue>" % (cover, store, iid, iid, iid, number, name)
        for iid, number, name, cover, store in issues
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?><response><error>OK</error>'
        "<number_of_total_results>%d</number_of_total_results><results>%s</results></response>" % (total, body)
    ).encode()


class _Session:
    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self.urls = []

    def get(self, url, params=None, verify=None, timeout=None):
        self.urls.append(url)
        body = self.bodies.pop(0)
        return SimpleNamespace(
            status_code=200,
            content=body,
            text=body.decode(),
            json=lambda: json.loads(body),
        )


@pytest.fixture
def comicvine(monkeypatch):
    config = SimpleNamespace(
        COMICVINE_API="key123",
        CV_ONLY=True,
        CV_CACHE_ENABLED=False,
        CV_VERIFY=True,
        CV_CACHE_TTL_SEARCH=3600,
        CV_CACHE_TTL_METADATA=86400,
        CV_CACHE_TTL_ARC=86400,
        PROBLEM_DATES=[],
        PROBLEM_DATES_SECONDS=0,
    )
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "cv_url", "https://cv.example/api/")
    monkeypatch.setattr(runtime.current(), "cv_rate_limiter", MagicMock())
    monkeypatch.setattr(runtime.current(), "cv_timeout", 30)
    monkeypatch.setattr(runtime.current(), "cv_cache", None)
    monkeypatch.setattr(runtime.current(), "backend_status_cv", "unknown")

    def install(*bodies):
        session = _Session(*bodies)
        monkeypatch.setattr(runtime.current(), "cv_session", session)
        return session

    return install


def test_without_an_api_key_nothing_is_requested(comicvine, monkeypatch):
    session = comicvine()
    monkeypatch.setattr(runtime.current().config, "COMICVINE_API", None)

    assert cv.pulldetails("43", "comic") is None
    assert session.urls == []


def test_a_volume_is_fetched_by_its_4050_id(comicvine):
    session = comicvine(VOLUME_XML)

    dom = cv.pulldetails("43", "comic")

    assert session.urls == [
        "https://cv.example/api/volume/4050-43/?api_key=key123&format=xml&field_list=name,count_of_issues,"
        "issues,start_year,site_detail_url,image,publisher,description,first_issue,deck,aliases"
    ]
    assert dom.getElementsByTagName("start_year")[0].firstChild.wholeText == "2012"
    assert runtime.current().backend_status_cv == "up"


def test_a_single_issue_is_fetched_as_json(comicvine):
    session = comicvine(json.dumps({"results": {"id": 4242, "issue_number": "1"}}).encode())

    payload = cv.pulldetails(None, "single_issue", issueid="4242")

    assert session.urls == ["https://cv.example/api/issue/4000-4242?api_key=key123&format=json"]
    assert payload["results"]["id"] == 4242


def test_an_unreachable_comicvine_marks_the_backend_down(comicvine, monkeypatch):
    def boom(*_a, **_k):
        raise ConnectionError("refused")

    monkeypatch.setattr(runtime.current(), "cv_session", SimpleNamespace(get=boom))

    assert cv.pulldetails("43", "comic") is None
    assert runtime.current().backend_status_cv == "down"


def test_get_comic_reads_the_series_from_a_volume(comicvine):
    comicvine(VOLUME_XML)

    comic = cv.getComic("43", "comic")

    assert comic["ComicName"] == "Saga"
    assert comic["ComicPublisher"] == "Image"
    assert comic["ComicYear"] == "2012"
    assert comic["ComicIssues"] == "2"
    assert comic["FirstIssueID"] == "4000-1"
    assert comic["ComicURL"] == "https://cv.example/volume/43"
    assert comic["Aliases"] == "Saga Vol 1##Saga (2012)"
    assert comic["ComicImage"] == "https://img.example/super.jpg"
    assert comic["ComicImageALT"] == "https://img.example/small.jpg"
    assert comic["ComicThumbURL"] == "https://img.example/thumb.jpg"
    assert comic["Issue_List"] == "None"


def _count_walks(dom):
    """Count each full walk of the document, by the tag it looks for."""
    walks = Counter()
    walk = dom.getElementsByTagName

    def counting(tag):
        walks[tag] += 1
        return walk(tag)

    dom.getElementsByTagName = counting
    return walks


def test_a_long_series_is_read_in_one_walk_for_names(comicvine):
    issues = "".join(
        "<issue><id>%d</id><name>Chapter %d</name><issue_number>%d</issue_number>"
        "<site_detail_url>https://cv.example/issue/%d</site_detail_url></issue>" % (n, n, n, n)
        for n in range(1, 301)
    ).encode()
    dom = parseString(re.sub(rb"<issues>.*</issues>", b"<issues>" + issues + b"</issues>", VOLUME_XML, flags=re.DOTALL))
    walks = _count_walks(dom)

    comic = cv.GetComicInfo("43", dom)

    assert walks["name"] == 1
    assert (comic["ComicName"], comic["ComicPublisher"], comic["ComicIssues"]) == ("Saga", "Image", "300")


@pytest.mark.parametrize(
    ("name", "publisher", "expected"),
    [
        (b"<name>Saga</name>", b"", ("Saga", "Unknown")),
        (b"<name>Saga</name>", b"<publisher><id>1</id><name></name></publisher>", ("Saga", "Unknown")),
        (
            b"<name> <![CDATA[Cloak & Dagger]]> </name>",
            b"<publisher><id>1</id><name>Image</name></publisher>",
            ("Cloak & Dagger", "Image"),
        ),
        (b"<name></name>", b"<publisher><id>1</id><name>Image</name></publisher>", None),
    ],
)
def test_only_the_volumes_own_name_and_publisher_are_read(comicvine, name, publisher, expected):
    body = VOLUME_XML.replace(b"<name>Saga</name>", name).replace(
        b"<publisher><id>4010-1</id><name>Image</name></publisher>", publisher
    )

    comic = cv.GetComicInfo("43", parseString(body))

    assert (comic and (comic["ComicName"], comic["ComicPublisher"])) == expected


@pytest.mark.parametrize(
    ("first_appearance", "year"),
    [(b"", None), (b"<first_appeared_in_issue><id>5</id><name>One</name></first_appeared_in_issue>", "2012")],
)
def test_a_long_story_arc_is_read_in_one_walk_for_ids(comicvine, monkeypatch, first_appearance, year):
    issues = b"".join(b"<issue><id>%d</id><name>Part</name></issue>" % n for n in range(1, 301))
    arc = b"<response><results><issues>" + issues + b"</issues>" + first_appearance + b"</results></response>"
    dom = parseString(arc)
    walks = _count_walks(dom)
    session = comicvine(arc, b"<response><results><cover_date>2012-03-14</cover_date></results></response>")
    monkeypatch.setattr(mb, "parseString", lambda _content: dom)
    monkeypatch.setattr(mb, "listStoryArcs", dict)
    monkeypatch.setattr(mb, "haveit_for_comicvine", lambda *_a: "No")

    info = mb.storyarcinfo("77")

    assert walks["id"] == 1
    assert (info["issues"], info["comicyear"]) == (300, year)
    assert len(session.urls) == (2 if year else 1)


def test_get_comic_pages_through_a_volumes_issue_list(comicvine):
    first = [("%d" % n, str(n), "Chapter %d" % n, "2012-%02d-01" % (n % 12 + 1), "2012-01-01") for n in range(1, 101)]
    session = comicvine(
        _issues_page(102, first),
        _issues_page(
            102,
            [
                ("101", "101", "Chapter 101", "2011-12-01", "0000-00-00"),
                ("102", "Issue #102", "", "0000-00-00", "2020-01-01"),
            ],
        ),
    )

    result = cv.getComic("43", "issue")

    assert [url.rsplit("&offset=", 1)[1] for url in session.urls] == ["0", "100"]
    assert "filter=volume:43" in session.urls[0]
    issues = result["issuechoice"]
    assert len(issues) == 102
    assert issues[0] == {
        "Comic_ID": "43",
        "Issue_ID": "1",
        "Issue_Number": "1",
        "Issue_Date": "2012-02-01",
        "Store_Date": "2012-01-01",
        "Digital_Date": "0000-00-00",
        "Issue_Name": "Chapter 1",
        "Image": "https://img.example/1-s.jpg",
        "ImageALT": "https://img.example/1-m.jpg",
    }
    assert issues[-1]["Issue_Number"] == "102", "an 'Issue #' prefix is dropped"
    assert result["firstdate"] == "2011-12-01", "a 0000-00-00 cover date never counts as the first"


def test_an_issue_description_with_a_digital_date_sets_it(comicvine):
    page = _issues_page(1, [("7", "7", "Seven", "2015-05-01", "2015-04-01")]).replace(
        b"<issue_number>",
        b"<description>Released digitally Mar 4, 2015 before the print edition.</description><issue_number>",
    )
    comicvine(page)

    result = cv.getComic("43", "issue")

    assert result["issuechoice"][0]["Digital_Date"] == "2015-03-04"


def test_get_comic_reports_a_failed_issue_fetch(comicvine, monkeypatch):
    comicvine()
    monkeypatch.setattr(runtime.current().config, "COMICVINE_API", None)

    assert cv.getComic("43", "issue") is False


ERROR_XML = (
    b"<response><error>Rate limit exceeded. Slow down cowboy.</error><number_of_total_results>0"
    b"</number_of_total_results><status_code>107</status_code><results></results></response>"
)


@pytest.mark.parametrize("last_page", [ERROR_XML, b"<html>gateway timeout", _issues_page(101, [])])
@pytest.mark.parametrize("arc", [False, True])
def test_an_issue_list_missing_a_page_is_not_returned(comicvine, last_page, arc):
    first = [("%d" % n, str(n), "Chapter %d" % n, "2012-01-01", "2012-01-01") for n in range(1, 101)]
    page = _issues_page(101, first)
    if arc:
        page = page.replace(b"</issue>", b"<volume><id>43</id><name>Saga</name></volume></issue>")
    comicvine(page, last_page)

    if arc:
        result = cv.getComic(None, "issue", arcid="9", arclist="1,1|2,2")
    else:
        result = cv.getComic("43", "issue")

    assert result is False


def test_an_issue_list_that_shrank_between_pages_is_complete(comicvine):
    """A cached first page can count an issue ComicVine has removed since."""
    first = [("%d" % n, str(n), "Chapter %d" % n, "2012-01-01", "2012-01-01") for n in range(1, 101)]
    comicvine(_issues_page(101, first), _issues_page(100, []))

    assert len(cv.getComic("43", "issue")["issuechoice"]) == 100


def test_an_error_answer_is_neither_returned_nor_cached(comicvine, monkeypatch):
    comicvine(ERROR_XML, VOLUME_XML)
    cache = MagicMock()
    cache.get.return_value = ERROR_XML
    monkeypatch.setattr(runtime.current(), "cv_cache", cache)
    monkeypatch.setattr(runtime.current().config, "CV_CACHE_ENABLED", True)

    assert cv.pulldetails("43", "comic") is None
    cache.set.assert_not_called()

    assert cv.pulldetails("43", "comic") is not None, "an error cached by an older version is asked for again"
    cache.set.assert_called_once()


def test_a_volume_issue_list_is_read_when_cv_only_is_off(comicvine, monkeypatch):
    monkeypatch.setattr(runtime.current().config, "CV_ONLY", False)
    dom = parseString(VOLUME_XML)

    issues, firstdate = cv.GetIssuesInfo("43", dom)

    # Inherited behavior: ids are read by position from the end of the issue count.
    assert [issue["Issue_ID"] for issue in issues] == ["4000-1", "4000-1"]
    assert firstdate == "2099-00-00"


def test_a_reached_request_limit_is_no_answer(comicvine, monkeypatch):
    """#1818"""
    warnings = []
    monkeypatch.setattr(cv.logger, "warn", warnings.append)
    monkeypatch.setattr(runtime.current(), "cv_limit_reached_at", None)
    comicvine(json.dumps({"error": "Rate limit exceeded.", "status_code": 107, "results": []}).encode())

    assert cv.limit_reached_since(0) is False
    assert cv.pulldetails(None, "single_issue", issueid="1") is None
    assert cv.limit_reached_since(0) is True
    assert any("Rate limit exceeded" in line for line in warnings)


@pytest.mark.parametrize("rtype", ["single_issue", "comic"])
def test_a_page_that_is_not_comicvines_is_neither_returned_nor_cached(comicvine, monkeypatch, rtype):
    cache = MagicMock(get=MagicMock(return_value=None))
    monkeypatch.setattr(runtime.current().config, "CV_CACHE_ENABLED", True)
    monkeypatch.setattr(runtime.current(), "cv_cache", cache)
    page = b"<html><body>Log in</body></html>" if rtype == "comic" else b'{"message": "log in"}'
    comicvine(page)

    assert cv.pulldetails("43", rtype, issueid="1") is None
    cache.set.assert_not_called()
