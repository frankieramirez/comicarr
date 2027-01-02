#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A grab in Interactive Search finds the chosen release again when its GUID is a number that is new each time."""

import pytest
from sqlalchemy import select, update

from comicarr.app.config.registry import REGISTRY
from comicarr.app.core.tables import comics, interactive_search_candidates, issues, provider_searches
from comicarr.app.search import engine as search
from comicarr.app.search import interactive, interactive_sessions
from comicarr.app.search.evaluation import ReleaseCandidateEvaluation, one_per_release
from comicarr.app.search.interactive_sessions import lookalike_digest
from tests.fakes.indexers import FakeIndexers

OWNER = {"actor": "alice", "browser_session": "browser-cookie"}
GOOD = "Example Series 001 (2024) (Digital) (Alpha)"


class World(FakeIndexers):
    """A Torznab feed whose GUIDs are numbers: each offer is (title, guid, size), and ``hour`` is in its date."""

    hour = 0
    # The number is another one in each answer, and not only in each search.
    new_in_each_answer = False
    answers = 0
    shown = staticmethod(lambda query, offers: offers)

    def _feed(self, host, query):
        items = ""
        self.answers += 1
        self.queries.append(query)
        for number, (title, guid, size) in enumerate(self.shown(query, self.offers)):
            if self.new_in_each_answer:
                guid = "%s%03d" % (guid, self.answers)
            items += (
                "<item><title>%s</title><guid>%s</guid><link>http://%s/get/%s-%s</link>"
                "<pubDate>Tue, 02 Jan 2024 0%s:00:00 +0000</pubDate><size>%s</size>"
                "<enclosure url='http://%s/get/%s-%s' length='%s' type='application/x-bittorrent'/>"
                "<torznab:attr name='seeders' value='22'/><torznab:attr name='peers' value='9'/></item>"
                % (title, guid, host, guid, number, self.hour, size, host, guid, number, size)
            )
        return (
            "<?xml version='1.0'?><rss version='2.0' xmlns:torznab='http://torznab.com/schemas/2015/feed'>"
            "<channel><title>x</title>%s</channel></rss>" % items
        )


@pytest.fixture
def world(monkeypatch, tmp_path):
    fake = World(monkeypatch, tmp_path, {"Alpha": "alpha.example"})
    config = fake.config
    for name, key in REGISTRY.items():
        if not hasattr(config, name):
            setattr(config, name, key.default)
    config.LOG_DIR = config.CACHE_DIR = str(tmp_path)
    config.PREFERRED_QUALITY = 0
    (tmp_path / "comicarr.log").touch()
    config.EXTRA_TORZNABS, config.EXTRA_NEWZNABS = config.EXTRA_NEWZNABS, []
    config.NEWZNAB, config.ENABLE_TORRENTS, config.ENABLE_TORRENT_SEARCH = False, True, True
    config.ENABLE_TORZNAB = True
    monkeypatch.setattr(interactive, "start_background_thread", lambda target, *, kwargs, **_o: target(**kwargs))
    fake.sent = []
    fake.queries = []
    with fake.engine.begin() as conn:
        conn.execute(update(provider_searches).values(type="torznab"))

    def verification(matches, info):
        if not matches or not isinstance(matches[0], dict):
            return info
        fake.sent.append((matches[0]["nzbtitle"], matches[0]["IssueID"]))
        info["foundc"] = {"status": True, "info": {"journal_release_key": "r", "journal_managed": True}}
        return info

    monkeypatch.setattr(search, "verification", verification)
    yield fake
    fake.engine.dispose()


def look(world, kind="issue", id_="i1"):
    started = interactive.start_search(world.ctx, entity_type=kind, entity_id=id_, **OWNER)
    assert started.get("success"), started
    return interactive.get_search(session_id=started["session_id"], **OWNER)


def grab(world, found, title, override=False):
    chosen = next(item for item in found["candidates"] if item["candidate"]["title"] == title)
    return interactive.grab_candidate(
        world.ctx, session_id=found["session_id"], candidate_id=chosen["candidate_id"], override=override, **OWNER
    )


def reasons(found):
    return {item["candidate"]["title"]: item["verdict"]["reason_code"] for item in found["candidates"]}


SIZE = 41943040
SCAN = "Example Series 001 (2024) (Scan) (Alpha)"
REFUSED = "candidate_changed"


@pytest.mark.parametrize("hour", [0, 1], ids=["same date", "new date"])
@pytest.mark.parametrize("guid", ["7000000", "7000005"], ids=["same number", "new number"])
def test_a_number_that_changes_is_the_same_release(world, guid, hour):
    world.offers = [(GOOD, "7000000", SIZE)]
    found = look(world)
    world.offers, world.hour = [(GOOD, guid, SIZE)], hour
    assert grab(world, found, GOOD)["status"] == "submitted"
    assert world.sent == [(GOOD, "i1")]


def test_an_override_reaches_the_release_under_its_new_number(world):
    world.config.IGNORE_SEARCH_WORDS = ["scan"]
    other = "Example Series 001 (2024) (Scan) (Beta)"
    world.offers = [(other, "7000001", SIZE), (SCAN, "7000002", SIZE)]
    found = look(world)
    assert reasons(found) == {other: "ignored.search_word", SCAN: "ignored.search_word"}
    world.offers = [(other, "7000011", SIZE), (SCAN, "7000012", SIZE)]
    assert grab(world, found, SCAN, override=True)["status"] == "submitted"
    assert world.sent == [(SCAN, "i1")]


@pytest.mark.parametrize("left", [2, 1], ids=["both are still there", "one of them is gone"])
def test_two_that_look_the_same_are_never_mixed_up(world, left):
    world.offers = [(GOOD, "7000001", SIZE), (GOOD, "7000002", SIZE)]
    found = look(world)
    assert len(found["candidates"]) == 2
    world.offers = [(GOOD, "7000011", SIZE), (GOOD, "7000012", SIZE)][:left]
    assert grab(world, found, GOOD)["code"] == REFUSED
    assert world.sent == []


def test_a_second_one_that_appears_is_refused(world):
    world.offers = [(GOOD, "7000001", SIZE)]
    found = look(world)
    world.offers = [(GOOD, "7000011", SIZE), (GOOD, "7000012", SIZE)]
    assert grab(world, found, GOOD)["code"] == REFUSED


def test_another_size_is_another_release(world):
    world.offers = [(GOOD, "7000001", SIZE)]
    found = look(world)
    world.offers = [(GOOD, "7000011", SIZE + 1)]
    assert grab(world, found, GOOD)["code"] == REFUSED


def test_the_same_number_wins_over_a_lookalike(world):
    world.offers = [(GOOD, "7000001", SIZE)]
    found = look(world)
    world.offers = [(GOOD, "7000009", SIZE), (GOOD, "7000001", SIZE)]
    assert grab(world, found, GOOD)["status"] == "submitted"


@pytest.mark.parametrize("guid", ["http://alpha.example/details/%s", "magnet:?xt=urn:btih:%s", "release-%s"])
def test_any_other_guid_that_changes_is_refused_as_before(world, guid):
    world.offers = [(GOOD, guid % 1, SIZE)]
    found = look(world)
    world.offers = [(GOOD, guid % 2, SIZE)]
    assert grab(world, found, GOOD)["code"] == REFUSED


def test_the_session_keeps_no_title_and_no_link(world):
    world.offers = [(GOOD, "7000001", SIZE)]
    look(world)
    with world.engine.begin() as conn:
        saved = conn.execute(select(interactive_search_candidates.c.reconstruction_json)).scalar_one()
    assert "lookalike_digest" in saved
    assert "Example" not in saved and "http" not in saved and "/get/" not in saved


def test_lookalike_digest():
    release = {"title": GOOD, "size_bytes": SIZE, "published_at": "one"}
    digest = lookalike_digest("7000001", release)
    assert digest == lookalike_digest("7000002", dict(release, published_at="two"))
    assert digest != lookalike_digest("7000001", dict(release, size_bytes=SIZE + 1))
    assert lookalike_digest("https://alpha.example/details/1?token=a", release) is None
    assert lookalike_digest("-7000001", release) == digest
    assert lookalike_digest("7000001a", release) is None
    assert lookalike_digest("7000001", dict(release, size_bytes=None)) is None
    assert lookalike_digest("7000001", dict(release, size_bytes=0)) is None
    # The session keeps the title without addresses, and a grab compares it with the feed's.
    address = dict(release, title="Example http://alpha.example/get?apikey=secret")
    kept = dict(address, title=interactive_sessions._sanitize_public(address["title"]))
    assert lookalike_digest("7000001", address) == lookalike_digest("7000001", kept)


def test_only_a_feed_is_found_by_title_and_size():
    kept = {
        "provider_type": "ddl",
        "lookalike_digest": lookalike_digest("7000001", {"title": GOOD, "size_bytes": SIZE}),
    }
    assert interactive._lookalike(None, {"reconstruction": kept}) is None


VOLUME = "Example Series v01 (2024) (Digital) (Alpha)"


@pytest.fixture
def manga(world):
    """A manga volume is asked for as "v01" and as "vol 01", and both answers have the release."""
    with world.engine.begin() as conn:
        conn.execute(update(comics).values(ComicID="900", ContentType="manga", MonitorMode="volumes"))
        conn.execute(update(issues).values(ComicID="900"))
    world.new_in_each_answer = True
    return world


def titles(found):
    return [item["candidate"]["title"] for item in found["candidates"]]


@pytest.mark.parametrize("override", [False, True], ids=["accepted", "overridden"])
def test_a_manga_volume_whose_number_is_new_in_each_answer(manga, override):
    manga.config.IGNORE_SEARCH_WORDS = ["digital"] if override else []
    manga.offers = [(VOLUME, "7", SIZE)]
    found = look(manga)
    assert manga.queries == ["example series v01", "example series vol 01"]
    assert titles(found) == [VOLUME]
    assert found["candidates"][0]["verdict"]["accepted"] is not override
    assert grab(manga, found, VOLUME, override=override)["status"] == "submitted"
    assert manga.sent == [(VOLUME, "i1")]


@pytest.mark.parametrize("one", [None, "v01", "vol 01"], ids=["both answers", "first answer", "second answer"])
def test_two_manga_volumes_in_one_answer_stay_two(manga, one):
    """``one``: the only query whose answer has both, the other has the first of them."""
    manga.offers = [(VOLUME, "7", SIZE), (VOLUME, "8", SIZE)]
    manga.shown = lambda query, offers: offers if one is None or query.endswith(" " + one) else offers[:1]
    found = look(manga)
    assert titles(found) == [VOLUME, VOLUME]
    assert grab(manga, found, VOLUME)["code"] == REFUSED
    assert manga.sent == []


def test_two_manga_volumes_under_their_own_numbers_stay_two(manga):
    manga.new_in_each_answer = False
    manga.offers = [(VOLUME, "7", SIZE), (VOLUME, "8", SIZE)]
    assert titles(look(manga)) == [VOLUME, VOLUME]


def test_a_series_search_lists_the_release_once_under_new_numbers(world):
    world.new_in_each_answer = True
    world.offers = [(GOOD, "7", SIZE)]
    found = look(world, "series", "s1")
    assert len(world.queries) > 1
    assert titles(found) == [GOOD]
    assert grab(world, found, GOOD)["status"] == "submitted"
    assert world.sent == [(GOOD, "i1")]


def test_a_series_search_keeps_two_of_one_answer(world):
    world.new_in_each_answer = True
    world.offers = [(GOOD, "7", SIZE), (GOOD, "8", SIZE)]
    found = look(world, "series", "s1")
    assert titles(found) == [GOOD, GOOD]
    assert grab(world, found, GOOD)["code"] == REFUSED


@pytest.mark.parametrize("override", [False, True], ids=["accepted", "overridden"])
@pytest.mark.parametrize("first", ["v01", "vol 01"], ids=["lookalike first", "chosen first"])
def test_the_chosen_number_wins_in_whichever_answer_it_is(manga, monkeypatch, override, first):
    def verification(matches, info):
        if matches and isinstance(matches[0], dict):
            manga.sent.append(matches[0]["link"])
            info["foundc"] = {"status": True, "info": {}}
        return info

    monkeypatch.setattr(search, "verification", verification)
    manga.new_in_each_answer = False
    manga.config.IGNORE_SEARCH_WORDS = ["digital"] if override else []
    manga.offers = [(VOLUME, "7", SIZE)]
    found = look(manga)
    # One answer has only one that looks alike, the other only the chosen one.
    manga.offers = [(VOLUME, "8", SIZE), (VOLUME, "7", SIZE)]
    manga.shown = lambda query, offers: offers[:1] if query.endswith(" " + first) else offers[1:]
    assert grab(manga, found, VOLUME, override=override)["status"] == "submitted"
    assert [link.rsplit("/", 1)[-1] for link in manga.sent] == ["7-0"]


def test_the_chosen_number_is_one_match_although_two_answers_have_it(manga):
    with manga.engine.begin() as conn:
        conn.execute(update(comics).values(AlternateSearch="Sample Series"))
    manga.new_in_each_answer = False
    manga.offers = [(VOLUME, "7", SIZE)]
    found = look(manga)
    manga.offers = [(VOLUME, "8", SIZE), (VOLUME, "7", SIZE)]
    manga.queries.clear()
    manga.shown = lambda query, offers: offers[:1] if len(manga.queries) == 1 else offers[1:]
    assert grab(manga, found, VOLUME)["status"] == "submitted"
    assert len(manga.queries) == 4


def test_two_that_any_answer_has_together_stay_two(manga):
    with manga.engine.begin() as conn:
        conn.execute(update(comics).values(AlternateSearch="Sample Series"))
    manga.new_in_each_answer = False
    manga.offers = [(VOLUME, "7", SIZE), (VOLUME, "8", SIZE)]
    manga.shown = lambda query, offers: {1: offers[:1], 2: offers[1:]}.get(len(manga.queries), offers)
    assert titles(look(manga)) == [VOLUME, VOLUME]


def test_a_series_search_lists_the_release_once_under_all_its_names(world):
    with world.engine.begin() as conn:
        conn.execute(update(comics).values(AlternateSearch="Sample Series"))
    world.new_in_each_answer = True
    world.offers = [(GOOD, "7", SIZE)]
    assert titles(look(world, "series", "s1")) == [GOOD]
    assert len(world.queries) > 3


def test_other_results_that_cannot_be_read_do_not_stop_a_grab(world, monkeypatch):
    world.offers = [(GOOD, "7000001", SIZE)]
    found = look(world)

    def unreadable(*_args):
        raise interactive_sessions.InteractiveSearchSessionError("stored release candidate is malformed")

    monkeypatch.setattr(interactive, "other_candidates", unreadable)
    world.offers = [(GOOD, "7000002", SIZE)]
    assert grab(world, found, GOOD)["code"] == REFUSED
    world.offers = [(GOOD, "7000001", SIZE)]
    assert grab(world, found, GOOD)["status"] == "submitted"


def evaluation(guid="7", answer=1, accepted=True, type_="torznab", **candidate):
    release = {"provider": "Alpha", "title": GOOD, "size_bytes": SIZE, "pack": False, **candidate}
    hint = {"provider_type": type_, "provider_item_id": guid}
    verdict = {"accepted": accepted}
    return ReleaseCandidateEvaluation(release, verdict, reconstruction_hint=hint, answers=frozenset([answer]))


@pytest.mark.parametrize(
    "other",
    [
        {"provider": "Beta"},
        {"title": SCAN},
        {"size_bytes": SIZE + 1},
        {"pack": True},
        {"guid": "magnet:?xt=urn:btih:8"},
        {"type_": "ddl"},
        {"answer": 1},
    ],
    ids=lambda other: next(iter(other)),
)
def test_what_makes_it_another_release(other):
    first = evaluation()
    assert one_per_release([first, evaluation("8", 2)]) == [first]
    second = evaluation(**{"guid": "8", "answer": 2, **other})
    assert one_per_release([first, second]) == [first, second]


def test_without_a_size_each_number_is_a_release():
    both = [evaluation("7", 1, size_bytes=None), evaluation("8", 2, size_bytes=None)]
    assert one_per_release(both) == both


def test_the_accepted_one_stands_for_the_release():
    refused, accepted = evaluation("7", 1, accepted=False), evaluation("8", 2)
    assert one_per_release([refused, accepted]) == [accepted]
    assert one_per_release([accepted, refused]) == [accepted]


def test_the_same_title_and_size_of_another_provider_is_another_release():
    digest = lookalike_digest("7", {"title": GOOD, "size_bytes": SIZE})
    stored = {"provider_type": "torznab", "provider_name": "Alpha", "lookalike_digest": digest}
    assert interactive._same_lookalike(stored, dict(stored))
    assert not interactive._same_lookalike(stored, dict(stored, provider_name="Beta"))
