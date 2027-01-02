#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A saved week that has not begun is read again, from Walksoftly only and in the background."""

import datetime
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import requests
from sqlalchemy import event, insert, select

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import metadata, weekly
from comicarr.app.core.workers import BackgroundWorkerRegistry
from comicarr.app.weekly import fallback, locg
from comicarr.app.weekly import service as weekly_service

# Saturday of week 41, 2026.
TODAY = datetime.date(2026, 10, 17)


def release(series, issue="1", comicid=None, issueid=None, week="43", **other):
    return {
        "series": series,
        "alias": None,
        "issue": issue,
        "publisher": "Image",
        "shipdate": "2026-10-28",
        "coverdate": None,
        "comicid": comicid,
        "issueid": issueid,
        "weeknumber": week,
        "link": None,
        "year": "2026",
        "volume": None,
        "seriesyear": "2026",
        "type": None,
        **other,
    }


@pytest.fixture
def walksoftly(tmp_path, monkeypatch):
    """The server with a week store, and a Walksoftly that answers with ``answer``."""
    config = SimpleNamespace(
        IGNORED_PUBLISHERS=None, written=[], writeconfig=lambda values: config.written.append(values)
    )
    workers = BackgroundWorkerRegistry()
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", config)
    monkeypatch.setattr(runtime.current(), "background_workers", workers)
    monkeypatch.setattr(runtime.current(), "user_agent", "Comicarr/1.0.0 (comicarr)")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(weekly_service, "_FETCH_ATTEMPTS", {})
    monkeypatch.setattr(weekly_service, "_REREADS", {})
    monkeypatch.setattr(weekly_service, "_manga_week", lambda window: None)
    monkeypatch.setattr(fallback, "pull_week", lambda *_a: pytest.fail("a backup source was asked"))
    clock = SimpleNamespace(now=1_000_000.0)
    monkeypatch.setattr(weekly_service.time, "monotonic", lambda: clock.now)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())

    source = SimpleNamespace(
        answer=[], status=200, asked=[], error=None, open=threading.Event(), workers=workers, clock=clock, config=config
    )
    source.open.set()

    def get(url, params, timeout, **_kwargs):
        source.asked.append((params["week"], timeout))
        source.open.wait(10)
        if source.error:
            raise source.error
        return SimpleNamespace(status_code=source.status, headers={}, json=lambda: source.answer)

    monkeypatch.setattr(locg.requests, "get", get)

    def look(week="43"):
        return weekly_service.get_week(week, "2026", today=TODAY)

    def settled(week="43"):
        """What the page shows once it has stopped asking again."""
        look(week)
        for thread in list(weekly_service._REREADS.values()):
            thread.join(10)
        answer = look(week)
        assert answer["refreshing"] is False
        return answer["rows"]

    source.look, source.settled = look, settled
    yield source
    source.open.set()
    for thread in list(weekly_service._REREADS.values()):
        thread.join(10)
    db.shutdown_engine()


def save(*releases):
    with db.get_engine().begin() as conn:
        for x in releases:
            values, name = locg._row({**x, "annuallink": None, "format": None})
            conn.execute(insert(weekly), {**values, **name})


def saved(name, value):
    with db.get_engine().connect() as conn:
        return dict(conn.execute(select(weekly.c[name], weekly.c[value])).tuples().all())


def titles(rows):
    return [row["COMIC"] for row in rows]


def test_a_future_week_gains_the_releases_announced_since(walksoftly):
    save(release("Known Early", comicid="7", issueid="70"), release("No Id Yet"), release("Withdrawn"))
    before = saved("COMIC", "rowid")
    walksoftly.answer = [
        release("Announced Later", comicid="9", issueid="90"),
        release("No Id Yet", comicid="8", issueid="80"),
        release("Known Early", comicid="7", issueid="70", shipdate="2026-10-29"),
    ]

    rows = {row["COMIC"]: row for row in walksoftly.settled()}

    assert set(rows) == {"Announced Later", "Known Early", "No Id Yet"}
    # Releases adds a series by the row it was shown.
    assert {title: rows[title]["rowid"] for title in ("Known Early", "No Id Yet")} == {
        title: before[title] for title in ("Known Early", "No Id Yet")
    }
    assert rows["Announced Later"]["rowid"] not in before.values()
    assert (rows["No Id Yet"]["ComicID"], rows["No Id Yet"]["IssueID"]) == ("8", "80")
    assert rows["Known Early"]["SHIPDATE"] == "2026-10-29"


def test_a_shorter_list_takes_nothing_away(walksoftly):
    save(*(release("Series %s" % n) for n in range(5)))
    walksoftly.answer = [release("Series 1", comicid="1", issueid="11"), release("New One")]

    rows = walksoftly.settled()

    assert titles(rows) == ["New One"] + ["Series %s" % n for n in range(5)]
    assert rows[2]["ComicID"] == "1"


def test_ids_that_the_new_list_lacks_stay(walksoftly):
    save(release("From ComicVine", comicid="5", issueid="50"))
    walksoftly.answer = [release("From ComicVine")]

    (row,) = walksoftly.settled()

    assert (row["ComicID"], row["IssueID"]) == ("5", "50")


def test_two_series_of_one_name_keep_their_own_rows(walksoftly):
    save(release("Hollow Crown", comicid="1", issueid="11"), release("Hollow Crown", comicid="2", issueid="22"))
    before = saved("ComicID", "rowid")
    walksoftly.answer = [
        release("Hollow Crown", comicid="3", issueid="33"),
        release("Hollow Crown", comicid="2", issueid="22"),
        release("Hollow Crown", comicid="1", issueid="11"),
    ]

    after = {row["ComicID"]: row["rowid"] for row in walksoftly.settled()}

    assert set(after) == {"1", "2", "3"}
    assert {key: after[key] for key in before} == before


def test_a_row_never_turns_into_another_series(walksoftly):
    save(release("Night Ferry", comicid="1", issueid="11"))
    before = saved("ComicID", "rowid")
    walksoftly.answer = [release("Night Ferry", comicid="3", issueid="33")]

    (row,) = walksoftly.settled()

    assert row["ComicID"] == "3"
    assert row["rowid"] != before["1"]


def test_a_moved_issue_changes_week_but_never_leaves_this_week(walksoftly):
    save(
        release("Out Today", comicid="1", issueid="11", week="41"),
        release("Moved Back", comicid="2", issueid="22", week="42"),
        release("Stays", week="43"),
    )
    walksoftly.answer = [
        release("Out Today", comicid="1", issueid="11"),
        release("Moved Back", comicid="2", issueid="22"),
        release("Stays"),
    ]

    walksoftly.settled()

    assert saved("COMIC", "weeknumber") == {"Out Today": "41", "Moved Back": "43", "Stays": "43"}


def test_an_answer_for_another_week_changes_nothing(walksoftly):
    save(release("Known Early"))
    walksoftly.answer = [release("This Week", week="41"), release("Also This Week", week="41")]

    assert titles(walksoftly.settled()) == ["Known Early"]


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 523},
        {"status": 200, "answer": []},
        {"status": 200, "answer": {"error": "maintenance"}},
        {"status": 200, "answer": [release("Half"), {"publisher": "Image"}]},
        {"error": requests.exceptions.ReadTimeout("no answer")},
    ],
    ids=["down", "empty", "not a list", "broken row", "hangs"],
)
def test_walksoftly_failing_leaves_the_saved_week(walksoftly, failure):
    save(release("Known Early"), release("Also Known"))
    vars(walksoftly).update(failure)

    assert titles(walksoftly.settled()) == ["Also Known", "Known Early"]
    assert walksoftly.asked == [("43", weekly_service.FUTURE_WEEK_TIMEOUT)]


def test_everyone_together_asks_once_in_six_hours_and_waits_for_nothing(walksoftly):
    save(release("Known Early"))
    walksoftly.answer = [release("Known Early"), release("Announced Later")]
    walksoftly.open.clear()

    with ThreadPoolExecutor(12) as pool:
        answers = list(pool.map(lambda _: walksoftly.look(), range(12)))

    assert [(titles(answer["rows"]), answer["refreshing"]) for answer in answers] == [(["Known Early"], True)] * 12
    walksoftly.open.set()
    assert titles(walksoftly.settled()) == ["Announced Later", "Known Early"]
    walksoftly.clock.now += weekly_service.FUTURE_WEEK_SECONDS - 1
    assert walksoftly.look()["refreshing"] is False
    assert len(walksoftly.asked) == 1
    walksoftly.clock.now += 1
    walksoftly.settled()
    assert len(walksoftly.asked) == 2


def test_the_pull_job_still_sees_when_its_own_weeks_were_read(walksoftly):
    save(release("Known Early"))
    walksoftly.answer = [release("Known Early"), release("Announced Later")]

    walksoftly.settled()

    assert walksoftly.asked and walksoftly.config.written == []


def test_only_weeks_that_have_not_begun_are_read_again(walksoftly):
    save(release("Now", week="41"), release("Before", week="40"), release("Ahead", week="42"))

    for week in ("41", "40", "42"):
        walksoftly.settled(week)

    assert [week for week, _timeout in walksoftly.asked] == ["42"]


def test_stopping_does_not_wait_for_walksoftly_and_writes_nothing_after(walksoftly):
    save(release("Known Early"))
    walksoftly.answer = [release("Known Early"), release("Announced Later")]
    walksoftly.open.clear()
    assert walksoftly.look()["refreshing"] is True

    # What shutdown waits for.
    assert walksoftly.workers.close() == ()
    walksoftly.open.set()

    assert titles(walksoftly.settled()) == ["Known Early"]
    walksoftly.clock.now += weekly_service.FUTURE_WEEK_SECONDS
    assert walksoftly.look()["refreshing"] is False


def test_a_write_that_breaks_off_leaves_the_saved_week_whole(walksoftly):
    save(release("Known Early"), release("Withdrawn"))
    walksoftly.answer = [release("Known Early", shipdate="2026-10-29"), release("Announced Later")]

    def cut(_conn, _cursor, statement, *_args):
        if statement.startswith("DELETE FROM weekly"):
            raise OSError("the server was killed here")

    event.listen(db.get_engine(), "before_cursor_execute", cut)

    rows = walksoftly.settled()

    assert [(row["COMIC"], row["SHIPDATE"]) for row in rows] == [
        ("Known Early", "2026-10-28"),
        ("Withdrawn", "2026-10-28"),
    ]


def test_a_week_that_began_for_the_reader_only_is_still_read_again(walksoftly, monkeypatch):
    """The page of a reader on Sunday opens it, and the saving goes by the server's Saturday."""
    kept_by = []
    update_week = locg.update_week
    monkeypatch.setattr(locg, "update_week", lambda *args: (kept_by.append(args[3]), update_week(*args)))
    save(release("Known Early", week="42"))
    walksoftly.answer = [release("Known Early", week="42"), release("Announced Later", week="42")]

    def look():
        return weekly_service.get_week(today=TODAY, reader_today=TODAY + datetime.timedelta(days=1))

    first = look()
    for thread in list(weekly_service._REREADS.values()):
        thread.join(10)

    assert (first["week"], first["offset"], first["refreshing"]) == ("42", 0, True)
    assert titles(look()["rows"]) == ["Announced Later", "Known Early"]
    assert kept_by == [(2026, 41)]
