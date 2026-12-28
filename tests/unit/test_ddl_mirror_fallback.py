#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A GetComics release is one download, however many of its mirrors fail.

The database, journal, handoff, worker and page parser are real. Only the page
request and the mirror downloads are faked.
"""

import json
import queue
import zipfile
from types import SimpleNamespace

import pytest
import requests
from sqlalchemy import insert, select, update
from urllib3.exceptions import ReadTimeoutError

from comicarr.app.acquisition.maintenance import MaintenanceController, ensure_acquisition_schema
from comicarr.app.core import runtime
from comicarr.app.core.db import get_engine, shutdown_engine
from comicarr.app.core.tables import activity_events, comics, ddl_info, failed, issues, metadata, pipeline_journal
from comicarr.app.downloads import getcomics, handoff, journal, service, silent_hosts
from comicarr.app.downloads.ddl import mediafire, mega, mega_public, pixeldrain
from comicarr.app.search import _pack_membership

SECRET = "s3cr3tkey"
INFO = (
    '<p style="text-align: center;">Example Series #1<br/>'
    "<strong>Language :</strong> English | <strong>Year :</strong> 2025 | "
    "<strong>Size :</strong> 50 MB</p>"
)
LINKS = {
    "GC-Mega": ("Mega Link", "https://mega.example/file/one#" + SECRET),
    "GC-Media": ("Mediafire Link", "https://mediafire.example/file/" + SECRET),
    "GC-Pixel": ("PixelDrain Link", "https://pixeldrain.example/u/" + SECRET),
    "GC-Main": ("Download Now", "https://getcomics.example/dls/" + SECRET),
    "GC-Mirror": ("Mirror Download", "https://getcomics.example/mirror/" + SECRET),
}
KEY = "issue-1|ddl|ddl:post"
FAILS = {"success": False, "filename": None, "path": None}
LOADSITE = getcomics.GC.loadsite


def _page(*link_types):
    button = '<p style="text-align: center;"><div class="aio-pulse"><a title="%s" href="%s">x</a></div></p>'
    return INFO + "".join(button % LINKS[link_type] for link_type in link_types)


def _command(link_type="GC-Mega", **overrides):
    command = {
        "id": "post",
        "link": LINKS[link_type][1],
        "site": "DDL(GetComics)",
        "series": "Example Series #1",
        "year": "2025",
        "size": "50 MB",
        "comicid": "comic-1",
        "issueid": "issue-1",
        "oneoff": False,
        "link_type": link_type,
        "filename": "Example Series #1 (2025)",
        "mainlink": "https://getcomics.example/post",
        "comicinfo": [{"pack": False, "booktype": None}],
        "packinfo": None,
        "remote_filesize": 0,
        "resume": None,
        "issues": "1",
        "pack": False,
    }
    return {**command, **overrides}


def _rows(table):
    with get_engine().connect() as conn:
        return [dict(row._mapping) for row in conn.execute(select(table))]


def _statuses():
    return {row["IssueID"]: row["Status"] for row in _rows(issues)}


class _Worker:
    """The real DDL worker with a scripted answer per mirror."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.page = _page("GC-Mega", "GC-Pixel")
        self.answers = {}
        self.tried = []
        self.page_loads = 0
        self.queue = runtime.current().ddl_queue
        self.link_type_failure = {}

        def load_page(_gc, item_id, _link):
            self.page_loads += 1
            if isinstance(self.page, Exception):
                raise self.page
            self.save_page(item_id)

        def mirror(link_type):
            return SimpleNamespace(ddl_download=lambda link, *args: self._answer(link_type, link))

        monkeypatch.setattr(getcomics.GC, "loadsite", load_page)
        monkeypatch.setattr(getcomics.GC, "downloadit", lambda gc, **kw: self._answer(kw["link_type"], kw["link"]))
        monkeypatch.setattr(service.mega, "MegaNZ", lambda: mirror("GC-Mega"))
        monkeypatch.setattr(service.mediafire, "MediaFire", lambda: mirror("GC-Media"))
        monkeypatch.setattr(service.pixeldrain, "PixelDrain", lambda: mirror("GC-Pixel"))
        # An idle worker sleeps; that is when the test ends.
        monkeypatch.setattr(service, "time", SimpleNamespace(sleep=lambda _seconds: self.queue.put("exit")))

    def save_page(self, item_id="post"):
        path = self.tmp_path / "html_cache" / ("getcomics-%s.html" % item_id)
        path.write_text(self.page, encoding="utf-8")

    def _answer(self, link_type, link):
        assert link == LINKS[link_type][1]
        self.tried.append(link_type)
        answer = self.answers[link_type]
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    def file(self, name, good=True):
        path = self.tmp_path / name
        if good:
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("page.jpg", b"page")
        else:
            path.write_bytes(b"<html>not a comic</html>")
        return {"success": True, "filename": name, "path": str(path)}

    def run(self, **overrides):
        command = _command(**overrides)
        internal = {key: command.pop(key) for key in ("journal_release_key",) if key in command}
        assert service.queue_ddl_download(command)["success"]
        for item in self.queue.queue:
            item.update(internal)
        service._ddl_downloader_loop(self.queue, self.link_type_failure, {"value": None})


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    shutdown_engine()
    (tmp_path / "html_cache").mkdir()
    config = SimpleNamespace(
        CACHE_DIR=str(tmp_path),
        SECURE_DIR=str(tmp_path),
        DDL_LOCATION=str(tmp_path),
        DDL_PRIORITY_ORDER=["mega", "mediafire", "pixeldrain", "main"],
        DDL_PREFER_UPSCALED=False,
        ENABLE_PROXY=False,
        ENABLE_DDL=True,
        HIGHCOUNT=0,
        POST_PROCESSING=True,
    )
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(runtime.current(), "ddl_queue", queue.Queue())
    monkeypatch.setattr(runtime.current(), "pp_queue", queue.Queue())
    monkeypatch.setattr(runtime.current(), "ddl_queued", set())
    monkeypatch.setattr(runtime.current(), "ddl_stuck_notified", set())
    monkeypatch.setattr(runtime.current(), "pack_issueids_dont_queue", {})
    monkeypatch.setattr(silent_hosts, "_silent_until", {})
    engine = get_engine()
    metadata.create_all(engine)
    assert ensure_acquisition_schema(engine).ready
    with engine.begin() as conn:
        conn.execute(insert(comics).values(ComicID="comic-1", ComicName="Example Series", ComicYear="2025"))
        for number in ("1", "2", "3"):
            conn.execute(
                insert(issues).values(
                    IssueID="issue-" + number,
                    ComicID="comic-1",
                    ComicName="Example Series",
                    Issue_Number=number,
                    Status="Snatched",
                )
            )
    yield _Worker(tmp_path, monkeypatch)
    shutdown_engine()


def _events():
    return [
        (row["activity"], row["status"], row["reason_code"], row["reason_detail"]) for row in _rows(activity_events)
    ]


def test_a_failed_mirror_followed_by_a_working_one_is_a_success(worker):
    worker.answers = {"GC-Mega": FAILS, "GC-Pixel": lambda: worker.file("Example.cbz")}

    worker.run()

    assert worker.tried == ["GC-Mega", "GC-Pixel"]
    assert _events() == [
        ("grab", "succeeded", None, "Mega failed, used Pixeldrain"),
        ("download", "succeeded", None, None),
    ]
    assert _rows(failed) == []
    assert _statuses()["issue-1"] == "Snatched"
    [row] = _rows(pipeline_journal)
    assert (row["release_key"], row["stage"], row["nzbname"]) == (KEY, "downloaded", "Example Series #1 (2025)")
    [download] = _rows(ddl_info)
    assert (download["status"], download["link_type"]) == ("Completed", "GC-Pixel")
    assert runtime.current().pp_queue.get_nowait()["nzb_name"] == "Example.cbz"
    assert runtime.current().ddl_queued == set()
    assert worker.link_type_failure == {}
    assert list((worker.tmp_path / "html_cache").iterdir()) == []


def test_a_first_mirror_that_works_adds_no_detail(worker):
    worker.answers = {"GC-Mega": lambda: worker.file("Example.cbz")}

    worker.run()

    assert _events() == [("grab", "succeeded", None, None), ("download", "succeeded", None, None)]
    assert "handoff_detail" not in _rows(pipeline_journal)[0]["payload_json"]


def test_every_mirror_failing_is_one_failure_that_names_them_all(worker):
    worker.page = _page("GC-Main", "GC-Mirror", "GC-Mega", "GC-Media", "GC-Pixel")
    worker.answers = dict.fromkeys(LINKS, FAILS)
    runtime.current().ddl_stuck_notified.add("post")

    worker.run()

    detail = "tried Mega, MediaFire, Pixeldrain, GetComics server, GetComics mirror"
    assert _events() == [("download", "failed", "submission_rejected", detail)]
    [row] = _rows(pipeline_journal)
    assert (row["stage"], row["fail_reason"]) == ("failed", "submission_rejected")
    [download] = _rows(ddl_info)
    assert download["status"] == "Failed"
    [blocked] = _rows(failed)
    assert (blocked["ID"], blocked["Provider"], blocked["NZBName"], blocked["Status"]) == (
        "post",
        "DDL",
        "Example Series #1 (2025)",
        "Failed",
    )
    assert _statuses() == {"issue-1": "Wanted", "issue-2": "Snatched", "issue-3": "Snatched"}
    assert list((worker.tmp_path / "html_cache").iterdir()) == []
    assert runtime.current().ddl_queued == set()
    assert runtime.current().ddl_stuck_notified == set()
    assert worker.link_type_failure == {}


def test_a_damaged_file_moves_on_to_the_next_mirror(worker):
    worker.answers = {
        "GC-Mega": lambda: worker.file("Broken.cbz", good=False),
        "GC-Pixel": lambda: worker.file("Example.cbz"),
    }

    worker.run()

    assert _events()[0] == ("grab", "succeeded", None, "Mega failed, used Pixeldrain")
    assert _rows(failed) == []
    assert _rows(ddl_info)[0]["status"] == "Completed"


def test_a_damaged_file_from_the_last_mirror_is_a_failure(worker):
    worker.page = _page("GC-Mega")
    worker.answers = {"GC-Mega": lambda: worker.file("Broken.cbz", good=False)}

    worker.run()

    assert _events() == [("download", "failed", "submission_rejected", "tried Mega")]
    assert len(_rows(failed)) == 1
    assert _statuses()["issue-1"] == "Wanted"
    assert runtime.current().pp_queue.empty()


def test_the_finalizer_still_checks_the_file(worker, monkeypatch):
    """A file that goes bad after the mirror loop accepted it never reaches post-processing."""
    worker.answers = {"GC-Mega": lambda: worker.file("Example.cbz")}
    verdicts = iter([{"status": True}, {"status": False}])
    monkeypatch.setattr(service, "check_file_condition", lambda _path: next(verdicts))

    worker.run()

    assert _rows(pipeline_journal)[0]["fail_reason"] == "ddl_download_or_artifact_validation_failed"
    assert _rows(ddl_info)[0]["status"] == "Failed"
    assert worker.tried == ["GC-Mega"]
    assert runtime.current().pp_queue.empty()


def test_an_external_link_has_no_other_mirrors(worker, monkeypatch):
    marked = []
    monkeypatch.setattr("comicarr.app.search.engine.FailedMark", lambda *args, **kwargs: marked.append(args))
    worker.answers = {"GC-Mega": FAILS}

    worker.run(site="DDL(External)")

    assert worker.tried == ["GC-Mega"]
    assert _events() == [("download", "failed", "submission_rejected", "tried Mega")]
    assert _rows(ddl_info) == []
    assert marked == [("issue-1", "comic-1", "post", None, "DDL(External)")]


def test_an_unreadable_page_ends_the_download_as_failed(worker, caplog):
    caplog.set_level("DEBUG", logger="comicarr")
    worker.page = requests.ConnectionError("no route to %s" % LINKS["GC-Mega"][1])
    worker.answers = {"GC-Mega": FAILS}

    worker.run()

    assert _events() == [("download", "failed", "submission_rejected", "tried Mega")]
    assert _rows(ddl_info)[0]["status"] == "Failed"
    assert runtime.current().ddl_queued == set()
    assert "ConnectionError" in caplog.text
    assert SECRET not in caplog.text


def test_a_failed_part_of_a_split_post_does_not_queue_the_post_again(worker):
    part = (
        '<li>Example Series Vol. %d #1-5 (2025) (50 MB) <a href="https://getcomics.example/dls/%d">Main Server</a></li>'
    )
    worker.page = _page("GC-Mega", "GC-Pixel") + "<h3>TPBs</h3><ul>" + part % (1, 1) + part % (2, 2) + "</ul>"
    worker.answers = {"GC-Mega": FAILS}

    worker.run(id="post-3", comicinfo=[{"pack": True, "booktype": "TPB"}], pack=True)

    assert worker.tried == ["GC-Mega"]
    assert {row["ID"]: row["status"] for row in _rows(ddl_info)} == {"post-3": "Failed"}


@pytest.mark.parametrize(
    "parts, grabbed", [(FAILS, "Wanted"), (None, "Snatched")], ids=["every-download-fails", "only-the-last-fails"]
)
def test_a_split_pack_keeps_its_issues_snatched_when_a_download_fails(worker, parts, grabbed):
    """One download cannot tell which issues the others brought, so nothing is released.

    The grabbed issue is wanted again only when no other part can still bring it (#1801).
    """
    part = '<li>Example Series Vol. %d #1-5 (2025) (50 MB) <a href="' + LINKS["GC-Main"][1] + '">Main Server</a></li>'
    worker.page = _page("GC-Mega") + "<h3>TPBs</h3><ul>" + part % 1 + part % 2 + "</ul>"
    worker.answers = {"GC-Main": parts or (lambda: worker.file("Part.cbz")), "GC-Mega": FAILS}
    with get_engine().begin() as conn:
        for number in (1, 2, 3):
            conn.execute(
                update(issues).where(issues.c.IssueID == "issue-%d" % number).values(Int_IssueNumber=number * 1000)
            )
    claimed = _pack_membership.issue_find_ids("Example Series", "comic-1", "1-3", "1", "post")
    assert set(runtime.current().pack_issueids_dont_queue.values()) == {"post"}
    pack = {"pack": True, "pack_numbers": "1-3", "pack_issuelist": claimed}
    gc = getcomics.GC(comicid="comic-1", issueid="issue-1")
    gc.loadsite("post", "https://getcomics.example/post")
    queued = gc.parse_downloadresults(
        "post", "https://getcomics.example/post", [{"pack": True, "booktype": "TPB"}], pack
    )
    assert queued["queued_ids"] == ["post-1", "post-2", "post-3"]

    service._ddl_downloader_loop(worker.queue, worker.link_type_failure, {"value": None})

    assert worker.tried == ["GC-Main", "GC-Main", "GC-Mega"]
    assert _statuses() == {"issue-1": grabbed, "issue-2": "Snatched", "issue-3": "Snatched"}


def test_a_mirror_whose_request_fails_counts_as_a_failed_mirror(worker, caplog):
    caplog.set_level("DEBUG", logger="comicarr")
    worker.answers = {
        "GC-Mega": requests.ConnectionError(LINKS["GC-Mega"][1]),
        "GC-Pixel": lambda: worker.file("Example.cbz"),
    }

    worker.run()

    assert _events()[0] == ("grab", "succeeded", None, "Mega failed, used Pixeldrain")
    assert _rows(failed) == []
    assert "Mega: ConnectionError for id=post" in caplog.text
    assert SECRET not in caplog.text


class _BrokenPage:
    status_code = 200

    @property
    def content(self):
        raise requests.exceptions.ChunkedEncodingError("broke off")


@pytest.mark.parametrize(
    "answer",
    [
        requests.ConnectionError("offline"),
        _BrokenPage(),
        SimpleNamespace(status_code=503, close=lambda: None),
    ],
    ids=["offline", "breaks-off", "error-page"],
)
def test_the_saved_page_is_used_when_getcomics_does_not_deliver(worker, monkeypatch, answer):
    def get(_session, _link, **_kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(getcomics.GC, "loadsite", LOADSITE)
    monkeypatch.setattr(getcomics.GC, "cookie_receipt", lambda _gc: None)
    monkeypatch.setattr(requests.Session, "get", get)
    page = worker.tmp_path / "html_cache" / "getcomics-post.html"
    page.write_text(_page("GC-Mega", "GC-Pixel"), encoding="utf-8")
    worker.answers = {"GC-Mega": FAILS, "GC-Pixel": lambda: worker.file("Example.cbz")}

    worker.run()

    assert worker.tried == ["GC-Mega", "GC-Pixel"]
    assert _rows(ddl_info)[0]["status"] == "Completed"


def test_an_unreachable_page_that_was_never_saved_is_an_error(worker):
    worker.page = requests.ConnectionError("offline")

    with pytest.raises(requests.ConnectionError):
        getcomics.GC(comicid="comic-1", issueid="issue-1").parse_downloadresults(
            "post", "https://getcomics.example/post", [{"pack": False}]
        )


def test_a_release_is_not_blamed_when_every_request_fails(worker):
    offline = requests.ConnectionError(LINKS["GC-Mega"][1])
    worker.answers = {"GC-Mega": offline, "GC-Pixel": offline}

    worker.run()

    assert worker.tried == ["GC-Mega", "GC-Pixel"]
    [row] = _rows(pipeline_journal)
    assert (row["stage"], row["fail_reason"]) == ("manual_review", "submission_outcome_unknown:ConnectionError")
    assert _rows(failed) == []
    assert _statuses()["issue-1"] == "Snatched"


@pytest.mark.parametrize("answers", ["first", "last"])
def test_one_mirror_that_answers_is_enough_to_call_the_release_failed(worker, answers):
    offline = requests.ConnectionError("offline")
    worker.answers = {
        "GC-Mega": FAILS if answers == "first" else offline,
        "GC-Pixel": offline if answers == "first" else FAILS,
    }

    worker.run()

    assert _rows(ddl_info)[0]["status"] == "Failed"
    assert len(_rows(failed)) == 1


@pytest.mark.parametrize(
    "site, error",
    [("DDL(GetComics)", PermissionError("disk")), ("DDL(External)", requests.ConnectionError("offline"))],
    ids=["other-error", "external"],
)
def test_other_errors_are_still_an_unknown_outcome(worker, caplog, site, error):
    if site == "DDL(GetComics)":
        worker.answers = {"GC-Mega": FAILS, "GC-Pixel": error}
    else:
        worker.answers = {"GC-Mega": error}

    worker.run(site=site)

    [row] = _rows(pipeline_journal)
    reason = "submission_outcome_unknown:" + type(error).__name__
    assert (row["stage"], row["fail_reason"]) == ("manual_review", reason)
    assert _rows(ddl_info)[0]["status"] == "Manual Review"
    assert "link_type=%s" % ("GC-Pixel" if site == "DDL(GetComics)" else "GC-Mega") in caplog.text
    assert _rows(failed) == []
    assert worker.link_type_failure == {}


def test_an_unpacked_release_is_not_checked_as_a_file(worker):
    folder = worker.tmp_path / "Example"
    folder.mkdir()
    worker.answers = {"GC-Mega": {"success": True, "filename": None, "path": str(folder)}}

    worker.run()

    assert worker.tried == ["GC-Mega"]
    assert _rows(ddl_info)[0]["status"] == "Completed"


def test_a_damaged_external_file_is_left_to_the_finalizer(worker, monkeypatch):
    monkeypatch.setattr("comicarr.app.search.engine.FailedMark", lambda *args, **kwargs: None)
    worker.answers = {"GC-Mega": lambda: worker.file("Broken.cbz", good=False)}

    worker.run(site="DDL(External)")

    assert _rows(pipeline_journal)[0]["fail_reason"] == "ddl_download_or_artifact_validation_failed"


def test_the_grabbed_name_is_kept_for_the_blocklist(worker):
    """Another mirror can be titled differently; the blocklist still gets the name that was grabbed."""
    worker.answers = {"GC-Mega": FAILS, "GC-Pixel": FAILS}

    worker.run(filename="Name It Was Grabbed Under")

    assert [row["NZBName"] for row in _rows(failed)] == ["Name It Was Grabbed Under"]


def test_an_unknown_link_type_is_named_after_the_mirror_that_downloads_it():
    assert service._ddl_mirror_name({"site": "DDL(GetComics)", "link_type": "Unknown"}) == "Pixeldrain"
    assert service._ddl_mirror_name({"site": "DDL(External)", "link_type": "Mega Link"}) == "Mega"


@pytest.mark.parametrize("accepted", [True, False])
def test_a_handoff_detail_is_redacted_and_bounded(worker, accepted):
    detail = "https://x.example/?token=%s %s" % (SECRET, "x" * 2000)

    handoff.record_acceptance(
        KEY, "ddl", {"status": accepted, "ddl_id": "post", "handoff_detail": detail}, issueid="issue-1", provider="DDL"
    )

    [event] = _rows(activity_events)
    assert SECRET not in event["reason_detail"] + _rows(pipeline_journal)[0]["payload_json"]
    payload = json.loads(_rows(pipeline_journal)[0]["payload_json"])
    assert len(payload["handoff_detail" if accepted else "fail_detail"]) == 1000


def test_a_page_that_offers_a_failed_mirror_again_does_not_loop(worker, monkeypatch):
    offers = iter([_command("GC-Mega")])

    def parse(*_args):
        return {"success": True, "commands": [next(offers)]}

    monkeypatch.setattr(getcomics.GC, "parse_downloadresults", parse)
    worker.answers = {"GC-Mega": FAILS}

    worker.run()

    assert worker.tried == ["GC-Mega"]
    assert _rows(ddl_info)[0]["status"] == "Failed"


def test_the_next_mirror_is_tried_when_its_row_cannot_be_saved(worker, monkeypatch):
    upsert = service.db.upsert

    def fail_for_the_next_mirror(table, values, keys):
        if table == "ddl_info" and values.get("link_type") == "GC-Pixel":
            raise OSError("database is locked")
        return upsert(table, values, keys)

    monkeypatch.setattr(service.db, "upsert", fail_for_the_next_mirror)
    worker.answers = {"GC-Mega": FAILS, "GC-Pixel": lambda: worker.file("Example.cbz")}

    worker.run()

    assert worker.tried == ["GC-Mega", "GC-Pixel"]
    assert _rows(ddl_info)[0]["status"] == "Completed"
    assert _rows(failed) == []


@pytest.mark.parametrize("reason", ["shutdown", "maintenance"])
def test_a_download_tries_its_mirrors_through_shutdown_and_maintenance(worker, reason):
    """Like any running download it finishes first; its one journal row never says failed."""

    def pause():
        if reason == "shutdown":
            worker.queue.put("exit")
        else:
            MaintenanceController().acquire_fence("test", "run-1", "test")
        return FAILS

    worker.answers = {"GC-Mega": pause, "GC-Pixel": lambda: worker.file("Example.cbz")}

    worker.run()

    assert worker.tried == ["GC-Mega", "GC-Pixel"]
    assert _events() == [
        ("grab", "succeeded", None, "Mega failed, used Pixeldrain"),
        ("download", "succeeded", None, None),
    ]
    assert _rows(ddl_info)[0]["status"] == "Completed"
    assert MaintenanceController().status().drained


def test_an_accepted_download_resumes_and_keeps_its_journal_row(worker):
    journal.record_transition(KEY, journal.RESERVED, payload={"issueid": "issue-1"}, issueid="issue-1", provider="DDL")
    journal.record_transition(KEY, journal.SNATCHED, payload={"issueid": "issue-1"}, issueid="issue-1", provider="DDL")
    worker.answers = {"GC-Mega": FAILS, "GC-Pixel": lambda: worker.file("Example.cbz")}

    worker.run(journal_release_key=KEY)

    [row] = _rows(pipeline_journal)
    assert row["stage"] == "downloaded"
    assert [event[:2] for event in _events()] == [("grab", "succeeded"), ("download", "succeeded")]


def test_the_row_follows_the_mirror_being_tried(worker):
    seen = {}

    def first():
        with get_engine().begin() as conn:
            conn.execute(update(ddl_info).values(updated_date="2020-01-01 00:00"))
        return FAILS

    def second():
        seen.update(_rows(ddl_info)[0])
        seen["owned"] = "post" in runtime.current().ddl_queued and service.active_ddl_item_id() == "post"
        return worker.file("Example.cbz")

    worker.answers = {"GC-Mega": first, "GC-Pixel": second}

    worker.run()

    assert seen["updated_date"] > "2020-01-01 00:00"
    assert (seen["status"], seen["link"], seen["link_type"]) == ("Downloading", LINKS["GC-Pixel"][1], "GC-Pixel")
    assert seen["owned"]


def test_a_failed_pack_releases_only_the_issues_it_still_holds(worker):
    with get_engine().begin() as conn:
        conn.execute(update(issues).where(issues.c.IssueID == "issue-3").values(Status="Downloaded"))
    runtime.current().pack_issueids_dont_queue.update({"issue-1": "post", "issue-2": "post", "issue-3": "post"})
    worker.page = _page("GC-Mega")
    worker.answers = {"GC-Mega": FAILS}

    worker.run(comicinfo=[{"pack": True, "booktype": None}], pack=True)

    assert _statuses() == {"issue-1": "Wanted", "issue-2": "Skipped", "issue-3": "Downloaded"}


def test_a_pack_releases_its_issues_before_it_is_marked_failed(worker, monkeypatch):
    upsert = service.db.upsert

    def stop_at_failed(table, values, keys):
        if table == "ddl_info" and values.get("status") == "Failed":
            raise SystemExit
        return upsert(table, values, keys)

    monkeypatch.setattr(service.db, "upsert", stop_at_failed)
    runtime.current().pack_issueids_dont_queue.update({"issue-1": "post", "issue-2": "post"})
    worker.page = _page("GC-Mega")
    worker.answers = {"GC-Mega": FAILS}

    with pytest.raises(SystemExit):
        worker.run(comicinfo=[{"pack": True, "booktype": None}], pack=True)

    assert _statuses()["issue-2"] == "Skipped"


@pytest.mark.parametrize(
    "pixel", [lambda worker: worker.file("Example.cbz"), lambda worker: FAILS], ids=["success", "failure"]
)
def test_no_link_or_key_is_stored_or_logged(worker, caplog, pixel):
    caplog.set_level("DEBUG", logger="comicarr")
    worker.answers = {"GC-Mega": FAILS, "GC-Pixel": lambda: pixel(worker)}

    worker.run()

    assert "Mega failed; trying Pixeldrain for id=post" in caplog.text
    assert SECRET not in caplog.text
    stored = json.dumps([_rows(activity_events), _rows(pipeline_journal)], default=str)
    assert SECRET not in stored
    assert "://" not in stored


SILENT = requests.ReadTimeout("Read timed out.")


def test_a_host_that_did_not_answer_is_tried_last_for_the_next_release(worker):
    worker.page = _page("GC-Mega", "GC-Media", "GC-Pixel")
    worker.answers = {"GC-Mega": SILENT, "GC-Media": FAILS, "GC-Pixel": lambda: worker.file("Example.cbz")}
    worker.run()
    assert worker.tried == ["GC-Mega", "GC-Media", "GC-Pixel"]
    worker.tried.clear()
    worker.page_loads = 0
    worker.save_page("second")

    worker.run(id="second", issueid="issue-2")

    assert worker.tried == ["GC-Media", "GC-Pixel"]
    # One page for the mirror that failed, as always; passing over the silent host asks nobody.
    assert worker.page_loads == 1
    assert {row["ID"]: (row["status"], row["link_type"]) for row in _rows(ddl_info)} == {
        "post": ("Completed", "GC-Pixel"),
        "second": ("Completed", "GC-Pixel"),
    }


def test_a_silent_host_is_still_asked_once_the_others_have_failed(worker):
    worker.page = _page("GC-Mega", "GC-Media", "GC-Pixel")
    worker.save_page()
    silent_hosts.note_failure("GC-Mega", SILENT)
    silent_hosts.note_failure("GC-Media", SILENT)
    worker.answers = {"GC-Mega": lambda: worker.file("Example.cbz"), "GC-Pixel": FAILS}

    worker.run()

    assert worker.tried == ["GC-Pixel", "GC-Mega"]
    assert _rows(ddl_info)[0]["status"] == "Completed"
    # It answered, so it is in its usual place again.
    assert silent_hosts.silent() == ["GC-Media"]


def test_a_silent_host_with_the_only_link_is_asked(worker):
    worker.page = _page("GC-Mega")
    worker.save_page()
    silent_hosts.note_failure("GC-Mega", SILENT)
    worker.answers = {"GC-Mega": lambda: worker.file("Example.cbz")}

    worker.run()

    assert worker.tried == ["GC-Mega"]
    assert _events()[0] == ("grab", "succeeded", None, None)


def test_a_silent_host_is_asked_when_the_page_was_not_saved(worker):
    silent_hosts.note_failure("GC-Mega", SILENT)
    worker.answers = {"GC-Mega": lambda: worker.file("Example.cbz")}

    worker.run()

    assert (worker.tried, worker.page_loads) == (["GC-Mega"], 0)


def test_every_host_silent_asks_each_once_and_blames_no_release(worker):
    worker.save_page()
    silent_hosts.note_failure("GC-Mega", SILENT)
    silent_hosts.note_failure("GC-Pixel", SILENT)
    worker.answers = {"GC-Mega": SILENT, "GC-Pixel": SILENT}

    worker.run()

    assert worker.tried == ["GC-Mega", "GC-Pixel"]
    assert _rows(pipeline_journal)[0]["stage"] == "manual_review"
    assert _rows(failed) == []


def test_a_silent_host_returns_to_its_place_after_a_while(worker, monkeypatch):
    worker.save_page()
    silent_hosts.note_failure("GC-Mega", SILENT)
    later = silent_hosts.monotonic() + silent_hosts.SILENT_FOR_SECONDS + 1
    monkeypatch.setattr(silent_hosts, "monotonic", lambda: later)
    worker.answers = {"GC-Mega": lambda: worker.file("Example.cbz")}

    worker.run()

    assert worker.tried == ["GC-Mega"]


def test_a_host_that_refuses_or_answers_keeps_its_place(worker):
    worker.answers = {"GC-Mega": requests.ConnectionError("refused"), "GC-Pixel": FAILS}

    worker.run()

    assert silent_hosts.silent() == []


def _download(link_type):
    link = LINKS[link_type][1]
    if link_type == "GC-Mega":
        link = "https://mega.nz/file/handle#" + "A" * 43
        return mega.MegaNZ().ddl_download(link, None, "post", "issue-1", link_type)
    if link_type == "GC-Media":
        return mediafire.MediaFire().ddl_download(link, "post", "issue-1")
    if link_type == "GC-Pixel":
        return pixeldrain.PixelDrain().ddl_download(link, "post", "issue-1")
    return getcomics.GC().downloadit(id="post", link=link, mainlink=None, issueid="issue-1", link_type=link_type)


@pytest.mark.parametrize("stalls", ["at once", "in the file"])
@pytest.mark.parametrize("link_type", LINKS)
def test_every_request_of_a_download_has_a_timeout_and_reports_it(tmp_path, monkeypatch, link_type, stalls):
    config = SimpleNamespace(DDL_LOCATION=str(tmp_path), SECURE_DIR=str(tmp_path), CACHE_DIR=str(tmp_path))
    config.ENABLE_PROXY = config.ENABLE_FLARESOLVERR = False
    (tmp_path / "mega").mkdir()
    monkeypatch.setattr(runtime.current(), "config", config, raising=False)
    monkeypatch.setattr(silent_hosts, "_silent_until", {})
    monkeypatch.setattr("comicarr.app.core.db.upsert", lambda *args, **kwargs: None)
    timeouts = []

    class Stalled:
        status_code = 200
        url = "https://host.example/Example.cbz"
        headers = requests.structures.CaseInsensitiveDict(
            {"Content-Disposition": "attachment; filename=Example.cbz", "Content-Length": "100"}
        )

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def raise_for_status(self):
            pass

        def close(self):
            pass

        def json(self):
            return {"availability": "", "name": "Example.cbz", "size": 100, "can_download": True}

        def iter_content(self, *_args, **_kwargs):
            yield b"page"
            # What requests raises for a read timeout in the middle of a body.
            raise requests.ConnectionError(ReadTimeoutError(None, None, "Read timed out."))

    def request(_session, _method, _url, timeout=None, **_kwargs):
        timeouts.append(timeout)
        if stalls == "at once":
            raise SILENT
        return Stalled()

    monkeypatch.setattr(requests.Session, "request", request)
    if stalls == "in the file":
        remote = mega_public.MegaFile("Example.cbz", 100, "https://host.example/x", b"k" * 16, b"n" * 8, b"m" * 8)
        monkeypatch.setattr(mega_public, "resolve", lambda _link: remote)

    try:
        assert _download(link_type)["success"] is False
    except requests.RequestException as e:
        silent_hosts.note_failure(link_type, e)

    assert timeouts and all(timeouts)
    assert silent_hosts.silent() == [link_type]
    assert not runtime.current().ddl_lock.locked()
