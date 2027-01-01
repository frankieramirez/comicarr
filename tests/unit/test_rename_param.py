#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Naming a download with File Format works for every file and issue it can meet."""

import configparser

import pytest
from sqlalchemy import insert

from comicarr.app.config import ini as config_module
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import comics, issues, metadata, storyarcs
from comicarr.app.downloads.service import rename_param


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Load a real config.ini with these settings, and a library with one dated and one undated issue."""

    def _start(**settings):
        lines = ["%s = %s" % item for item in {"secure_dir": tmp_path / "secure", **settings}.items()]
        (tmp_path / "secure").mkdir()
        (tmp_path / "config.ini").write_text("[General]\n%s\n" % "\n".join(lines), encoding="utf-8")
        monkeypatch.setattr(config_module, "config", configparser.ConfigParser())
        monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path), raising=False)
        monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path), raising=False)
        monkeypatch.setattr(
            "comicarr.app.system.maintenance.Maintenance.backup_files", lambda self, **kwargs: True, raising=False
        )
        config = config_module.Config(str(tmp_path / "config.ini"))
        monkeypatch.setattr(config, "provider_sequence", lambda *args, **kwargs: None)
        monkeypatch.setattr(runtime.current(), "config", config, raising=False)
        config.read(startup=False)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        shutdown_engine()
        metadata.create_all(get_engine())
        with get_engine().begin() as conn:
            conn.execute(
                insert(comics).values(
                    ComicID="1",
                    ComicName="Example Series",
                    ComicName_Filesafe="Example Series",
                    ComicYear="2024",
                    ComicPublisher="Publisher",
                    ComicLocation=str(tmp_path / "library"),
                )
            )
            for issue_id, number, date in (("11", "1", "2024-05-01"), ("12", "2", None)):
                conn.execute(
                    insert(issues).values(
                        IssueID=issue_id,
                        ComicID="1",
                        ComicName="Example Series",
                        Issue_Number=number,
                        Int_IssueNumber=int(number) * 1000,
                        IssueDate=date,
                    )
                )

    yield _start
    shutdown_engine()


def _name(filename, issue_id="11", number="1"):
    return rename_param("1", "Example Series", number, filename, issueid=issue_id)["nfilename"]


@pytest.mark.parametrize("extension", [".cbz", ".cbr", ".cb7", ".pdf", ".epub"])
@pytest.mark.parametrize(
    "file_format, stem", [("$Series $Issue ($Year)", "Example Series 001 (2024)"), ("", "release")]
)
def test_every_file_type_keeps_its_extension(start, extension, file_format, stem):
    start(file_format=file_format, zero_level="True", zero_level_n="00x")
    runtime.current().config.FILE_FORMAT = file_format

    assert _name("release" + extension.upper()) == stem + extension


def test_an_issue_without_a_date_is_renamed(start):
    start(file_format="$Series $Issue", zero_level="True", zero_level_n="00x")

    assert _name("release.cbz", "12", "2") == "Example Series 002.cbz"


def _undated(tmp_path, start, file_format, cover_date=None, release_date=None, digital_date=None, arc_year="2019"):
    """Issue 3 with these dates, in the library (series year 2024) and in a story arc (series year `arc_year`)."""
    start(file_format=file_format, zero_level="True", zero_level_n="00x", destination_dir=tmp_path / "library")
    dates = {"IssueDate": cover_date, "ReleaseDate": release_date, "DigitalDate": digital_date}
    with get_engine().begin() as conn:
        conn.execute(
            insert(issues).values(
                IssueID="13",
                ComicID="1",
                ComicName="Example Series",
                Issue_Number="3",
                Int_IssueNumber=3000,
                **dates,
            )
        )
        conn.execute(
            insert(storyarcs).values(
                IssueArcID="A1",
                StoryArcID="A",
                StoryArc="Example Arc",
                ComicID="1",
                IssueID="13",
                ComicName="Example Series",
                IssueNumber="3",
                SeriesYear=arc_year,
                IssuePublisher="Publisher",
                **dates,
            )
        )


def _issue_3(arc=None):
    return rename_param("1", "Example Series", "3", "release.cbz", issueid="13", arc=arc)["nfilename"]


@pytest.mark.parametrize("cover_date", [None, "", "None", "0000-00-00"])
@pytest.mark.parametrize(
    "release_date, digital_date, year",
    [
        ("2023-12-20", "2022-11-02", "2023"),
        ("2023-xx-20", None, "2023"),
        (None, "2022-11-02", "2022"),
        (None, None, None),
    ],
)
@pytest.mark.parametrize("arc", [None, "Example Arc"])
def test_a_missing_cover_date_uses_the_release_then_the_digital_then_the_series_year(
    start, tmp_path, cover_date, release_date, digital_date, year, arc
):
    _undated(tmp_path, start, "$Series $Issue ($Year)", cover_date, release_date, digital_date)

    assert _issue_3(arc) == "Example Series 003 (%s).cbz" % (year or ("2019" if arc else "2024"))


def test_a_missing_cover_date_takes_the_month_from_the_release_date(start, tmp_path):
    _undated(tmp_path, start, "$Series $Issue ($monthname $month $Year)", release_date="2023-12-20")

    assert _issue_3() == "Example Series 003 (December 12 2023).cbz"


@pytest.mark.parametrize(
    "release_date, year", [(None, "2024"), ("2023", "2023"), ("2023-00-20", "2023"), ("2023-13-20", "2023")]
)
def test_a_date_without_a_month_leaves_the_month_name_empty(start, tmp_path, release_date, year):
    _undated(tmp_path, start, "$Series $Issue ($monthname $Year)", release_date=release_date)

    assert _issue_3() == "Example Series 003 ( %s).cbz" % year


def test_a_series_year_that_is_not_a_year_is_left_out(start, tmp_path):
    _undated(tmp_path, start, "$Series $Issue ($Year)", arc_year="None")

    assert _issue_3("Example Arc") == "Example Series 003 ().cbz"


@pytest.mark.parametrize("stored", [{}, {"replace_char": "None"}, {"replace_char": "_"}, {"replace_char": "."}])
def test_replace_spaces_uses_an_underscore_unless_another_character_is_set(start, stored):
    start(file_format="$Series $Issue", zero_level="True", zero_level_n="00x", replace_spaces="True", **stored)
    character = "." if stored.get("replace_char") == "." else "_"

    assert _name("release.cbz") == "Example Series 001.cbz".replace(" ", character)


FRACTIONS = [("\xbd", "000.5"), ("1\xbd", "001.5"), ("3\xbc", "003.25"), ("10\xbe", "010.75")]


@pytest.mark.parametrize("number, named", FRACTIONS)
def test_a_fraction_keeps_its_whole_number(start, number, named):
    """#1780: 1\xbd was named like \xbd and could replace its file."""
    start(file_format="$Series $Issue", zero_level=True, zero_level_n="00x")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "11").values(Issue_Number=number))

    assert _name("release.cbz", number=number) == "Example Series %s.cbz" % named


@pytest.mark.parametrize("number, named", FRACTIONS)
def test_an_imported_fraction_keeps_its_whole_number(start, number, named):
    from types import SimpleNamespace

    from comicarr.app.downloads import postprocess_pipeline

    start(zero_level=True, zero_level_n="00x")
    run = SimpleNamespace(module="", narrate=lambda _message: None)

    pretty, _ = postprocess_pipeline._pretty_issue_number(run, *postprocess_pipeline._split_issue_suffix(number))

    assert pretty == named


@pytest.mark.parametrize(
    "number, name",
    [
        ("FCBD", "FCBD"),
        ("TPB", "TPB"),
        ("One-Shot", "One-Shot"),
        ("9.X", "9.X"),
        ("Director's Cut", "Directors Cut"),
        ("A/B?", "A-B"),
    ],
)
def test_an_issue_without_a_number_is_named_after_its_words(start, number, name):
    start(file_format="$Series $Issue ($Year)", zero_level="True", zero_level_n="00x")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "11").values(Issue_Number=number))

    assert _name("release.cbz", number=number) == "Example Series %s (2024).cbz" % name


def test_series_year_token_uses_series_start_year_without_changing_year(start):
    start(file_format="$Series ($SeriesYear) $Issue ($Year)", zero_level="True", zero_level_n="00x")
    with get_engine().begin() as conn:
        conn.execute(issues.update().where(issues.c.IssueID == "11").values(IssueDate="2025-06-01"))

    assert _name("release.cbz") == "Example Series (2024) 001 (2025).cbz"


@pytest.mark.parametrize("missing_year", (None, "0000"))
def test_series_year_token_is_empty_when_missing(start, missing_year):
    start(file_format="$Series ($SeriesYear) $Issue", zero_level="True", zero_level_n="00x")
    with get_engine().begin() as conn:
        conn.execute(comics.update().where(comics.c.ComicID == "1").values(ComicYear=missing_year))

    assert _name("release.cbz") == "Example Series () 001.cbz"
