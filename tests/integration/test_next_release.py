#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A Usenet download that fails is followed by a search for another release, three times at most.

The grabs go through the real handoff to the recorded SABnzbd and NZBGet, and
what the search would take next is asked of the real ``searcher``.
"""

import datetime
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from comicarr.app.attention import ResolutionRequest, read, resolve
from comicarr.app.core import db, pacing, runtime
from comicarr.app.core.tables import (
    acquisition_run_items,
    acquisition_runs,
    activity_events,
    annuals,
    comics,
    failed,
    issues,
    manga_volumes,
    nzblog,
    pipeline_journal,
    snatched,
    storyarcs,
)
from comicarr.app.downloads import (
    folder_watch,
    grabs,
    inflight_sweep,
    journal,
    next_release,
    postprocessing,
    recovery,
    sab_reconcile,
)
from comicarr.app.search import engine
from comicarr.app.search.commands import SearchCommand, enqueue_search_command
from comicarr.app.search.evaluation_handoff import handoff_matches
from comicarr.app.search.queue import LATER, NEW_ISSUE, ROUTINE
from tests.fakes import pipeline
from tests.integration.test_acquisition_pipeline import _isolated_db, _ready_search_route, nzb, sab  # noqa: F401

ISSUE = pipeline.ISSUE_ID
ONE = "Absolute.Batman.001.2024.Digital.Zone-Empire"
TWO = "Absolute.Batman.001.2024.Digital.Son.of.Ultron-Empire"
THREE = "Absolute.Batman.001.2024.Digital.Shan-Empire"
FOUR = "Absolute.Batman.001.2024.Webrip"
NEXT, ASK, SEVERAL, NO_OTHER = (
    "download_failed_next_release",
    "download_failed_no_auto_handling",
    "download_failed_several_releases",
    "download_failed_no_other_release",
)


@pytest.fixture(autouse=True)
def auto_search(_isolated_db, monkeypatch):  # noqa: F811
    job = SimpleNamespace(next_run_time=datetime.datetime.now(datetime.timezone.utc))
    monkeypatch.setattr(runtime.current(), "scheduler", SimpleNamespace(get_job={"search": job}.get), raising=False)
    monkeypatch.setattr(runtime.current(), "use_blackhole", False, raising=False)
    monkeypatch.setattr(runtime.current(), "nzb_pool", None, raising=False)
    monkeypatch.setattr(runtime.current(), "sn_pool", None, raising=False)
    monkeypatch.setattr(pacing, "stopped_within", lambda _seconds: False)
    return job


def _watch(monkeypatch):
    waits = iter(range(20))
    with monkeypatch.context() as patch:
        stopping = SimpleNamespace(wait=lambda _seconds: next(waits, None) is None)
        patch.setattr(runtime.current(), "stopping", stopping, raising=False)
        folder_watch.FolderWatch(SimpleNamespace(running=False, rest_until=0.0))._run()


@pytest.fixture
def fail(request, tmp_path, monkeypatch):
    """Send a release to the client and let it fail. Returns ``(fail reason, search that was queued)``."""

    def fail(name=ONE, release_id=None, indexer="Example Indexer", client="sab", found_by="watch", picked=False):
        fake = request.getfixturevalue(client)
        monkeypatch.setattr(pipeline, "INDEXER", indexer)
        monkeypatch.setattr(pipeline, "INDEXER_ID", release_id or "id-of-" + name)
        follows = found_by == "monitor"
        for setting in ("SAB_CLIENT_POST_PROCESSING", "NZBGET_CLIENT_POST_PROCESSING"):
            monkeypatch.setattr(runtime.current().config, setting, follows)
        send = pipeline.send_to_sab if client == "sab" else pipeline.send_to_nzbget
        _response, item = send(pipeline.cached_nzb(tmp_path, name), name)
        key = pipeline.release_key(name)
        if picked:
            journal.record_transition(key, journal.SNATCHED, payload={"picked": True})
        job = list(fake.jobs)[-1]
        fake.fail(job, *([] if client == "sab" else ["health"]))
        if found_by == "watch":
            _watch(monkeypatch)
        elif found_by == "restart":
            recovery.replay_pipeline()
        elif client == "sab":
            pipeline.monitor_sab(item)
        else:
            pipeline.monitor_nzbget(item)
        while not runtime.current().pp_queue.empty():
            pipeline.post_process_next()
        row = journal.read_one(key)
        assert row["stage"] == journal.FAILED
        return row["fail_reason"], _queued_search()

    return fail


def _queued_search():
    queue = runtime.current().search_queue
    if queue.empty():
        return None
    command = SearchCommand.from_mapping(queue.get_nowait())
    assert queue.empty()
    return command


def _status():
    return db.select_one(select(issues.c.Status).where(issues.c.IssueID == ISSUE))["Status"]


def _needs_you():
    return [(group.base_reason, member.issue_id) for group in read().groups for member in group.members]


def _an_hour_passes(hours=1):
    """What was written so far was written ``hours`` ago."""
    with db.get_engine().begin() as conn:
        for row in conn.execute(select(failed)).mappings().all():
            earlier = datetime.datetime.fromisoformat(row["DateFailed"]) - datetime.timedelta(hours=hours)
            conn.execute(
                failed.update()
                .where(failed.c.NZBName == row["NZBName"], failed.c.Provider == row["Provider"])
                .values(DateFailed=earlier.strftime("%Y-%m-%d %H:%M:%S"))
            )
        for row in conn.execute(select(acquisition_runs)).mappings().all():
            earlier = datetime.datetime.fromisoformat(row["created_at"]) - datetime.timedelta(hours=hours)
            conn.execute(
                acquisition_runs.update()
                .where(acquisition_runs.c.run_id == row["run_id"])
                .values(created_at=earlier.isoformat())
            )
        for row in conn.execute(select(pipeline_journal)).mappings().all():
            earlier = datetime.datetime.fromisoformat(row["updated_date"]) - datetime.timedelta(hours=hours)
            conn.execute(
                pipeline_journal.update()
                .where(pipeline_journal.c.release_key == row["release_key"])
                .values(updated_date=earlier.strftime("%Y-%m-%d %H:%M:%S"))
            )


def _match(name, release_id=None):
    return {
        "ComicName": pipeline.SERIES,
        "IssueNumber": "1",
        "comyear": "2024",
        "IssueDate": "2024-12-01",
        "oneoff": False,
        "nzbid": release_id or "id-of-" + name,
        "pack": False,
    }


def _search_takes(name, release_id=None, indexer="Example Indexer", manual=False, kind="newznab"):
    """Whether the search goes on to send this release."""

    class Sent(Exception):
        pass

    class Stat(dict):
        def get(self, _key, _default=None):
            return kind

        def __getitem__(self, _key):
            raise Sent

    [match] = handoff_matches([_match(name, release_id)], manual_grab=manual)
    try:
        answer = engine.searcher(
            "newznab", name, [match], "https://x.example/1", ISSUE, pipeline.COMIC_ID, indexer, provider_stat=Stat(on=1)
        )
    except Sent:
        return True
    assert answer == "downloadchk-fail"
    return False


@pytest.mark.parametrize("found_by", ["watch", "monitor", "restart"])
@pytest.mark.parametrize("client", ["sab", "nzb"])
def test_a_failed_download_is_followed_by_a_search_for_another_release(fail, client, found_by):
    reason, search = fail(client=client, found_by=found_by)

    assert reason == NEXT
    assert search.issueid == ISSUE
    # Behind a person's searches, and held back while an indexer asks for a pause.
    assert (search.queue_priority, search.skips_hold, search.manual) == (ROUTINE, False, False)
    assert _status() == "Wanted"
    assert _needs_you() == []
    assert not _search_takes(ONE)
    assert _search_takes(TWO)


@pytest.mark.parametrize("found_by", ["watch", "monitor", "restart"])
def test_after_three_releases_a_person_is_asked(fail, found_by):
    assert fail(ONE, found_by=found_by)[0] == NEXT
    assert fail(TWO, found_by=found_by)[0] == NEXT

    assert fail(THREE, found_by=found_by) == (SEVERAL, None)

    assert _needs_you() == [(SEVERAL, ISSUE)]
    assert _status() == "Snatched"


def test_retry_after_three_releases_looks_for_a_fourth_and_counts_from_one_again(fail, monkeypatch):
    for name in (ONE, TWO, THREE):
        fail(name)
    _an_hour_passes()
    _ready_search_route(monkeypatch)

    request = ResolutionRequest(action="retry", release_keys=(pipeline.release_key(),), actor="operator")
    assert resolve(SimpleNamespace(config=runtime.current().config), request).success

    assert _queued_search().issueid == ISSUE
    assert _needs_you() == []
    assert [_search_takes(name) for name in (ONE, TWO, THREE, FOUR)] == [False, False, False, True]
    assert fail(FOUR)[0] == NEXT


def test_the_count_starts_again_after_a_month(fail):
    fail(ONE)
    fail(TWO)
    _an_hour_passes(hours=31 * 24)

    assert fail(THREE)[0] == NEXT
    assert not _search_takes(ONE)


def test_the_same_release_at_a_second_indexer_is_not_another_release(fail):
    fail(ONE)
    # Two indexers do not write a name the same way.
    same = ONE.replace(".", " ") + ".nzb"

    assert not _search_takes(same, "other-id", indexer="Another Indexer")
    assert _search_takes(TWO, "id-of-" + ONE, indexer="Another Indexer")

    # Somebody who takes it all the same does not use up a second try.
    fail(same, "other-id", indexer="Another Indexer")
    assert fail(TWO)[0] == NEXT


def test_interactive_search_and_other_routes_still_offer_the_failed_release(fail):
    fail(ONE)

    assert _search_takes(ONE, manual=True)
    assert _search_takes(ONE, kind="torznab")
    runtime.current().use_blackhole = True
    assert _search_takes(ONE)


def test_a_release_that_a_person_picked_is_told_and_not_replaced(fail):
    assert fail(ONE, picked=True) == (ASK, None)
    assert _needs_you() == [(ASK, ISSUE)]
    assert not _search_takes(ONE)


def test_the_journal_knows_which_grab_a_person_picked(sab, tmp_path, monkeypatch):  # noqa: F811
    """The next automatic grab from the same indexer reuses the row and must not inherit it."""
    body = pipeline.cached_nzb(tmp_path).read_bytes()
    answer = SimpleNamespace(
        status_code=200, headers={"x-dnzb-name": pipeline.RELEASE}, iter_content=lambda chunk_size: [body]
    )
    monkeypatch.setattr(engine, "get_http_session", lambda **_: SimpleNamespace(get=lambda *_args, **_kwargs: answer))
    for name, value in {"CACHE_DIR": str(tmp_path / "cache"), "ENABLE_DDL": False, "ENFORCE_PERMS": False}.items():
        monkeypatch.setattr(runtime.current().config, name, value)
    monkeypatch.setattr(runtime.current(), "user_agent", "test", raising=False)
    key = journal.release_key(ISSUE, "Example Indexer")

    def grab(name, manual):
        [match] = handoff_matches([_match(name)], manual_grab=manual)
        newznab = ("Example Indexer", "https://x.example", "1", "key", "0")
        link, stat = "https://x.example/1", {"type": "newznab"}
        ids = ISSUE, pipeline.COMIC_ID
        engine.searcher("newznab", name, [match], link, *ids, "Example Indexer", newznab=newznab, provider_stat=stat)
        assert journal.read_one(key)["stage"] == journal.SNATCHED
        return json.loads(journal.read_one(key)["payload_json"]).get("picked", False)

    assert grab(ONE, True) is True
    journal.mark_failed(key, ASK)
    assert grab(TWO, False) is False


def test_switched_off_a_failed_download_is_told_as_before(sab, fail, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runtime.current().config, "RETRY_FAILED_DOWNLOADS", False)

    assert fail(ONE) == (ASK, None)
    assert _needs_you() == [(ASK, ISSUE)]
    assert db.select_all(select(failed)) == []
    assert _search_takes(ONE)


def test_failed_download_handling_keeps_what_it_did(sab, monkeypatch, tmp_path):  # noqa: F811
    config = runtime.current().config
    monkeypatch.setattr(config, "FAILED_DOWNLOAD_HANDLING", True)
    monkeypatch.setattr(config, "SAB_CLIENT_POST_PROCESSING", True)
    _response, item = pipeline.send_to_sab(sab.nzb)
    sab.fail(list(sab.jobs)[-1])
    pipeline.monitor_sab(item)

    pipeline.post_process_next()

    assert journal.read_one(pipeline.release_key())["fail_reason"] == ASK
    assert [row["Status"] for row in db.select_all(select(failed))] == ["Failed"]
    assert _queued_search() is None


def test_failed_download_handling_goes_by_its_own_list(fail, monkeypatch):
    fail(ONE)
    monkeypatch.setattr(runtime.current().config, "FAILED_DOWNLOAD_HANDLING", True)

    assert _search_takes(ONE)


def test_switched_off_halfway_a_person_is_told_at_once(fail, monkeypatch):
    fail(ONE)
    monkeypatch.setattr(runtime.current().config, "RETRY_FAILED_DOWNLOADS", False)

    assert fail(TWO) == (ASK, None)
    assert _search_takes(ONE)


def _series(**values):
    with db.get_engine().begin() as conn:
        conn.execute(comics.update().values(**values))


def _pack(issue_id="issue-2"):
    with db.get_engine().begin() as conn:
        row = {**pipeline.comic_issue_row(), "IssueID": issue_id, "Issue_Number": "2", "Status": "Snatched"}
        conn.execute(issues.insert().values(**row))
        link = {"IssueID": issue_id, "PROVIDER": "Example Indexer", "ID": "id-of-" + ONE, "NZBName": ONE}
        conn.execute(nzblog.insert().values(**link))


@pytest.mark.parametrize("why", ["paused", "no auto-search", "pack"])
def test_a_person_is_told_when_comicarr_should_not_search(sab, fail, auto_search, why):  # noqa: F811
    {
        "paused": lambda: _series(Status="Paused"),
        "no auto-search": lambda: setattr(auto_search, "next_run_time", None),
        "pack": _pack,
    }[why]()

    assert fail(ONE) == (ASK, None)
    assert _needs_you() == [(ASK, ISSUE)]


def _status_of(issue_id):
    return db.select_one(select(issues.c.Status).where(issues.c.IssueID == issue_id))["Status"]


def _pack_rests(issue_id, release_id="id-of-" + ONE, indexer="Example Indexer"):
    return grabs.pack_rests(issue_id, indexer, release_id, ONE, "1 - 2")


@pytest.mark.parametrize("retry", [True, False], ids=["retry-on", "retry-off"])
@pytest.mark.parametrize("client", ["sab", "nzb"])
def test_the_other_issues_of_a_failed_pack_are_searched_for_again(fail, request, monkeypatch, client, retry):
    """#1977"""
    request.getfixturevalue(client)
    monkeypatch.setattr(runtime.current().config, "RETRY_FAILED_DOWNLOADS", retry)
    _pack()

    assert fail(ONE, client=client) == (ASK, None)

    assert (_status(), _status_of("issue-2")) == ("Snatched", "Wanted")
    # Not with the same pack, or it would fail for each of them.
    assert _pack_rests("issue-2")
    assert not _pack_rests("issue-2", release_id="another")
    assert not _pack_rests("issue-2", indexer="Another Indexer")
    # Retry under Needs you may take it once more.
    assert not _pack_rests(ISSUE)


def test_a_failed_pack_is_tried_again_after_a_month(sab, fail, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runtime.current().config, "RETRY_FAILED_DOWNLOADS", False)
    _pack()
    fail(ONE)
    _an_hour_passes(hours=24 * 29)
    assert _pack_rests("issue-2")
    _an_hour_passes(hours=24 * 2)
    assert not _pack_rests("issue-2")


def test_only_the_issues_that_still_wait_for_the_failed_pack_are_wanted_again(fail):
    _pack()
    _pack("issue-3")
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "issue-3").values(Status="Downloaded"))

    fail(ONE)

    assert (_status_of("issue-2"), _status_of("issue-3")) == ("Wanted", "Downloaded")


def test_a_pack_whose_import_failed_keeps_its_issues(sab, monkeypatch, tmp_path):  # noqa: F811
    """A person can still import what is in it."""
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", True)
    monkeypatch.setattr(pipeline, "INDEXER", "Example Indexer")
    monkeypatch.setattr(pipeline, "INDEXER_ID", "id-of-" + ONE)
    _pack()
    _response, item = pipeline.send_to_sab(pipeline.cached_nzb(tmp_path, ONE), ONE)
    sab.fail_on_script(list(sab.jobs)[-1], "/done/" + ONE, "clean.sh")
    pipeline.monitor_sab(item)
    while not runtime.current().pp_queue.empty():
        pipeline.post_process_next()

    assert _status_of("issue-2") == "Snatched"
    assert not _pack_rests("issue-2")


@pytest.mark.parametrize("status", ["Skipped", "Ignored", "Archived"])
def test_an_issue_that_is_no_longer_wanted_is_not_searched(fail, monkeypatch, status):
    """Somebody changed it while the download was on its way."""
    sent = pipeline.snatch_record.foundsearch

    def foundsearch(*args, **kwargs):
        sent(*args, **kwargs)
        with db.get_engine().begin() as conn:
            conn.execute(issues.update().values(Status=status))

    monkeypatch.setattr(pipeline.snatch_record, "foundsearch", foundsearch)

    assert fail(ONE) == (ASK, None)
    assert _status() == status


def test_an_issue_with_another_grab_on_its_way_is_left_to_that_grab(fail):
    key = "%s|torrents" % ISSUE
    journal.record_transition(key, journal.SNATCHED, issueid=ISSUE, downloader_type="qbittorrent")

    assert fail(ONE, found_by="monitor") == (NEXT, None)
    assert _status() == "Snatched"


def test_a_failed_script_or_a_damaged_file_is_never_answered_with_another_release(sab, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", True)
    for name, spoil in (
        (ONE, lambda job: sab.fail_on_script(job, "/done/" + ONE, "clean.sh")),
        (TWO, lambda job: sab.complete(job, _damaged(sab, TWO))),
    ):
        _response, item = pipeline.send_to_sab(pipeline.cached_nzb(tmp_path, name), name)
        spoil(list(sab.jobs)[-1])
        pipeline.monitor_sab(item)
        while not runtime.current().pp_queue.empty():
            pipeline.post_process_next()

        assert journal.read_one(pipeline.release_key(name))["fail_reason"] == ASK
        assert _queued_search() is None
        assert db.select_all(select(failed)) == []


def _damaged(sab, name):  # noqa: F811
    path = sab.local_complete / sab.category / name / pipeline.FILENAME
    path.parent.mkdir(parents=True)
    path.write_bytes(pipeline.comic_archive()[:500])
    return str(path)


def _many_issues(count):
    with db.get_engine().begin() as conn:
        for number in range(count):
            conn.execute(issues.insert().values(**{**pipeline.comic_issue_row(), "IssueID": "many-%d" % number}))


def _fifty_fail(sab, tmp_path, monkeypatch, start=0, count=50):  # noqa: F811
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", True)
    for number in range(start, start + count):
        name = "Release.%d" % number
        monkeypatch.setattr(pipeline, "INDEXER_ID", name)
        _response, item = pipeline.send_to_sab(
            pipeline.cached_nzb(tmp_path, name), name, issueid="many-%d" % (number % 50)
        )
        sab.fail(list(sab.jobs)[-1])
        pipeline.monitor_sab(item)


def test_a_bad_usenet_provider_does_not_turn_fifty_failures_into_a_hundred_and_fifty(sab, tmp_path, monkeypatch):  # noqa: F811
    _many_issues(50)

    _fifty_fail(sab, tmp_path, monkeypatch)

    assert runtime.current().search_queue.qsize() == 5
    reasons = [row["fail_reason"] for row in db.select_all(select(pipeline_journal.c.fail_reason))]
    assert (reasons.count(NEXT), reasons.count(ASK)) == (5, 45)
    # The other 45 releases are not to blame: Retry may take them again when the provider works.
    assert len(db.select_all(select(failed))) == 5


def test_searches_go_on_once_a_download_arrives_again(sab, tmp_path, monkeypatch):  # noqa: F811
    _many_issues(50)
    _fifty_fail(sab, tmp_path, monkeypatch, count=6)
    _an_hour_passes()
    assert next_release.nothing_arrives()
    # A direct download of a failed one says nothing about Usenet.
    _add(snatched, IssueID="many-0", Status="Post-Processed", DateAdded=journal.now())
    assert next_release.nothing_arrives()
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", False)
    pipeline.send_to_sab(pipeline.cached_nzb(tmp_path))
    assert next_release.nothing_arrives()

    pipeline.write_download(sab.local_complete / "comics" / pipeline.RELEASE / pipeline.FILENAME)
    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(sab.local_complete), "source": "monitor"})

    assert _status() == "Downloaded"
    assert not next_release.nothing_arrives()


def test_the_pass_at_startup_leaves_a_retried_failure_alone(fail):
    """The issue was marked Snatched by the grab that followed. An old failure must not undo that."""
    from comicarr.app.attention import _reconciliation

    fail(ONE)
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(Status="Snatched"))

    _reconciliation.reconcile_existing_excluded_rows()

    assert _status() == "Snatched"


def test_when_the_search_cannot_be_queued_the_issue_stays_wanted(fail, monkeypatch):
    monkeypatch.setattr(runtime.current().search_queue, "put", lambda _item: 1 / 0)

    assert fail(ONE) == (NEXT, None)
    assert _status() == "Wanted"


def test_a_file_that_arrives_after_three_failures_leaves_needs_you(fail, sab):  # noqa: F811
    for name in (ONE, TWO, THREE):
        fail(name)
    assert _needs_you()
    pipeline.write_download(sab.local_complete / "comics" / pipeline.RELEASE / pipeline.FILENAME)

    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(sab.local_complete), "source": "monitor"})

    assert _status() == "Downloaded"
    assert _needs_you() == []


def test_an_automatic_search_does_not_start_the_count_again(fail):
    fail(ONE)
    fail(TWO)
    _an_hour_passes()
    enqueue_search_command({"issueid": ISSUE, "comicid": pipeline.COMIC_ID}, trigger="search_all")
    runtime.current().search_queue.get_nowait()

    assert fail(THREE)[0] == SEVERAL
    assert db.select_all(select(acquisition_run_items))


def _sent(issue_id, comic_id="comic"):
    key = journal.release_key(issue_id, "Example Indexer", nzbname=issue_id)
    payload = {"issueid": issue_id, "comicid": comic_id, "provider": "Example Indexer", "nzbname": issue_id}
    payload["route"] = "sabnzbd"
    journal.record_transition(key, journal.SNATCHED, payload=payload, issueid=issue_id, downloader_type="sabnzbd")
    return key


def _add(table, **values):
    with db.get_engine().begin() as conn:
        conn.execute(table.insert().values(**values))


def test_a_chapter_and_an_annual_are_searched_again(sab):  # noqa: F811
    runtime.current().config.ANNUALS_ON = True
    _add(comics, ComicID="md-1", ComicName="Manga", ComicYear="2020", Status="Active", ContentType="manga")
    row = {"ComicName": "Manga", "Status": "Snatched", "ReleaseDate": "2021-01-01", "Issue_Number": "5"}
    _add(issues, IssueID="md-1-ch5", ComicID="md-1", **row)
    _add(annuals, IssueID="annual-1", ComicID=pipeline.COMIC_ID, **row)

    for issue_id, entity_type in (("md-1-ch5", "issue"), ("annual-1", "annual")):
        assert next_release.close_failed_download(_sent(issue_id), client_gave_up=True) == NEXT
        search = _queued_search()
        assert (search.issueid, search.entity_type) == (issue_id, entity_type)


def test_a_person_is_told_about_what_only_an_arc_or_a_volume_list_knows_and_about_one_offs(sab):  # noqa: F811
    runtime.current().config.HIGHCOUNT = 900005
    _add(storyarcs, IssueArcID="arc-1", StoryArcID="1", ComicName="Saga", Status="Snatched", ReleaseDate="2021-01-01")
    _add(
        manga_volumes, VolumeID="md-1-v2", updated_at="2026-01-01", ComicID="md-1", VolumeNumber="2", Status="Snatched"
    )

    for issue_id in ("arc-1", "md-1-v2", "900003"):
        assert next_release.close_failed_download(_sent(issue_id), client_gave_up=True) == ASK
    assert _queued_search() is None
    # The number of a one-off can be given to another comic after a restart.
    assert {row["IssueID"] for row in db.select_all(select(failed))} == {"arc-1", "md-1-v2"}


def test_two_that_find_the_same_failure_search_once(sab, monkeypatch):  # noqa: F811
    """The watch and a Reconcile pressed at the same moment have both read the open row."""
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(Status="Snatched"))
    key = _sent(ISSUE)
    decide = next_release._decide

    def meanwhile(*args):
        answer = decide(*args)
        monkeypatch.setattr(next_release, "_decide", decide)
        assert next_release.close_failed_download(key, client_gave_up=True) == NEXT
        return answer

    monkeypatch.setattr(next_release, "_decide", meanwhile)
    next_release.close_failed_download(key, client_gave_up=True)

    assert _queued_search().issueid == ISSUE
    assert len(db.select_all(select(failed))) == 1


def test_a_failure_is_told_when_the_history_cannot_be_read(fail, monkeypatch):
    monkeypatch.setattr(next_release, "nothing_arrives", lambda: 1 / 0)

    assert fail(ONE) == (ASK, None)
    assert _needs_you() == [(ASK, ISSUE)]


def _a_day_later(hours=25):
    _an_hour_passes(hours)
    inflight_sweep.sweep()


def _set_status(status):
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(Status=status))


def _import_file(sab):  # noqa: F811
    pipeline.write_download(sab.local_complete / "comics" / pipeline.RELEASE / pipeline.FILENAME)
    postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": str(sab.local_complete), "source": "monitor"})
    assert _status() == "Downloaded"


@pytest.mark.parametrize("post_processing", [True, False])
def test_an_issue_that_no_other_release_turned_up_for_is_told_after_a_day(fail, monkeypatch, post_processing):
    monkeypatch.setattr(runtime.current().config, "POST_PROCESSING", post_processing, raising=False)
    fail(ONE)
    _a_day_later(hours=23)
    assert _needs_you() == []

    _a_day_later(hours=2)

    assert _needs_you() == [(NO_OTHER, ISSUE)]
    # The daily search goes on.
    assert _status() == "Wanted"
    [first, told] = db.select_all(
        select(activity_events).where(activity_events.c.reason_code.isnot(None)).order_by(activity_events.c.event_id)
    )
    assert (first["reason_code"], first["reason_detail"]) == (NEXT, ONE)
    assert (told["reason_code"], told["reason_detail"], told["subject_id"]) == (NO_OTHER, ONE, ISSUE)

    assert not journal.reopen_failed(pipeline.release_key(), NEXT, NO_OTHER)
    updated = journal.read_one(pipeline.release_key())["updated_date"]
    _a_day_later()
    assert _needs_you() == [(NO_OTHER, ISSUE)]
    assert journal.read_one(pipeline.release_key())["updated_date"] < updated


def test_nobody_is_asked_twice_about_the_same_failure(fail, monkeypatch):
    fail(ONE)
    _a_day_later()
    _ready_search_route(monkeypatch)
    request = ResolutionRequest(action="retry", release_keys=(pipeline.release_key(),), actor="operator")
    assert resolve(SimpleNamespace(config=runtime.current().config), request).success
    assert _queued_search().skips_hold

    _a_day_later()

    assert _needs_you() == []


def test_two_failed_releases_of_one_issue_are_one_entry(fail):
    fail(ONE)
    _an_hour_passes()
    fail(TWO, indexer="Another Indexer")

    for _ in range(2):
        _a_day_later()
        assert _needs_you() == [(NO_OTHER, ISSUE)]
    assert journal.read_one(pipeline.release_key())["fail_reason"] == NO_OTHER


@pytest.mark.parametrize("status", ["Snatched", "Skipped", "Archived"])
def test_the_entry_leaves_when_the_issue_is_no_longer_wanted(fail, status):
    fail(ONE)
    _a_day_later()
    assert _needs_you()

    _set_status(status)
    inflight_sweep.sweep()

    assert _needs_you() == []
    _set_status("Wanted")
    _a_day_later()
    assert _needs_you() == []


def test_an_issue_that_is_being_grabbed_or_is_no_longer_wanted_is_not_told(fail):
    fail(ONE)
    _set_status("Skipped")
    _a_day_later()
    _set_status("Wanted")
    journal.record_transition("%s|torrents" % ISSUE, journal.SNATCHED, issueid=ISSUE, downloader_type="qbittorrent")
    inflight_sweep.sweep()

    assert _needs_you() == []


def test_the_next_failure_is_told_again_and_the_file_ends_it(fail, sab):  # noqa: F811
    fail(ONE)
    _a_day_later()
    assert fail(TWO, indexer="Another Indexer")[0] == NEXT
    _a_day_later()
    assert _needs_you() == [(NO_OTHER, ISSUE)]

    _import_file(sab)

    assert _needs_you() == []


def test_a_restart_between_the_failure_and_its_search_does_not_leave_it_silent(fail, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(next_release, "_search_again", lambda _issue: None)
        fail(ONE)

    _a_day_later()

    assert _needs_you() == [(NO_OTHER, ISSUE)]


def test_a_restart_before_the_failure_is_recorded_does_not_count_it_twice(sab, monkeypatch):  # noqa: F811
    _set_status("Snatched")
    key = _sent(ISSUE)

    assert next_release._decide(key, True) == next_release._decide(key, True)
    assert next_release.close_failed_download(key, client_gave_up=True) == NEXT

    assert next_release._releases_failed(ISSUE) == 1


def _auto_search(monkeypatch):
    monkeypatch.setattr(engine, "search_providers_available", lambda _config: True)
    engine.searchforissue()
    queue, found = runtime.current().search_queue, []
    while not queue.empty():
        found.append(queue.get_nowait()["queue_priority"])
    return found


def test_a_dead_issue_takes_turns_with_the_older_ones_after_three_days(fail, monkeypatch):
    today = datetime.date.today().isoformat()
    fail(ONE)
    with db.get_engine().begin() as conn:
        conn.execute(issues.update().values(DateAdded=today, ReleaseDate=today))

    assert _auto_search(monkeypatch) == [NEW_ISSUE]
    _an_hour_passes(hours=71)
    assert _auto_search(monkeypatch) == [NEW_ISSUE]
    _an_hour_passes(hours=2)
    assert _auto_search(monkeypatch) == [LATER]

    monkeypatch.setattr(runtime.current().config, "RETRY_FAILED_DOWNLOADS", False)
    assert _auto_search(monkeypatch) == [NEW_ISSUE]


def _statuses():
    return {row["NZBName"]: row["Status"] for row in db.select_all(select(failed))}


def test_releases_that_failed_in_an_outage_get_one_more_chance(sab, tmp_path, monkeypatch, fail):  # noqa: F811
    _many_issues(50)
    _fifty_fail(sab, tmp_path, monkeypatch, count=5)
    _an_hour_passes()
    inflight_sweep.sweep()
    assert next_release.is_put_aside("many-0", "Example Indexer", "Release.0", "Release.0")

    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", False)
    pipeline.send_to_sab(pipeline.cached_nzb(tmp_path))
    _import_file(sab)
    inflight_sweep.sweep()

    assert set(_statuses().values()) == {next_release.FORGIVEN}
    assert not next_release.is_put_aside("many-0", "Example Indexer", "Release.0", "Release.0")
    assert next_release._releases_failed("many-0") == 0

    # A second failure is the release's own.
    while not runtime.current().search_queue.empty():
        runtime.current().search_queue.get_nowait()
    _fifty_fail(sab, tmp_path, monkeypatch, count=5)
    assert set(_statuses().values()) == {next_release.DEAD_TWICE}
    _an_hour_passes()
    _add(snatched, IssueID=ISSUE, Status="Post-Processed", DateAdded=journal.now())
    inflight_sweep.sweep()
    assert next_release.is_put_aside("many-0", "Example Indexer", "Release.0", "Release.0")


def test_an_outage_of_more_than_a_day_is_still_one(sab, tmp_path, monkeypatch):  # noqa: F811
    _many_issues(50)
    _fifty_fail(sab, tmp_path, monkeypatch, count=5)
    _an_hour_passes(hours=30)
    _fifty_fail(sab, tmp_path, monkeypatch, start=5, count=1)

    assert set(_statuses().values()) == {next_release.SUSPECT}


def test_four_dead_releases_are_not_an_outage(sab, tmp_path, monkeypatch):  # noqa: F811
    _many_issues(50)
    _fifty_fail(sab, tmp_path, monkeypatch, count=4)

    assert set(_statuses().values()) == {next_release.DEAD}


def test_a_clock_that_was_wrong_does_not_stop_the_searches(sab, tmp_path, monkeypatch, fail):  # noqa: F811
    _many_issues(50)
    _fifty_fail(sab, tmp_path, monkeypatch, count=5)
    enqueue_search_command({"issueid": ISSUE, "comicid": pipeline.COMIC_ID}, trigger="issue_wanted")
    while not runtime.current().search_queue.empty():
        runtime.current().search_queue.get_nowait()
    _an_hour_passes(hours=-24 * 200)

    assert fail(ONE)[0] == NEXT
    assert next_release._releases_failed(ISSUE) == 1
    _an_hour_passes(hours=-24 * 200)
    inflight_sweep.sweep()
    assert (NO_OTHER, ISSUE) in _needs_you()


@pytest.mark.parametrize("removed", [True, False])
def test_late_news_of_the_first_download_does_not_hurt_the_second(sab, tmp_path, monkeypatch, removed):  # noqa: F811
    """The sweep closed the first failure, and the search sent another release under the same journal row."""
    monkeypatch.setattr(runtime.current().config, "SAB_CLIENT_POST_PROCESSING", True)
    monkeypatch.setattr(runtime.current().config, "SAB_REMOVE_FAILED", removed)
    _response, first = pipeline.send_to_sab(pipeline.cached_nzb(tmp_path, ONE), ONE)
    sab.fail(list(sab.jobs)[-1])
    key = pipeline.release_key(ONE)
    assert sab_reconcile.queue_completed_postprocess(journal.read_one(key))["action"] == "failed"
    monkeypatch.setattr(pipeline, "INDEXER_ID", "id-of-two")
    pipeline.send_to_sab(pipeline.cached_nzb(tmp_path, TWO), TWO)
    second = journal.read_one(key)

    for _ in range(4):
        pipeline.monitor_sab(first)

    assert journal.read_one(key) == second
    assert _status() == "Snatched"
    assert set(_statuses()) == {ONE}
