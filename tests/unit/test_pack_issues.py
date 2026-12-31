#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The issues of a pack that fails, is stopped or lacks some of them are searched for again."""

import datetime
import json
import queue
import threading

import pytest
from sqlalchemy import delete, insert, select, update

from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.activity.service import cancel_in_flight
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import activity_events, comics, ddl_info, failed, issues, metadata, nzblog
from comicarr.app.downloads import grabs, journal, postprocess_match, postprocessing, service
from comicarr.app.search import engine as search
from comicarr.app.search.evaluation_handoff import handoff_matches
from tests.fakes import pipeline

GETCOMICS = "DDL(GetComics)"
SEARCHED = pipeline.ISSUE_ID
KEY = journal.release_key(SEARCHED, "DDL", discriminant="post")
IDS = {SEARCHED if number == 1 else str(900 + number): number for number in range(1, 5)}


@pytest.fixture(autouse=True)
def series_root(tmp_path, monkeypatch):
    state = runtime.current()
    monkeypatch.setattr(state, "data_dir", str(tmp_path))
    config = pipeline.default_config(
        DDL_LOCATION=str(tmp_path / "downloads"),
        CHECK_FOLDER=str(tmp_path / "downloads"),
        FILE_OPTS="copy",
        ENABLE_META=False,
        CACHE_DIR=str(tmp_path / "cache"),
        DESTINATION_DIR=str(tmp_path / "library"),
    )
    monkeypatch.setattr(state, "config", config, raising=False)
    monkeypatch.setattr(state, "use_sabnzbd", False, raising=False)
    monkeypatch.setattr(state, "use_nzbget", False, raising=False)
    monkeypatch.setattr(state, "use_blackhole", False, raising=False)
    monkeypatch.setattr(state, "acquisition_workers_blocked", False, raising=False)
    monkeypatch.setattr(state, "pp_queue", queue.Queue(), raising=False)
    monkeypatch.setattr(state, "api_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(state, "pack_issueids_dont_queue", {})
    monkeypatch.setattr(postprocess_match, "wait_until_settled", lambda _path: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    root = tmp_path / "library" / "Absolute Batman (2024)"
    root.mkdir(parents=True)
    just_refreshed = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db.get_engine().begin() as conn:
        conn.execute(insert(comics).values(**{**pipeline.comic_series_row(root), "LastUpdated": just_refreshed}))
        for issue_id, number in IDS.items():
            row = {"IssueID": issue_id, "Issue_Number": str(number), "Int_IssueNumber": number * 1000}
            conn.execute(insert(issues).values(**{**pipeline.comic_issue_row(), **row, "Status": "Snatched"}))
    yield root
    db.shutdown_engine()


def _statuses():
    return {int(row["Issue_Number"]): row["Status"] for row in db.select_all(select(issues))}


def _set(number, **values):
    with db.get_engine().begin() as conn:
        conn.execute(update(issues).where(issues.c.Issue_Number == str(number)).values(**values))


def _pack(release_id="post", numbers=(1, 2, 3, 4), status="Downloading", pack=1):
    """A post that the search took: the download history has it for every issue it names."""
    with db.get_engine().begin() as conn:
        conn.execute(
            insert(ddl_info).values(
                ID=release_id, status=status, pack=pack, packinfo=json.dumps({"pack_numbers": "1 - 4", "pack": True})
            )
        )
        for issue_id, number in IDS.items():
            if number in numbers:
                # One row for each issue and provider: a later post takes it over.
                conn.execute(delete(nzblog).where(nzblog.c.IssueID == issue_id))
                values = {"NZBName": "Absolute.Batman.1", "PROVIDER": GETCOMICS, "ID": release_id}
                conn.execute(insert(nzblog).values(IssueID=issue_id, **values))


def _payload(**more):
    return {"issueid": SEARCHED, "comicid": pipeline.COMIC_ID, "provider": "DDL", "id": "post", "ddl": True, **more}


def _reserve():
    journal.record_transition(
        KEY, journal.RESERVED, payload=_payload(), issueid=SEARCHED, provider="DDL", downloader_type="ddl"
    )


def _failed_download(issue_id=SEARCHED, hours_ago=1):
    at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours_ago)
    with db.get_engine().begin() as conn:
        conn.execute(
            insert(activity_events).values(
                activity="download",
                status="failed",
                subject_type="issue",
                subject_id=issue_id,
                subject_label="Absolute Batman",
                release_key=journal.release_key(issue_id, "DDL", discriminant="post"),
                created_at=at.isoformat(),
            )
        )


def _search_takes(number=2, release_id="post", numbers="1 - 4", manual=False):
    """Whether the search goes on to send this pack for an issue."""
    candidate = {
        "ComicName": "Absolute Batman",
        "IssueNumber": str(number),
        "comyear": "2024",
        "IssueDate": "2024-01-01",
        "oneoff": False,
        "nzbid": release_id,
        "pack": True,
        "pack_numbers": numbers,
        "pack_issuelist": None,
    }

    class Sent(Exception):
        pass

    def stat(_self, _key):
        raise Sent

    # The first thing after the checks is what the provider is.
    provider_stat = type("Stat", (dict,), {"__getitem__": stat})()
    issue_id = next(issue_id for issue_id, its in IDS.items() if its == number)
    match = handoff_matches([candidate], manual_grab=manual)
    link = "https://posts.example/1"
    name = "Absolute.Batman.%s" % number
    try:
        answer = search.searcher(
            GETCOMICS, name, match, link, issue_id, pipeline.COMIC_ID, GETCOMICS, provider_stat=provider_stat
        )
    except Sent:
        return True
    assert answer == "downloadchk-fail"
    return False


# The pack is taken


def test_a_pack_marks_only_the_issues_that_somebody_waits_for(monkeypatch):
    for number, status in enumerate(("Wanted", "Failed", "Skipped", "Downloaded"), start=1):
        _set(number, Status=status)
    sent = {"nzbid": "post", "nzbname": "Absolute.Batman", "sent_to": "DDL", "alt_nzbname": None, "SARC": None}
    monkeypatch.setattr(search, "searcher", lambda *_a, **_kw: sent)
    monkeypatch.setattr(search, "nzbname_create", lambda *_a, **_kw: "Absolute.Batman")
    monkeypatch.setattr(search, "notify_snatch", lambda *_a, **_kw: None)
    marked = []
    monkeypatch.setattr(search.snatch_record, "foundsearch", lambda _comic, issue, **_kw: marked.append(IDS[issue]))
    match = {
        "downloadit": True,
        "chkit": None,
        "ComicTitle": "Absolute Batman #1 - 4",
        "nzbid": "post",
        "nzbtitle": "Absolute Batman #1 - 4",
        "comyear": "2024",
        "nzbprov": GETCOMICS,
        "tmpprov": GETCOMICS,
        "IssueID": SEARCHED,
        "ComicID": pipeline.COMIC_ID,
        "newznab": None,
        "torznab": None,
        "provider_stat": {},
        "pack": True,
        "pack_numbers": "1 - 4",
        "pack_issuelist": {"issues": [{"issueid": issue_id} for issue_id in IDS]},
        "entry": {"id": "post", "link": "https://posts.example/1", "series": "Absolute Batman", "year": "2024"},
    }
    info = {
        "nzbprov": GETCOMICS,
        "RSS": "no",
        "foundc": {"status": False, "info": None},
        "ComicName": "Absolute Batman",
        "ComicYear": "2024",
        "IssueID": SEARCHED,
        "ComicID": pipeline.COMIC_ID,
        "SARC": None,
        "IssueArcID": None,
        "smode": "want",
        "oneoff": False,
        "IssueNumber": "1",
    }

    search.verification([match], info)

    assert marked == [1, 2]
    # The import finds every file of the pack by the history.
    assert len(db.select_all(select(nzblog))) == 4


# The pack fails or is stopped


def test_a_failed_pack_gives_back_only_what_is_still_on_its_way():
    _pack()
    _set(1, Status="Wanted")
    _set(2, Status="Skipped", AcquisitionIntent="skipped")
    _set(3, Status="Downloaded")

    service.reverse_the_pack_snatch("post", pipeline.COMIC_ID)

    assert _statuses() == {1: "Wanted", 2: "Skipped", 3: "Downloaded", 4: "Wanted"}


def test_an_issue_that_somebody_does_not_want_is_not_searched_for():
    _pack()
    _set(2, AcquisitionIntent="skipped")
    _set(3, AcquisitionIntent="ignored")
    _set(4, AcquisitionIntent="wanted")

    service.reverse_the_pack_snatch("post", pipeline.COMIC_ID)

    assert _statuses() == {1: "Wanted", 2: "Skipped", 3: "Ignored", 4: "Wanted"}


@pytest.mark.parametrize("waits", [True, False])
def test_a_failed_pack_leaves_the_issues_that_another_pack_brings(waits):
    _pack()
    runtime.current().pack_issueids_dont_queue.update(dict.fromkeys(IDS, "post"))
    _pack("other", numbers=(3, 4), status="Queued" if waits else "Failed")
    if not waits:
        # Its turn came: the row is for the issue it was grabbed for, not for the rest.
        journal.record_transition("903|ddl||other", journal.SNATCHED, issueid="903", provider="DDL")

    service.reverse_the_pack_snatch("post", pipeline.COMIC_ID)

    assert _statuses() == {1: "Wanted", 2: "Wanted", 3: "Snatched", 4: "Snatched"}


def test_a_pack_stopped_while_it_downloads_is_not_taken_again():
    _pack()
    _reserve()

    cancel_in_flight("journal", release_key=KEY)

    assert set(_statuses().values()) == {"Wanted"}
    assert [_search_takes(number) for number in IDS.values()] == [False] * 4
    assert _search_takes(release_id="other")
    assert _search_takes(manual=True)


def test_a_failed_pack_is_not_taken_once_for_each_of_its_issues():
    _pack(status="Failed")
    assert _search_takes()

    _failed_download()

    assert [_search_takes(number) for number in (2, 3, 4)] == [False] * 3
    # This one is under Needs you: Retry there may take the pack.
    assert _search_takes(1)
    assert _search_takes(release_id="another-post")
    assert _search_takes(manual=True)
    # It has more issues than when it failed.
    assert _search_takes(numbers="1 - 5")


def test_a_failed_pack_gets_another_try_the_next_day_and_rests_longer_each_time():
    _pack(status="Failed")
    _failed_download(hours_ago=23)
    assert _search_takes()

    _failed_download(hours_ago=23 + 72)

    assert not _search_takes()


def test_a_stopped_pack_from_an_indexer_is_known_by_its_name():
    with db.get_engine().begin() as conn:
        conn.execute(insert(failed).values(ID="1", Provider="Indexer", NZBName="Pack.One", Status="Stopped"))

    assert grabs.pack_rests("902", "Indexer", "1", "Pack.One", "1 - 4")
    assert not grabs.pack_rests("902", "Indexer", "1", "Pack.Two", "1 - 4")
    assert not grabs.pack_rests("902", "Other", "1", "Pack.One", "1 - 4")


# The pack is imported


def _import(tmp_path, *numbers, recover=False):
    """The request that the download worker queues for a pack it has unpacked."""
    folder = tmp_path / "downloads" / "Absolute Batman 001-004 (2024)"
    folder.mkdir(parents=True)
    for number in numbers:
        pipeline.write_download(folder / ("Absolute Batman %03d (2024).cbz" % number))
    item = {
        "nzb_name": folder.name,
        "nzb_folder": str(folder),
        "issueid": SEARCHED,
        "comicid": pipeline.COMIC_ID,
        "failed": False,
        "apicall": True,
        "ddl": True,
        "download_info": {"provider": "DDL", "id": "post"},
        "journal_release_key": KEY,
    }
    stage = journal.POST_PROCESSING if recover else journal.DOWNLOADED
    payload = _payload(ddl_id="post", nzb_folder=str(folder), nzb_name=folder.name)
    journal.record_transition(
        KEY, stage, payload=payload, issueid=SEARCHED, provider="DDL", downloader_type="ddl", nzbname=folder.name
    )
    return postprocessing.recover(KEY) if recover else postprocessing.run(item)


@pytest.mark.parametrize("recover", [False, True])
def test_what_a_pack_did_not_hold_is_wanted_again(tmp_path, series_root, recover):
    _pack(status="Completed")
    _set(4, Status="Skipped")

    _import(tmp_path, 1, 2, recover=recover)

    assert len(list(series_root.iterdir())) == 2
    assert _statuses() == {1: "Downloaded", 2: "Downloaded", 3: "Wanted", 4: "Skipped"}
    grabs.pack_imported("held-everything", "DDL", pipeline.COMIC_ID)
    assert [row["ID"] for row in db.select_all(select(failed))] == ["post"]
    # The same post would bring nothing new, until it names other issues.
    assert not _search_takes(3)
    assert _search_takes(3, numbers="1 - 5")
    assert _search_takes(3, manual=True)


def test_the_issues_of_a_pack_are_wanted_again_only_once_all_its_files_are_imported(tmp_path, monkeypatch):
    _pack(status="Completed")
    done = postprocessing._ran([{"mode": "stop", "failed_files": 0}])
    execution = postprocessing._ran([{"mode": "stop", "failed_files": 1}])
    monkeypatch.setattr(postprocessing, "_execute", lambda _item: execution)
    monkeypatch.setattr(postprocessing, "_processed", lambda _execution, **_kw: None)
    _import(tmp_path, 1, 2)
    journal.mark_done(KEY)

    postprocessing._want_what_a_pack_lacked(execution, KEY)

    assert set(_statuses().values()) == {"Snatched"}

    # A post that is no pack has no other issues.
    with db.get_engine().begin() as conn:
        conn.execute(update(ddl_info).values(pack=0))
    postprocessing._want_what_a_pack_lacked(done, KEY)
    assert set(_statuses().values()) == {"Snatched"}
    with db.get_engine().begin() as conn:
        conn.execute(update(ddl_info).values(pack=1))

    # Import under Needs you is another entry that names the pack's own.
    journal.record_transition("again", journal.POST_PROCESSED, issueid=SEARCHED)
    postprocessing._want_what_a_pack_lacked(done, "again", KEY)

    assert set(_statuses().values()) == {"Wanted"}
