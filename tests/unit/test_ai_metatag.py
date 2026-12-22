#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Post-processing's only way into the AI package costs nothing while AI is off."""

import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from comicarr.app.ai import metatag


@pytest.fixture
def comic(tmp_path):
    path = tmp_path / "Saga 001.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo><Title>One</Title></ComicInfo>")
    return str(path)


@pytest.fixture
def steps(monkeypatch):
    steps = SimpleNamespace(
        read=MagicMock(side_effect=metatag._read_comicinfo),
        enrich=MagicMock(return_value=1),
        reconcile=MagicMock(return_value=1),
    )
    monkeypatch.setattr(metatag, "_read_comicinfo", steps.read)
    monkeypatch.setattr(metatag, "enrich_metadata", steps.enrich)
    monkeypatch.setattr(metatag, "reconcile_metadata", steps.reconcile)
    return steps


def _ai(monkeypatch, client):
    monkeypatch.setattr(metatag, "get_ai_runtime", lambda: SimpleNamespace(ai_client=client))


def test_the_archive_is_never_opened_while_ai_is_off(monkeypatch, comic, steps):
    _ai(monkeypatch, None)

    before = metatag.before_tagging(comic)
    metatag.after_tagging(comic, "1", before)

    assert before is None
    steps.read.assert_not_called()
    steps.enrich.assert_not_called()
    steps.reconcile.assert_not_called()


def test_the_values_from_before_and_after_tagging_are_compared(monkeypatch, comic, steps):
    _ai(monkeypatch, object())

    before = metatag.before_tagging(comic)
    with zipfile.ZipFile(comic, "w") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo><Title>Chapter One</Title></ComicInfo>")
    metatag.after_tagging(comic, "1", before)

    steps.enrich.assert_called_once_with(cbz_path=comic, issue_id="1")
    steps.reconcile.assert_called_once_with(
        cbz_path=comic, issue_id="1", pre_cmtag_info={"Title": "One"}, post_cmtag_info={"Title": "Chapter One"}
    )


def test_a_failing_step_does_not_stop_the_import_or_the_next_step(monkeypatch, comic, steps):
    _ai(monkeypatch, object())
    steps.enrich.side_effect = RuntimeError("model is down")
    steps.reconcile.side_effect = RuntimeError("model is down")

    metatag.after_tagging(comic, "1", metatag.before_tagging(comic))

    steps.reconcile.assert_called_once()
