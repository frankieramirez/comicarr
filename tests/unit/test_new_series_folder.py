#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Every new series gets a folder of its own, also the third one of the same name and year (#1974)."""

import pytest

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, metadata
from comicarr.app.library.filers import FileHandlers
from tests.fakes import pipeline


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    state = runtime.current()
    monkeypatch.setattr(state, "data_dir", str(tmp_path))
    settings = pipeline.default_config(DESTINATION_DIR="/comics", FOLDER_FORMAT="$Series ($Year)")
    monkeypatch.setattr(state, "config", settings, raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    yield settings
    db.shutdown_engine()


def _add(kind, year="2021", volume=None, name="Example City Stories"):
    """Give a series its folder as adding it does."""
    comic_id = str(len(db.select_all(comics.select())) + 1)
    values = {
        "ComicName": name,
        "ComicPublisher": "Example House",
        "PublisherImprint": None,
        "ComicYear": year,
        "ComicVersion": volume,
        "Type": kind,
        "Corrected_Type": None,
    }
    handler = FileHandlers(comic=dict(values))
    folder = handler.folder_create()["comlocation"]
    other = handler.series_folder_collision_detection(folder, comic_id, kind, year, volume)
    folder = other["comlocation"] if other else folder
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(ComicID=comic_id, ComicLocation=folder, **values))
    return folder.removeprefix("/comics/")


def test_series_of_the_same_name_and_year_get_different_folders():
    assert [_add(kind) for kind in ("Print", "TPB", "TPB", "TPB", "TPB", "TPB")] == [
        "Example City Stories (2021)",
        "Example City Stories (2021) [TPB]",
        "Example City Stories V2021 (2021)",
        "Example City Stories V2021 (2021) [TPB]",
        "Example City Stories (2021) (2)",
        "Example City Stories (2021) (3)",
    ]


def test_the_volume_number_tells_two_runs_apart():
    assert [_add("Print", volume=volume) for volume in ("v1", "v2", "v2")] == [
        "Example City Stories (2021)",
        "Example City Stories V2 (2021)",
        "Example City Stories V2021 (2021)",
    ]


def test_a_format_that_has_the_type_and_the_volume_already(config):
    config.FOLDER_FORMAT = "$Series $VolumeY ($Year) [$Type]"
    assert [_add("TPB") for _ in range(2)] == [
        "Example City Stories V2021 (2021) [TPB]",
        "Example City Stories V2021 (2021) [TPB] (2)",
    ]


def test_the_folders_above_the_series_stay(config):
    config.FOLDER_FORMAT = "$Publisher/$Series ($Year)"
    assert [_add(kind) for kind in ("Print", "TPB")] == [
        "Example House/Example City Stories (2021)",
        "Example House/Example City Stories (2021) [TPB]",
    ]


def test_a_folder_that_only_starts_the_same_is_no_collision():
    assert [_add("Print", name=name) for name in ("Example City Stories (2021) Extra", "Example City Stories")] == [
        "Example City Stories (2021) Extra (2021)",
        "Example City Stories (2021)",
    ]
