#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Torrents that nobody shares can fill a client's queue, so that no later one ever starts."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from comicarr.app import attention
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import pipeline_journal
from comicarr.app.downloads import client_state, journal, left_behind
from comicarr.app.notifications import service, trouble
from tests.fakes import pipeline
from tests.fakes.torrents import DOWNLOADING, ERROR, PAUSED, QUEUED, STALLED
from tests.integration.test_left_behind import RANDOM
from tests.integration.test_torrents_told import HASH, _hours_ago, torrents_in

WAITS = "torrent_queue_stands_still"


@pytest.fixture(params=("qbittorrent", "deluge"))
def queue(request, tmp_path, monkeypatch):
    for torrents in torrents_in(request.param, tmp_path, monkeypatch):
        yield _behind_dead_ones(torrents)


def _behind_dead_ones(torrents):
    """One grab behind three torrents that somebody else added and nobody shares."""
    for number in range(3):
        torrents.client.add(str(number) * 40, "Other %s" % number, "/elsewhere", ["x"])
        torrents.client.torrents[str(number) * 40].update(state=STALLED, progress=number / 10)
    torrents.grab(sent=40).update(state=QUEUED)
    return torrents


def _dead(torrents):
    return [torrents.client.torrents[str(number) * 40] for number in range(3)]


def test_a_torrent_behind_dead_ones_is_told_after_two_days_and_left_alone(queue):
    queue.hours(7.5)
    assert queue.told() == []
    queue.hours(5)
    assert queue.shown() == [(WAITS, ("retry", "stop_wanting"))]
    assert queue.status() == "Snatched"
    assert runtime.current().search_queue.empty()
    assert queue.client.torrents[HASH]["state"] == QUEUED


def test_it_is_not_told_before_two_days(queue):
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(20)))
    queue.hours(13)
    assert queue.told() == []


def test_transmission_is_left_alone(tmp_path, monkeypatch):
    """It does not count torrents that stand still."""
    for torrents in torrents_in("transmission", tmp_path, monkeypatch):
        torrents = _behind_dead_ones(torrents)
        with db.get_engine().begin() as conn:
            conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(60)))
        torrents.hours(20)
        assert torrents.told() == []


# --- what must stay quiet --------------------------------------------------------


def test_a_long_queue_that_moves_is_not_told(queue):
    first, second, _third = _dead(queue)
    queue.one_more_with_an_error()
    for step in range(10):
        # A slow one, and then another takes the place of a finished one.
        if step < 5:
            first["progress"] = 0.5 + step / 1000
        else:
            queue.client.torrents.pop(str(step - 5) * 40, None)
            queue.client.add(str(step) * 40, "Next", "/elsewhere", ["x"])
            queue.client.torrents[str(step) * 40]["state"] = STALLED
        queue.hours(10)
    assert queue.told() == ["torrent_error"]


@pytest.mark.parametrize("state", [PAUSED, ERROR, QUEUED])
def test_a_queue_with_nothing_before_it_is_not_told(queue, state):
    """The person paused what runs, or lets the client start nothing."""
    for torrent in _dead(queue):
        torrent["state"] = state
    queue.hours(60)
    assert queue.told() == []


def test_a_client_that_is_paused_as_a_whole_is_not_told(queue):
    """Deluge calls every torrent paused. qBittorrent keeps the states, and no tracker answers."""
    if queue.client.route == "deluge":
        for torrent in queue.client.torrents.values():
            torrent["state"] = PAUSED
    queue.client.online = False
    queue.hours(60)
    assert queue.told() == []


def test_a_client_without_internet_is_not_told_and_the_time_does_not_count(queue):
    queue.hours(6)
    queue.client.online = False
    queue.hours(48)
    queue.client.online = True
    queue.hours(5)
    assert queue.told() == []
    queue.hours(2)
    assert queue.told() == [WAITS]


def test_a_client_that_is_switched_off_is_not_told_and_the_time_does_not_count(queue):
    queue.hours(6)
    queue.client.reachable = False
    queue.hours(48)
    queue.client.reachable = True
    queue.hours(5)
    assert queue.told() == []
    queue.hours(2)
    assert queue.told() == [WAITS]


def test_one_question_without_a_tracker_does_not_start_the_wait_again(queue):
    """A tracker is asked every half hour or so, and just then it has not answered yet."""
    for _hour in range(13):
        queue.scan(1, every=5 * 60)
        queue.client.online = False
        queue.scan(1, every=5 * 60)
        queue.client.online = True
        queue.scan(10, every=5 * 60)
    queue.hours(2)
    assert queue.told() == [WAITS]


def test_a_look_without_a_scan_asks_for_no_list(queue):
    """The quick look after a grab asks often, and needs no more than the state."""
    asked = queue.client.asked
    assert client_state.ask(queue.client.route, [HASH]) == {HASH: client_state.WORKING}
    first = queue.client.asked - asked
    client_state.ask(queue.client.route, [HASH], {})
    extra = {"qbittorrent": 2, "deluge": 1}[queue.client.route]
    assert queue.client.asked - asked - first == first + extra


# --- how an entry ends ------------------------------------------------------------


def test_the_entry_goes_when_the_torrent_starts_and_its_comic_is_imported(queue):
    queue.hours(13)
    assert queue.told() == [WAITS]
    for torrent in _dead(queue):
        torrent["state"] = PAUSED
    torrent = queue.client.torrents[HASH]
    torrent.update(state=DOWNLOADING, files=[RANDOM])
    queue.scan()
    assert attention.read().member_total == 0
    assert journal.read_one(pipeline.release_key())["stage"] == journal.SNATCHED
    queue.finish(torrent)
    queue.scan(3)
    assert queue.status() == "Downloaded"
    assert queue.placed() == [RANDOM]


def test_the_entry_goes_when_the_queue_moves_on(queue):
    """The person removed a dead torrent, and another one has its turn first."""
    queue.hours(13)
    queue.scan(2)
    assert queue.told() == [WAITS]
    _dead(queue)[0].update(state=DOWNLOADING, progress=0.5)
    queue.scan()
    assert queue.told() == []
    # It is told again when the queue stands still for two more days.
    queue.hours(13)
    assert queue.told() == []
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(48)))
    queue.scan(2)
    assert queue.told() == [WAITS]


def test_one_that_started_and_stops_is_told_as_that_a_day_later(queue):
    queue.hours(13)
    queue.client.torrents[HASH]["state"] = STALLED
    queue.scan()
    assert queue.told() == []
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(13)))
    queue.hours(13)
    assert queue.told() == ["torrent_no_progress"]


def test_the_entry_goes_when_the_comic_arrives(queue):
    queue.hours(13)
    assert queue.told() == [WAITS]
    queue.finish(queue.client.torrents[HASH])
    queue.scan(3)
    assert queue.status() == "Downloaded"
    assert attention.read().member_total == 0


@pytest.mark.parametrize("change", ["paused", "away"])
def test_the_entry_stays_while_the_torrent_did_not_start(queue, change):
    queue.hours(13)
    if change == "paused":
        queue.client.torrents[HASH]["state"] = PAUSED
    else:
        queue.client.reachable = False
    queue.hours(3)
    assert queue.told() == [WAITS]


def test_one_that_is_removed_while_it_waits_is_told_as_that(queue):
    queue.hours(13)
    assert queue.told() == [WAITS]
    del queue.client.torrents[HASH]
    queue.hours(7)
    assert queue.told() == ["torrent_removed"]


def test_one_that_starts_and_finishes_between_two_scans_is_imported_when_the_client_runs_a_script(queue):
    queue.client.script = True
    queue.client.torrents[HASH]["files"] = [RANDOM]
    queue.hours(13)
    assert queue.told() == [WAITS]
    queue.finish(queue.client.torrents[HASH])
    queue.hours(7)
    assert queue.status() == "Downloaded"
    assert attention.read().member_total == 0


def test_it_stays_told_the_second_time_too(queue):
    """The queue moved on further after the first entry went, while nobody was told."""
    queue.hours(13)
    queue.scan(2)
    for progress in (0.5, 0.7):
        _dead(queue)[0]["progress"] = progress
        queue.scan()
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(updated_date=_hours_ago(48)))
    queue.hours(13)
    queue.scan(3)
    assert queue.told() == [WAITS]


def test_one_that_a_person_settled_stays_settled(queue):
    queue.hours(13)
    request = attention.ResolutionRequest("stop_wanting", (pipeline.release_key(),), "operator")
    assert attention.resolve(SimpleNamespace(config=runtime.current().config), request).success
    queue.client.torrents[HASH]["state"] = DOWNLOADING
    queue.scan(2)
    assert journal.read_one(pipeline.release_key())["stage"] == journal.FAILED


# --- one message for all of them --------------------------------------------------


def test_many_of_them_are_one_message(queue, monkeypatch, tmp_path):
    sent = []
    clock = {"now": 1e9}
    monkeypatch.setattr(trouble, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(trouble, "_first_seen", {})
    monkeypatch.setattr(trouble, "_library_is_gone", lambda: False)
    monkeypatch.setattr(service, "send_later", lambda _send, _title, text, keep: sent.append(text))
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    runtime.current().config.NOTIFY_NEEDS_YOU = True
    runtime.current().config.DISCORD_ENABLED = True
    (tmp_path / trouble.TOLD_FILE).write_text(json.dumps({}))

    def look(hours):
        for _hour in range(hours):
            trouble.tell([])
            clock["now"] += 3600

    queue.hours(13)
    row = dict(db.select_one(select(pipeline_journal)))
    look(3)
    assert sent == ["Absolute Batman #1: the torrent waits in the client's queue, and nothing before it moves"]
    for number in range(60):
        # One more every few hours, each of a series of its own.
        entry = {**row, "release_key": "r%s" % number, "issueid": "9%s" % number, "status": None}
        entry["payload_json"] = json.dumps({"comicid": "c%s" % number, "comicname": "Series %s" % number})
        with db.get_engine().begin() as conn:
            conn.execute(pipeline_journal.insert().values(**entry))
        look(5)
    assert attention.read().member_total == 61
    assert len(sent) == 1
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(status="imported"))
    look(26)
    with db.get_engine().begin() as conn:
        conn.execute(update(pipeline_journal).values(status=None))
    look(2)
    assert sent[1:] == ["61 downloads: the torrent waits in the client's queue, and nothing before it moves"]


def test_the_reason_the_notifier_knows_is_the_one_that_is_told():
    assert trouble._ONE_CAUSE == (left_behind.FAIL_REASON_TORRENT_QUEUED,) == (WAITS,)
