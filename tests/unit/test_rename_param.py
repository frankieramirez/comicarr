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
from comicarr.app.core.tables import comics, issues, metadata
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


@pytest.mark.parametrize("stored", [{}, {"replace_char": "None"}, {"replace_char": "_"}, {"replace_char": "."}])
def test_replace_spaces_uses_an_underscore_unless_another_character_is_set(start, stored):
    start(file_format="$Series $Issue", zero_level="True", zero_level_n="00x", replace_spaces="True", **stored)
    character = "." if stored.get("replace_char") == "." else "_"

    assert _name("release.cbz") == "Example Series 001.cbz".replace(" ", character)
