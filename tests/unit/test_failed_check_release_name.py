#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""failed_check() also knows a failed release by its name.

A release ID belongs to one indexer, so the same usenet release found through
another indexer has another ID. Without an ID match, a Failed row of the same
issue with the same release name counts as this release. Any other candidate
for the issue stays "Good".
"""

from types import SimpleNamespace

import pytest

from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import failed, metadata
from comicarr.app.downloads import failed as failed_mod
from comicarr.app.search import engine as search

NAME = "Saga.001.2012.Digital.Empire"


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    shutdown_engine()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    engine = get_engine()
    metadata.create_all(engine)
    yield
    shutdown_engine()


def _seed_failed(*, nzbname=NAME, release_id="indexer-a-1", issueid="1001", provider="Indexer A", status="Failed"):
    with get_engine().begin() as conn:
        conn.execute(
            failed.insert().values(
                ID=release_id,
                Status=status,
                ComicID="C1",
                IssueID=issueid,
                Provider=provider,
                ComicName="Saga",
                Issue_Number="1",
                NZBName=nzbname,
                DateFailed="2026-01-01 00:00:00",
            )
        )


def _check(nzbname, *, release_id="indexer-b-9", issueid="1001"):
    return failed_mod.FailedProcessor(
        nzb_name=nzbname,
        id=release_id,
        issueid=issueid,
        comicid="C1",
        prov="Indexer B",
    ).failed_check()


def test_same_release_from_another_indexer_is_failed():
    _seed_failed()

    assert _check(NAME) == "Failed"


@pytest.mark.parametrize(
    "stored, candidate",
    [
        ("Saga.-.001.2012.Digital-Empire", "Saga-001 (2012) (Digital) (Empire)"),
        ("saga.001.2012.digital.empire", NAME),
        (NAME + ".nzb", NAME),
        (NAME, NAME + ".cbz"),
    ],
)
def test_name_is_compared_by_its_letters_and_digits(stored, candidate):
    _seed_failed(nzbname=stored)

    assert _check(candidate) == "Failed"


def test_another_release_of_the_issue_stays_good():
    """One failed release must not reject the other candidates for the issue."""
    _seed_failed()

    assert _check("Saga.001.2012.Digital.Minutemen") == "Good"


def test_indexerguid_id_without_a_match_falls_back_to_the_name():
    _seed_failed()

    assert _check(NAME, release_id="{indexerguid:abc,searchid:5,x:y}") == "Failed"


def test_same_name_for_another_issue_stays_good():
    _seed_failed()

    assert _check(NAME, issueid="1002") == "Good"


def test_only_a_failed_row_matches_by_name():
    _seed_failed(status="Retry")

    assert _check(NAME) == "Good"


@pytest.mark.parametrize("stored, candidate", [("", ""), (None, None), ("...", "---"), (NAME, None)])
def test_a_name_without_letters_or_digits_never_matches(stored, candidate):
    _seed_failed(nzbname=stored)

    assert _check(candidate) == "Good"


@pytest.mark.parametrize("status", ["Failed", "Good", "Retry", "Retrysame"])
def test_id_match_keeps_its_own_status(status):
    _seed_failed(release_id="indexer-b-9", provider="Indexer B", status=status)
    _seed_failed(release_id="indexer-a-1")

    assert _check(NAME) == status


@pytest.fixture
def _indexers(monkeypatch):
    def entry(name):
        return (name, "https://%s.example" % name.split()[0].lower(), "1", "key", "", "1")

    config = SimpleNamespace(
        EXTRA_TORZNABS=[entry("Tracker T"), entry("Shared Name")],
        EXTRA_NEWZNABS=[entry("Indexer A"), entry("Shared Name")],
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)


@pytest.mark.parametrize(
    "provider",
    [
        "32P",
        "WWT",
        "DEM",
        "Tracker T (torznab)",
        "Aggregator - Torrents (torznab) [RSS]",
        "Tracker T",
        "tracker t",
        "Prowlarr",
        "Torznab 1",
        "DDL(External)",
        "DDL",
    ],
)
def test_torrent_or_ddl_failure_with_the_same_name_stays_good(_indexers, provider):
    _seed_failed(provider=provider)

    assert _check(NAME) == "Good"


@pytest.mark.parametrize(
    "provider",
    [
        "Indexer A (newznab)",
        "Indexer A",
        "experimental",
        "Torrents And More (newznab)",
        "Tracker T (newznab)",
        "Shared Name",
        "Prowlarr (Usenet)",
        "Unknown Indexer",
        "Paddle",
    ],
)
def test_usenet_or_unrecognised_failure_with_the_same_name_is_failed(_indexers, provider):
    _seed_failed(provider=provider)

    assert _check(NAME) == "Failed"


def test_torrent_failure_with_the_same_id_is_failed(_indexers):
    _seed_failed(release_id="indexer-b-9", provider="Tracker T (torznab)")

    assert _check(NAME) == "Failed"


def _name_given_to_failed_check(monkeypatch, *, nzbprov, provider_stat, use_blackhole=False):
    """Run searcher() up to the failed-release check and return the name it hands over."""
    seen = {}

    class FakeFailedProcessor:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def failed_check(self):
            return "Failed"

    monkeypatch.setattr(search.failed, "FailedProcessor", FakeFailedProcessor)
    monkeypatch.setattr(runtime.current(), "use_blackhole", use_blackhole)
    monkeypatch.setattr(
        runtime.current(),
        "config",
        SimpleNamespace(FAILED_DOWNLOAD_HANDLING=True, SAB_PRIORITY=None),
        raising=False,
    )
    candidate = {
        "ComicName": "Saga",
        "IssueNumber": "1",
        "comyear": "2012",
        "oneoff": False,
        "nzbid": "indexer-b-9",
        "pack": False,
        "IssueDate": "2012-03-14",
    }
    result = search.searcher(
        nzbprov,
        NAME,
        [candidate],
        "https://indexer.example/get/indexer-b-9",
        "1001",
        "C1",
        "Indexer B",
        provider_stat=provider_stat,
    )
    assert result == "downloadchk-fail"
    return seen["nzb_name"]


@pytest.mark.parametrize("provider_stat", [{"type": "newznab"}, {}])
def test_usenet_candidate_is_checked_by_name(monkeypatch, provider_stat):
    assert _name_given_to_failed_check(monkeypatch, nzbprov="newznab", provider_stat=provider_stat) == NAME


@pytest.mark.parametrize(
    "nzbprov, provider_type, use_blackhole",
    [
        ("torznab", "torznab", False),
        ("32P", "torrent", False),
        ("DDL(GetComics)", "DDL", False),
        ("newznab", "newznab", True),
    ],
)
def test_other_candidates_are_checked_by_id_only(monkeypatch, nzbprov, provider_type, use_blackhole):
    name = _name_given_to_failed_check(
        monkeypatch, nzbprov=nzbprov, provider_stat={"type": provider_type}, use_blackhole=use_blackhole
    )

    assert name is None
