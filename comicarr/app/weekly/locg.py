#  Copyright (C) 2012–2024 Mylar3 contributors
#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#  Originally based on Mylar3 (https://github.com/mylar3/mylar3).
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Comicarr is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Comicarr.  If not, see <http://www.gnu.org/licenses/>.

import datetime
import re
from email.utils import parsedate_to_datetime

import requests
from sqlalchemy import bindparam, delete, insert, select, update

from comicarr.app.common.series_names import dynamic_series_key
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import weekly
from comicarr.app.search.service import ignored_publisher_check

CLOUDFLARE_ORIGIN_ERRORS = {
    "520": "returned an unknown error",
    "521": "is down",
    "522": "timed out while connecting",
    "523": "is unreachable",
    "524": "timed out while responding",
}

ORIGIN_OUTAGE_CAUSE = "Walksoftly is unreachable. The pull-list source is down upstream."


def _retry_advice(retry_after):
    """Phrase a Retry-After value, which is either delta-seconds or an HTTP date."""
    value = str(retry_after or "").strip()
    if not value:
        return ""
    if value.isdigit():
        return " Upstream asked us to retry in %s seconds." % value
    return " Upstream asked us to retry after %s." % value


def _retry_after_seconds(retry_after):
    """Parse a Retry-After header into whole seconds from now, or None."""
    value = str(retry_after or "").strip()
    if not value:
        return None
    if value.isdigit():
        seconds = int(value)
    else:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
        seconds = int((retry_at - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    return seconds if seconds > 0 else None


def locg(pulldate=None, weeknumber=None, year=None, store=None, timeout=60):
    """Read one week from Walksoftly and hand its rows to ``store``, which is ``store_week`` by default."""
    todaydate = datetime.datetime.today().replace(second=0, microsecond=0)
    if pulldate:
        logger.info("pulldate is : " + str(pulldate))
        if pulldate is None or pulldate == "00000000":
            weeknumber = todaydate.strftime("%U")
        elif "-" in pulldate:
            weektmp = datetime.date(*(int(s) for s in pulldate.split("-")))
            weeknumber = weektmp.strftime("%U")
            weeknumber_new = todaydate.strftime("%U")
            if weeknumber_new > weeknumber:
                weeknumber = weeknumber_new

    else:
        if str(weeknumber).isdigit() and int(weeknumber) <= 52:
            weeknumber = weeknumber
        else:
            logger.warn("Invalid date requested. Aborting pull-list retrieval/update at this time.")
            return {"status": "failure"}

    if year is None:
        year = todaydate.strftime("%Y")

    params = {"week": str(weeknumber), "year": str(year)}

    url = "https://walksoftly.itsaninja.party/newcomics.php"

    try:
        r = requests.get(
            url,
            params=params,
            verify=True,
            headers={
                "User-Agent": runtime.current().user_agent[: runtime.current().user_agent.find("/") + 7]
                + runtime.current().user_agent[runtime.current().user_agent.find("(") + 1]
            },
            timeout=timeout,
        )
    except requests.exceptions.RequestException as e:
        logger.warn("[PULL-LIST] Error encountered retrieving pull-list: %s" % (e,))
        runtime.current().backend_status_ws = "down"
        return {"status": "failure"}

    if str(r.status_code) == "619":
        logger.warn("[%s] No date supplied, or an invalid date was provided [%s]" % (r.status_code, pulldate))
        return {"status": "failure"}
    elif str(r.status_code) in CLOUDFLARE_ORIGIN_ERRORS:
        logger.warn(
            "[%s] Walksoftly %s, so it is currently unreachable. Data shown may be stale until it comes back online.%s"
            % (
                r.status_code,
                CLOUDFLARE_ORIGIN_ERRORS[str(r.status_code)],
                _retry_advice(r.headers.get("Retry-After")),
            )
        )
        runtime.current().backend_status_ws = "down"
        failure = {
            "status": "failure",
            "origin_error": True,
            "cause": ORIGIN_OUTAGE_CAUSE,
        }
        retry_after = _retry_after_seconds(r.headers.get("Retry-After"))
        if retry_after is not None:
            failure["retry_after"] = retry_after
        return failure
    elif str(r.status_code) == "999" or str(r.status_code) == "111":
        logger.warn(
            "[%s] Unable to retrieve data from site - this is a site.specific issue [%s]" % (r.status_code, pulldate)
        )
        runtime.current().backend_status_ws = "down"
        return {"status": "failure"}
    elif str(r.status_code) == "200":
        try:
            data = r.json()
            pull = [_release(x) for x in data if not ignored_publisher_check(x["publisher"])]
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            cause = "The release list for week %s, %s cannot be read: %s" % (weeknumber, year, type(e).__name__)
            logger.warn("[PULL-LIST] %s %s" % (cause, e))
            runtime.current().backend_status_ws = "down"
            return {"status": "failure", "unreadable": cause}

        runtime.current().backend_status_ws = "up"

        logger.info("[WEEKLY-PULL] There are %s issues for week %s, %s" % (len(data), weeknumber, year))

        if len(pull) == 0:
            logger.warn(
                "[PULL-LIST] Weekly pull for week %s, %s has no data. This is probably a back-end related error of some kind."
                % (weeknumber, year)
            )
            return {"status": "failure"}

        (store or store_week)(pull, weeknumber, year)

        return {"status": "success", "count": len(data), "weeknumber": weeknumber, "year": year}

    else:
        if str(r.status_code) == "666":
            logger.warn("[%s] The error returned is: %s" % (r.status_code, r.headers))
            return {"status": "update_required"}
        else:
            logger.warn("[%s] The error returned is: %s" % (r.status_code, r.headers))
            return {"status": "failure"}


def _release(x):
    """One listed release as a pull-list record. Raises when it has no name or number, or a field is missing."""
    if not isinstance(x["series"], str) or not isinstance(x["issue"], str):
        raise TypeError("a release without a name or number: %s" % (x,))
    return {
        "series": x["series"],
        "alias": x["alias"],
        "issue": x["issue"],
        "publisher": x["publisher"],
        "shipdate": x["shipdate"],
        "coverdate": x["coverdate"],
        "comicid": x["comicid"],
        "issueid": x["issueid"],
        "weeknumber": x["weeknumber"],
        "annuallink": x["link"],
        "year": x["year"],
        "volume": x["volume"],
        "seriesyear": x["seriesyear"],
        "format": x["type"],
    }


def _row(x):
    """One release as the saved row's values and its name and number."""
    comicid = None
    issueid = None
    comicname = x["series"]
    if x["comicid"] is not None:
        comicid = x["comicid"]
    if x["issueid"] is not None:
        issueid = x["issueid"]

    dynamic_name = dynamic_series_key(comicname)

    controlValueDict = {"DynamicName": dynamic_name, "ISSUE": re.sub("#", "", x["issue"]).strip()}

    newValueDict = {
        "SHIPDATE": x["shipdate"],
        "PUBLISHER": x["publisher"],
        "STATUS": "Skipped",
        "COMIC": comicname,
        "ComicID": comicid,
        "IssueID": issueid,
        "weeknumber": x["weeknumber"],
        "annuallink": x["annuallink"],
        "year": x["year"],
        "volume": x["volume"],
        "seriesyear": x["seriesyear"],
        "format": x["format"],
    }
    return newValueDict, controlValueDict


def store_week(pull, weeknumber, year):
    """Replace the saved pull list for one week with ``pull``, all or nothing.

    Every pull-list source hands its rows to this, in the record shape
    ``locg()`` builds from Walksoftly, so the ``weekly`` table and everything
    reading it stay source-agnostic.

    Releases adds a series by the rowid it was shown. So a release that stays on
    the list keeps its row, and a new one does not get the rowid of one that goes
    in the same call. SQLite can give the highest rowid again in a later call.
    """
    from comicarr.app.core.tables import metadata as table_metadata

    todaydate = datetime.datetime.today().replace(second=0, microsecond=0)
    table_metadata.create_all(db.get_engine(), tables=[weekly], checkfirst=True)

    rows = []
    for values, name in map(_row, pull):
        ids = {key: values.pop(key) for key in ("ComicID", "IssueID")}
        rows.append(({**values, **name}, ids))
    listed = {tuple(map(str, ids.values())) for _, ids in rows if all(ids.values())}

    def work(conn):
        saved = conn.execute(
            select(weekly.c.rowid, weekly.c.ComicID, weekly.c.IssueID).where(
                weekly.c.weeknumber == str(int(weeknumber)), weekly.c.year == str(int(year))
            )
        ).all()
        # Only some databases match a row by an empty id, so it goes first and comes back as a new one.
        empty = [rowid for rowid, *ids in saved if "" in ids]
        unlisted = [rowid for rowid, *ids in saved if "" not in ids and tuple(ids) not in listed]
        conn.execute(delete(weekly).where(weekly.c.rowid.in_(empty)))
        db.upsert_many_conn(conn, "weekly", rows)
        conn.execute(delete(weekly).where(weekly.c.rowid.in_(unlisted)))

    logger.info("Re-creating pullist to ensure everything's fresh.")
    db.run_transaction(work)

    logger.info("[PULL-LIST] Successfully populated pull-list into Comicarr for week %s of %s" % (weeknumber, year))
    pull_refresh = todaydate.strftime("%Y-%m-%d %H:%M:%S")
    runtime.current().config.writeconfig(values={"pull_refresh": pull_refresh})


def update_week(pull, weeknumber, year, this_week):
    """Bring the saved list of a week that has not begun up to date, all or nothing.

    ``store_week`` gives every row a new rowid, and Releases adds a series by the rowid it was shown. Here a
    release keeps its row. Rows that are not listed any more go, unless the list is shorter than the saved
    one: then it may be incomplete. An issue saved for ``this_week``, as (year, week), or before stays there,
    because the pull job reads those weeks more often.
    """
    week, year = str(int(weeknumber)), str(int(year))
    listed = {}
    for position, x in enumerate(pull):
        values, name = _row(x)
        if (str(values["weeknumber"]), str(values["year"])) == (week, year):
            listed[str(values["IssueID"] or "") or position] = {**values, **name, "weeknumber": week, "year": year}

    def work(conn):
        rows = select(weekly)
        saved = conn.execute(rows.where(weekly.c.weeknumber == week, weekly.c.year == year)).mappings()
        saved = {row["rowid"]: row for row in saved}
        same_issue = conn.execute(rows.where(weekly.c.IssueID.in_([key for key in listed if isinstance(key, str)])))
        by_issue = {row["IssueID"]: row for row in same_issue.mappings()}
        unlisted = dict(saved)
        changed, unmatched, new = [], [], []
        for key, row in listed.items():
            held = by_issue.get(key)
            if held is None:
                unmatched.append(row)
            elif unlisted.pop(held["rowid"], None) or _week_of(held) > this_week:
                changed.append((held, row))
        for row in unmatched:
            held = next((other for other in unlisted.values() if _same_release(other, row)), None)
            if held is None:
                new.append(row)
            else:
                del unlisted[held["rowid"]]
                changed.append((held, row))

        if changed:
            values = [
                {**row, **{key: row[key] or held[key] for key in ("ComicID", "IssueID")}, "held": held["rowid"]}
                for held, row in changed
            ]
            conn.execute(update(weekly).where(weekly.c.rowid == bindparam("held")), values)
        if new:
            conn.execute(insert(weekly), new)
        if unlisted and len(listed) >= len(saved):
            conn.execute(delete(weekly).where(weekly.c.rowid.in_(list(unlisted))))
        return len(new)

    if listed:
        added = db.run_transaction(work)
        logger.info("[PULL-LIST] Read week %s of %s again: %s new releases" % (week, year, added))


def _week_of(row):
    return int(row["year"] or 0), int(row["weeknumber"] or 0)


def _same_release(saved, listed):
    """Whether two rows of one week agree on name and number, and on each id that both have."""
    return all(saved[key] == listed[key] for key in ("DynamicName", "ISSUE")) and all(
        not saved[key] or not listed[key] or str(saved[key]) == str(listed[key]) for key in ("ComicID", "IssueID")
    )
