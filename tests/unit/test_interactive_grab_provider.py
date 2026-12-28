#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A grab re-checks its release with the provider it came from, and with no other."""

import pytest

from comicarr.app.downloads.getcomics import GC
from comicarr.app.search import engine as search
from comicarr.app.search import interactive, search_history
from comicarr.app.search import service as search_service
from tests.fakes.indexers import FakeIndexers

OWNER = {"actor": "alice", "browser_session": "browser-cookie"}
HOSTS = {"Alpha": "alpha.test", "Beta": "beta.test", "Gamma": "gamma.test"}


@pytest.fixture
def indexers(monkeypatch, tmp_path):
    fake = FakeIndexers(monkeypatch, tmp_path, HOSTS)
    monkeypatch.setattr(interactive, "start_background_thread", lambda target, *, kwargs, **_options: target(**kwargs))
    yield fake
    fake.engine.dispose()


@pytest.fixture
def handoffs(monkeypatch):
    sent = []

    def verification(matches, info):
        if not matches or not isinstance(matches[0], dict):  # a provider pass hands nothing off
            return info
        sent.append(matches[0])
        info["foundc"] = {"status": True, "info": {"journal_release_key": "release-1", "journal_managed": True}}
        return info

    monkeypatch.setattr(search, "verification", verification)
    return sent


def _search(indexers, entity_type="issue", entity_id="i1"):
    started = interactive.start_search(indexers.ctx, entity_type=entity_type, entity_id=entity_id, **OWNER)
    found = interactive.get_search(session_id=started["session_id"], **OWNER)
    assert found["state"] == "complete"
    return found


def _grab(indexers, found, provider, title="", override=False):
    candidate = next(
        item
        for item in found["candidates"]
        if item["candidate"]["provider"] == provider and title in item["candidate"]["title"]
    )
    indexers.requests.clear()
    return interactive.grab_candidate(
        indexers.ctx,
        session_id=found["session_id"],
        candidate_id=candidate["candidate_id"],
        override=override,
        **OWNER,
    )


def test_grab_asks_only_the_provider_the_release_came_from(indexers, handoffs):
    found = _search(indexers)
    assert [item["candidate"]["provider"] for item in found["candidates"]] == list(HOSTS)

    result = _grab(indexers, found, "Beta")

    assert result["status"] == "submitted"
    assert indexers.asked() == {"beta.test": 1}
    assert handoffs[0]["link"].startswith("http://beta.test/")


def test_a_release_that_its_own_provider_dropped_is_still_refused(indexers, handoffs):
    found = _search(indexers)
    listed = indexers.titles
    indexers.titles = lambda host, query: [] if host == "beta.test" else listed(host, query)

    result = _grab(indexers, found, "Beta")

    assert result["code"] == "candidate_changed"
    assert handoffs == []


def test_a_release_that_its_provider_now_lists_twice_is_still_refused(indexers, handoffs):
    found = _search(indexers)
    listed = indexers.titles
    indexers.titles = lambda host, query: listed(host, query) * 2

    # Only accepted duplicates are suppressed; two overrideable ones both match.
    indexers.config.IGNORE_SEARCH_WORDS = ["Digital"]
    assert _grab(indexers, found, "Beta")["code"] == "candidate_changed"
    assert handoffs == []


def test_overriding_a_pack_from_other_years_takes_only_that_pack(indexers, handoffs, monkeypatch, tmp_path):
    def posts(_self, query):
        # Only a later query finds the second pack, and the search stops at the first accepted one.
        last, years = (8, "1990-1994") if query.startswith('"') else (9, "1980-1984")
        yield {
            "title": "Example Series #1 - %s" % last,
            "filename": "Example Series #1 - %s (%s)" % (last, years),
            "series": "Example Series",
            "issues": "1 - %s" % last,
            "year": years,
            "pack": True,
            "gc_booktype": "issue",
            "size": "400M",
            "pubdate": "Tue, 02 Jan 2024 00:00:00",
            "link": "http://getcomics.test/%s" % last,
            "id": str(last),
            "site": "DDL(GetComics)",
        }

    monkeypatch.setattr(GC, "perform_search_queries", posts)
    monkeypatch.setattr(GC, "cookie_receipt", lambda _self: None)
    vars(indexers.config).update(
        ENABLE_DDL=True,
        ENABLE_GETCOMICS=True,
        ENABLE_PROXY=False,
        PACK_PRIORITY=False,
        DDL_QUERY_DELAY=0,
        SECURE_DIR=str(tmp_path),
    )
    indexers.config.PROVIDER_ORDER["3"] = "DDL(GetComics)"
    found = _search(indexers)
    packs = [item for item in found["candidates"] if item["candidate"]["pack"]]
    assert {(item["candidate"]["title"], item["verdict"]["reason_code"]) for item in packs} == {
        ("Example Series #1 - 8", "rejected.year_mismatch"),
        ("Example Series #1 - 9", "rejected.year_mismatch"),
    }

    result = _grab(indexers, found, "DDL(GetComics)", title="1 - 9", override=True)

    assert result["status"] == "submitted"
    assert indexers.requests == []
    assert [sent["entry"]["id"] for sent in handoffs] == ["9"]


def test_grab_from_a_provider_that_is_blocked_now_is_refused_without_a_request(indexers, handoffs, monkeypatch):
    found = _search(indexers)
    monkeypatch.setattr(search_service, "block_provider_check", lambda name, **_kwargs: name == "Beta")

    assert _grab(indexers, found, "Beta")["code"] == "candidate_changed"
    assert indexers.requests == []
    assert handoffs == []


def test_grab_from_a_renamed_provider_asks_every_provider(indexers, handoffs):
    """Nothing in the plan has the stored name, so the check stays as wide as it was."""
    found = _search(indexers)
    entry = indexers.config.EXTRA_NEWZNABS[1]
    indexers.config.EXTRA_NEWZNABS[1] = ("Delta", *entry[1:])

    assert _grab(indexers, found, "Beta")["code"] == "candidate_changed"
    assert indexers.asked() == dict.fromkeys(HOSTS.values(), 1)
    assert handoffs == []


def test_grab_keeps_what_the_whole_search_saw_on_the_issue_page(indexers, handoffs):
    found = _search(indexers)
    before = search_history.read("i1")
    assert before["providers"] == sorted(HOSTS)

    assert _grab(indexers, found, "Beta")["status"] == "submitted"

    assert search_history.read("i1") == before


def test_the_provider_scope_ends_with_the_block(indexers):
    with search.only_provider("Beta"):
        assert search.provider_order(comic_id="s1")["prov_order"] == ["newznab: Beta"]
    assert len(search.provider_order(comic_id="s1")["prov_order"]) == 3
