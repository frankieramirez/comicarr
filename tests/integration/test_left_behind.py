#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Every grab ends in the library or under Needs you, also when only the Folder Monitor looks for it.

The clients are the fakes of the acquisition tests, the folders and the
database are real, and the Folder Monitor scans on a clock of its own.
"""

import datetime
import queue
import threading
import time
import zipfile
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from comicarr.app import attention
from comicarr.app.acquisition.maintenance import ensure_acquisition_schema
from comicarr.app.core import db, runtime
from comicarr.app.core.tables import activity_events, comics, issues, metadata, nzblog, pipeline_journal
from comicarr.app.downloads import (
    client_state,
    folder_monitor,
    handoff,
    inflight_sweep,
    journal,
    left_behind,
    postprocess_match,
    postprocess_pipeline,
    recovery,
)
from comicarr.app.search.health import build_route_readiness
from comicarr.app.series import folder_rescan
from tests.fakes import pipeline
from tests.fakes import sabnzbd as sab_fake
from tests.fakes.nzbget import FakeNzbget
from tests.fakes.sabnzbd import FakeSabnzbd

RANDOM = "6f2a9c0be71d4f35a8c1e90b7d264f13.cbz"
MINUTE = 60
HOUR = 60 * MINUTE


def _minutes_ago(minutes):
    return (datetime.datetime.now() - datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


class Setup:
    """One client, one series with two issues, and a Folder Monitor on the client's finished folder."""

    def __init__(self, client, root, monkeypatch):
        self.client = client
        self.root = root
        self.now = 1e6
        self.finished = root / "complete"
        self.finished.mkdir()
        self.library = root / "library" / "Absolute Batman (2024)"
        self.library.mkdir(parents=True)
        self.monkeypatch = monkeypatch
        self.monitor = folder_monitor.FolderCheck()

    def grab(self, name=pipeline.RELEASE, issueid=pipeline.ISSUE_ID):
        """Send one release for one issue. Returns the client's id for it."""
        from comicarr.app.downloads import nzbget

        self.want(issueid)
        before = set(self.client.jobs)
        nzb = pipeline.cached_nzb(self.root, name)
        if isinstance(self.client, FakeSabnzbd):
            _response, item = pipeline.send_to_sab(nzb, name, issueid=issueid)
        else:
            _response, item = pipeline._hand_off(
                "nzbget", lambda: nzbget.NZBGet().sender(str(nzb)), name, issueid=issueid
            )
        assert item["snatch_error"] is None
        with db.get_engine().begin() as conn:
            conn.execute(update(pipeline_journal).values(updated_date=_minutes_ago(10)))
        [job] = set(self.client.jobs) - before
        if isinstance(self.client, FakeNzbget):
            self.client.jobs[job]["name"] = name
        return job

    def want(self, issueid):
        with db.get_engine().begin() as conn:
            conn.execute(update(issues).where(issues.c.IssueID == issueid).values(Status="Wanted"))

    def lands(self, job, *files, name=pipeline.RELEASE, folder=None):
        """The client finishes the job, which leaves ``files`` in its own folder."""
        folder = folder or self.finished / "comics" / name
        paths = [pipeline.write_download(folder / file) for file in files]
        if isinstance(self.client, FakeSabnzbd):
            self.client.complete(job, str(paths[0] if len(paths) == 1 else folder))
        else:
            self.client.complete(job)
        return paths

    def scan(self, times=1, every=5 * MINUTE):
        for _ in range(times):
            self.monitor.run()
            self.now += every

    def sweep(self):
        """The in-flight sweep, on a clock that moves on until every retry is spent."""
        now = datetime.datetime.now()
        for attempt in range(6):
            now += datetime.timedelta(minutes=10 * 2**attempt)
            inflight_sweep.sweep(now)

    def restart(self):
        self.monitor = folder_monitor.FolderCheck()
        recovery.replay_pipeline()
        requests = runtime.current().pp_queue
        while not requests.empty():
            pipeline.postprocessing.run(requests.get_nowait())

    def status(self, issueid=pipeline.ISSUE_ID):
        return db.select_one(select(issues.c.Status).where(issues.c.IssueID == issueid))["Status"]

    def placed(self):
        return sorted(path.name for path in self.library.iterdir())

    def told(self):
        entries = db.select_all(
            select(pipeline_journal).where(pipeline_journal.c.stage.in_(("manual_review", "failed")))
        )
        return [row["fail_reason"] for row in entries if row["status"] not in journal.RESOLVED_STATUSES]


SECOND = "523815"


def _setup(client, tmp_path, monkeypatch, **values):
    ctx = runtime.current()
    monkeypatch.setattr(ctx, "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("COMICARR_ACQUISITION_MAINTENANCE", raising=False)
    db.shutdown_engine()
    metadata.create_all(db.get_engine())
    assert ensure_acquisition_schema(db.get_engine()).ready
    setup = Setup(client, tmp_path, monkeypatch)
    started = time.time() - setup.now
    monkeypatch.setattr(
        ctx,
        "config",
        pipeline.default_config(
            CHECK_FOLDER=str(setup.finished), CACHE_DIR=str(tmp_path / "cache"), IGNORE_SEARCH_WORDS=[], **values
        ),
    )
    for name in ("nzb_pool", "sn_pool", "folder_watch"):
        monkeypatch.setattr(ctx, name, None)
    for name in ("pp_queue", "nzb_queue", "return_nzb_queue", "snatched_queue", "search_queue"):
        monkeypatch.setattr(ctx, name, queue.Queue())
    for name in ("import_lock", "acquisition_workers_blocked"):
        monkeypatch.setattr(ctx, name, False)
    monkeypatch.setattr(ctx, "monitor_status", "Waiting")
    monkeypatch.setattr(ctx, "stopping", threading.Event())
    monkeypatch.setattr(ctx, "passed_file_checks", {})
    monkeypatch.setattr(ctx, "use_sabnzbd", isinstance(client, FakeSabnzbd))
    monkeypatch.setattr(ctx, "use_nzbget", isinstance(client, FakeNzbget))
    monkeypatch.setattr("comicarr.app.downloads.sabnzbd.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.time",
        SimpleNamespace(time=lambda: time.time() + 60, sleep=lambda _seconds: None),
    )
    monkeypatch.setattr(
        "comicarr.app.downloads.postprocess_match.watchlist_refresh.refresh_series_list", lambda _ids: None
    )
    monkeypatch.setattr(
        left_behind, "time", SimpleNamespace(monotonic=lambda: setup.now, time=lambda: started + setup.now)
    )
    second = {**pipeline.comic_issue_row(), "IssueID": SECOND, "Issue_Number": "2", "Int_IssueNumber": 2000}
    with db.get_engine().begin() as conn:
        conn.execute(comics.insert().values(**{**pipeline.comic_series_row(setup.library), "Total": 2}))
        conn.execute(issues.insert(), [pipeline.comic_issue_row(), {**second, "Status": "Skipped"}])
    return setup


@pytest.fixture
def sab(tmp_path, monkeypatch):
    fake = FakeSabnzbd().install(monkeypatch)
    yield _setup(
        fake,
        tmp_path,
        monkeypatch,
        SAB_HOST=fake.host,
        SAB_APIKEY=fake.apikey,
        SAB_CATEGORY=fake.category,
        SAB_VERSION=sab_fake.VERSION,
        SAB_MOVING_DELAY=0,
    )
    db.shutdown_engine()


@pytest.fixture
def nzbget(tmp_path, monkeypatch):
    fake = FakeNzbget().install(monkeypatch)
    yield _setup(
        fake,
        tmp_path,
        monkeypatch,
        NZBGET_HOST=fake.host,
        NZBGET_PORT=fake.port,
        NZBGET_USERNAME=fake.username,
        NZBGET_PASSWORD=fake.password,
        NZBGET_CATEGORY=fake.category,
        NZBGET_DIRECTORY=str(tmp_path / "complete"),
        NZB_DOWNLOADER=1,
    )
    db.shutdown_engine()


@pytest.fixture(params=["sab", "nzbget"])
def usenet(request):
    return request.getfixturevalue(request.param)


@pytest.mark.parametrize("files", [[RANDOM], [RANDOM, "release.nfo"], ["001.cbz"], ["inside/%s" % RANDOM]])
def test_a_comic_whose_name_says_nothing_is_imported_as_what_was_asked_for(usenet, files):
    usenet.lands(usenet.grab(), *files)
    usenet.scan(3)
    assert usenet.status() == "Downloaded"
    assert len(usenet.placed()) == 1
    assert usenet.told() == []
    assert journal.read_one(pipeline.release_key())["stage"] == journal.POST_PROCESSED
    # Its name still says nothing when the series is scanned the next time.
    folder_rescan.force_rescan(pipeline.COMIC_ID)
    assert usenet.status() == "Downloaded"


@pytest.mark.parametrize(
    "file",
    ["Absolute Batman 002 (2024).cbz", "Example Hero 001 (2024).cbz", "002.cbz", "Absolute Batman 001 (1999).cbz"],
)
def test_a_comic_that_says_it_is_something_else_goes_to_a_person(usenet, file):
    [path] = usenet.lands(usenet.grab(), file)
    # Issue 2 is in the library, so the plain scan does not take that one for itself.
    with db.get_engine().begin() as conn:
        conn.execute(issues.delete().where(issues.c.IssueID == SECOND))
    usenet.scan(3)
    usenet.sweep()
    assert usenet.status() != "Downloaded"
    assert usenet.told() == ["no_matching_issue"]
    assert path.exists()


def test_a_comic_whose_own_tags_name_another_issue_goes_to_a_person(sab):
    [path] = sab.lands(sab.grab(), RANDOM)
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo><Series>Absolute Batman</Series><Number>7</Number></ComicInfo>")
    sab.scan(3)
    sab.sweep()
    assert sab.told() == ["no_matching_issue"]
    assert path.exists()


def test_two_comics_without_a_name_go_to_a_person(sab):
    sab.lands(sab.grab(), RANDOM, "a" + RANDOM)
    sab.scan(3)
    sab.sweep()
    assert sab.told() == ["no_matching_issue"]
    assert sab.placed() == []


def test_a_person_who_drops_a_file_into_the_job_folder_gets_it_filed_as_what_it_is(sab):
    sab.lands(sab.grab(), RANDOM)
    pipeline.write_download(sab.finished / "comics" / pipeline.RELEASE / "Absolute Batman 002 (2024).cbz")
    sab.scan(3)
    assert sab.status() == sab.status(SECOND) == "Downloaded"
    assert "Absolute Batman 002 (2024).cbz" in sab.placed()


def test_a_file_that_nobody_grabbed_is_left_alone(sab):
    path = pipeline.write_download(sab.finished / "comics" / pipeline.RELEASE / RANDOM)
    sab.scan(3)
    sab.sweep()
    assert path.exists()
    assert sab.told() == []


def test_two_open_grabs_with_similar_names_get_their_own_comic(usenet):
    first, second = "Absolute.Batman.001.2024.Digital", "Absolute.Batman.002.2024.Digital"
    jobs = usenet.grab(first), usenet.grab(second, SECOND)
    [one] = usenet.lands(jobs[0], RANDOM, name=first)
    [two] = usenet.lands(jobs[1], RANDOM.replace("6", "7"), name=second)
    usenet.scan(3)
    assert usenet.status() == usenet.status(SECOND) == "Downloaded"
    found = {row["IssueID"]: row["Location"] for row in db.select_all(select(issues.c.IssueID, issues.c.Location))}
    assert found == {pipeline.ISSUE_ID: one.name, SECOND: two.name}


def test_two_issues_grabbed_with_one_release_go_to_a_person(sab):
    """Nobody can say which of the two issues the comic without a name is."""
    jobs = sab.grab(), sab.grab(issueid=SECOND)
    sab.lands(jobs[0], RANDOM)
    sab.lands(jobs[1], RANDOM, folder=sab.finished / "comics" / (pipeline.RELEASE + ".1"))
    sab.scan(3)
    sab.sweep()
    assert sab.placed() == []
    assert sab.told() == ["no_matching_issue"] * 2


def test_two_grabs_of_one_issue_import_it_once(sab, monkeypatch):
    first = sab.grab()
    monkeypatch.setattr(pipeline, "INDEXER", "otherindexer")
    second = sab.grab("Absolute.Batman.001.2024.Digital")
    sab.lands(first, RANDOM)
    [left] = sab.lands(second, RANDOM.replace("6", "7"), name="Absolute.Batman.001.2024.Digital")
    sab.scan(4)
    sab.sweep()
    assert len(sab.placed()) == 1
    assert sab.told() == []
    assert left.exists()


def test_a_grab_that_was_stopped_is_left_alone(sab):
    [path] = sab.lands(sab.grab(), RANDOM)
    sab.scan()
    assert journal.record_transition(pipeline.release_key(), journal.CANCELLED)
    sab.scan(3)
    assert path.exists()
    assert sab.status() == "Snatched"


def test_a_grab_that_was_sent_again_while_the_client_answered_waits_for_its_own_answer(sab, monkeypatch):
    [path] = sab.lands(sab.grab(), RANDOM)
    sab.scan()
    ask = recovery.recovery_classify.classify_details

    def sent_again(row, **kwargs):
        details = ask(row, **kwargs)
        with db.get_engine().begin() as conn:
            conn.execute(
                update(pipeline_journal).values(payload_json='{"route": "sabnzbd", "nzo_id": "SABnzbd_nzo_2"}')
            )
        return details

    monkeypatch.setattr(recovery.recovery_classify, "classify_details", sent_again)
    sab.scan()
    assert path.exists()
    assert journal.read_one(pipeline.release_key())["stage"] == journal.SNATCHED


def test_a_restart_in_between_changes_nothing(usenet):
    usenet.lands(usenet.grab(), RANDOM)
    usenet.scan()
    usenet.restart()
    usenet.scan(3)
    assert usenet.status() == "Downloaded"
    assert len(usenet.placed()) == 1
    assert usenet.told() == []


def _restart_before_the_client_is_up(setup, monkeypatch):
    """The journal names the indexer with its type and nzblog without it, as the search records them."""

    def refuse(*_args, **_kwargs):
        raise ConnectionRefusedError

    with db.get_engine().begin() as conn:
        conn.execute(update(nzblog).values(PROVIDER="Indexer"))
    with monkeypatch.context() as down:
        down.setattr(setup.client, "reachable", False, raising=False)
        down.setattr(setup.client, "handle_xmlrpc", refuse, raising=False)
        setup.restart()
        setup.sweep()


def test_a_download_goes_on_when_comicarr_is_up_before_its_client(usenet, monkeypatch):
    monkeypatch.setattr(pipeline, "INDEXER", "Indexer (newznab)")
    job = usenet.grab()
    _restart_before_the_client_is_up(usenet, monkeypatch)
    assert usenet.told() == []
    assert journal.read_one(pipeline.release_key())["stage"] == journal.SNATCHED

    usenet.lands(job, pipeline.FILENAME)
    inflight_sweep.sweep()
    pipeline.postprocessing.run(runtime.current().pp_queue.get_nowait())
    assert usenet.status() == "Downloaded"
    assert usenet.told() == []


def test_a_download_the_client_has_forgotten_is_told_until_it_arrives(usenet, monkeypatch):
    monkeypatch.setattr(pipeline, "INDEXER", "Indexer (newznab)")
    usenet.client.forget(usenet.grab())
    _restart_before_the_client_is_up(usenet, monkeypatch)
    usenet.sweep()
    assert len(usenet.told()) == 1
    pipeline.write_download(usenet.finished / pipeline.FILENAME)
    usenet.scan()
    assert usenet.status() == "Downloaded"
    assert usenet.told() == []


class _Killed(BaseException):
    pass


def _killed(*_args, **_kwargs):
    raise _Killed


def _stopped_at(setup, monkeypatch, moment):
    """An import that a kill cuts off right after the move, or once the move is on record."""
    place = postprocess_match.place
    with monkeypatch.context() as patch:
        if moment == "moved":
            patch.setattr(postprocess_match, "place", lambda *args, **kwargs: (place(*args, **kwargs), _killed()))
        else:
            patch.setattr(postprocess_pipeline, "_enforce_permissions", _killed)
        with pytest.raises(_Killed):
            setup.scan(3)
    assert setup.status() == "Snatched"
    assert len(setup.placed()) == 1


@pytest.mark.parametrize("file", [RANDOM, pipeline.FILENAME])
@pytest.mark.parametrize("moment", ["moved", "on record"])
def test_a_restart_right_after_the_move_loses_no_comic(usenet, monkeypatch, moment, file):
    usenet.lands(usenet.grab(), file)
    _stopped_at(usenet, monkeypatch, moment)
    usenet.restart()
    usenet.sweep()
    usenet.scan()
    assert usenet.status() == "Downloaded"
    assert usenet.placed() == [file]
    if file == RANDOM:
        assert usenet.told() == []
    series = db.select_one(select(comics.c.Have))
    assert series["Have"] == 1


@pytest.mark.parametrize("change", ["half", "gone", "of another issue"])
def test_a_restart_takes_only_the_file_that_was_moved(sab, monkeypatch, change):
    sab.lands(sab.grab(), RANDOM)
    _stopped_at(sab, monkeypatch, "moved")
    placed = sab.library / RANDOM
    whole = placed.read_bytes()

    def second_has(location):
        with db.get_engine().begin() as conn:
            conn.execute(update(issues).where(issues.c.IssueID == SECOND).values(Location=location))

    if change == "half":
        placed.write_bytes(whole[:100])
    elif change == "gone":
        placed.unlink()
    else:
        second_has(RANDOM)
    sab.restart()
    assert sab.status() == "Snatched"

    placed.write_bytes(whole)
    second_has(None)
    sab.sweep()
    assert sab.status() == "Downloaded"
    assert sab.told() == []


def test_a_comic_the_scan_can_read_is_taken_by_the_scan(sab, monkeypatch):
    monkeypatch.setattr(left_behind, "_settle", lambda *_args: pytest.fail("not left behind"))
    sab.lands(sab.grab(), pipeline.FILENAME)
    sab.scan(3)
    assert sab.status() == "Downloaded"


def test_nothing_is_asked_of_the_client_without_an_open_grab(sab, monkeypatch):
    monkeypatch.setattr(client_state, "ask", lambda *_args: pytest.fail("asked"))
    sab.scan(3)


def test_a_client_that_does_not_answer_is_left_alone_for_an_hour(sab, monkeypatch):
    sab.grab()
    asked = []

    def ask(*_args):
        asked.append(sab.now)
        raise ConnectionError

    monkeypatch.setattr(client_state, "ask", ask)
    sab.scan(12)
    assert len(asked) == 1
    sab.scan()
    assert len(asked) == 2


def test_a_download_that_is_still_running_is_not_touched(sab):
    sab.grab()
    path = pipeline.write_download(sab.finished / "comics" / pipeline.RELEASE / RANDOM)
    sab.scan(100)
    assert path.exists()
    assert sab.told() == []


def test_completed_download_handling_keeps_its_own_grabs(sab, monkeypatch):
    [path] = sab.lands(sab.grab(), RANDOM)
    monkeypatch.setattr(runtime.current(), "nzb_pool", threading.current_thread())
    sab.scan(3)
    assert path.exists()


def test_without_post_processing_nothing_is_imported(sab):
    [path] = sab.lands(sab.grab(), RANDOM)
    runtime.current().config.POST_PROCESSING = False
    sab.scan(3)
    assert path.exists()


@pytest.mark.parametrize("category", ["", "comics"])
def test_a_client_that_calls_the_folder_by_another_path_is_understood(sab, category):
    job = sab.grab()
    pipeline.write_download(sab.finished / category / pipeline.RELEASE / RANDOM)
    sab.client.complete(job, "/elsewhere/complete/%s/%s" % (pipeline.RELEASE, RANDOM))
    sab.scan(3)
    assert sab.status() == "Downloaded"


def test_a_finished_download_outside_the_monitored_folders_is_not_fetched(sab, tmp_path):
    [path] = sab.lands(sab.grab(), RANDOM, folder=tmp_path / "elsewhere" / pipeline.RELEASE)
    runtime.current().config.MANUAL_PP_FOLDER = str(tmp_path / "elsewhere")
    sab.scan(6)
    assert path.exists()
    assert sab.told() == []


def test_a_download_that_never_arrives_is_told_after_hours_and_forgotten_when_it_does(sab, tmp_path):
    sab.lands(sab.grab(), RANDOM, folder=tmp_path / "elsewhere" / pipeline.RELEASE)
    sab.scan(12 * 5)
    assert sab.told() == []
    sab.scan(12 * 2)
    assert sab.told() == ["done_signal_without_library_placement"]
    assert attention.read().member_total == 1
    pipeline.write_download(sab.finished / pipeline.FILENAME)
    sab.scan()
    assert sab.status() == "Downloaded"
    assert sab.told() == []


def test_a_missing_folder_stops_no_search_and_its_downloads_are_told(usenet):
    """The search is let through on the promise that a person hears of what was not imported."""
    config = runtime.current().config
    config.SAB_DIRECTORY = config.NZBGET_DIRECTORY = None
    config.NZB_DOWNLOADER = 0 if runtime.current().use_sabnzbd else 1
    config.NEWZNAB, config.EXTRA_NEWZNABS = True, [["Indexer", "https://indexer.test", "1", "key", "", "1"]]
    usenet.lands(usenet.grab(), RANDOM)
    share = usenet.finished.rename(usenet.root / "share")

    route = build_route_readiness(config)["nzb"]
    assert (route["ready"], route["path_ready"]) == (True, False)
    usenet.scan(12 * 7)
    assert usenet.told() == ["done_signal_without_library_placement"]
    assert attention.read().member_total == 1

    share.rename(usenet.finished)
    pipeline.write_download(usenet.finished / pipeline.FILENAME)
    usenet.scan()
    assert usenet.status() == "Downloaded"
    assert usenet.told() == []


def test_a_job_without_a_folder_of_its_own_is_only_that_file(sab):
    """With "comics*" as the category folder SABnzbd puts every job into one folder."""
    shared = sab.finished
    other = pipeline.write_download(shared / RANDOM.replace("6", "7"))
    sab.lands(sab.grab(), RANDOM, folder=shared)
    sab.scan(3)
    assert sab.status() == "Downloaded"
    assert sab.placed() == [RANDOM]
    assert other.exists()


def test_a_failure_here_does_not_stop_the_folder_monitor(sab, monkeypatch):
    monkeypatch.setattr(left_behind.folder_watch, "outstanding", lambda *_args, **_kwargs: 1 / 0)
    pipeline.write_download(sab.finished / pipeline.FILENAME)
    sab.want(pipeline.ISSUE_ID)
    sab.scan()
    assert sab.status() == "Downloaded"
    assert db.select_all(select(nzblog)) == []


BETTER = "Absolute.Batman.001.2024.Better"


def _stage():
    return journal.read_one(pipeline.release_key())["stage"]


def _imported_told():
    events = db.select_all(select(activity_events).where(activity_events.c.activity == "import"))
    return [event["status"] for event in events]


def test_a_comic_that_is_wanted_again_is_grabbed_again(usenet):
    """The indexer has one record per issue. The first grab must not hold it once its comic is here."""
    [first] = usenet.lands(usenet.grab(), pipeline.FILENAME)
    usenet.scan()
    assert usenet.status() == "Downloaded"
    assert _imported_told().count("succeeded") == 1

    second = usenet.grab(BETTER)
    assert _stage() == journal.SNATCHED
    usenet.scan(2)
    assert (usenet.status(), _stage()) == ("Snatched", journal.SNATCHED)
    with pytest.raises(handoff.HandoffReservationError):
        usenet.grab(BETTER)

    usenet.lands(second, "Absolute Batman 001 (2024) (Better).cbz", name=BETTER)
    usenet.scan()
    assert (usenet.status(), _stage()) == ("Downloaded", journal.POST_PROCESSED)
    assert not first.exists()


def test_a_grab_that_is_still_on_its_way_holds_its_place(usenet):
    """The comic came from somewhere else. A second grab from this indexer would make two."""
    running = usenet.grab()
    pipeline.write_download(usenet.finished / pipeline.FILENAME)
    usenet.scan(3)
    assert (usenet.status(), _stage()) == ("Downloaded", journal.SNATCHED)
    with pytest.raises(handoff.HandoffReservationError):
        usenet.grab(BETTER)

    usenet.library.joinpath(pipeline.FILENAME).unlink()
    usenet.lands(running, pipeline.FILENAME)
    usenet.scan()
    assert (usenet.status(), _stage()) == ("Downloaded", journal.POST_PROCESSED)


@pytest.mark.parametrize("restart_after", ["import", "wish"])
def test_a_restart_before_the_comic_is_wanted_again_changes_nothing(usenet, restart_after):
    usenet.lands(usenet.grab(), pipeline.FILENAME)
    usenet.scan()
    if restart_after == "wish":
        usenet.want(pipeline.ISSUE_ID)
    usenet.restart()
    usenet.sweep()
    assert _imported_told().count("succeeded") == 1
    usenet.grab(BETTER)
    assert _stage() == journal.SNATCHED


def test_a_client_that_is_not_there_right_after_the_import_is_asked_later(sab, monkeypatch):
    sab.lands(sab.grab(), pipeline.FILENAME)
    with monkeypatch.context() as patch:
        patch.setattr(client_state, "ask", lambda *_args: 1 / 0)
        sab.scan()
        assert (sab.status(), _stage()) == ("Downloaded", journal.SNATCHED)
    sab.scan(12)
    assert _stage() == journal.POST_PROCESSED


def test_a_grab_that_was_sent_again_while_the_client_answered_stays_open(sab, monkeypatch):
    sab.lands(sab.grab(), pipeline.FILENAME)
    ask = client_state.ask

    def sent_again(*args):
        states = ask(*args)
        if sab.status() == "Downloaded":
            with db.get_engine().begin() as conn:
                conn.execute(
                    update(pipeline_journal)
                    .where(pipeline_journal.c.release_key == pipeline.release_key())
                    .values(payload_json='{"route": "sabnzbd", "nzo_id": "SABnzbd_nzo_2"}')
                )
        return states

    monkeypatch.setattr(client_state, "ask", sent_again)
    sab.scan()
    assert (sab.status(), _stage()) == ("Downloaded", journal.SNATCHED)


def test_nothing_is_closed_while_completed_download_handling_or_maintenance_has_the_grab(sab, monkeypatch):
    sab.lands(sab.grab(), pipeline.FILENAME)
    with monkeypatch.context() as patch:
        patch.setattr(runtime.current(), "nzb_pool", threading.current_thread())
        sab.scan(2)
        assert (sab.status(), _stage()) == ("Downloaded", journal.SNATCHED)
    with monkeypatch.context() as patch:
        patch.setattr(runtime.current(), "acquisition_workers_blocked", True)
        sab.scan()
        assert _stage() == journal.SNATCHED
    sab.scan()
    assert _stage() == journal.POST_PROCESSED
