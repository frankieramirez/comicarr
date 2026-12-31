#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A name with "Director's" in it, with and without the word "Cut" behind it."""

import pytest

from comicarr.app.core import runtime
from comicarr.app.library import filechecker
from tests.fakes import pipeline


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(runtime.current(), "config", pipeline.default_config())


@pytest.mark.parametrize(
    "filename, series, number",
    [
        ("Director's Notes 001.cbz", "Director's Notes", "001"),
        ("Director's 001 (2020).cbz", "Director's", "001"),
        ("The Director's Chair 002.cbz", "The Director's Chair", "002"),
        ("Director's Cut 001.cbz", "Director's Cut", "001"),
        ("Example 001 Director's Cut (2020).cbz", "Example", "001 Director's Cut"),
        ("Example 001 Director's Edition (2020).cbz", "Example", "001"),
    ],
)
def test_the_name_is_read(filename, series, number):
    parsed = filechecker.FileChecker(file=filename).listFiles()

    assert (parsed["series_name"], parsed["issue_number"]) == (series, number)


def test_a_folder_that_holds_such_a_file_is_listed(tmp_path):
    for name in ("Director's Notes 001.cbz", "Example 002.cbz"):
        (tmp_path / name).write_bytes(b"x" * 200000)

    found = filechecker.FileChecker(str(tmp_path), justparse=True).listFiles()

    assert sorted(file["series_name"] for file in found["comiclist"]) == ["Director's Notes", "Example"]
