#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A new run of a followed series is told until someone adds or hides it, and nothing else is told."""

import configparser
import datetime
import json
import queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import insert

from comicarr.app.common.series_names import dynamic_series_key
from comicarr.app.config import ini as config_module
from comicarr.app.config.registry import REGISTRY
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, metadata, weekly
from comicarr.app.weekly import new_runs, router

TODAY = datetime.date(2023, 5, 20)
NEW = [("149444", "1", "110496")]


@pytest.fixture
def library(tmp_path, monkeypatch):
    process = runtime.current()
    config = SimpleNamespace(
        HIDDEN_NEW_RUNS=None,
        AUTOWANT_UPCOMING=True,
        AUTOWANT_ALL=False,
        DESTINATION_DIR=str(tmp_path / "comics"),
        FOLDER_FORMAT="$Publisher/$Series ($Year)",
        FORMAT_BOOKTYPE=False,
        REPLACE_SPACES=False,
        ADDITIONAL_LIBRARY_ROOTS=str(tmp_path / "second"),
    )

    def write(values):
        for key, value in values.items():
            setattr(config, key.upper(), value)
        return True

    config.writeconfig_values = write
    today = type("Day", (datetime.date,), {"today": classmethod(lambda cls: TODAY)})
    monkeypatch.setattr(new_runs, "datetime", SimpleNamespace(date=today, timedelta=datetime.timedelta))
    monkeypatch.setattr(process, "data_dir", str(tmp_path))
    monkeypatch.setattr(process, "config", config)
    monkeypatch.setattr(process, "add_list", queue.Queue())
    monkeypatch.setattr(process, "series_being_added", None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    yield config
    db.shutdown_engine()


def series(**over):
    row = {
        "ComicID": "110496",
        "ComicName": "Avengers",
        "ComicYear": "2018",
        "ComicPublisher": "Marvel",
        "LatestIssue": "66",
        "LatestDate": "2023-03-29",
        "Status": "Active",
        "Type": "Print",
        "ContentType": "comic",
        **over,
    }
    row.setdefault("DynamicComicName", dynamic_series_key(row["ComicName"]))
    with db.get_engine().begin() as conn:
        conn.execute(insert(comics).values(**row))


def release(**over):
    row = {
        "ComicID": "149444",
        "COMIC": "Avengers",
        "ISSUE": "1",
        "PUBLISHER": "Marvel Comics",
        "SHIPDATE": "2023-05-17",
        "seriesyear": "2023",
        "format": "Print",
        **over,
    }
    row["IssueID"] = "%s-%s" % (row["ComicID"] or row["COMIC"], row["ISSUE"])
    with db.get_engine().begin() as conn:
        conn.execute(insert(weekly).values(**row, DynamicName=dynamic_series_key(row["COMIC"])))


def told(comic_id=None, today=TODAY):
    found = new_runs.told(comic_id, today)["runs"]
    return [(run["comic_id"], run["issue"], run["follows"]["comic_id"]) for run in found]


def test_a_new_run_is_told_once_with_its_first_release(library):
    series()
    release()
    release(ISSUE="2", SHIPDATE="2023-06-14")

    assert told() == told("110496") == NEW
    assert told("another") == []


@pytest.mark.parametrize(
    "followed, row",
    [
        ({"Status": "Paused"}, {}),
        ({"ComicPublisher": "Panini"}, {}),
        ({"LatestDate": "1996-08-01", "ComicYear": "1963"}, {}),
        ({"ComicYear": "2024"}, {}),
        ({"LatestDate": None}, {}),
        ({"ContentType": "manga"}, {}),
        ({"Type": "TPB"}, {}),
        ({}, {"seriesyear": None}),
        ({}, {"format": "TPB"}),
        ({}, {"COMIC": "Avengers: Twilight"}),
        # ComicVine can list one run twice, and Metron dates the followed run itself a year later.
        ({"ComicYear": "2023", "LatestIssue": "5"}, {"ISSUE": "6"}),
        ({}, {"ComicID": None, "seriesyear": "2019", "ISSUE": "67"}),
        ({"LatestIssue": "1"}, {"ComicID": None, "seriesyear": "2019", "ISSUE": "2"}),
    ],
)
def test_not_told(library, followed, row):
    series(**followed)
    release(**row)

    assert told() == []


def test_a_restart_within_one_year_is_told(library):
    series(ComicYear="2023", LatestIssue="5")
    release()

    assert told() == NEW


def test_a_row_without_a_comicvine_id_is_told_until_its_run_is_in_the_library(library):
    series()
    release(ComicID=None, PUBLISHER=None)
    assert told() == [(None, "1", "110496")]
    refused = json.loads(router.add_new_run(router.NewRunRequest(key="avengers-2023"), ctx=None).body)
    assert "Search for it" in refused["detail"]

    series(ComicID="149444", ComicYear="2023", LatestIssue="1", LatestDate="2023-05-17")
    assert told() == []


def test_only_the_newest_run_in_the_library_counts(library):
    series()
    series(ComicID="2", ComicYear="2023", LatestDate="2023-06-01")
    release(ComicID="3", seriesyear="2021")

    assert told() == []


def test_releases_tells_for_eight_weeks_and_the_series_page_for_longer(library):
    series()
    release()
    release(ISSUE="4", SHIPDATE="2023-08-16")
    later = datetime.date(2023, 8, 20)

    assert told(today=later) == []
    assert told("110496", today=later) == NEW


def test_a_series_that_comicvine_did_not_answer_for_is_still_told(library):
    """The add can fail after the name and the year were stored, or stop with the process."""
    series()
    release()
    series(
        ComicID="149444",
        ComicName="Fetch failed, try refreshing. (149444)",
        DynamicComicName="avengers",
        ComicYear="2023",
    )

    assert told() == NEW
    runtime.current().series_being_added = "149444"
    assert told() == []


def test_hide_is_remembered_for_that_run_only(library):
    series()
    release()
    assert new_runs.told("110496", TODAY)["runs"]

    assert router.hide_new_run(router.NewRunRequest(key="149444")) == {"success": True}
    assert router.hide_new_run(router.NewRunRequest(key="149444")) == {"success": True}
    assert library.HIDDEN_NEW_RUNS == "149444"
    assert told() == told("110496") == []
    assert router.hide_new_run(router.NewRunRequest(key="no such run")).status_code == 404

    release(ComicID="150000", SHIPDATE="2023-05-18")
    assert told() == [("150000", "1", "110496")]


def test_hide_that_cannot_be_saved_says_so(library, monkeypatch):
    series()
    release()
    monkeypatch.setattr(library, "writeconfig_values", lambda values: False)

    assert router.hide_new_run(router.NewRunRequest(key="149444")).status_code == 500
    assert told() == NEW


def test_a_hidden_run_survives_the_settings_file(tmp_path, monkeypatch):
    key = REGISTRY["HIDDEN_NEW_RUNS"]
    assert not key.readable and not key.writable
    ini = tmp_path / "config.ini"
    ini.write_text(
        "[General]\nsecure_dir = %s\nconfig_version = 19\nminimal_ini = False\nencrypt_passwords = False\n" % tmp_path,
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "config", None)
    monkeypatch.setattr("comicarr.app.system.maintenance.Maintenance.backup_files", lambda self, **kwargs: True)

    def load():
        monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
        config = config_module.Config(str(ini))
        config.configure = MagicMock()
        config.provider_sequence = MagicMock()
        return config.read(startup=False)

    title = new_runs._title_key({"DynamicName": dynamic_series_key("100% Astérix, 2"), "seriesyear": "2023"})
    runtime.current().config = load()
    monkeypatch.setattr(new_runs, "find", lambda: [{"key": "149444"}, {"key": title}])
    assert new_runs.hide("149444") and new_runs.hide(title)
    runtime.current().config = load()

    assert new_runs._hidden() == ["149444", title]


@pytest.fixture
def queued(library, monkeypatch):
    from comicarr.app.series import add_workers

    monkeypatch.setattr(
        add_workers, "queue_series_adds", lambda items: [runtime.current().add_list.put(item) for item in items]
    )
    return lambda: list(runtime.current().add_list.queue)


def test_add_wants_the_run_and_takes_the_line_away(library, queued):
    series(ComicLocation="%s/Marvel/Avengers (2018)" % library.DESTINATION_DIR)
    release()

    result = router.add_new_run(router.NewRunRequest(key="149444"), ctx=SimpleNamespace(config=library))

    assert result["want_queued"] is True
    # The automatic folder, as for every other add.
    assert queued() == [{"comicid": "149444", "comicname": None, "seriesyear": None, "want": True}]
    assert told() == []
    again = router.add_new_run(router.NewRunRequest(key="149444"), ctx=SimpleNamespace(config=library))
    assert again.status_code == 409 and len(queued()) == 1


def test_add_wants_nothing_when_new_issues_are_not_wanted(library, queued):
    library.AUTOWANT_UPCOMING = False
    series()
    release()

    assert new_runs.told(None, TODAY)["wants"] is False
    assert new_runs.add(SimpleNamespace(config=library), "149444")["want_queued"] is False
    assert "want" not in queued()[0]


def test_add_uses_the_additional_library_root_of_the_followed_run(library, queued, tmp_path):
    series(ComicLocation=str(tmp_path / "second" / "Team books" / "Avengers"), dirlocked=1)
    release()

    assert new_runs.add(SimpleNamespace(config=library), "149444")["success"]
    assert queued()[0]["location"] == str(tmp_path / "second" / "Marvel" / "Avengers (2023)")


def test_add_leaves_a_folder_that_is_taken_alone(library, queued, tmp_path):
    library.FOLDER_FORMAT = "$Series"
    series(ComicLocation=str(tmp_path / "second" / "Avengers"), dirlocked=1)
    release()

    assert new_runs.add(SimpleNamespace(config=library), "149444")["success"]
    assert "location" not in queued()[0]
