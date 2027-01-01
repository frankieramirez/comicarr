#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Series refresh: re-read watched series from their source and keep statuses.

Moved from ``comicarr/updater.py`` (#1462). ``refresh_series_list`` is the
old ``dbUpdate``, ``run_refresh_queue`` the old ``addvialist`` worker, and
``run_scheduled_refresh`` the old ``watchlist_updater`` job. Other modules
call ``app/series/refresh.py``; the parts of the add this still needs go
through ``app/series/add.py``.
"""

import datetime
import operator
import queue as queue_module
import re
import sys
import time
import traceback
from collections.abc import Mapping
from contextlib import contextmanager
from functools import partial

from sqlalchemy import select

from comicarr.app.common import dates as common_dates
from comicarr.app.common import series_kind
from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.core import db, job_history, logger, pacing, runtime
from comicarr.app.core.tables import (
    annuals,
    comics,
    issues,
    jobhistory,
)
from comicarr.app.core.workers import queued_series
from comicarr.app.metadata import cv, rate_limiter, series_metadata
from comicarr.app.series import add, rescan
from comicarr.app.series import queries as series_queries
from comicarr.app.series import service as series_service
from comicarr.app.series.new_issues import listed_late
from comicarr.app.series.same_issue import (
    MOST_TAKEN_OUT,
    STAYS,
    doubled_ids,
    has_or_chose,
    taken_out,
    turned_down,
    under_new_ids,
)

# How often, and for how many seconds, a refresh waits when ComicVine's hourly
# limit is reached. Together a little over that hour.
LIMIT_WAIT = 600
LIMIT_TRIES = 7

# Seconds between the end of one queued refresh and the start of the next, so a
# batch does not press on ComicVine or MangaDex.
REFRESH_GAP = 3

# A refresh that began this often is not kept again when the database fails.
KEEP_THROUGH_OUTAGES = 5


# How often a series whose refresh fails is refreshed: once for the change, and
# then by the next daily updates.
REFRESH_TRIES = 4


def _explicit_intent(row):
    """The user's explicit acquisition intent on a pre-refresh row, or None for policy."""
    value = (row or {}).get("AcquisitionIntent")
    if not value or str(value).lower() == "policy":
        return None
    return str(value).lower()


class RefreshFailed(Exception):
    """A refresh that left the series as it was. ``detail`` is for the operator."""

    def __init__(self, reason_code="refresh_failed", detail=None):
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.detail = detail


def _give_up(calledfrom, comicid, comicname, seriesyear, reason_code="refresh_failed", detail=None):
    """End a refresh that failed. The refresh worker reports its own, as it may try again."""
    if calledfrom == "refresh":
        raise RefreshFailed(reason_code, detail)
    _report_refresh_failed(comicid, comicname, seriesyear, reason_code, detail)


def _require_answer(result):
    """Raise when an add function says that its source gave no answer."""
    if isinstance(result, Mapping) and result.get("status") in ("failure", "incomplete"):
        raise RefreshFailed()


def _stopped_before_turn():
    """Hold one queued refresh back until ``REFRESH_GAP`` seconds after the last one ended.

    True when the app stops meanwhile.
    """
    last_ended = runtime.current().last_refresh_ended
    return pacing.stopped_within(0 if last_ended is None else max(0, last_ended + REFRESH_GAP - time.monotonic()))


@contextmanager
def _refresh_turn():
    """Note when a queued refresh ended.

    The end is kept on the runtime because an idle worker retires after a
    second and the next refresh gets a new one.
    """
    try:
        yield
    finally:
        runtime.current().last_refresh_ended = time.monotonic()


def refresh_is_queued(comicid, *covered_by, manual_comicid=None):
    """Whether a full refresh of this series waits in the queue, or one of the lighter ``covered_by`` modes.

    With ``manual_comicid``, whether adding that annual to the series waits there.
    """
    waiting = [item for item in queued_series(runtime.current().refresh_queue) if item["comicid"] == str(comicid)]
    if manual_comicid is not None:
        return any(str(item.get("manual_comicid")) == str(manual_comicid) for item in waiting)
    return any(item.get("r_mode") in (None, *covered_by) for item in waiting)


def run_refresh_queue(queue, ledger=None, maintenance=None):
    from comicarr.app.acquisition.maintenance import MaintenanceBlocked, MaintenanceController, maintenance_retry_delay
    from comicarr.app.acquisition.models import ItemOutcome
    from comicarr.app.acquisition.runs import RunLedger

    worker_maintenance = maintenance
    while True:
        try:
            item = queue.get(timeout=1)
        except queue_module.Empty:
            if add.refresh_worker_should_retire(queue):
                break
            continue

        command_ledger = None
        run_id = None
        comicid = None
        refreshing = False
        begun = 0
        try:
            if item == "exit":
                break
            if not isinstance(item, Mapping):
                raise ValueError("refresh command must be an object")

            values = {str(key).lower(): value for key, value in item.items()}
            comicid = values.get("comicid")
            if comicid in (None, ""):
                raise ValueError("refresh command is missing comicid")
            comicname = values.get("comicname")
            seriesyear = values.get("seriesyear")
            display_year = seriesyear if seriesyear not in (None, "") else "Unknown"
            r_mode = values.get("r_mode")
            run_id = values.get("run_id")

            if run_id:
                command_ledger = ledger or RunLedger()
                ledger_item = command_ledger.get_item(run_id, "series", comicid)
                if ledger_item is None:
                    raise ValueError("refresh command references an unknown durable obligation")
                if ItemOutcome(ledger_item["state"]).terminal:
                    continue
                if ledger_item["state"] == ItemOutcome.RUNNING.value:
                    continue
                begun = ledger_item.get("attempt_count") or 0

            if r_mode is None and runtime.current().import_lock:
                queue.put(item)
                logger.info("[MASS-REFRESH] Import is active; deliberately requeued %s before claim" % comicid)
                time.sleep(1)
                continue

            if _stopped_before_turn():
                # Not claimed yet: the ledger queues it again at the next start.
                break

            if command_ledger and run_id:
                if not command_ledger.claim_item(run_id, "series", comicid):
                    continue

            if worker_maintenance is None:
                worker_maintenance = MaintenanceController()
            lease_context = worker_maintenance.lease(
                "refresh-worker",
                work_kind="metadata_refresh",
                entity_type="series",
                entity_id=comicid,
            )
            started = time.monotonic()
            with lease_context as lease, _refresh_turn(), cv.fresh_answers(), rate_limiter.standing_back():
                if r_mode == "updateissuedata":
                    logger.info(
                        "[MASS-REFRESH][WEEKLY-UPDATER] Now updating series data for %s (%s) [%s] "
                        % (comicname, display_year, comicid)
                    )
                    worker_maintenance.assert_lease_current(lease)
                    _require_answer(
                        add.update_issue_data(
                            comicid,
                            comicname,
                            calledfrom=values["calledfrom"],
                            serieslast_updated=values["serieslast_updated"],
                        )
                    )
                elif r_mode == "manualannual":
                    logger.info(
                        "[MASS-REFRESH][WEEKLY-UPDATER][AnnualID:%s] Now updating series data for %s (%s) [%s] "
                        % (values["manual_comicid"], comicname, display_year, comicid)
                    )
                    worker_maintenance.assert_lease_current(lease)
                    add.add_manual_annual(
                        manual_comicid=values["manual_comicid"],
                        comicname=comicname,
                        comicyear=seriesyear,
                        comicid=comicid,
                        forceadd=True,
                        serieslast_updated=values["serieslast_updated"],
                    )
                else:
                    logger.info(
                        "[MASS-REFRESH][1/%s] Now refreshing %s (%s) [%s] "
                        % (queue.qsize() + 1, comicname, display_year, comicid)
                    )
                    worker_maintenance.assert_lease_current(lease)
                    refreshing = True
                    refresh_series_list([comicid], calledfrom="refresh")
            if command_ledger and run_id:
                done = partial(command_ledger.record_outcome, run_id, "series", comicid, ItemOutcome.SUCCEEDED)
                if not db.keep_trying(done, "The refresh queue"):
                    break
        except Exception as e:
            if isinstance(e, MaintenanceBlocked):
                if command_ledger and run_id and comicid is not None:
                    # Without an answer from the database the gate counts as closed too.
                    record = partial(command_ledger.record_requeue, run_id, "series", comicid, reason=str(e))
                    if not db.keep_trying(record, "The refresh queue"):
                        break
                queue.put(item)
                time.sleep(maintenance_retry_delay(begun + 1))
                continue
            unanswered = isinstance(e, RefreshFailed) and e.reason_code == "refresh_failed"
            if unanswered and cv.limit_reached_since(started):
                tries = values.get("limit_tries", 0) + 1
                if tries < LIMIT_TRIES:
                    logger.info(
                        "[MASS-REFRESH] ComicVine's hourly limit is reached. Trying %s again in %s minutes"
                        % (comicid, LIMIT_WAIT // 60)
                    )
                    if command_ledger and run_id:
                        command_ledger.record_requeue(run_id, "series", comicid, reason="comicvine_limit")
                    queue.put(dict(item, limit_tries=tries))
                    if pacing.stopped_within(LIMIT_WAIT):
                        break
                    continue
            if command_ledger and run_id and comicid is not None:
                keep = begun < KEEP_THROUGH_OUTAGES and db.is_unavailable(e)
                item_id = (run_id, "series", comicid)
                if keep:
                    record = partial(command_ledger.record_requeue, *item_id, reason="database unavailable")
                else:
                    record = partial(command_ledger.record_outcome, *item_id, ItemOutcome.FAILED, reason=str(e))
                if not db.keep_trying(record, "The refresh queue"):
                    # The ledger still has it as open and queues it again at the next start.
                    break
                if keep:
                    logger.warn("[MASS-REFRESH] The database failed during the refresh of %s: %s" % (comicid, e))
                    queue.put(item)
                    continue
            logger.error(
                "[MASS-REFRESH] Refresh command for %s failed; continuing worker: %s\n%s"
                % (comicid, e, traceback.format_exc())
            )
            if refreshing:
                _report_refresh_failed(
                    comicid,
                    comicname,
                    seriesyear,
                    getattr(e, "reason_code", "refresh_failed"),
                    getattr(e, "detail", None),
                )
        finally:
            try:
                queue.task_done()
            except (AttributeError, ValueError):
                pass
    return False


def _report_refresh_failed(comicid, comicname, seriesyear, reason_code="refresh_failed", detail=None):
    logger.warn(
        "There was an error when refreshing this series - Make sure directories are writable/exist, and check the logs for any errors/problems."
    )
    try:
        from comicarr.app.activity.producers import emit_series_activity

        emit_series_activity(
            "refresh",
            "failed",
            comicid,
            comicname=comicname,
            seriesyear=seriesyear,
            reason_code=reason_code,
            reason_detail=detail,
        )
    except Exception as emit_err:
        logger.fdebug("[ACTIVITY] refresh.failed emit skipped: %s" % emit_err)


def _report_refreshed(comicid, comicname, seriesyear):
    try:
        from comicarr.app.activity.producers import emit_series_activity

        emit_series_activity("refresh", "succeeded", comicid, comicname=comicname, seriesyear=seriesyear)
    except Exception as emit_err:
        logger.fdebug("[ACTIVITY] refresh.succeeded emit skipped: %s" % emit_err)


def _with_current_state(conn, ComicID, iss_list):
    """``iss_list`` with the status and file each issue has now, locked until ``conn`` commits.

    ``iss_list`` was read before the refresh waited for ComicVine. An issue wanted, skipped, grabbed
    or imported since must stay so. Its dates stay those of ``iss_list``: the refresh has already
    written ComicVine's over the ones a user edited. An issue that was deleted since keeps what it had;
    the refresh has already stored it again, without a status. An issue that came from another series of the
    library with this refresh is added, when a person has it or decided about it.
    """
    # Changes nothing. SQLite holds off other writers from the first write on, and on a server a
    # second refresh of this series waits here, or it would look for rows that the first one replaced.
    conn.execute(comics.update().where(comics.c.ComicID == ComicID).values(ComicID=ComicID))
    current = {}
    for table in (issues, annuals):
        columns = (table.c[name] for name in ("IssueID", "Status", "AcquisitionIntent", "Location", "ComicSize"))
        stmt = select(*columns).where(table.c.ComicID == ComicID).order_by(table.c.IssueID).with_for_update()
        current.update((row["IssueID"], row) for row in conn.execute(stmt).mappings() if row["Status"] is not None)
    known = {row["IssueID"] for row in iss_list}
    came = [issue_id for issue_id, row in current.items() if issue_id not in known and has_or_chose(row)]
    came_rows = conn.execute(select(issues).where(issues.c.IssueID.in_(came))).mappings() if came else ()
    return [{**row, **current.get(row["IssueID"], {})} for row in iss_list] + [dict(row) for row in came_rows]


def _stored_elsewhere(conn, row):
    """Whether the issue is stored already: in another series, or in this one after it moved in or out of an annual."""
    return any(
        conn.execute(select(table.c.IssueID).where(table.c.IssueID == row["IssueID"])).first()
        for table in (issues, annuals)
    )


def _keep_taken_out(conn, ComicID, stored, listed):
    """Put back what ComicVine took out of the series at once. The first time, return the numbers of those issues.

    Its editors split and merge volumes. The issues then move to another one, and when that is added or
    refreshed it takes these rows over, with what a person had or chose.
    """
    of_series = comics.c.ComicID == ComicID
    flag = conn.execute(select(comics.c.cv_removed).where(of_series)).scalar()
    known = flag in (STAYS, MOST_TAKEN_OUT)
    kept = []
    for row in taken_out(stored, listed, again=known):
        if not _stored_elsewhere(conn, row):
            conn.execute((annuals if "ReleaseComicID" in row else issues).insert(), dict(row))
            if not turned_down(row):
                kept.append(str(row["Issue_Number"]))
    now = MOST_TAKEN_OUT if kept else 0
    if flag != STAYS and now != (flag or 0):
        conn.execute(comics.update().where(of_series).values(cv_removed=now))
    return [] if known else kept


def _replace_issue_rows(conn, ComicID, chkstatus, iss_list, lastupdated, pause_status):
    """Swap a series' issues for the ones just fetched, and put back what ``iss_list`` had for them.

    Everything goes through ``conn``: another connection would neither see these
    rows nor, on SQLite, be allowed to write. The caller commits once, so a
    refresh that stops half way leaves the series as it was.

    When ComicVine has taken out most of what a person has, those issues stay, and ``chkstatus["kept"]`` names them
    the first time.
    """
    iss_list = _with_current_state(conn, ComicID, iss_list)
    logger.fdebug("Deleting all old issue data to make sure new data is clean...")
    conn.execute(issues.delete().where(issues.c.ComicID == ComicID))
    conn.execute(annuals.delete().where(annuals.c.ComicID == ComicID))
    add.store_issue_rows(chkstatus["issuedata"], nostatus="True", serieslast_updated=lastupdated, conn=conn)
    if chkstatus["anndata"] is not None:
        chkstatus["anndata"] = [
            row for row in chkstatus["anndata"] if not (row.get("kept") and _stored_elsewhere(conn, row))
        ]
        add.add_manual_annual(annchk=chkstatus["anndata"], conn=conn)

    issues_new = list(conn.execute(select(issues).where(issues.c.ComicID == ComicID)).mappings())
    ann_list = []
    if runtime.current().config.ANNUALS_ON:
        annuals_list = list(conn.execute(select(annuals).where(annuals.c.ComicID == ComicID)).mappings())
        ann_list += annuals_list
        issues_new += annuals_list

    iss_list = under_new_ids(iss_list, issues_new)
    was = {row["IssueID"]: {name: row[name] for name in ("Status", "AcquisitionIntent")} for row in iss_list}
    doubled = doubled_ids([{**row, **was.get(row["IssueID"], {})} for row in issues_new])

    chkstatus["kept"] = _keep_taken_out(conn, ComicID, iss_list, issues_new)

    logger.fdebug("Attempting to put the Status' back how they were.")
    icount = 0
    restored = {"issues": [], "annuals": []}
    new_rows = {}
    for row in issues_new:
        new_rows.setdefault(row["IssueID"], []).append(row)
    nowdate = datetime.datetime.now()
    now_week = datetime.datetime.strftime(nowdate, "%Y%U")
    for issue in iss_list:
        for issuenew in new_rows.get(issue["IssueID"], ()):
            try:
                if issuenew["IssueID"] == issue["IssueID"]:
                    newVAL = None
                    ctrlVAL = {"IssueID": issue["IssueID"]}
                    if any([issuenew["Status"] != issue["Status"], issue["IssueDate_Edit"] is not None]):
                        if issuenew["Status"] is None and (
                            issue["Status"] == "Downloaded" or issue["Status"] == "Archived"
                        ):
                            newVAL = {
                                "Location": issue["Location"],
                                "ComicSize": issue["ComicSize"],
                                "Status": issue["Status"],
                            }
                        elif issuenew["Status"] == "Downloaded" or issue["Status"] == "Snatched":
                            newVAL = {"Location": issue["Location"], "ComicSize": issue["ComicSize"]}
                            if issuenew["Status"] == "Downloaded":
                                newVAL["Status"] = issuenew["Status"]
                            else:
                                newVAL["Status"] = issue["Status"]

                        elif issue["Status"] == "Archived":
                            newVAL = {
                                "Status": issue["Status"],
                                "Location": issue["Location"],
                                "ComicSize": issue["ComicSize"],
                            }
                        else:
                            newVAL = {"Status": issue["Status"]}

                    intent = _explicit_intent(issue)
                    if intent is None and all([issuenew["Status"] is None, issue["Status"] == "Skipped"]):
                        # It is Skipped because it had no date, which ComicVine may have added now.
                        undated = {issue["ReleaseDate"], issue["IssueDate"]} <= {None, "0000-00-00"}
                        if issuenew["ReleaseDate"] == "0000-00-00":
                            dk = re.sub("-", "", issue["IssueDate"]).strip()
                        else:
                            dk = re.sub("-", "", issuenew["ReleaseDate"]).strip()
                        if dk == "00000000":
                            logger.warn(
                                "Issue Data is invalid for Issue Number %s. Marking this issue as Skipped"
                                % issue["Issue_Number"]
                            )
                            newVAL = {"Status": "Skipped"}
                        else:
                            datechk = datetime.datetime.strptime(dk, "%Y%m%d")
                            issue_week = datetime.datetime.strftime(datechk, "%Y%U")
                            if pause_status is True:
                                newVAL = {"Status": issue["Status"]}
                                logger.fdebug(
                                    "[PAUSE-CATCH-STATUS] Series is Paused - keeping status of %s for #%s"
                                    % (issue["Status"], issue["Issue_Number"])
                                )
                            elif issue["IssueID"] in doubled:
                                newVAL = {"Status": "Skipped"}
                            else:
                                if runtime.current().config.AUTOWANT_ALL:
                                    newVAL = {"Status": "Wanted"}
                                elif issue_week >= now_week and runtime.current().config.AUTOWANT_UPCOMING:
                                    logger.fdebug("Issue_week: %s -- now_week: %s" % (issue_week, now_week))
                                    logger.fdebug("Issue date [%s] is in/beyond current week - marking as Wanted." % dk)
                                    newVAL = {"Status": "Wanted"}
                                elif all(
                                    [
                                        int(re.sub("-", "", lastupdated).strip()) < int(dk)
                                        or (undated and listed_late(ComicID, dk, conn)),
                                        runtime.current().config.AUTOWANT_UPCOMING is True,
                                    ]
                                ):
                                    logger.info("Autowant upcoming triggered for issue #%s" % issuenew["Issue_Number"])
                                    newVAL = {"Status": "Wanted"}
                                else:
                                    newVAL = {"Status": "Skipped"}

                    if intent is not None:
                        # The refresh deletes and re-inserts the rows; carry the
                        # user's own Want/Skip/Ignore over instead of re-deriving it.
                        if newVAL is None:
                            newVAL = {"Status": issue["Status"]}
                        newVAL["AcquisitionIntent"] = intent

                    if newVAL is not None:
                        if issue["DateAdded"]:
                            newVAL["DateAdded"] = issue["DateAdded"]
                        if issue["IssueDate_Edit"] is not None:
                            if issue["IssueDate_Edit"] == "0000-00-00":
                                logger.fdebug(
                                    "[#%s] Reverting previously edited Issue Date and replacing with CV Issue Date."
                                    % issue["Issue_Number"]
                                )
                                newVAL["IssueDate"] = issue["IssueDate"]
                                newVAL["IssueDate_Edit"] = None
                            else:
                                if issue["IssueDate_Edit"].endswith("s"):
                                    issue_type = "store"
                                    newVAL["ReleaseDate"] = issue["ReleaseDate"]
                                else:
                                    issue_type = "cover"
                                    newVAL["IssueDate"] = issue["IssueDate"]
                                logger.fdebug(
                                    "[#%s] Detected manually edited %s Issue Date."
                                    % (issue_type, issue["Issue_Number"])
                                )
                                logger.fdebug(
                                    "new value : "
                                    + str(issue["IssueDate"])
                                    + " ... cv value : "
                                    + str(issuenew["IssueDate"])
                                )
                                newVAL["IssueDate_Edit"] = issue["IssueDate_Edit"]

                        if any(d["IssueID"] == str(issue["IssueID"]) for d in ann_list):
                            logger.fdebug(
                                "annual detected for " + str(issue["IssueID"]) + " #: " + str(issue["Issue_Number"])
                            )
                            restored["annuals"].append((newVAL, ctrlVAL))
                        else:
                            restored["issues"].append((newVAL, ctrlVAL))
                        icount += 1
                        break
            except (RuntimeError, TypeError, ValueError, OSError) as e:
                logger.warn("Something is out of whack somewhere with the series: %s" % e)
            except:
                logger.warn("Unexpected Error: %s" % sys.exc_info()[0])
                raise
    for table_name, pairs in restored.items():
        # Rows that set the same columns share a statement. These rows are all stored
        # already, so their order matters only when one is written twice.
        if len({key["IssueID"] for _, key in pairs}) == len(pairs):
            pairs.sort(key=lambda pair: tuple(pair[0]))
        db.upsert_many_conn(conn, table_name, pairs)

    return icount


def refresh_series_list(ComicIDList=None, calledfrom=None, sched=False):
    if runtime.current().import_lock:
        logger.info("Import is currently running - deferring this until the next scheduled run sequence.")
        return
    if ComicIDList is None:
        if runtime.current().config.UPDATE_ENDED:
            logger.info(
                "Updating only Continuing Series (option enabled) - this might cause problems with the pull-list matching for rebooted series"
            )
            comiclist = []
            stmt = (
                select(
                    comics.c.LatestDate,
                    comics.c.ComicPublished,
                    comics.c.ForceContinuing,
                    comics.c.NewPublish,
                    comics.c.LastUpdated,
                    comics.c.ComicID,
                    comics.c.ComicName,
                    comics.c.Corrected_SeriesYear,
                    comics.c.Corrected_Type,
                    comics.c.ContentType,
                    comics.c.ComicYear,
                    comics.c.Status,
                )
                .where((comics.c.Status == "Active") | (comics.c.Status == "Loading"))
                .order_by(comics.c.LastUpdated.desc(), comics.c.LatestDate.asc())
            )
            completelist = db.select_all(stmt)
            for comlist in completelist:
                if comlist["LatestDate"] is None:
                    recentstatus = "Loading"
                elif comlist["ComicPublished"] is None or comlist["ComicPublished"] == "":
                    recentstatus = "Unknown"
                elif comlist["ForceContinuing"] == 1:
                    recentstatus = "Continuing"
                elif "present" in comlist["ComicPublished"].lower() or (
                    common_dates.today()[:4] in comlist["LatestDate"]
                ):
                    latestdate = comlist["LatestDate"]
                    c_date = datetime.date(int(latestdate[:4]), int(latestdate[5:7]), 1)
                    n_date = datetime.date.today()
                    recentchk = (n_date - c_date).days
                    if comlist["NewPublish"]:
                        recentstatus = "Continuing"
                    else:
                        if recentchk < 55:
                            recentstatus = "Continuing"
                        else:
                            recentstatus = "Ended"
                else:
                    recentstatus = "Ended"

                if recentstatus == "Continuing":
                    comiclist.append(
                        {
                            "LatestDate": comlist["LatestDate"],
                            "LastUpdated": comlist["LastUpdated"],
                            "ComicID": comlist["ComicID"],
                            "ComicName": comlist["ComicName"],
                            "ComicYear": comlist["ComicYear"],
                            "Status": comlist["Status"],
                            "Corrected_SeriesYear": comlist["Corrected_SeriesYear"],
                            "Corrected_Type": comlist["Corrected_Type"],
                            "ContentType": comlist["ContentType"],
                        }
                    )

        else:
            stmt = (
                select(
                    comics.c.LatestDate,
                    comics.c.LastUpdated,
                    comics.c.ComicID,
                    comics.c.ComicName,
                    comics.c.ComicYear,
                    comics.c.Corrected_SeriesYear,
                    comics.c.Corrected_Type,
                    comics.c.ContentType,
                    comics.c.Status,
                )
                .where((comics.c.Status == "Active") | (comics.c.Status == "Loading"))
                .order_by(comics.c.LastUpdated.desc(), comics.c.LatestDate.asc())
            )
            comiclist = db.select_all(stmt)
    else:
        comiclisting = ComicIDList
        stmt = (
            select(
                comics.c.ComicID,
                comics.c.ComicName,
                comics.c.ComicYear,
                comics.c.Corrected_SeriesYear,
                comics.c.Corrected_Type,
                comics.c.ContentType,
                comics.c.LastUpdated,
                comics.c.Status,
            )
            .where(comics.c.ComicID.in_(comiclisting))
            .order_by(comics.c.LastUpdated.desc(), comics.c.LatestDate.asc())
        )
        comiclist = db.select_all(stmt)

    if all([sched is False, calledfrom is None]):
        logger.info("Starting update for %i active comics" % len(comiclist))

    cnt = 1

    if sched is True:
        logger.fdebug(
            "Refresh sequence set to fire every %s minutes for %s day(s)"
            % (runtime.current().config.DBUPDATE_INTERVAL, runtime.current().config.REFRESH_CACHE)
        )

    for comic in sorted(
        comiclist, key=lambda x: x if isinstance(operator.itemgetter("LastUpdated"), str) else "", reverse=True
    ):
        dspyear = comic["ComicYear"]
        csyear = None
        fixed_type = None

        if comic["Corrected_Type"] is not None:
            fixed_type = comic["Corrected_Type"]

        if comic["Corrected_SeriesYear"] is not None:
            csyear = comic["Corrected_SeriesYear"]
            if int(csyear) != int(comic["ComicYear"]):
                comic["ComicYear"] = csyear
                dspyear = csyear

        if ComicIDList is None:
            ComicID = comic["ComicID"]
            ComicName = comic["ComicName"]
            c_date = comic["LastUpdated"]
            if c_date is None:
                logger.error(
                    ComicName
                    + " failed during a previous add /refresh as it has no Last Update timestamp. Forcing refresh now."
                )
            else:
                c_obj_date = datetime.datetime.strptime(c_date, "%Y-%m-%d %H:%M:%S")
                n_date = datetime.datetime.now()
                absdiff = abs(n_date - c_obj_date)
                hours = (absdiff.days * 24 * 60 * 60 + absdiff.seconds) / 3600.0
                cache_hours = runtime.current().config.REFRESH_CACHE * 24
                if hours < cache_hours:
                    cnt += 1
                    continue
            logger.info("[%s/%s] Refreshing :%s (%s) [%s]" % (cnt, len(comiclist), ComicName, dspyear, ComicID))
        else:
            ComicID = comic["ComicID"]
            ComicName = comic["ComicName"]
            logger.info("Refreshing/Updating: %s (%s) [%s]" % (ComicName, dspyear, ComicID))

        pause_status = False
        if comic["Status"] == "Paused":
            pause_status = True

        lastupdated = "0000-00-00"
        if comic["LastUpdated"] is not None:
            lastupdated = datetime.datetime.strptime(comic["LastUpdated"], "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d")

        mismatch = "no"
        if series_kind.provider_of(ComicID) in series_kind.MANGA_PROVIDERS or series_kind.is_manga(comic):
            chkstatus = add.reload_series(ComicID, mismatch)
            if chkstatus["status"] != "complete":
                return _give_up(calledfrom, ComicID, ComicName, dspyear)
            try:
                rescan.rescan_series(ComicID)
            except Exception as e:
                logger.error("[MANGA-REFRESH] folder rescan failed for %s: %s" % (ComicID, e))
                detail = redact_sensitive_text(str(e))[:1000]
                return _give_up(calledfrom, ComicID, ComicName, dspyear, "rescan_failed", detail)
        elif ComicID[:1] == "G":
            # Grand Comics Database series can no longer refresh: the GCD
            # scraper was removed with the site's search (ADR-0007, #1404).
            logger.warn(
                "[GCD] %s was added from the Grand Comics Database, which Comicarr can no longer read. "
                "Add the series again from ComicVine to keep it up to date." % ComicID
            )
            return
        else:
            if runtime.current().config.CV_ONETIMER == 1:
                logger.fdebug("CV_OneTimer option enabled...")
                logger.fdebug("Gathering the status of all issues for the series.")
                iss_list = db.select_all(select(issues).where(issues.c.ComicID == ComicID))

                if not iss_list:
                    logger.fdebug("No issue data available. This is Whack.")
                    whack = True
                else:
                    logger.fdebug("Checking how out of whack the series is.")
                    whack = series_service.havetotals(refreshit=ComicID)

                if calledfrom == "weekly":
                    if whack:
                        logger.info(
                            "Series is out of whack. Forcibly refreshing series to ensure everything is in order."
                        )
                        return True
                    else:
                        return False

                annload = []

                if runtime.current().config.ANNUALS_ON:
                    annual_load = db.select_all(
                        select(annuals).where((annuals.c.ComicID == ComicID) & (annuals.c.Deleted != 1))
                    )
                    logger.fdebug("checking annual db")
                    for annthis in annual_load:
                        if not any(d["ReleaseComicID"] == annthis["ReleaseComicID"] for d in annload):
                            annload.append(
                                {
                                    "ReleaseComicID": annthis["ReleaseComicID"],
                                    "ReleaseComicName": annthis["ReleaseComicName"],
                                    "ComicID": annthis["ComicID"],
                                    "ComicName": annthis["ComicName"],
                                    "Deleted": bool(annthis["Deleted"]),
                                }
                            )
                    iss_list += annual_load
                logger.fdebug("Refreshing the series and pulling in new data using only CV.")

                if not whack:
                    chkstatus = add.reload_series(
                        ComicID, mismatch, calledfrom="dbupdate", annload=annload, csyear=csyear, fixed_type=fixed_type
                    )
                    if chkstatus.get("reason_code") == "comicvine_lists_none":
                        # Its issues stay, so their files are looked for as ever.
                        rescan.rescan_series(ComicID)
                        if chkstatus["known"]:
                            if calledfrom == "refresh":
                                _report_refreshed(ComicID, ComicName, dspyear)
                            continue
                    if chkstatus["status"] != "complete":
                        why = chkstatus.get("reason_code", "refresh_failed")
                        return _give_up(calledfrom, ComicID, ComicName, dspyear, why, chkstatus.get("detail"))
                    if "series_status" in chkstatus:
                        # It may have been paused or resumed while ComicVine answered.
                        pause_status = chkstatus["series_status"] == "Paused"

                    icount = db.run_transaction(
                        partial(
                            _replace_issue_rows,
                            ComicID=ComicID,
                            chkstatus=chkstatus,
                            iss_list=iss_list,
                            lastupdated=lastupdated,
                            pause_status=pause_status,
                        )
                    )

                    logger.info(
                        "In the process of converting the data to CV, I changed the status of "
                        + str(icount)
                        + " issues."
                    )

                    issuesnew = db.select_all(
                        select(issues).where(
                            (issues.c.ComicID == ComicID) & (issues.c.Status == None)  # noqa: E711
                        )
                    )

                    newiss = []
                    now_week = datetime.datetime.now().strftime("%Y%U")
                    doubled = ()
                    if issuesnew:
                        doubled = doubled_ids(db.select_all(select(issues).where(issues.c.ComicID == ComicID)))

                    for iss in issuesnew:
                        if iss["ReleaseDate"] == "0000-00-00":
                            dk = re.sub("-", "", iss["IssueDate"]).strip()
                        else:
                            dk = re.sub("-", "", iss["ReleaseDate"]).strip()
                        if dk == "00000000":
                            logger.warn(
                                "Issue Data is invalid for Issue Number %s. Marking this issue as Skipped"
                                % iss["Issue_Number"]
                            )
                            newstatus = "Skipped"
                        else:
                            datechk = datetime.datetime.strptime(dk, "%Y%m%d")
                            issue_week = datetime.datetime.strftime(datechk, "%Y%U")
                            logger.info("issue_week: %s" % issue_week)
                            if iss["IssueID"] in doubled:
                                newstatus = "Skipped"
                                logger.info(
                                    "ComicVine lists #%s twice. Marking the new entry as Skipped" % iss["Issue_Number"]
                                )
                            elif pause_status is True:
                                newstatus = "Skipped"
                                logger.fdebug(
                                    "[PAUSE-ISSUE-CATCH-STATUS] Series is Paused, but new issue detected - setting status of %s for #%s"
                                    % (iss["Status"], iss["Issue_Number"])
                                )
                            else:
                                if runtime.current().config.AUTOWANT_ALL:
                                    logger.fdebug("autowant all")
                                    newstatus = "Wanted"
                                elif issue_week >= now_week and runtime.current().config.AUTOWANT_UPCOMING:
                                    logger.fdebug("Issue_week: %s -- now_week: %s" % (issue_week, now_week))
                                    logger.fdebug("Issue date [%s] is in/beyond current week - marking as Wanted." % dk)
                                    newstatus = "Wanted"
                                elif all(
                                    [
                                        int(re.sub("-", "", lastupdated).strip()) < int(dk) or listed_late(ComicID, dk),
                                        runtime.current().config.AUTOWANT_UPCOMING is True,
                                    ]
                                ):
                                    logger.info("Autowant upcoming triggered for issue #%s" % iss["Issue_Number"])
                                    newstatus = "Wanted"
                                else:
                                    logger.info("setting to Skipped")
                                    newstatus = "Skipped"
                        logger.fdebug("[#%s]status is : %s" % (iss["Issue_Number"], newstatus))

                        newiss.append({"IssueID": iss["IssueID"], "Status": newstatus, "Annual": False})

                    if runtime.current().config.ANNUALS_ON:
                        annualsnew = db.select_all(
                            select(annuals).where(
                                (annuals.c.ComicID == ComicID) & (annuals.c.Status == None)  # noqa: E711
                            )
                        )

                        for ann in annualsnew:
                            ann_date = ann["ReleaseDate"]
                            if not ann_date or ann_date == "0000-00-00":
                                ann_date = ann["IssueDate"] or "0000-00-00"
                            dk = re.sub("-", "", ann_date).strip()
                            try:
                                datechk = datetime.datetime.strptime(dk, "%Y%m%d")
                            except ValueError:
                                # A malformed date (2026-02-30) is as unusable as 0000-00-00.
                                dk = "00000000"
                            if dk == "00000000":
                                logger.warn(
                                    "Issue Data is invalid for Issue Number %s. Marking this issue as Skipped"
                                    % ann["Issue_Number"]
                                )
                                newstatus = "Skipped"
                            else:
                                issue_week = datetime.datetime.strftime(datechk, "%Y%U")
                                logger.info("issue_week: %s" % issue_week)
                                if pause_status is True:
                                    newstatus = ann["Status"]
                                    logger.fdebug(
                                        "[PAUSE-ANNUAL-CATCH-STATUS] Series is Paused - keeping status of %s for #%s"
                                        % (ann["Status"], ann["Issue_Number"])
                                    )
                                else:
                                    if runtime.current().config.AUTOWANT_ALL:
                                        logger.fdebug("autowant all")
                                        newstatus = "Wanted"
                                    elif issue_week >= now_week and runtime.current().config.AUTOWANT_UPCOMING:
                                        logger.fdebug("Issue_week: %s -- now_week: %s" % (issue_week, now_week))
                                        logger.fdebug(
                                            "Issue date [%s] is in/beyond current week - marking as Wanted." % dk
                                        )
                                        newstatus = "Wanted"
                                    elif all(
                                        [
                                            int(re.sub("-", "", lastupdated).strip()) < int(dk),
                                            runtime.current().config.AUTOWANT_UPCOMING is True,
                                        ]
                                    ):
                                        logger.info("Autowant upcoming triggered for issue #%s" % ann["Issue_Number"])
                                        newstatus = "Wanted"
                                    else:
                                        logger.info("setting to Skipped")
                                        newstatus = "Skipped"
                            logger.fdebug("[#%s]status is : %s" % (ann["Issue_Number"], newstatus))

                            newiss.append({"IssueID": ann["IssueID"], "Status": newstatus, "Annual": True})

                    with db.UpsertBatch("issues") as issue_batch, db.UpsertBatch("annuals") as annual_batch:
                        for newi in newiss:
                            ctrlVAL = {"IssueID": newi["IssueID"]}
                            newVAL = {"Status": newi["Status"]}
                            if newi["Annual"]:
                                annual_batch.add(newVAL, ctrlVAL)
                            else:
                                issue_batch.add(newVAL, ctrlVAL)

                    logger.info(
                        "I have added " + str(len(newiss)) + " new issues for this series that were not present before."
                    )
                    rescan.rescan_series(ComicID)

                    if not calledfrom == "json_api" and runtime.current().config.SERIES_METADATA_LOCAL is True:
                        sm = series_metadata.metadata_Series(ComicID, bulk=False, api=False)
                        sm.update_metadata()

                    # The rest of the refresh is done.
                    kept = ", ".join("#%s" % number for number in chkstatus["kept"][:20])
                    if kept:
                        _give_up(calledfrom, ComicID, ComicName, dspyear, "comicvine_lists_few", kept)

                else:
                    chkstatus = add.reload_series(ComicID, mismatch, annload=annload, csyear=csyear)

            else:
                chkstatus = add.reload_series(ComicID, mismatch)

        cnt += 1
        if isinstance(chkstatus, Mapping) and chkstatus.get("status") == "incomplete":
            _give_up(calledfrom, ComicID, ComicName, dspyear)
        elif isinstance(chkstatus, Mapping) and chkstatus.get("unanswered"):
            _give_up(calledfrom, ComicID, ComicName, dspyear, detail=chkstatus["unanswered"])
        elif calledfrom == "refresh":
            try:
                from comicarr.app.activity.producers import emit_series_activity

                emit_series_activity(
                    "refresh",
                    "succeeded",
                    ComicID,
                    comicname=ComicName,
                    seriesyear=dspyear,
                )
            except Exception as emit_err:
                logger.fdebug("[ACTIVITY] refresh.succeeded emit skipped: %s" % emit_err)
        if sched is True:
            # A scheduled pass refreshes one stale series per tick.
            break
        if calledfrom != "refresh" and len(comiclist) > 1:
            time.sleep(15)

    logger.fdebug("Update complete")


def _stored_epoch(value):
    """Read ``jobhistory.last_date`` as epoch seconds, or ``None`` if unreadable.

    The column is ``TEXT``, so SQLite hands the stored epoch back as a string
    (#1592). An unreadable value is treated like a missing one.
    """
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        logger.warn("[BACKFILL-UPDATE] Ignoring unreadable stored update point: %r" % (value,))
        return None


def _utc_text(value):
    """A stored UTC time, in ISO format or as older versions wrote it, for the ComicVine request. None if unreadable."""
    try:
        return common_dates.normalize_utc_datetime(datetime.datetime.fromisoformat(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _updater_failed(message):
    """End a run of the DB Updater that got no answer, and return what tells the scheduler so.

    The next run asks for the same changes.
    """
    logger.warn("[BACKFILL-UPDATE] %s Deferring backfill job until next db update scheduled run time." % message)
    runtime.current().db_backfill = False
    job_history.job_management(
        job="DB Updater",
        last_run_completed=common_dates.utctimestamp(),
        status="Waiting",
        failure=True,
        failure_message=message,
    )
    runtime.current().updater_status = "Waiting"
    return job_history.FAILED


def _failed_refreshes():
    """The series whose last refresh failed. Their change was read once, and a run only asks for later ones.

    A reason that starts with "comicvine_" is what ComicVine answered, and it would answer the same again.
    """
    from comicarr.app.acquisition.runs import RunLedger

    try:
        return RunLedger(db.get_engine()).failing_entities("refresh", REFRESH_TRIES, apart_from="comicvine_")
    except Exception as e:
        logger.warn("[BACKFILL-UPDATE] Could not read which refreshes failed: %s" % e)
        return set()


def run_scheduled_refresh(calledfrom=None, sched=False):

    started = time.time()
    last_date = None
    last_run = None

    chk_time = db.select_one(
        select(
            jobhistory.c.prev_run_datetime,
            jobhistory.c.last_run_completed,
            jobhistory.c.last_date,
            jobhistory.c.prev_run_timestamp,
            jobhistory.c.last_success_timestamp,
            jobhistory.c.last_failure_timestamp,
        ).where(jobhistory.c.JobName == "DB Updater")
    )

    last_runtimestamp = None
    if chk_time:
        last_run = _stored_epoch(chk_time["last_date"])
        last_date = _utc_text(chk_time["prev_run_datetime"])
        if (chk_time["last_failure_timestamp"] or 0) <= (chk_time["last_success_timestamp"] or 0):
            last_runtimestamp = chk_time["prev_run_timestamp"]
    elif runtime.current().db_backfill is True:
        ld = datetime.datetime.today()
        lastrun = ld - datetime.timedelta(weeks=runtime.current().config.BACKFILL_LENGTH)
        last_date = datetime.datetime.strftime(lastrun, "%Y-%m-%d %H:%M:%S")
        logger.info(
            "[BACKFILL-UPDATE][%s weeks] Setting backfill date to : %s. Anything that has "
            " been updated since this date will get refreshed. Let's GoOoo"
            % (runtime.current().config.BACKFILL_LENGTH, last_date)
        )

    if last_runtimestamp is not None and not runtime.current().db_backfill and started < last_runtimestamp + 900:
        logger.info("[BACKFILL-UPDATE] Update ran < 15 minutes ago. Not running.")
        return
    if last_run is not None:
        last_date = datetime.datetime.strftime(datetime.datetime.utcfromtimestamp(last_run), "%Y-%m-%d %H:%M:%S")
    elif last_date is None:
        # The first run. Each series was read when it was added.
        since = datetime.datetime.utcfromtimestamp(started - 86400)
        last_date = datetime.datetime.strftime(since, "%Y-%m-%d %H:%M:%S")

    job_history.job_management(job="DB Updater", current_run=common_dates.utctimestamp(), status="Running")
    runtime.current().updater_status = "Running"

    logger.info("[BACKFILL-UPDATE] last date set to : %s" % last_date)

    try:
        update_list = cv.getComic(comicid=None, rtype="db_updater", dateinfo=last_date)
    except Exception as e:
        logger.error("[BACKFILL-UPDATE] %s" % traceback.format_exc())
        return _updater_failed("The changes could not be read: %s." % type(e).__name__)
    if not update_list:
        return _updater_failed("ComicVine gave no usable answer. The server log has the reason.")

    if update_list["count"] == 0:
        logger.info("[BACKFILL-UPDATE] Nothing new has been posted to any series in your watchlist")
        db.upsert("jobhistory", {"last_date": started}, {"JobName": "DB Updater"})
        runtime.current().db_backfill = False
        job_history.job_management(job="DB Updater", last_run_completed=common_dates.utctimestamp(), status="Waiting")
        runtime.current().updater_status = "Waiting"
        return

    set_the_bar = False

    if update_list["totalcount"] >= 1500 or not update_list.get("complete", True):
        # Only the oldest changes were read. The next run goes on after them.
        set_the_bar = True
        if runtime.current().db_backfill is False:
            logger.info(
                "[BACKFILL-UPDATE] %s items returned since last CV update run. Will run every"
                " %s minutes grabbing the next 1500 results each time"
                % (update_list["totalcount"], runtime.current().config.BACKFILL_TIMESPAN)
            )
            runtime.current().db_backfill = True

    library = {}

    if runtime.current().config.ANNUALS_ON is True:
        ann_stmt = (
            select(
                comics.c.ComicName,
                comics.c.ComicID,
                comics.c.ComicYear,
                annuals.c.ReleaseComicID,
                comics.c.Status,
                comics.c.LastUpdated,
                comics.c.Total,
            )
            .select_from(comics.outerjoin(annuals, comics.c.ComicID == annuals.c.ComicID))
            .order_by(comics.c.ComicID)
        )
        list_rows = series_queries.first_row_per_series(db.select_all(ann_stmt))
    else:
        list_rows = db.select_all(
            select(
                comics.c.ComicName,
                comics.c.ComicID,
                comics.c.Status,
                comics.c.ComicYear,
                comics.c.LastUpdated,
                comics.c.Total,
            ).order_by(comics.c.ComicID)
        )

    failed_before = _failed_refreshes()
    prev_failed_updates = []
    popthecheck = []
    for row in list_rows:
        try:
            comicvine_id = int(row["ComicID"])
        except (TypeError, ValueError):
            logger.fdebug(
                "[BACKFILL-UPDATE] Skipping non-ComicVine series id %s during ComicVine update" % row["ComicID"]
            )
            continue

        if row["ComicName"] is None and runtime.current().config.ANNUALS_ON:
            logger.fdebug("Popping the check for: %s" % row["ComicID"])
            popthecheck.append(
                {"comicid": row["ComicID"], "comicname": row["ComicName"], "seriesyear": row["ComicYear"]}
            )
            continue
        elif not row["LastUpdated"] and all(
            ["ComicID" not in row["ComicName"], row["Status"] != "Loading", row["ComicName"] is not None]
        ):
            prev_failed_updates.append(
                {"comicid": comicvine_id, "comicname": row["ComicName"], "seriesyear": row["ComicYear"]}
            )
        else:
            try:
                tm = datetime.datetime.strptime(row["LastUpdated"], "%Y-%m-%d %H:%M:%S")
            except Exception:
                prev_failed_updates.append(
                    {"comicid": comicvine_id, "comicname": row["ComicName"], "seriesyear": row["ComicYear"]}
                )
            else:
                library[comicvine_id] = {
                    "comicid": comicvine_id,
                    "status": row["Status"],
                    "comicname": row["ComicName"],
                    "seriesyear": row["ComicYear"],
                    "lastupdated": time.mktime(tm.timetuple()),  # stored in local time
                    "total": row["Total"],
                }
                left = series_queries.is_left_on_loading(row["ComicID"], row["Status"])
                if left or str(row["ComicID"]) in failed_before:
                    prev_failed_updates.append(
                        {"comicid": comicvine_id, "comicname": row["ComicName"], "seriesyear": row["ComicYear"]}
                    )

    if len(popthecheck) > 0:
        logger.fdebug("doing the popcheck")
        for pc in popthecheck:
            pc_row = db.select_one(
                select(annuals.c.ComicName, annuals.c.ComicID, annuals.c.Status).where(
                    (annuals.c.ReleaseComicID == pc["comicid"]) & (annuals.c.ComicName != None)  # noqa: E711
                )
            )
            if not pc_row:
                prev_failed_updates.append(
                    {"comicid": int(pc["comicid"]), "comicname": pc["comicname"], "seriesyear": pc["seriesyear"]}
                )
                continue

    if runtime.current().config.ANNUALS_ON is True:
        # A changed annual is read again with the series it belongs to.
        for row in db.select_all(
            select(annuals.c.ReleaseComicID, annuals.c.ComicID).where(annuals.c.Deleted != 1).distinct()
        ):
            release_id, comicid = str(row["ReleaseComicID"] or ""), str(row["ComicID"] or "")
            if release_id.isdecimal() and comicid.isdecimal() and int(comicid) in library:
                library.setdefault(int(release_id), library[int(comicid)])

    to_check = []
    loaddate_stamp = None
    cntr = int(update_list["count"])
    checked = set()
    for x in update_list["results"]:
        try:
            changed_at = cv.updated_at(x["last_updated"])
            series = library.get(x["comicid"]["id"])
        except Exception:
            logger.fdebug(
                "[BACKFILL-UPDATE] Unable to properly determine item [%s] due to invalid CV entry"
                " - ignoring (this should be fine)" % (x,)
            )
            continue
        if set_the_bar:
            loaddate_stamp = changed_at
        if series and series["lastupdated"] < changed_at and series["comicid"] not in checked:
            checked.add(series["comicid"])
            to_check.append({key: series[key] for key in ("comicid", "comicname", "seriesyear")})

    if len(to_check) > 0:
        logger.info("[BACKFILL-UPDATE] [%s] series to update: %s" % (len(to_check), to_check))
    if len(prev_failed_updates) > 0:
        logger.info(
            "[BACKFILL-UPDATE] [%s] series need to be updated due to previous"
            " failures: %s" % (len(prev_failed_updates), prev_failed_updates)
        )
        to_check += [x for x in prev_failed_updates if x["comicid"] not in checked]
    else:
        logger.info("[BACKFILL-UPDATE] No previous failures on updates detected (checked against %s items)" % (cntr))

    logger.info("[BACKFILL-UPDATE] Setting last update date to: %s" % loaddate_stamp)

    watch = []
    for x in to_check:
        if not refresh_is_queued(x["comicid"]):
            watch.append({"comicid": x["comicid"], "comicname": x["comicname"], "seriesyear": x["seriesyear"]})

    if len(watch) > 0:
        logger.info("[SHIZZLE-WHIZZLE] Now queueing to refresh %s series" % (len(watch)))
        try:
            add.refresh_series(watch)
        except Exception:
            pass

    # Without a place to go on from, everything up to the start of this run was read.
    next_from = started if loaddate_stamp is None else loaddate_stamp
    db.upsert("jobhistory", {"last_date": next_from}, {"JobName": "DB Updater"})
    if loaddate_stamp is not None:
        logger.info(
            "[BACKFILL-UPDATE] [%s/%s] Setting last date update point temporarily to %s [%s]"
            % (
                update_list["count"],
                update_list["totalcount"],
                datetime.datetime.strftime(datetime.datetime.utcfromtimestamp(loaddate_stamp), "%Y-%m-%d %H:%M:%S"),
                loaddate_stamp,
            )
        )

    job_history.job_management(job="DB Updater", last_run_completed=common_dates.utctimestamp(), status="Waiting")
    runtime.current().updater_status = "Waiting"

    if runtime.current().db_backfill is True and loaddate_stamp is None:
        runtime.current().db_backfill = False
    return
