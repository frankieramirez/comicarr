#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A download that was stopped, or lost, must not hold up its issue (#1891, #1892, #1895, #1898, #1899)."""

import queue
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.activity.service import cancel_in_flight
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, failed, issues, metadata, nzblog
from comicarr.app.downloads import failed as failed_mod
from comicarr.app.downloads import grabs, handoff, journal, service
from comicarr.app.search import engine as search
from comicarr.app.search.evaluation_handoff import handoff_matches

INDEXER = "Example Indexer (torznab)"
KEY = "issue-1|example indexer"
OLD, NEW = "a" * 40, "b" * 40


@pytest.fixture(autouse=True)
def library(tmp_path, monkeypatch):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    config = SimpleNamespace(
        HIGHCOUNT=0, POST_PROCESSING=True, FAILED_DOWNLOAD_HANDLING=False, FAILED_AUTO=True, ENABLE_DDL=False
    )
    monkeypatch.setattr(ctx, "config", config)
    monkeypatch.setattr(ctx, "pp_queue", queue.Queue())
    monkeypatch.setattr(ctx, "pack_issueids_dont_queue", {})
    monkeypatch.setattr(ctx, "ddl_queued", set())
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    with engine.begin() as conn:
        conn.execute(insert(comics).values(ComicID="comic-1", ComicName="Example Comics", ComicYear="2024"))
        for number in "123":
            conn.execute(
                insert(issues).values(
                    IssueID="issue-" + number,
                    ComicID="comic-1",
                    ComicName="Example Comics",
                    Issue_Number=number,
                    Status="Snatched",
                )
            )
    yield
    shutdown_engine()


def _rows(table):
    with get_engine().connect() as conn:
        return [dict(row._mapping) for row in conn.execute(select(table))]


def _statuses():
    return {row["IssueID"][-1]: row["Status"] for row in _rows(issues)}


def _log(release_id, *numbers, provider=INDEXER, name="Example.Comics.001.2024"):
    with get_engine().begin() as conn:
        for number in numbers:
            conn.execute(
                insert(nzblog).values(IssueID="issue-" + number, NZBName=name, PROVIDER=provider, ID=release_id)
            )


def _grab(torrent_hash=OLD, name="Example.Comics.001.2024"):
    """A grab as the search makes it: reserved, sent, accepted."""
    handoff.perform_handoff(
        KEY,
        "qbittorrent",
        lambda: {"status": True, "hash": torrent_hash},
        payload={"issueid": "issue-1", "comicid": "comic-1", "provider": INDEXER, "nzbname": name},
        issueid="issue-1",
        provider=INDEXER,
        nzbname=name,
    )
    return {
        "issueid": "issue-1",
        "comicid": "comic-1",
        "hash": torrent_hash,
        "provider": INDEXER,
        "nzbname": name,
        "journal_release_key": KEY,
    }


def _watch(monkeypatch, *items):
    asked = []

    def torrentinfo(torrent_hash, **_kwargs):
        asked.append(torrent_hash)
        return {"snatch_status": "INVALID HASH", "completed": False}

    monkeypatch.setattr("comicarr.app.search.service.torrentinfo", torrentinfo)
    work = queue.Queue()
    for item in (*items, "exit"):
        work.put(item)
    service.worker_main(work)
    return asked


def test_a_stopped_torrent_does_not_touch_the_next_grab(monkeypatch):
    old = _grab()
    cancel_in_flight("journal", release_key=KEY)
    _grab(NEW, name="Example.Comics.001.2024.Other")

    assert _watch(monkeypatch, old) == []

    row = journal.read_one(KEY)
    assert (row["stage"], row["hash"]) == (journal.SNATCHED, NEW)


def test_a_stopped_torrent_is_no_longer_watched(monkeypatch):
    old = _grab()
    cancel_in_flight("journal", release_key=KEY)

    assert _watch(monkeypatch, old) == []


def test_the_current_torrent_is_watched_whatever_the_case_of_its_hash(monkeypatch):
    item = _grab(OLD.upper())

    assert _watch(monkeypatch, dict(item, hash=OLD)) == [OLD]


def test_a_stopped_usenet_download_is_not_asked_for_again(monkeypatch):
    key = "issue-1|example usenet"
    payload = {"issueid": "issue-1", "comicid": "comic-1", "provider": "Example Usenet", "NZBID": 7}
    journal.record_transition(key, journal.SNATCHED, payload=payload, issueid="issue-1", provider="Example Usenet")
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "return_nzb_queue", queue.Queue())
    asked = []

    def processor(_self, item):
        asked.append(item["NZBID"])
        return {"status": "waiting"}

    monkeypatch.setattr(service.nzbget, "NZBGet", lambda **_kw: type("Fake", (), {"processor": processor})())
    monkeypatch.setattr(service, "cdh_monitor", lambda *_a, **_kw: None)

    def watch(nzbid):
        work = queue.Queue()
        work.put({"NZBID": nzbid, "clientmode": "nzbget", "journal_release_key": key})
        work.put("exit")
        service.nzb_monitor(work)

    watch(6)
    assert asked == []
    watch(7)
    assert asked == [7]
    cancel_in_flight("journal", release_key=key)
    watch(7)
    assert asked == [7]


def test_a_conflict_that_needs_you_hides_does_not_block_the_next_grab():
    _grab()
    assert not journal.record_transition(KEY, journal.DOWNLOADED, payload={"issueid": "issue-1"}, hash=NEW)
    assert journal.read_one(KEY)["fail_reason"] == "immutable_payload_conflict:hash"
    # A late answer to the old grab must not bring it back.
    assert not journal.record_transition(KEY, journal.SNATCHED, issueid="issue-1", provider=INDEXER)

    _grab(NEW)

    row = journal.read_one(KEY)
    assert (row["stage"], row["hash"], row["fail_reason"]) == (journal.SNATCHED, NEW, None)


def test_a_pack_that_fails_after_a_restart_releases_its_issues():
    _log("post", "1", "2", provider="DDL(GetComics)")
    _log("other-post", "3", provider="DDL(GetComics)")

    service.reverse_the_pack_snatch("post-1", "comic-1")  # One part of a post that was split.
    assert _statuses() == {"1": "Snatched", "2": "Snatched", "3": "Snatched"}

    service.reverse_the_pack_snatch("post", "comic-1")

    assert _statuses() == {"1": "Wanted", "2": "Wanted", "3": "Snatched"}


def test_a_failed_pack_leaves_an_issue_that_another_download_has():
    _log("post", "1", "2", provider="DDL(GetComics)")
    _grab()

    service.reverse_the_pack_snatch("post", "comic-1")

    assert _statuses()["1"] == "Snatched"
    assert _statuses()["2"] == "Wanted"


def _fail(**overrides):
    messages = queue.Queue()
    values = {
        "nzb_name": "Example Comics 001 (2024) (digital).cbz",
        "nzb_folder": "/downloads/example",
        "queue": messages,
        "prov": INDEXER,
        "id": "release-1",
        "issueid": "issue-1",
        **overrides,
    }
    failed_mod.FailedProcessor(**values).Process()
    return messages.get_nowait()[0]["mode"]


@pytest.fixture
def numeric_issue():
    # Failed handling only takes ComicVine's numeric ids.
    with get_engine().begin() as conn:
        conn.execute(
            insert(issues).values(
                IssueID="1001", ComicID="comic-1", ComicName="Example Comics", Issue_Number="1", Status="Snatched"
            )
        )
        conn.execute(
            insert(nzblog).values(IssueID="1001", NZBName="Example.Comics.001.2024", PROVIDER=INDEXER, ID="release-1")
        )


@pytest.mark.parametrize("client_id", ["release-1", "SABnzbd_nzo_1", None])
def test_failed_handling_searches_again_for_the_rest_of_a_pack(numeric_issue, client_id):
    """#1977"""
    _log("release-1", "2", "3", provider=INDEXER)
    with get_engine().begin() as conn:
        conn.execute(update(nzblog).values(NZBName="Example.Comics.001.2024"))
        conn.execute(update(issues).where(issues.c.Issue_Number.in_(("2", "3"))).values(Status="Snatched"))

    assert _fail(nzb_name="Example.Comics.001.2024", issueid="1001", id=client_id) == "retry"

    assert (_statuses()["2"], _statuses()["3"]) == ("Wanted", "Wanted")
    pack = (INDEXER, "release-1", "Example.Comics.001.2024", "1 - 3")
    assert grabs.pack_rests("issue-2", *pack)
    assert not grabs.pack_rests("1001", *pack)


def test_a_damaged_file_with_another_name_is_found_by_its_issue(numeric_issue):
    assert _fail(issueid="1001") == "retry"

    [mark] = _rows(failed)
    assert (mark["ID"], mark["NZBName"], mark["Status"]) == ("release-1", "Example.Comics.001.2024", "Failed")
    assert {row["IssueID"]: row["Status"] for row in _rows(issues)}["1001"] == "Failed"


@pytest.mark.parametrize("other", [{"id": "release-2"}, {"prov": "Another Indexer"}, {"issueid": None}])
def test_a_damaged_file_of_another_grab_is_not_mixed_up(numeric_issue, other):
    assert _fail(**{"issueid": "1001", **other}) == "stop"
    assert _rows(failed) == []


def test_the_reason_for_refusing_a_file_is_logged(tmp_path, monkeypatch, capture_logs):
    broken = tmp_path / "Example Comics 001.cbz"
    broken.write_bytes(b"<html>not a comic</html>")
    nzstat = {
        "status": True,
        "failed": False,
        "name": broken.name,
        "location": str(broken),
        "issueid": "issue-1",
        "comicid": "comic-1",
        "download_info": {"provider": INDEXER, "id": "release-1"},
    }

    service.cdh_monitor(queue.Queue(), {"nzo_id": "nzo1"}, nzstat)

    assert "Example Comics 001.cbz was refused: Unknown file type" in capture_logs.text


def test_stopping_a_download_lets_the_issue_be_searched_for_again():
    _grab()
    _log("release-1", "1")

    cancel_in_flight("journal", release_key=KEY)

    assert _statuses() == {"1": "Wanted", "2": "Snatched", "3": "Snatched"}


def test_stopping_a_pack_releases_all_its_issues():
    _grab()
    _log("pack", "1", "2")

    cancel_in_flight("journal", release_key=KEY)

    assert _statuses() == {"1": "Wanted", "2": "Wanted", "3": "Snatched"}


def test_stopping_leaves_an_issue_that_another_download_has():
    _grab()
    journal.record_transition("issue-1|other", journal.SNATCHED, issueid="issue-1", provider="Other")

    cancel_in_flight("journal", release_key=KEY)

    assert _statuses()["1"] == "Snatched"


def test_stopping_does_not_change_an_issue_that_is_here():
    _grab()
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "issue-1").values(Status="Downloaded"))

    cancel_in_flight("journal", release_key=KEY)

    assert _statuses()["1"] == "Downloaded"


def _search_takes(release_id, name, provider=INDEXER, manual=False):
    """Whether the search goes on to send this release."""
    [match] = handoff_matches(
        [
            {
                "ComicName": "Example Comics",
                "IssueNumber": "1",
                "comyear": "2024",
                "IssueDate": "2024-01-01",
                "oneoff": False,
                "nzbid": release_id,
                "pack": False,
            }
        ],
        manual_grab=manual,
    )

    class Sent(Exception):
        pass

    def stat(_self, _key):
        raise Sent

    # The first thing after the check for a stopped release is what the provider is.
    provider_stat = type("Stat", (dict,), {"__getitem__": stat})()
    try:
        answer = search.searcher(
            provider,
            name,
            [match],
            "https://indexer.example/1",
            "issue-1",
            "comic-1",
            provider,
            provider_stat=provider_stat,
        )
    except Sent:
        return True
    assert answer == "downloadchk-fail"
    return False


@pytest.mark.parametrize("handling", [False, True])
def test_the_next_search_does_not_take_the_stopped_release_again(monkeypatch, handling):
    monkeypatch.setattr(runtime.current().config, "FAILED_DOWNLOAD_HANDLING", handling)
    monkeypatch.setattr(runtime.current(), "use_blackhole", False)
    _grab()
    _log("release-1", "1")
    cancel_in_flight("journal", release_key=KEY)

    assert not _search_takes("release-1", "Example.Comics.001.2024")
    assert not _search_takes("release-1", "Example.Comics.001.2024", provider="Example Indexer (torznab) [RSS]")
    assert _search_takes("release-2", "Example.Comics.001.2024.Other")
    # Another indexer may well have a copy that works.
    assert _search_takes("release-1", "Example.Comics.001.2024", provider="Another Indexer")
    # Somebody who picks it in Interactive Search wants exactly this one.
    assert _search_takes("release-1", "Example.Comics.001.2024", manual=True)


def test_a_download_stopped_while_it_is_sent_is_known_by_its_name(monkeypatch):
    _log("older-release", "1", name="Example.Comics.001.Older")
    handoff.reserve(
        KEY,
        "qbittorrent",
        payload={"issueid": "issue-1", "comicid": "comic-1", "provider": INDEXER},
        issueid="issue-1",
        provider=INDEXER,
        nzbname="Example.Comics.001.2024",
    )

    cancel_in_flight("journal", release_key=KEY)

    assert not _search_takes("release-1", "Example.Comics.001.2024")
    assert _search_takes("older-release", "Example.Comics.001.Older")


def test_two_stopped_releases_are_both_remembered():
    for torrent_hash, release_id, name in ((OLD, "release-1", "One"), (NEW, "release-2", "Two")):
        _grab(torrent_hash, name=name)
        with get_engine().begin() as conn:
            conn.execute(nzblog.delete())
        _log(release_id, "1", name=name)
        cancel_in_flight("journal", release_key=KEY)

    assert not _search_takes("release-1", "One")
    assert not _search_takes("release-2", "Two")
