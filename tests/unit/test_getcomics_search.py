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

"""GetComics WP REST API search (issue #904)."""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.downloads import getcomics
from comicarr.app.search import engine as search


def _post(post_id, title, link, date="2026-09-23T10:00:00", size="47 MB", year="2026"):
    return {
        "id": post_id,
        "date": date,
        "link": link,
        "title": {"rendered": title},
        "excerpt": {
            "rendered": (
                '<p style="text-align: center;"><strong>Year : </strong>%s | '
                "<strong>Size :</strong> %s</p>" % (year, size)
            )
        },
    }


class _Response:
    def __init__(self, posts, total_pages=1, status=200):
        self.status_code = status
        self.headers = {"X-WP-TotalPages": str(total_pages)}
        self._posts = posts
        self.text = ""

    def json(self):
        return self._posts


class _Session:
    def __init__(self, pages):
        self.pages = pages
        self.requests = []

    def get(self, url, params=None, **kwargs):
        self.requests.append({"url": url, "params": dict(params)})
        return self.pages[params["page"]]


def _source(session):
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.url = "https://getcomics.org"
    gc.headers = {"User-Agent": "test"}
    gc.session = session
    gc.query = {"comicname": "Absolute Batman", "issue": "24", "year": "2026"}
    gc.provider_stat = {"lastrun": 0, "hits": 0}
    gc.pack_receipts = [
        "+ TPBs",
        "+TPBs",
        "+ TPB",
        "+TPB",
        "TPB",
        "+ Deluxe Books",
        "+ Annuals",
        "+Annuals",
        " & ",
    ]
    return gc


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(DDL_QUERY_DELAY=0))
    monkeypatch.setattr(search, "last_run_check", lambda *args, **kwargs: None)


def test_wp_posts_yield_parsed_results():
    session = _Session(
        {
            1: _Response(
                [
                    _post(12345, "Absolute Batman #24 (2026)", "https://getcomics.org/absolute-batman-24-2026/"),
                    _post(12340, "Absolute Batman #23 (2026)", "https://getcomics.org/absolute-batman-23-2026/"),
                ],
                total_pages=1,
            )
        }
    )

    results = list(_source(session).perform_search_queries("Absolute Batman"))

    request = session.requests[0]
    assert request["url"] == "https://getcomics.org/wp-json/wp/v2/posts"
    assert request["params"]["search"] == "Absolute Batman"
    assert request["params"]["orderby"] == "relevance"
    assert request["params"]["page"] == 1

    assert len(results) == 2
    first = next(r for r in results if r["id"] == "12345")
    assert first["title"] == "Absolute Batman #24 (2026)"
    assert first["link"] == "https://getcomics.org/absolute-batman-24-2026/"
    assert first["size"] == "47M"
    assert first["year"] == "2026"
    assert first["pack"] is False
    assert first["site"] == "DDL(GetComics)"


def test_pages_follow_x_wp_totalpages_and_dedupe():
    session = _Session(
        {
            1: _Response(
                [_post(1, "Absolute Batman #24 (2026)", "https://getcomics.org/absolute-batman-24-2026/")],
                total_pages=2,
            ),
            2: _Response(
                [
                    _post(1, "Absolute Batman #24 (2026)", "https://getcomics.org/absolute-batman-24-2026/"),
                    _post(2, "Absolute Batman #23 (2026)", "https://getcomics.org/absolute-batman-23-2026/"),
                ],
                total_pages=2,
            ),
        }
    )

    results = list(_source(session).perform_search_queries("Absolute Batman"))

    assert [r["params"]["page"] for r in session.requests] == [1, 2]
    assert [r["id"] for r in results] == ["1", "2"]


def test_non_200_stops_without_results():
    session = _Session({1: _Response([], status=503)})

    assert list(_source(session).perform_search_queries("Absolute Batman")) == []
    assert len(session.requests) == 1


def test_posts_without_year_size_block_are_skipped():
    post = _post(7, "Absolute Batman #24 (2026)", "https://getcomics.org/absolute-batman-24-2026/")
    post["excerpt"]["rendered"] = "<p>no metadata block</p>"
    session = _Session({1: _Response([post], total_pages=1)})

    assert list(_source(session).perform_search_queries("Absolute Batman")) == []


def test_a_size_range_does_not_end_the_search():
    session = _Session(
        {
            1: _Response(
                [
                    _post(1, "Absolute Batman #24 (2026)", "https://getcomics.org/24/", size="40-60 MB"),
                    _post(2, "Absolute Batman #23 (2026)", "https://getcomics.org/23/"),
                ]
            )
        }
    )

    results = list(_source(session).perform_search_queries("Absolute Batman"))

    assert [(result["link"], result["size"]) for result in results] == [
        ("https://getcomics.org/24/", None),
        ("https://getcomics.org/23/", "47M"),
    ]


class _Unanswered(_Session):
    """A site that ends each request with the next of ``answers``, where an exception is raised."""

    def __init__(self, *answers):
        super().__init__({})
        self.answers = list(answers)

    def get(self, url, params=None, **kwargs):
        self.requests.append({"url": url, "params": dict(params)})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.mark.parametrize(
    ("answer", "code", "told"),
    [
        (_Response({}, status=403), "request_error", "GetComics refused the search (HTTP 403)."),
        (_Response({}, status=503), "request_error", "GetComics refused the search (HTTP 503)."),
        (_Response({}, status=429), "rate_limited", "GetComics refused the search (HTTP 429)."),
        (_Response({"code": "x"}), "request_error", "GetComics answered with a page instead of search results"),
    ],
)
def test_a_refused_search_is_not_an_empty_one(answer, code, told):
    source = _source(_Unanswered(answer))

    assert list(source.perform_search_queries("Absolute Batman")) == []

    assert source.failure[0] == code
    assert source.failure[1].startswith(told)


@pytest.mark.parametrize("answers", [(503, 200), (200, 503), (503, 200, 403)])
def test_one_answer_is_enough(answers):
    """Several searches are made for one issue."""
    source = _source(_Unanswered(*(_Response([] if status == 200 else {}, status=status) for status in answers)))

    for _ in answers:
        list(source.perform_search_queries("Absolute Batman"))

    assert source.failure is None


def test_a_site_that_does_not_answer_in_time_is_told(monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(DDL_QUERY_DELAY=0, PACK_PRIORITY=False))
    source = _source(_Unanswered(getcomics.requests.exceptions.ReadTimeout("30 seconds")))
    source.search_format = ["%s #%s (%s)", "%s #%s"]
    monkeypatch.setattr(source, "cookie_receipt", lambda: None)

    source.search(is_info={"chktpb": 0})

    assert source.failure == ("timeout", "GetComics did not answer in time.")


class _Catalogue(_Session):
    """A site where ``found`` maps a search to its posts, 20 to a page. Every other search finds nothing."""

    def __init__(self, found):
        super().__init__({})
        self.found = found

    def get(self, url, params=None, **kwargs):
        self.requests.append((params["search"], params["page"]))
        posts = self.found.get(params["search"], [])
        first = (params["page"] - 1) * 20
        return _Response(posts[first : first + 20], total_pages=max(1, -(-len(posts) // 20)))


def _other_posts(count):
    return [_post(n, "Batman Beyond #%d (2026)" % n, "https://getcomics.org/%d/" % n) for n in range(count)]


def _search_issue(monkeypatch, found, series_year="2016", **config):
    settings = {"DDL_QUERY_DELAY": 0, "PACK_PRIORITY": False, "IGNORE_SEARCH_WORDS": [], **config}
    monkeypatch.setattr(runtime.current(), "config", SimpleNamespace(**settings))
    source = _source(_Catalogue(found))
    source.query = {"comicname": "Batman", "issue": "5", "year": "2018"}
    source.search_format = ['"%s #%s (%s)"', "%s #%s (%s)", "%s #%s", "%s %s"]
    monkeypatch.setattr(source, "cookie_receipt", lambda: None)
    seen = []

    class Evaluator:
        def evaluate(self, entries, _info, prefer_pack=None):
            links = [entry["link"] for entry in entries]
            seen.extend(links)
            return SimpleNamespace(selected=[link for link in links if link.endswith("/pack/")])

    matches = source.search({"chktpb": 0, "SeriesYear": series_year}, evaluator=Evaluator())
    return matches, source.session.requests, seen


_USUAL = ['"Batman #5 (2018)"', "Batman #5 (2018)", "Batman #5"]


def test_a_well_known_name_does_not_read_every_page(monkeypatch):
    matches, requests, _seen = _search_issue(monkeypatch, {"Batman 5": _other_posts(4000)})

    assert matches == []
    assert requests == [
        *((query, 1) for query in _USUAL),
        *(("Batman 5", page) for page in range(1, 6)),
        ("Batman 2016", 1),
    ]


def test_a_pack_on_a_page_that_was_left_is_found_by_the_year_of_the_series(monkeypatch):
    pack = _post(9999, "Batman #1 \u2013 50 (2016-2018)", "https://getcomics.org/pack/", year="2016-2018")

    matches, requests, _seen = _search_issue(
        monkeypatch, {"Batman 5": [*_other_posts(4000), pack], "Batman 2016": [*_other_posts(30), pack]}
    )

    assert matches == ["https://getcomics.org/pack/"]
    assert requests[-2:] == [("Batman 2016", 1), ("Batman 2016", 2)]


@pytest.mark.parametrize("count", [0, 20, 100])
def test_up_to_five_pages_are_all_read_and_no_search_is_added(monkeypatch, count):
    _matches, requests, seen = _search_issue(monkeypatch, {"Batman 5": _other_posts(count)})

    assert len(seen) == count
    assert requests == [
        *((query, 1) for query in _USUAL),
        *(("Batman 5", page) for page in range(1, max(1, count // 20) + 1)),
    ]


@pytest.mark.parametrize("series_year", [None, "None", ""])
def test_a_series_without_a_year_adds_no_search(monkeypatch, series_year):
    _matches, requests, _seen = _search_issue(monkeypatch, {"Batman 5": _other_posts(4000)}, series_year)

    assert requests[-1] == ("Batman 5", 5)
