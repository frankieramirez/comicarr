#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Direct downloads are switched off while some of them wait, and perhaps on again.

Real worker, real recovery and a real database. Only the fetch of the file is
scripted, and the worker's pause between two looks at its queue.
"""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from comicarr.app.config import ini
from comicarr.app.core import lifecycle, runtime
from comicarr.app.core.db import get_engine
from comicarr.app.core.tables import annuals, comics, ddl_info, failed, issues, nzblog, pipeline_journal, snatched
from comicarr.app.downloads import grabs, journal, recovery, service
from tests.unit.test_ddl_restart import _grab, app  # noqa: F401


def _all(column):
    with get_engine().connect() as conn:
        return sorted(conn.execute(select(column)).scalars().all())


def _set(table, *where, **values):
    with get_engine().begin() as conn:
        conn.execute(update(table).where(*where).values(**values))


def _grabbed(*numbers):
    keys = [_grab(number) for number in numbers]
    for number in numbers:
        _set(nzblog, nzblog.c.IssueID == "70%s" % number, ID="d%s" % number)
    return keys


def _switch(on):
    """What saving the setting does."""
    runtime.current().config.ENABLE_DDL = on
    lifecycle.queue_schedule("ddl_queue", "start" if on else "stop")


@pytest.fixture
def world(app, monkeypatch):  # noqa: F811
    """``work_on()`` works until ``pauses`` looks at an empty or switched-off queue are over."""
    monkeypatch.setattr(runtime.current(), "pack_issueids_dont_queue", {})
    worker = SimpleNamespace(is_alive=lambda: True, join=lambda _seconds: None)
    monkeypatch.setattr(runtime.current(), "ddl_pool", worker)
    app.during, app.at_pause = {}, []

    def fetch(item, fetch=app.fetch):
        app.during.pop(item["id"], lambda: None)()
        return fetch(item)

    def pause(_seconds):
        if app.at_pause:
            app.at_pause.pop(0)()
        else:
            runtime.current().ddl_queue.put("exit")

    def work():
        app.boot()
        service.ddl_downloader(runtime.current().ddl_queue)

    monkeypatch.setattr(service, "_download_ddl_link", fetch)
    monkeypatch.setattr(service.pacing, "stopped_within", pause)
    app.work_on = work
    return app


def test_off_ends_after_the_running_file_and_the_rest_is_wanted(world):
    _grabbed(1, 2, 3)
    world.during["d1"] = lambda: _switch(False)

    world.work_on()

    assert world.fetched == ["d1"]
    assert _all(issues.c.Status) == ["Snatched", "Wanted", "Wanted"]
    # The first one is downloaded and is still to be imported.
    assert _all(ddl_info.c.ID) == _all(nzblog.c.ID) == ["d1"]
    # They may be taken from the same place once direct downloads are on again.
    assert _all(failed.c.ID) == []
    assert runtime.current().ddl_queued == set()


def test_off_and_on_while_a_file_comes_in_goes_on(world):
    _grabbed(1, 2)
    world.during["d1"] = lambda: (_switch(False), _switch(True))
    world.at_pause = [lambda: _grabbed(3)]

    world.work_on()

    assert world.fetched == ["d1", "d2", "d3"]


def test_on_again_later_downloads_what_is_found_then(world):
    _grabbed(1)
    _switch(False)

    def found_again():
        _switch(True)
        _grabbed(2)

    world.at_pause = [found_again]
    world.work_on()

    assert world.fetched == ["d2"]


def test_a_search_that_was_under_way_at_the_switch_does_not_leave_its_issue_behind(world):
    _switch(False)
    world.at_pause = [lambda: _grabbed(1), lambda: None]

    world.work_on()

    assert (_all(issues.c.Status), _all(ddl_info.c.ID)) == (["Wanted"], [])


@pytest.mark.parametrize("off_before", ["the stop", "the start"])
def test_a_restart_does_not_tell_of_what_was_put_away(world, off_before):
    _grabbed(1, 2)
    if off_before == "the stop":
        _switch(False)
        world.work_on()
        world.restart()
    else:
        _switch(False)
        world.restart()
        service.put_away_waiting_ddl()
    world.restart()

    assert _all(issues.c.Status) == ["Wanted", "Wanted"]
    assert _all(pipeline_journal.c.stage) == []


def test_a_download_that_a_stop_cut_off_is_put_away_too(world):
    (key,) = _grabbed(1)
    world.kills = 1
    world.boot()
    world.work()
    world.restart()
    _switch(False)

    world.work_on()

    assert journal.read_one(key)["stage"] == journal.CANCELLED
    assert (_all(issues.c.Status), _all(ddl_info.c.ID)) == (["Wanted"], [])
    # And when it is found again it is a download like any other.
    _switch(True)
    with get_engine().begin() as conn:
        for table in (comics, issues, snatched):
            conn.execute(table.delete())
    _grabbed(1)
    world.work_on()
    assert journal.read_one(key)["stage"] == journal.DOWNLOADED


@pytest.mark.parametrize("status", ["Downloaded", "Skipped", "Ignored", "Archived", "Wanted"])
def test_what_somebody_decided_meanwhile_stays(world, status):
    _grabbed(1)
    _set(issues, Status=status)
    _switch(False)

    world.work_on()

    assert (_all(issues.c.Status), _all(ddl_info.c.ID)) == ([status], [])


def test_an_issue_with_another_download_on_its_way_is_left_alone(world):
    _grabbed(1)
    other = journal.release_key("701", "nzb.one", nzbname="Example 1")
    journal.record_transition(other, journal.SNATCHED, issueid="701", provider="nzb.one", downloader_type="nzb")
    _switch(False)

    world.work_on()

    assert (_all(issues.c.Status), _all(ddl_info.c.status)) == (["Snatched"], ["Queued"])


def test_a_download_for_no_issue_of_the_library_waits_until_the_switch_is_on(world):
    _grabbed(1)
    with get_engine().begin() as conn:
        conn.execute(issues.delete())
    _switch(False)
    while_off = []
    world.at_pause = [lambda: None, lambda: (while_off.extend(world.fetched), _switch(True))]

    world.work_on()

    assert (while_off, world.fetched) == ([], ["d1"])


def test_an_annual_is_wanted_again(world):
    _grabbed(1)
    with get_engine().begin() as conn:
        conn.execute(issues.delete())
        conn.execute(annuals.insert().values(IssueID="701", ComicID="1", Status="Snatched"))
    _switch(False)

    world.work_on()

    assert _all(annuals.c.Status) == ["Wanted"]


def test_no_issue_of_a_waiting_pack_stays_snatched(world):
    _grabbed(1, 2, 3)
    pack = json.dumps({"pack": True, "pack_numbers": "1 - 3"})
    with get_engine().begin() as conn:
        conn.execute(ddl_info.delete().where(ddl_info.c.ID != "d1"))
        # The post is split into two downloads, and its issues are in the history under the post's ID.
        conn.execute(update(ddl_info).values(ID="d1-1", pack=True, packinfo=pack))
        row = dict(conn.execute(select(ddl_info)).mappings().one())
        conn.execute(ddl_info.insert().values({**row, "ID": "d1-2"}))
        conn.execute(update(nzblog).values(ID="d1"))
    _switch(False)

    world.work_on()

    assert "Snatched" not in _all(issues.c.Status)
    assert (_all(ddl_info.c.ID), _all(nzblog.c.ID)) == ([], [])


def test_one_that_cannot_be_put_away_is_tried_again_and_does_not_hold_back_the_others(world, monkeypatch):
    _grabbed(1, 2)
    seen = []

    def release(row, release=grabs.release_waiting):
        if row["ID"] == "d1" and not seen:
            raise OSError("database is locked")
        return release(row)

    monkeypatch.setattr(grabs, "release_waiting", release)
    _switch(False)
    world.at_pause = [lambda: seen.append(_all(issues.c.Status))]

    world.work_on()

    assert seen == [["Snatched", "Wanted"]]
    assert _all(issues.c.Status) == ["Wanted", "Wanted"]


def test_a_kill_while_they_are_put_away_leaves_no_issue_behind(world, monkeypatch):
    _grabbed(1)
    _switch(False)

    def killed(*_ids):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(service.dl_queries, "delete_queued_ddl", killed)
        service.put_away_waiting_ddl()

    recovery.replay_pipeline()
    service.put_away_waiting_ddl()

    assert (_all(issues.c.Status), _all(ddl_info.c.ID)) == (["Wanted"], [])


def _order(stored):
    config = object.__new__(ini.Config)
    indexers = [(name, "https://%s.test" % name, "1", "key", "", "1", 1) for name in ("one", "two")]
    vars(config).update(ENABLE_DDL=True, ENABLE_GETCOMICS=True, ENABLE_EXTERNAL_SERVER=False, NEWZNAB=True)
    vars(config).update(ENABLE_TORZNAB=False, ENABLE_TORRENT_SEARCH=False, PROVIDER_ORDER=stored)
    vars(config).update(EXTRA_NEWZNABS=indexers, EXTRA_TORZNABS=[], PROWLARR_URL=None, PROWLARR_APIKEY=None)
    chosen, _serialized = config._calculate_provider_order()
    return list(chosen.values())


def test_getcomics_is_asked_last_unless_somebody_chose_otherwise():
    assert _order("0, DDL(GetComics), 1, one, 2, two") == ["DDL(GetComics)", "one", "two"]
    assert _order("0, one, 1, two") == ["one", "two", "DDL(GetComics)"]
    assert _order(None) == ["one", "two", "DDL(GetComics)"]


def test_retry_while_they_are_off_says_so_and_keeps_the_failed_download(world):
    from comicarr.app.downloads.router import requeue_ddl_item

    _grabbed(1)
    _set(ddl_info, status="Failed")
    _switch(False)

    answer = requeue_ddl_item("d1")

    assert (answer.status_code, json.loads(answer.body)["code"]) == (409, "direct_downloads_off")
    world.work_on()
    assert _all(ddl_info.c.status) == ["Failed"]
    assert _all(issues.c.Status) == ["Snatched"]

    _switch(True)
    assert requeue_ddl_item("d1")["success"]
