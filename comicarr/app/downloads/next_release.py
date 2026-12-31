#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Fetch another release when a Usenet download fails, and ask a person after three (ADR-0001).

Every route that closes a failed download with failed-download handling off
comes through ``close_failed_download``: the folder watch, the completed
download monitors, the SABnzbd sweep and startup recovery.

A release that the client gave up on is put aside for its issue, as a row in
``failed`` with the Status ``DEAD``. Automatic searches pass over it, at every
indexer. Those rows are also the count, so it survives a restart and needs no
storage of its own. It starts again when a person starts a search for the
issue, and after ``COUNTED_FOR``.

An issue whose only release is dead stays Wanted. ``follow_up`` tells a person
once, after ``TOLD_AFTER``, and takes it back when a release turns up. After
``SEARCHED_DAILY_FOR`` Auto-Search gives it turns with the older issues.

When five downloads in a row fail, the provider or the disk is the likely
cause. The releases are then ``SUSPECT``, and ``follow_up`` gives each of them
one more chance (``FORGIVEN``) once a Usenet download arrives again.
"""

from __future__ import annotations

import datetime

from sqlalchemy import func, select, update

from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import (
    acquisition_run_items,
    acquisition_runs,
    annuals,
    failed,
    issues,
    pipeline_journal,
    snatched,
)
from comicarr.app.downloads import failed as failed_mod
from comicarr.app.downloads import grabs, journal

DEAD = "Dead"
SUSPECT = "Dead in an outage"
FORGIVEN = "Forgiven"
# It failed again after it was forgiven, so it is never forgiven a second time.
DEAD_TWICE = "Dead twice"
_PUT_ASIDE = (DEAD, SUSPECT, DEAD_TWICE)
MOST_RELEASES = 3
COUNTED_FOR = datetime.timedelta(days=30)
TOLD_AFTER = datetime.timedelta(days=1)
SEARCHED_DAILY_FOR = datetime.timedelta(days=3)
# This many failures within ``_OUTAGE_WINDOW``, and nothing arrived in between: the releases are not to blame.
_OUTAGE_FAILURES = 5
_OUTAGE_WINDOW = datetime.timedelta(hours=24)
_USENET = ("sabnzbd", "nzbget")
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def is_on():
    """Whoever turned failed-download handling on keeps what that does."""
    config = runtime.current().config
    return bool(getattr(config, "RETRY_FAILED_DOWNLOADS", False)) and not config.FAILED_DOWNLOAD_HANDLING


def close_failed_download(release_key, *, client_gave_up=False, **fields):
    """Close a failed download, search again or leave it to a person. Returns the reason that was recorded.

    ``client_gave_up`` says that the download itself failed. Without it the
    fault may be a script, a path or a damaged file, and a person is told.
    None means that nothing was recorded, because the report is about an earlier
    download and the row has another one by now.
    """
    if is_about_an_earlier_download(release_key, fields.get("payload") or {}):
        return None
    reason, issue = failed_mod.FAIL_REASON_NO_AUTO_HANDLING, None
    try:
        grab = _given_up(release_key, client_gave_up)
    except Exception as e:
        logger.error("[NEXT-RELEASE] Could not read %s: %s" % (release_key, type(e).__name__))
        grab = None
    if is_on():
        try:
            reason, issue = _decide(release_key, client_gave_up)
        except Exception as e:
            logger.error("[NEXT-RELEASE] %s is left to a person: %s: %s" % (release_key, type(e).__name__, e))
    if issue:
        fields["issueid"] = issue["issueid"]
        # The issue page and Activity show which release it was.
        fields["payload"] = {**(fields.get("payload") or {}), "fail_detail": issue["release"]}
    won = failed_mod.terminalize_failed_download(
        release_key,
        reason,
        # Settled: the pass at startup must not make the issue Wanted again later on.
        status=failed_mod.STATUS_RETRIED if issue else None,
        **fields,
    )
    if won and issue:
        _search_again(issue)
    if won and grab:
        try:
            grabs.pack_failed(*grab)
        except Exception as e:
            logger.error("[NEXT-RELEASE] The pack of %s was not given back: %s" % (release_key, type(e).__name__))
    return reason


def _given_up(release_key, client_gave_up):
    """The issue and the indexer of a grab that the Usenet client itself gave up on, or None."""
    row = journal.read_one(release_key)
    if not row:
        return None
    payload = journal.load_payload(row["payload_json"]) or {}
    route = str(payload.get("route") or row["downloader_type"] or "").lower()
    # NZBGet names a cause only when it gave up itself. The journal keeps it for post-processing.
    if route not in _USENET or not (client_gave_up or payload.get("fail_cause")):
        return None
    return payload.get("issueid") or row["issueid"], payload.get("provider") or row["provider"]


def is_about_an_earlier_download(release_key, reported):
    """True when the row belongs to another job of the client by now than the one that is ``reported``.

    The next grab from the same indexer reuses the row, and a second route can
    still come with news of the first one.
    """
    try:
        row = journal.read_one(release_key)
    except Exception as e:
        logger.error("[NEXT-RELEASE] Could not read %s: %s" % (release_key, type(e).__name__))
        return False
    if not row or journal.is_terminal(row["stage"]):
        return False
    payload = journal.load_payload(row["payload_json"]) or {}
    now, then = (str(ids.get("nzo_id") or ids.get("NZBID") or "") for ids in (payload, reported))
    if not now or not then or now == then:
        return False
    logger.info("[NEXT-RELEASE] %s has another download by now, so late news of %s is ignored." % (release_key, then))
    return True


def _decide(release_key, client_gave_up):
    """``(fail reason, issue to search again or None)``."""
    ask = failed_mod.FAIL_REASON_NO_AUTO_HANDLING, None
    row = journal.read_one(release_key)
    if not row or journal.is_terminal(row["stage"]):
        return ask
    payload = journal.load_payload(row["payload_json"]) or {}
    issue_id, provider = _given_up(release_key, client_gave_up) or (None, None)
    if issue_id is None or journal.is_synthetic_oneoff(issue_id):
        return ask
    if nothing_arrives():
        logger.warn(
            "[NEXT-RELEASE] The last %s Usenet downloads all failed, so Comicarr does not search again for %s. "
            "Check the download client and its Usenet provider." % (_OUTAGE_FAILURES, release_key)
        )
        return ask
    issue_id = str(issue_id)
    logged = grabs.logged_grab(issue_id, provider) or {}
    name = row["nzbname"] or payload.get("nzbname") or logged.get("NZBName")
    if not name:
        return ask
    db.upsert(
        "failed",
        {
            "Status": DEAD_TWICE if _failed_before(issue_id, name, (FORGIVEN, DEAD_TWICE)) else DEAD,
            "ComicName": payload.get("comicname"),
            "Issue_Number": payload.get("issuenumber"),
            "IssueID": issue_id,
            "ComicID": payload.get("comicid"),
            "DateFailed": common_dates.now(),
        },
        {"ID": str(logged.get("ID") or ""), "Provider": str(provider or ""), "NZBName": str(name)},
    )
    _suspect_an_outage()
    if payload.get("picked"):
        # A person chose this release, so a person hears of it.
        return ask
    issue = _issue_to_search(issue_id)
    if issue is None or set(grabs.issues_of_release(logged.get("ID"), provider, issue["comicid"])) - {issue_id}:
        return ask
    if _releases_failed(issue_id) >= MOST_RELEASES:
        return failed_mod.FAIL_REASON_SEVERAL_RELEASES, None
    return failed_mod.FAIL_REASON_NEXT_RELEASE, {**issue, "release": str(name)}


def nothing_arrives():
    """True while a bad Usenet provider or a full disk fails every download: another release would fail too."""
    return _outage_began() is not None


def only_usenet_failures():
    """``nothing_arrives``, also when failed downloads are not replaced: then only the journal has them.

    That is so with failed-download handling on, or with the search for another release off.
    """
    row = pipeline_journal.c
    dates = db.select_all(
        select(row.updated_date)
        .where(
            row.stage == journal.FAILED,
            row.downloader_type.in_(_USENET),
            row.updated_date.between(_ago(_OUTAGE_WINDOW), _ago()),
        )
        .order_by(row.updated_date.desc())
        .limit(_OUTAGE_FAILURES)
    )
    in_a_row = len(dates) == _OUTAGE_FAILURES and not _usenet_arrived_since(dates[-1]["updated_date"])
    return in_a_row or nothing_arrives()


def _outage_began():
    """When the first of the last five downloads failed, if nothing arrived since then, else None."""
    dates = db.select_all(
        select(failed.c.DateFailed)
        # A date in the future is from before the clock was set back.
        .where(failed.c.Status.in_(_PUT_ASIDE), failed.c.DateFailed.between(_ago(_OUTAGE_WINDOW), _ago()))
        .order_by(failed.c.DateFailed.desc())
        .limit(_OUTAGE_FAILURES)
    )
    if len(dates) < _OUTAGE_FAILURES or _usenet_arrived_since(dates[-1]["DateFailed"]):
        return None
    return dates[-1]["DateFailed"]


def _suspect_an_outage():
    # As long as there are suspects nothing has arrived, however long that takes.
    suspects = db.select_one(select(func.min(failed.c.DateFailed).label("first")).where(failed.c.Status == SUSPECT))
    began = (suspects or {}).get("first") or _outage_began()
    if began is not None:
        with db.get_engine().begin() as conn:
            conn.execute(
                update(failed).where(failed.c.Status == DEAD, failed.c.DateFailed >= began).values(Status=SUSPECT)
            )


def _usenet_arrived_since(date):
    # The history does not say how a file arrived, the journal does.
    row = pipeline_journal.c
    usenet = select(row.issueid).where(
        row.downloader_type.in_(_USENET),
        row.stage != journal.FAILED,
        row.updated_date > _ago(3 * _OUTAGE_WINDOW),
    )
    arrived = select(snatched.c.IssueID).where(
        snatched.c.Status.in_(("Downloaded", "Post-Processed")), snatched.c.DateAdded > date
    )
    return not {str(grab["issueid"]) for grab in db.select_all(usenet)}.isdisjoint(
        str(file["IssueID"]) for file in db.select_all(arrived)
    )


def _issue_to_search(issue_id):
    """The search command for an issue that Auto-Search would search for if it were Wanted, or None."""
    from comicarr.app.search.commands import evaluate_search_candidate
    from comicarr.app.search.new_wanted import _auto_search_is_on
    from comicarr.app.series import queries as series_queries

    issue, is_annual = failed_mod._library_row(issue_id)
    if issue is None or (is_annual and not runtime.current().config.ANNUALS_ON) or not _auto_search_is_on():
        return None
    entity_type = "annual" if is_annual else "issue"
    state = series_queries.get_search_candidate_state(issue_id, entity_type)
    if state is None or state["LegacyStatus"] not in ("Snatched", "Reserved"):
        return None
    allowed = evaluate_search_candidate(
        {**state, "LegacyStatus": "Wanted"},
        release_date=issue["ReleaseDate"],
        digital_date=issue["DigitalDate"],
        issue_date=issue["IssueDate"],
    )
    if not allowed["status"]:
        return None
    return {
        "issueid": issue_id,
        "comicid": issue["ComicID"],
        "comicname": issue["ComicName"],
        "seriesyear": issue["ComicYear"],
        "issuenumber": issue["Issue_Number"],
        "entity_type": entity_type,
    }


def _releases_failed(issue_id):
    """How many different releases of the issue failed since a person last started a search for it."""
    from comicarr.app.search.commands import _ONE_ISSUE_TRIGGERS

    since = _ago(COUNTED_FOR)
    item, run = acquisition_run_items.c, acquisition_runs.c
    asked = db.select_one(
        select(func.max(run.created_at).label("at"))
        .select_from(acquisition_run_items.join(acquisition_runs, run.run_id == item.run_id))
        .where(item.command_kind == "search", item.entity_id == issue_id, run.trigger.in_(_ONE_ISSUE_TRIGGERS))
    )
    if asked and asked["at"]:
        # The ledger is in UTC, ``failed`` in local time.
        asked_at = datetime.datetime.fromisoformat(asked["at"]).astimezone().strftime(_DATE_FORMAT)
        if asked_at <= _ago():
            since = max(since, asked_at)
    dead = select(failed.c.NZBName).where(
        failed.c.IssueID == issue_id, failed.c.Status.in_(_PUT_ASIDE), failed.c.DateFailed >= since
    )
    return len({failed_mod._release_name_key(row["NZBName"]) for row in db.select_all(dead)})


def _ago(time=datetime.timedelta()):
    return (datetime.datetime.now() - time).strftime(_DATE_FORMAT)


def _search_again(issue):
    """Queue an ordinary automatic search: behind a person's, and held back by a provider's rate limit."""
    from comicarr.app.search.commands import enqueue_search_command
    from comicarr.app.series import queries as series_queries

    try:
        state = series_queries.get_search_candidate_state(issue["issueid"], issue["entity_type"])
        if not state or state["LegacyStatus"] != "Wanted":
            # Another grab of it is on its way.
            return
        enqueue_search_command(issue, trigger="failed_next_release", scope_type=issue["entity_type"])
    except Exception as e:
        # It is Wanted, so the next Auto-Search looks for it.
        logger.error("[NEXT-RELEASE] No search was queued for %s: %s" % (issue["issueid"], type(e).__name__))


def is_put_aside(issue_id, provider, release_id, name):
    """True when a download client gave up on this release of the issue, whichever indexer it came from."""
    if issue_id in (None, "") or not is_on():
        return False
    return _failed_before(str(issue_id), name, _PUT_ASIDE, release_id, provider)


def _failed_before(issue_id, name, statuses, release_id=None, provider=None):
    """True when the issue has a row with one of ``statuses`` for this release, by its name or its id at the indexer."""
    found = select(failed).where(failed.c.IssueID == issue_id, failed.c.Status.in_(statuses))
    key = failed_mod._release_name_key(name)
    return any(
        (key and failed_mod._release_name_key(row["NZBName"]) == key)
        or (row["ID"] and row["ID"] == str(release_id) and grabs._same_source(row["Provider"], provider))
        for row in db.select_all(found)
    )


def follow_up():
    """Every few minutes: tell a person what stayed without a release, take back what was settled, end an outage."""
    for step in (_tell_or_take_back, _forgive_after_an_outage):
        try:
            step()
        except Exception as e:
            logger.error("[NEXT-RELEASE] %s failed: %s: %s" % (step.__name__, type(e).__name__, e))


def _tell_or_take_back():
    """Keep the entries for "no other release" true. The newest failure of an issue speaks for it."""
    row = pipeline_journal.c
    new, told = failed_mod.FAIL_REASON_NEXT_RELEASE, failed_mod.FAIL_REASON_NO_OTHER_RELEASE
    newest, due = {}, []
    for grab in db.select_all(
        select(row.release_key, row.issueid, row.fail_reason, row.status, row.updated_date)
        .where(row.stage == journal.FAILED, row.fail_reason.in_((new, told)))
        .order_by(row.updated_date.desc())
    ):
        is_newest = newest.setdefault(grab["issueid"], grab) is grab
        if grab["fail_reason"] == told:
            if grab["status"] not in journal.RESOLVED_STATUSES:
                due.append((grab, is_newest))
        elif is_newest and not _ago(TOLD_AFTER) < grab["updated_date"] <= _ago():
            due.append((grab, True))
    if not due:
        return
    ids = {grab["issueid"] for grab, _is_newest in due}
    wanted = {
        issue["IssueID"]
        for table in (issues, annuals)
        for issue in db.select_all(select(table.c.IssueID).where(table.c.IssueID.in_(ids), table.c.Status == "Wanted"))
    }
    for grab, is_newest in due:
        waits = is_newest and grab["issueid"] in wanted and not grabs.has_open_grab(grab["issueid"])
        if waits and grab["fail_reason"] == new:
            journal.reopen_failed(grab["release_key"], new, told)
        elif not waits and grab["fail_reason"] == told:
            journal.stamp_resolution(grab["release_key"], journal.STATUS_RETRIED)


def _forgive_after_an_outage():
    suspects = db.select_one(select(func.max(failed.c.DateFailed).label("last")).where(failed.c.Status == SUSPECT))
    if not suspects or not suspects["last"] or not _usenet_arrived_since(min(suspects["last"], _ago())):
        return
    with db.get_engine().begin() as conn:
        count = conn.execute(update(failed).where(failed.c.Status == SUSPECT).values(Status=FORGIVEN)).rowcount
    logger.info("[NEXT-RELEASE] Downloads arrive again, so %s failed releases get one more chance." % count)


def without_a_release_for_days():
    """Ids of issues whose last release failed so long ago that a daily search is not worth its requests."""
    if not is_on():
        return set()
    last = func.max(failed.c.DateFailed)
    rows = select(failed.c.IssueID).where(failed.c.Status.in_(_PUT_ASIDE)).group_by(failed.c.IssueID)
    return {row["IssueID"] for row in db.select_all(rows.having(last < _ago(SEARCHED_DAILY_FOR)))}
