#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Import and Search again solve a download under Needs you that did not fit its issue.

The same setup as in test_left_behind: real folders and database, fake clients.
"""

import json

import pytest
from sqlalchemy import delete, select, update

from comicarr.app import attention
from comicarr.app.attention import router
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import annuals, comics, issues, pipeline_journal, storyarcs
from comicarr.app.downloads import grabs, journal, postprocessing
from comicarr.app.series import folder_rescan
from tests.fakes import pipeline
from tests.integration.test_left_behind import SECOND, nzbget, sab, usenet  # noqa: F401
from tests.integration.test_torrents_told import torrents  # noqa: F401

OTHER = "Copper Kings 007 (2021).cbz"
CUT_OFF = b"PK\x03\x04" + b"\0" * 5000


def _entry(setup):
    """The one unresolved entry under Needs you."""
    rows = db.select_all(select(pipeline_journal).where(pipeline_journal.c.stage.in_(journal.BAND_STAGES)))
    [row] = [row for row in rows if row["status"] not in journal.RESOLVED_STATUSES]
    return row


def _told(setup, *files, broken=False, name=pipeline.RELEASE):
    """A download that ends under Needs you. Returns its paths."""
    paths = setup.lands(setup.grab(name), *files, name=name)
    if broken:
        for path in paths:
            path.write_bytes(CUT_OFF)
    setup.scan(3)
    setup.sweep()
    _entry(setup)
    return paths


def _press(action, *keys, source=None):
    report = attention.resolve(
        runtime.current(),
        attention.ResolutionRequest(action=action, release_keys=keys, actor="user:1", import_source=source),
    )
    queue = runtime.current().pp_queue
    while not queue.empty():
        postprocessing.run(queue.get_nowait())
    return report


def _import(setup, **changed):
    """Import as the dialog does it. Returns what the dialog showed."""
    key = _entry(setup)["release_key"]
    shown = router.get_import_source(key)
    source = {name: shown[name] for name in ("nzb_name", "nzb_folder")}
    assert _press("import", key, source=attention.ImportSource(**{**source, **changed})).success
    return shown


@pytest.mark.parametrize(
    "file",
    [
        OTHER,
        "Knight of Gotham 001 (2024).cbz",
        "Absolute Batman 001 (1999).cbz",
        "Absolute Batman 801 (2024).cbz",
        "Absolute Batman 002 (2024).cbz",
        "002.cbz",
        "inside/%s" % OTHER,
    ],
)
def test_import_files_the_one_comic_as_the_issue_of_the_entry(usenet, file):  # noqa: F811
    with db.get_engine().begin() as conn:
        # So that the plain scan does not take issue 2 for itself.
        conn.execute(delete(issues).where(issues.c.IssueID == SECOND))
    _told(usenet, file)
    with db.get_engine().begin() as conn:
        conn.execute(
            issues.insert().values(
                **{**pipeline.comic_issue_row(), "IssueID": SECOND, "Issue_Number": "2", "Int_IssueNumber": 2000}
            )
        )
        conn.execute(update(issues).where(issues.c.IssueID == SECOND).values(Status="Wanted"))

    shown = _import(usenet)

    assert (shown["nzb_name"], shown["filed_as"], shown["files"]) == (file.split("/")[-1], "Absolute Batman #1", [])
    assert (usenet.status(), usenet.status(SECOND)) == ("Downloaded", "Wanted")
    assert len(usenet.placed()) == 1
    assert usenet.told() == []
    # And it stays that issue when the series is scanned the next time.
    folder_rescan.force_rescan(pipeline.COMIC_ID)
    assert (usenet.status(), usenet.status(SECOND)) == ("Downloaded", "Wanted")


def test_a_file_that_keeps_its_own_name_is_only_renamed_when_it_says_another_issue(sab):  # noqa: F811
    [path] = _told(sab, OTHER)
    path = path.rename(path.with_name("Absolute Batman 001 (2024) (Digital) (Zone).cbz"))
    _import(sab)
    assert sab.placed() == [path.name]


def test_a_release_that_is_called_like_a_file_is_still_a_folder(sab):  # noqa: F811
    name = "Absolute Batman 001 (2024) (Zone).cbz"
    _told(sab, OTHER, name=name)
    with db.get_engine().begin() as conn:
        payload = journal.load_payload(_entry(sab)["payload_json"])
        conn.execute(update(pipeline_journal).values(payload_json=json.dumps({**payload, "nzb_name": name})))
    assert _import(sab)["nzb_name"] == OTHER
    assert sab.status() == "Downloaded"


def test_a_bulk_import_goes_by_the_names(sab):  # noqa: F811
    paths = _told(sab, OTHER)

    _press("import", _entry(sab)["release_key"])

    assert sab.told() == ["no_matching_issue"]
    assert (sab.placed(), sab.status()) == ([], "Snatched")
    assert paths[0].exists()


def test_a_download_with_two_comics_is_not_guessed(sab):  # noqa: F811
    one, two = _told(sab, OTHER, "Copper Kings 008 (2021).cbz")

    shown = _import(sab)

    assert (shown["nzb_name"], shown["files"]) == (pipeline.RELEASE, [one.name, two.name])
    assert sab.told() == ["no_matching_issue"]
    assert sab.placed() == []

    _import(sab, nzb_name=two.name)
    assert (sab.status(), len(sab.placed()), sab.told()) == ("Downloaded", 1, [])
    assert one.exists()


def test_import_takes_only_the_file_it_named_from_a_shared_folder(sab):  # noqa: F811
    runtime.current().config.FILE_OPTS = "move"
    _told(sab, OTHER)
    shared = sab.finished / "comics"
    neighbours = [pipeline.write_download(shared / name) for name in ("Example Hero 001 (2024).cbz", OTHER)]

    _import(sab, nzb_folder=str(shared))

    assert sab.status() == "Downloaded"
    assert [path.exists() for path in neighbours] == [True, False]
    assert (shared / pipeline.RELEASE / OTHER).exists()


@pytest.mark.parametrize("file", [OTHER, "Job/" + OTHER])
def test_a_torrent_is_filed_as_the_issue_too(torrents, file):  # noqa: F811
    other = pipeline.write_download(torrents.finished / "Example Hero 001 (2024).cbz")
    torrents.finish(torrents.grab(file))
    torrents.scan(3)
    torrents.sweep()
    assert torrents.told() == ["no_matching_issue"]

    assert _import(torrents)["nzb_name"] == OTHER

    assert (torrents.status(), len(torrents.placed()), torrents.told()) == ("Downloaded", 1, [])
    assert other.exists()


def test_a_comic_that_arrived_meanwhile_is_not_replaced(sab):  # noqa: F811
    [path] = _told(sab, OTHER)
    good = pipeline.write_download(sab.library / "Absolute Batman 001 (2024).cbz")
    before = good.read_bytes()
    with db.get_engine().begin() as conn:
        conn.execute(
            update(issues)
            .where(issues.c.IssueID == pipeline.ISSUE_ID)
            .values(Status="Downloaded", Location=good.name, ComicSize="1")
        )
    assert _import(sab)["filed_as"] is None
    assert (sab.placed(), good.read_bytes(), path.exists()) == ([good.name], before, True)


@pytest.mark.parametrize("bulk", [False, True])
def test_a_damaged_download_says_so_and_is_not_imported(usenet, bulk):  # noqa: F811
    [path] = _told(usenet, "Absolute Batman 001 (2024).cbz", broken=True)
    assert usenet.told() == ["download_unreadable"]

    if bulk:
        _press("import", _entry(usenet)["release_key"])
    else:
        _import(usenet)

    assert usenet.told() == ["download_unreadable"]
    assert (usenet.placed(), path.exists()) == ([], True)


def test_a_stop_during_the_import_does_not_forget_what_the_person_said(sab, monkeypatch):  # noqa: F811
    _told(sab, OTHER)

    class Stop(BaseException):
        pass

    def stop(*_args, **_kwargs):
        raise Stop

    with monkeypatch.context() as patched:
        patched.setattr("comicarr.app.downloads.postprocess_pipeline.process_folder_matches", stop)
        with pytest.raises(Stop):
            _import(sab)
    assert sab.status() == "Snatched"

    sab.restart()
    sab.scan()

    assert (sab.status(), len(sab.placed()), sab.told()) == ("Downloaded", 1, [])


def test_import_files_an_annual_and_an_issue_of_a_story_arc(sab):  # noqa: F811
    _told(sab, OTHER)
    with db.get_engine().begin() as conn:
        conn.execute(
            storyarcs.insert().values(
                IssueArcID="a1",
                StoryArcID="s1",
                StoryArc="The Zoo",
                IssueID=pipeline.ISSUE_ID,
                ComicID=pipeline.COMIC_ID,
                ComicName="Absolute Batman",
                IssueNumber="1",
                SeriesYear="2024",
                Status="Snatched",
            )
        )
        conn.execute(delete(issues).where(issues.c.IssueID == pipeline.ISSUE_ID))
        conn.execute(
            annuals.insert().values(
                IssueID=pipeline.ISSUE_ID,
                ComicID=pipeline.COMIC_ID,
                ComicName="Absolute Batman",
                ReleaseComicName="Absolute Batman Annual",
                ReleaseComicID="9",
                Issue_Number="1",
                Int_IssueNumber=1000,
                IssueDate="2024-11-01",
                ReleaseDate="2024-11-01",
                Status="Snatched",
                Deleted=0,
            )
        )
    _import(sab)
    assert db.select_one(select(annuals.c.Status))["Status"] == "Downloaded"
    assert (len(sab.placed()), sab.told()) == (1, [])


def test_the_dialog_does_not_promise_what_manga_does_not_do(sab):  # noqa: F811
    _told(sab, OTHER)
    with db.get_engine().begin() as conn:
        conn.execute(update(comics).values(ContentType="manga"))
    shown = router.get_import_source(_entry(sab)["release_key"])
    assert (shown["filed_as"], shown["files"]) == (None, [])


def _takes(name, monkeypatch, **how):
    from tests.integration import test_next_release

    monkeypatch.setattr(test_next_release, "ISSUE", how.pop("issue", pipeline.ISSUE_ID))
    return test_next_release._search_takes(name, **how)


def _search_again(setup, monkeypatch):
    searched = []
    monkeypatch.setattr("comicarr.app.search.routes.route_health", lambda *_args, **_kwargs: {"success": True})
    monkeypatch.setattr(
        "comicarr.app.search.service.search_issue",
        lambda _ctx, issue_id, **_kwargs: searched.append(issue_id) or {"success": True},
    )
    assert _press("search_again", _entry(setup)["release_key"]).success
    assert searched == [pipeline.ISSUE_ID]


@pytest.mark.parametrize("imported_first", [False, True])
@pytest.mark.parametrize("broken", [False, True])
def test_search_again_passes_over_the_release_that_did_not_fit(usenet, monkeypatch, broken, imported_first):  # noqa: F811
    _told(usenet, "Absolute Batman 001 (1999).cbz", broken=broken)
    if imported_first:
        # Without a file to name, the entry comes back with a row of its own.
        _press("import", _entry(usenet)["release_key"])
    assert _takes(pipeline.RELEASE, monkeypatch)

    _search_again(usenet, monkeypatch)

    assert not _takes(pipeline.RELEASE, monkeypatch)
    # The same release from another indexer, and the same one as a torrent.
    assert not _takes(pipeline.RELEASE, monkeypatch, release_id="x9", indexer="Another")
    assert not _takes(pipeline.RELEASE, monkeypatch, kind="torznab")
    # Another release, another issue, and a person who picks this one all the same.
    assert _takes(pipeline.RELEASE + "-Son.of.Ultron", monkeypatch)
    assert _takes(pipeline.RELEASE, monkeypatch, issue=SECOND)
    assert _takes(pipeline.RELEASE, monkeypatch, manual=True)


def test_search_again_after_another_trouble_may_take_the_same_release(sab, monkeypatch):  # noqa: F811
    _told(sab, OTHER)
    for reason, takes in (("recovery_attempts_exhausted:post_processing", True), ("no_matching_issue", False)):
        with db.get_engine().begin() as conn:
            conn.execute(update(pipeline_journal).values(fail_reason=reason, status=None))
        _search_again(sab, monkeypatch)
        assert _takes(pipeline.RELEASE, monkeypatch) is takes


def test_a_direct_download_is_refused_by_its_post(sab):  # noqa: F811
    """Every post for an issue has nearly the same title, also the one that replaces a wrong one."""
    row = {
        "release_key": "%s|ddl|post-1" % pipeline.ISSUE_ID,
        "issueid": pipeline.ISSUE_ID,
        "provider": "DDL",
        "nzbname": "Absolute.Batman.#1.(2024)",
        "payload_json": '{"download_info": {"provider": "DDL", "id": "post-1"}}',
    }
    grabs.refuse_release(row)
    assert grabs.was_refused(pipeline.ISSUE_ID, "DDL(GetComics)", "post-1", None)
    assert not grabs.was_refused(pipeline.ISSUE_ID, "DDL(GetComics)", "post-2", None)
    assert not grabs.was_refused(pipeline.ISSUE_ID, "Example Indexer", "post-1", None)


def test_an_entry_from_a_full_disk_goes_when_the_comic_is_in_the_library(sab):  # noqa: F811
    _told(sab, OTHER)
    stuck = "recovery_attempts_exhausted:post_processing"

    def says(status, location=None):
        with db.get_engine().begin() as conn:
            conn.execute(update(pipeline_journal).values(fail_reason=stuck))
            mine = issues.c.IssueID == pipeline.ISSUE_ID
            conn.execute(update(issues).where(mine).values(Status=status, Location=location))
        sab.scan()
        return sab.told()

    pipeline.write_download(sab.library / "1.cbz")
    # Still on its way, called Downloaded without a file, and with a file that is gone.
    assert [says("Snatched", "1.cbz"), says("Downloaded"), says("Downloaded", "2.cbz")] == [[stuck]] * 3
    assert says("Downloaded", "1.cbz") == []
