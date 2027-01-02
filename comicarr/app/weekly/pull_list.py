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


import csv
import datetime
import json
import os
import re
import shutil
import sys
import time
import traceback

import sqlalchemy
from sqlalchemy import and_, delete, func, null, or_, select, text, update

import comicarr
from comicarr.app.common import configured as configured
from comicarr.app.common import dates as common_dates
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, comics, futureupcoming, issues, weekly
from comicarr.app.core.workers import queued_series
from comicarr.app.library import directories
from comicarr.app.search import mb
from comicarr.app.search import service as search_service
from comicarr.app.series import add_workers, comic_add, watchlist_refresh
from comicarr.app.series import service as series_service
from comicarr.app.storyarcs import readinglist
from comicarr.app.weekly import locg, watchlist_match


def _weekly_pull_result(status, retry_hint=None, origin_error=False, cause=None, source=None):
    result = {"status": status}
    if retry_hint:
        result["retry_after"] = retry_hint
    if origin_error:
        result["origin_error"] = True
    if cause:
        result["cause"] = cause
    if source:
        result["source"] = source
    return result


def _pull_from_backup(weeknumber, year):
    """Fill one week from Metron or ComicVine after Walksoftly failed for it (#919)."""
    from comicarr.app.weekly import fallback

    try:
        midweek = configured.weekly_info(weeknumber, year)["midweek"]
        result = fallback.pull_week(weeknumber, year, midweek)
    except Exception as e:
        logger.warn("[PULL-LIST] Backup pull-list fetch for week %s, %s failed: %s" % (weeknumber, year, e))
        return {"status": "failure"}
    if result["status"] == "success":
        logger.info(
            "[PULL-LIST] Walksoftly is unavailable, so the pull list for week %s, %s was filled from %s (%s issues)."
            % (weeknumber, year, result["source"], result["count"])
        )
    else:
        logger.warn(
            "[PULL-LIST] No backup source filled the pull list for week %s, %s: %s"
            % (weeknumber, year, result.get("cause"))
        )
    return result


def _weekly_pull_has_data(weeknumber, year):
    """Return True if the weekly table already holds cached rows for the given week."""
    try:
        stmt = select(weekly.c.SHIPDATE).where(
            and_(
                weekly.c.weeknumber == str(int(weeknumber)),
                weekly.c.year == str(int(year)),
            )
        )
        return db.select_one(stmt) is not None
    except Exception as e:
        logger.warn("[PULL-LIST] Unable to check for cached pull-list data: %s" % e)
        return False


def _watched_releases(weeknumber, year):
    """The week's rows that could belong to a watched series or annual, one per name.

    One row can match several series, and a name several rows. The lowest one
    stands for the name, so every database gives the same answer.
    """

    def released(watched, series_year, publisher, belongs):
        return (
            select(
                weekly.c.ComicID.label("comicid"),
                func.coalesce(weekly.c.COMIC, watched.c.ComicName).label("ComicName"),
                series_year.label("SeriesYear"),
                weekly.c.rowid.label("rowid"),
                weekly.c.ISSUE.label("issue"),
                weekly.c.IssueID.label("issueid"),
                publisher.label("ComicPublisher"),
                weekly.c.weeknumber,
                weekly.c.SHIPDATE.label("shipdate"),
                weekly.c.DynamicName.label("dynamicname"),
                weekly.c.annuallink,
                weekly.c.format,
            )
            .select_from(weekly.join(watched, belongs))
            .where(weekly.c.weeknumber == str(int(weeknumber)), weekly.c.year == str(year))
        )

    rows = db.select_all(released(annuals, null(), null(), annuals.c.ReleaseComicID == weekly.c.ComicID))
    rows += db.select_all(
        released(
            comics,
            comics.c.ComicYear,
            comics.c.ComicPublisher,
            or_(
                comics.c.ComicID == weekly.c.ComicID,
                comics.c.DynamicComicName == weekly.c.DynamicName,
                weekly.c.annuallink == comics.c.ComicID,
            ),
        )
    )

    def none_first(*values):
        return tuple((value is not None, value or "") for value in values)

    rows.sort(key=lambda row: (none_first(row["comicid"], row["ComicName"], row["SeriesYear"]), row["rowid"]))
    by_name = {}
    for row in rows:
        by_name.setdefault(row["dynamicname"], row)
    return [by_name[name] for name in sorted(by_name, key=none_first)]


def _published_now(published):
    """Whether a series' publication run still includes this year.

    ``ComicPublished`` is blank for series whose metadata never loaded. One
    blank row used to raise TypeError and abort the whole weekly pull check,
    so no series on the watchlist got its new issues added.
    """
    published = published or ""
    return "Present" in published or common_dates.now()[:4] in published


def _is_comicvine_id(value):
    """Whether ``value`` is a ComicVine id. Followed manga have ids such as ``md-<uuid>``."""
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _latest_issue_date(latestdate):
    """The series' latest issue date, or None when it cannot be read.

    Accepts ``YYYY-MM-DD``, ``YYYY-MM`` (day defaults to 01) and the old
    two-digit ``YY-MM`` form. Manga and never-refreshed series carry values
    like ``Unknown-Unknow-01`` or nothing at all.
    """
    latestdate = str(latestdate or "")
    if latestdate[8:] == "":
        if "-" in latestdate[:4] and not latestdate.startswith("20"):
            st_date = latestdate.find("-")
            latestdate = "20" + latestdate[:st_date] + "-" + latestdate[st_date + 1 :]
        latest_day = "01"
    else:
        latest_day = latestdate[8:]
    try:
        return datetime.date(int(latestdate[:4]), int(latestdate[5:7]), int(latest_day))
    except ValueError:
        return None


def pullit(forcecheck=None, weeknumber=None, year=None):
    if weeknumber is None:
        try:
            pull_date = db.select_one(select(weekly.c.SHIPDATE))
            logger.info("Weekly pull list present - checking if it's up-to-date..")
            if pull_date is None:
                pulldate = "00000000"
            else:
                pulldate = pull_date["SHIPDATE"]
        except sqlalchemy.exc.OperationalError:
            logger.info("Error Retrieving weekly pull list - attempting to adjust")
            with db.get_engine().begin() as conn:
                conn.execute(text("DROP TABLE IF EXISTS weekly"))
                conn.execute(
                    text(
                        "CREATE TABLE IF NOT EXISTS weekly (SHIPDATE TEXT, PUBLISHER TEXT, ISSUE TEXT, COMIC VARCHAR(150), EXTRA TEXT, STATUS TEXT, ComicID TEXT, IssueID TEXT, CV_Last_Update TEXT, DynamicName TEXT, weeknumber TEXT, year TEXT, volume TEXT, seriesyear TEXT, annuallink TEXT, format TEXT, rowid INTEGER PRIMARY KEY)"
                    )
                )
            pulldate = "00000000"
            logger.fdebug("Table re-created, trying to populate")
        except TypeError:
            logger.info("Error Retrieving weekly pull list - attempting to adjust")
            with db.get_engine().begin() as conn:
                conn.execute(text("DROP TABLE IF EXISTS weekly"))
                conn.execute(
                    text(
                        "CREATE TABLE IF NOT EXISTS weekly (SHIPDATE TEXT, PUBLISHER TEXT, ISSUE TEXT, COMIC VARCHAR(150), EXTRA TEXT, STATUS TEXT, ComicID TEXT, IssueID TEXT, CV_Last_Update TEXT, DynamicName TEXT, weeknumber TEXT, year TEXT, volume TEXT, seriesyear TEXT, annuallink TEXT, format TEXT, rowid INTEGER PRIMARY KEY)"
                    )
                )
            pulldate = "00000000"
            logger.fdebug("Table re-created, trying to populate")
    else:
        pulldate = None

    if pulldate is None and weeknumber is None:
        pulldate = "00000000"

    newrl = os.path.join(runtime.current().config.CACHE_DIR, "newreleases.txt")
    runtime.current().pullbyfile = False

    # ALT_PULL is always 2 (config.configure forces it); the PreviewsWorld
    # scraper behind ALT_PULL 1 was removed (ADR-0007, #1404).
    if runtime.current().config.ALT_PULL == 2:
        logger.info("[PULL-LIST] Populating & Loading pull-list data directly from alternate website")
        weekly_info = configured.weekly_info()
        current_weeknumber = weekly_info["weeknumber"]
        retry_hint = None
        origin_error = False
        cause = None
        source = None
        for x in [1, 2]:
            if x == 1:
                if pulldate is not None:
                    weeknumber = weekly_info["weeknumber"]
                    year = weekly_info["year"]

                weeknumber_mod = weekly_info["prev_weeknumber"]
                year_mod = weekly_info["prev_year"]
            else:
                time.sleep(2)
                weeknumber_mod = weeknumber
                year_mod = year

            if all([forcecheck == "yes", x == 1, current_weeknumber != weeknumber]):
                continue

            logger.info(
                "[PULL-LIST] Populating & Loading pull-list data directly from alternate website for specific week of %s, %s"
                % (weeknumber_mod, year_mod)
            )
            chk_locg = locg.locg(weeknumber=weeknumber_mod, year=year_mod)

            if chk_locg["status"] == "up2date":
                logger.info(
                    "[PULL-LIST] Pull-list is already up-to-date with "
                    + str(chk_locg["count"])
                    + "issues. Polling watchlist against it to see if anything is new."
                )
                runtime.current().pullnew = "no"
                new_pullcheck(chk_locg["weeknumber"], chk_locg["year"])
                retry_hint = None
                origin_error = False
                cause = None
            elif chk_locg["status"] == "success":
                logger.info(
                    "[PULL-LIST] Weekly Pull List successfully loaded with " + str(chk_locg["count"]) + " issues."
                )
                new_pullcheck(chk_locg["weeknumber"], chk_locg["year"])
                retry_hint = None
                origin_error = False
                cause = None
            elif chk_locg["status"] == "update_required":
                logger.warn("[PULL-LIST] Your version of Comicarr is not up-to-date. You MUST update before this works")
                return {"status": "failure"}
            else:
                logger.warn(
                    "[PULL-LIST] Unable to retrieve weekly pull-list. Pull list for week %s, %s may be stale."
                    % (weeknumber_mod, year_mod)
                )
                if chk_locg.get("origin_error"):
                    retry_hint = chk_locg.get("retry_after") or retry_hint
                    origin_error = True
                    cause = chk_locg.get("cause") or cause
                else:
                    retry_hint = None
                    origin_error = False
                    cause = chk_locg.get("unreadable")
                # The previous week has settled, so rows already saved for it
                # beat a fresh backup query. The current week is still
                # gaining store dates, so the backup sources are asked first (#919).
                # Not when one odd release spoils the list: a backup that knows few
                # releases would then replace a week that was read hours ago.
                has_saved_rows = _weekly_pull_has_data(weeknumber_mod, year_mod)
                unreadable = chk_locg.get("unreadable")
                if not (has_saved_rows and (x == 1 or unreadable)):
                    fallback = _pull_from_backup(weeknumber_mod, year_mod)
                    if fallback["status"] == "success":
                        source = fallback["source"]
                        new_pullcheck(weeknumber_mod, year_mod)
                        continue
                if has_saved_rows:
                    logger.info(
                        "[PULL-LIST] Falling back to the cached pull-list already stored for week %s, %s."
                        % (weeknumber_mod, year_mod)
                    )
                    runtime.current().pullnew = "no"
                    new_pullcheck(weeknumber_mod, year_mod)
                    if x == 2 and unreadable:
                        # Told, as it may not pass by itself, and the saved list only gets older.
                        return _weekly_pull_result("failure", cause=unreadable)
                    continue
                if x == 1:
                    logger.fdebug(
                        "[PULL-LIST] No cached pull-list for the previous week %s, %s - continuing on to the current week."
                        % (weeknumber_mod, year_mod)
                    )
                    continue
                return _weekly_pull_result("failure", retry_hint=retry_hint, origin_error=origin_error, cause=cause)
        return _weekly_pull_result(
            "success", retry_hint=retry_hint, origin_error=origin_error, cause=cause, source=source
        )

    else:
        logger.info("[PULL-LIST] Populating & Loading pull-list data from file")
        runtime.current().pullbyfile = pull_the_file(newrl)

    if runtime.current().config.ALT_PULL != 2 or runtime.current().pullbyfile is True:
        newfl = os.path.join(runtime.current().config.CACHE_DIR, "Clean-newreleases.txt")

        newtxtfile = open(newfl, "w")

        if check(newrl, "Service Unavailable"):
            logger.info("Retrieval site is offline at the moment.Aborting pull-list update amd will try again later.")
            pullitcheck(forcecheck=forcecheck)
        else:
            pass

        substitutes = os.path.join(runtime.current().data_dir, "substitutes.csv")
        if not os.path.exists(substitutes):
            logger.debug("no substitues.csv file located - not performing substitutions on weekly pull list")
            substitute_check = False
        else:
            substitute_check = True
            shortrep = []
            longrep = []
            with open(substitutes) as f:
                reader = csv.reader(f, delimiter="|")
                for row in reader:
                    if not row[0].startswith("#"):
                        logger.fdebug("Substitutes file read : " + str(row))
                        shortrep.append(row[0])
                        longrep.append(row[1])
            f.close()

        not_these = [
            "PREVIEWS",
            "Shipping",
            "Every Wednesday",
            "Please check with",
            "PREMIER PUBLISHERS",
            "BOOKS",
            "COLLECTIBLES",
            "MCFARLANE TOYS",
            "New Releases",
            "Upcoming Releases",
        ]

        excludes = [
            "2ND PTG",
            "3RD PTG",
            "4TH PTG",
            "5TH PTG",
            "6TH PTG",
            "7TH PTG",
            "8TH PTG",
            "9TH PTG",
            "NEW PTG",
            "POSTER",
            "COMBO PACK",
        ]

        checkit = ["COMICS", "IDW PUBLISHING", "MAGAZINES", "MERCHANDISE"]

        checkit2 = ["DC", "MARVEL", "DARK HORSE", "IMAGE"]
        cmty = ["HC", "TP", "GN", "SC", "ONE SHOT", "PI"]

        specialissues = {"au", "ai", "inh", "now", "mu", "deaths"}

        pub = "COMICS"
        prevcomic = ""
        previssue = ""

        for i in open(newrl):
            if not i.strip():
                continue
            if "MAGAZINES" in i:
                break
            if "MERCHANDISE" in i:
                break
            for nono in not_these:
                if nono in i:
                    if i.startswith("Shipping") or i.startswith("New Releases") or i.startswith("Upcoming Releases"):
                        shipdatechk = i.split()
                        if i.startswith("Shipping"):
                            shipdate = shipdatechk[1]
                        elif i.startswith("New Releases"):
                            shipdate = shipdatechk[3]
                        elif i.startswith("Upcoming Releases"):
                            shipdate = shipdatechk[3]
                        sdsplit = shipdate.split("/")
                        mo = sdsplit[0]
                        dy = sdsplit[1]
                        if len(mo) == 1:
                            mo = "0" + sdsplit[0]
                        if len(dy) == 1:
                            dy = "0" + sdsplit[1]
                        shipdate = sdsplit[2] + "-" + mo + "-" + dy
                        shipdaterep = shipdate.replace("-", "")
                        pulldate = re.sub("-", "", str(pulldate))
                        logger.fdebug("shipdate: " + str(shipdaterep))
                        logger.fdebug("today: " + str(pulldate))
                        if pulldate == shipdaterep:
                            logger.info("No new pull-list available - will re-check again in 24 hours.")
                            runtime.current().pullnew = "no"
                            return pullitcheck()
                        else:
                            logger.info("Preparing to update to the new listing.")
                    break
            else:
                runtime.current().pullnew = "yes"
                for yesyes in checkit:
                    if yesyes in i:
                        if format(str(yesyes)) == "COMICS":
                            for chkchk in checkit2:
                                flagged = "no"
                                if chkchk in i:
                                    bl = i.split()
                                    blchk = str(bl[0]) + " " + str(bl[1])
                                    if chkchk in blchk:
                                        pub = format(str(chkchk)) + " COMICS"
                                        break
                                else:
                                    if all([i.find("COMICS") < 1, len(i.strip()) == 6]) or ("GRAPHIC NOVELS" in i):
                                        pub = "COMICS"
                                        break
                                    elif i.find("COMICS") > 12:
                                        flagged = "yes"
                                        break
                        else:
                            if all([i.find("COMICS") < 1, len(i.strip()) == 6]) or ("GRAPHIC NOVELS" in i):
                                pub = "COMICS"
                                break
                            else:
                                pub = format(str(yesyes))
                                break
                        if flagged == "no":
                            break
                else:
                    dupefound = "no"
                    if "#" in i:
                        issname = i.split()
                        issnamec = len(issname)
                        n = 0
                        while n < issnamec:
                            if "#" in (issname[n]):
                                if issname[n] == "PI":
                                    issue = "NA"
                                    break

                                x = None
                                try:
                                    x = float(re.sub("#", "", issname[n].strip()))
                                except ValueError:
                                    if any(d in re.sub(r"[^a-zA-Z0-9]", "", issname[n]).strip() for d in specialissues):
                                        issue = issname[n]
                                    else:
                                        logger.fdebug("Comp issue set detected as : " + str(issname[n]) + ". Ignoring.")
                                        issue = "NA"
                                else:
                                    issue = issname[n]

                                if "ongoing" not in issname[n - 1].lower() and "(vu)" not in issname[n - 1].lower():
                                    comicend = n - 1
                                else:
                                    comicend = n - 2
                                break
                            n += 1
                        if issue == "":
                            issue = "NA"
                        comicnm = issname[1]
                        n = 2
                        while n < comicend + 1:
                            comicnm = comicnm + " " + issname[n]
                            n += 1
                        re.sub(r"1 FOR \$1", "", comicnm).strip()
                        try:
                            comicrm = issname[comicend + 2]
                        except Exception:
                            try:
                                comicrm = issname[comicend + 1]
                            except Exception:
                                try:
                                    comicrm = issname[comicend]
                                except Exception:
                                    comicrm = "$"
                        if "$" in comicrm:
                            comicrm = "None"
                        n = comicend + 3
                        while n < issnamec:
                            if "$" in (issname[n]):
                                break
                            comicrm = str(comicrm) + " " + str(issname[n])
                            n += 1

                        issue = re.sub("#", "", issue)
                        dupefound = "no"
                    else:
                        issname = i.split()
                        issnamec = len(issname)
                        n = 1
                        issue = ""
                        while n < issnamec:
                            for cm in cmty:
                                if "ONE" in issue and "SHOT" in issname[n + 1]:
                                    issue = "OS"
                                if cm == (issname[n]):
                                    if issname[n] == "PI":
                                        issue = "NA"
                                        break
                                    issue = issname[n]
                                    comicend = n - 1
                                    break
                            n += 1
                        if issue == "" or issue is None:
                            issue = "NA"
                            comicend = n - 1
                        comicnm = issname[1]
                        n = 2
                        while n < comicend + 1:
                            try:
                                comicnm = comicnm + " " + issname[n]
                            except IndexError:
                                comicnm = comicnm
                                break
                            n += 1
                        if len(issname) <= (comicend + 2):
                            comicrm = "None"
                        else:
                            comicrm = issname[comicend + 2]
                        if "$" in comicrm:
                            comicrm = "None"
                        n = comicend + 3
                        while n < issnamec:
                            if "$" in (issname[n]) or "PI" in (issname[n]):
                                break
                            comicrm = str(comicrm) + " " + str(issname[n])
                            n += 1
                        if "NA" not in issue and issue != "":
                            dupefound = "no"

                    if runtime.current().config.ALT_PULL == 1:
                        if "&amp;" in comicnm:
                            comicnm = re.sub("&amp;", "&", comicnm).strip()
                        if "&amp;" in pub:
                            pub = re.sub("&amp;", "&", pub).strip()
                        if "&amp;" in comicrm:
                            comicrm = re.sub("&amp;", "&", comicrm).strip()

                    if "O/T" in comicnm:
                        comicnm = re.sub("O/T", "OF THE", comicnm)

                    if substitute_check:
                        for repindex, repcheck in enumerate(shortrep):
                            if len(comicnm) >= len(repcheck):
                                if comicnm[: len(repcheck)] == repcheck:
                                    logger.fdebug(
                                        "Switch worked on "
                                        + comicnm
                                        + " replacing "
                                        + str(repcheck)
                                        + " with "
                                        + str(longrep[repindex])
                                    )
                                    comicnm = re.sub(repcheck, longrep[repindex], comicnm)

                    for excl in excludes:
                        if excl in str(comicrm):
                            dupefound = "yes"
                    if prevcomic == str(comicnm) and previssue == str(issue):
                        dupefound = "yes"
                    if (dupefound != "yes") and ("NA" not in str(issue)):
                        newtxtfile.write(
                            str(shipdate)
                            + "\t"
                            + str(pub)
                            + "\t"
                            + str(issue)
                            + "\t"
                            + str(comicnm)
                            + "\t"
                            + str(comicrm)
                            + "\tSkipped"
                            + "\n"
                        )
                    prevcomic = str(comicnm)
                    previssue = str(issue)

        newtxtfile.close()

        if (
            all([pulldate == "00000000", runtime.current().config.ALT_PULL != 2])
            or runtime.current().pullbyfile is True
        ):
            pulldate = shipdate

        try:
            weektmp = datetime.date(*(int(s) for s in pulldate.split("-")))
        except TypeError:
            weektmp = datetime.date.today()

        weeknumber, pull_year = common_dates.current_week(weektmp)

        logger.info("Populating the NEW Weekly Pull list into Comicarr for week " + str(weeknumber))

        with db.get_engine().begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS weekly"))
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS weekly (SHIPDATE, PUBLISHER TEXT, ISSUE TEXT, COMIC VARCHAR(150), EXTRA TEXT, STATUS TEXT, ComicID TEXT, IssueID TEXT, CV_Last_Update TEXT, DynamicName TEXT, weeknumber TEXT, year TEXT, volume TEXT, seriesyear TEXT, annuallink TEXT, format TEXT, rowid INTEGER PRIMARY KEY)"
                )
            )

        csvfile = open(newfl, "rb")
        creader = csv.reader(csvfile, delimiter="\t")
        t = 1

        for row in creader:
            if "MERCHANDISE" in row:
                break
            if "MAGAZINES" in row:
                break
            if "BOOK" in row:
                break
            try:
                cl_d = comicarr.app.library.filechecker.FileChecker()
                cl_dyninfo = cl_d.dynamic_replace(row[3])
                dynamic_name = re.sub(r"[\|\s]", "", cl_dyninfo["mod_seriesname"].lower()).strip()
                controlValueDict = {"COMIC": row[3], "ISSUE": row[2], "EXTRA": row[4]}
                newValueDict = {
                    "SHIPDATE": row[0],
                    "PUBLISHER": row[1],
                    "STATUS": row[5],
                    "COMICID": None,
                    "DYNAMICNAME": dynamic_name,
                    "WEEKNUMBER": int(weeknumber),
                    "YEAR": pull_year,
                }
                db.upsert("weekly", newValueDict, controlValueDict)
            except Exception:
                pass
            t += 1
        csvfile.close()
        os.remove(os.path.join(runtime.current().config.CACHE_DIR, "Clean-newreleases.txt"))
        os.remove(os.path.join(runtime.current().config.CACHE_DIR, "newreleases.txt"))

        logger.info("Weekly Pull List successfully loaded.")

    if runtime.current().config.ALT_PULL != 2 or runtime.current().pullbyfile is True:
        pullitcheck(forcecheck=forcecheck)

    if runtime.current().ai_client is not None:
        try:
            from comicarr.app.ai.pull_list import generate_suggestions

            logger.fdebug("[AI-PULLLIST] Triggering suggestion generation after pull list update")
            generate_suggestions()
        except Exception as e:
            logger.error("[AI-PULLLIST] Failed to generate suggestions after pull: %s" % e)


def pullitcheck(comic1off_name=None, comic1off_id=None, forcecheck=None, futurepull=None, issue=None):
    if futurepull is None:
        logger.info("Checking the Weekly Releases list for comics I'm watching...")
    else:
        logger.info("Checking the Future Releases list for upcoming comics I am watching for...")

    not_t = ["TP", "NA", "HC", "PI"]

    not_c = ["PTG", "COMBO PACK", "(PP #"]

    lines = []
    unlines = []
    pubdate = []
    latestissue = []
    w = 0
    wc = 0
    tot = 0
    watchfnd = []
    watchfndiss = []
    watchfndextra = []

    a_list = []
    b_list = []
    comicid = []

    if comic1off_name is None:
        weeklylist = []
        stmt = select(comics).where(comics.c.Status == "Active")
        comiclist = db.select_all(stmt)
        if comiclist is None:
            pass
        else:
            for weekly_item in comiclist:
                weeklylist.append(
                    {
                        "ComicName": weekly_item["ComicName"],
                        "ComicID": weekly_item["ComicID"],
                        "ComicName_Filesafe": weekly_item["ComicName_Filesafe"],
                        "ComicYear": weekly_item["ComicYear"],
                        "ComicPublisher": weekly_item["ComicPublisher"],
                        "ComicPublished": weekly_item["ComicPublished"],
                        "LatestDate": weekly_item["LatestDate"],
                        "LatestIssue": weekly_item["LatestIssue"],
                        "ForceContinuing": weekly_item["ForceContinuing"],
                        "AlternateSearch": weekly_item["AlternateSearch"],
                        "DynamicName": weekly_item["DynamicComicName"],
                    }
                )

        if len(weeklylist) > 0:
            for week in weeklylist:
                if _published_now(week["ComicPublished"]) or week["ForceContinuing"] == 1:
                    logger.fdebug("ComicName: " + week["ComicName"])
                    latestdate = week["LatestDate"]
                    logger.fdebug("latestdate:  " + str(latestdate))
                    c_date = _latest_issue_date(latestdate)
                    if c_date is None and week["ForceContinuing"] != 1:
                        logger.fdebug("Unreadable latest date %r for %s - skipping." % (latestdate, week["ComicName"]))
                        continue
                    n_date = datetime.date.today()
                    logger.fdebug("c_date : " + str(c_date) + " ... n_date : " + str(n_date))
                    recentchk = (n_date - c_date).days if c_date is not None else 0
                    logger.fdebug("recentchk: " + str(recentchk) + " days")
                    chklimit = series_service.publisher_recency_days(week["ComicPublisher"])
                    logger.fdebug("Check date limit set to : " + str(chklimit))
                    logger.fdebug(" ----- ")
                    if recentchk < int(chklimit) or week["ForceContinuing"] == 1:
                        if week["ForceContinuing"] == 1:
                            logger.fdebug("Forcing Continuing Series enabled for series...")
                        a_list.append(week["ComicName"])
                        b_list.append(week["ComicYear"])
                        comicid.append(week["ComicID"])
                        pubdate.append(week["ComicPublished"])
                        latestissue.append(week["LatestIssue"])
                        lines.append(a_list[w].strip())
                        unlines.append(a_list[w].strip())
                        w += 1

                        Altload = search_service.LoadAlternateSearchNames(week["AlternateSearch"], week["ComicID"])
                        if Altload == "no results":
                            pass
                        else:
                            wc = 0
                            alt_cid = Altload["ComicID"]
                            n = 0
                            iscnt = Altload["Count"]
                            while n <= iscnt:
                                try:
                                    altval = Altload["AlternateName"][n]
                                except IndexError:
                                    break
                                cleanedname = altval["AlternateName"]
                                a_list.append(altval["AlternateName"])
                                b_list.append(week["ComicYear"])
                                comicid.append(alt_cid)
                                pubdate.append(week["ComicPublished"])
                                latestissue.append(week["LatestIssue"])
                                lines.append(a_list[w + wc].strip())
                                unlines.append(a_list[w + wc].strip())
                                logger.fdebug("loading in Alternate name for " + str(cleanedname))
                                n += 1
                                wc += 1
                            w += wc

                    else:
                        logger.fdebug("Determined to not be a Continuing series at this time.")
    else:
        logger.fdebug("This is a one-off for " + comic1off_name + " [ latest issue: " + str(issue) + " ]")
        lines.append(comic1off_name.strip())
        unlines.append(comic1off_name.strip())
        comicid.append(comic1off_id)
        latestissue.append(issue)
        w = 1

    if w >= 1:
        cnt = int(w - 1)
        int(w - 1)
        otot = 0

        logger.fdebug("You are watching for: " + str(w) + " comics")
        if w > 0:
            while cnt > -1:
                latestiss = latestissue[cnt]
                if runtime.current().config.ALT_PULL != 2:
                    lines[cnt] = lines[cnt].upper()
                logger.fdebug("looking for : " + lines[cnt])
                cl_d = comicarr.app.library.filechecker.FileChecker()
                cl_dyninfo = cl_d.dynamic_replace(lines[cnt])
                dynamic_name = re.sub(r"[\|\s]", "", cl_dyninfo["mod_seriesname"].lower()).strip()
                sqlsearch = "%" + dynamic_name + "%"
                logger.fdebug("searchsql: " + sqlsearch)
                if futurepull is None:
                    stmt = select(
                        weekly.c.PUBLISHER,
                        weekly.c.ISSUE,
                        weekly.c.COMIC,
                        weekly.c.EXTRA,
                        weekly.c.SHIPDATE,
                        weekly.c.DynamicName,
                    ).where(weekly.c.DynamicName.ilike(sqlsearch))
                    weekly_results = db.select_all(stmt)
                else:
                    with db.get_engine().connect() as conn:
                        result = conn.execute(
                            text(
                                "SELECT PUBLISHER, ISSUE, COMIC, EXTRA, SHIPDATE FROM future WHERE COMIC LIKE :search COLLATE NOCASE"
                            ),
                            {"search": sqlsearch},
                        )
                        weekly_results = [dict(row._mapping) for row in result]
                for week in weekly_results:
                    try:
                        if week is None:
                            break
                        for nono in not_t:
                            if nono in week["PUBLISHER"]:
                                continue
                            if nono in week["ISSUE"]:
                                continue
                        for nothere in not_c:
                            if week["EXTRA"] is not None:
                                if nothere in week["EXTRA"]:
                                    continue

                        comicnm = week["COMIC"]
                        dyn_comicnm = week["DynamicName"]
                        dyn_watchnm = dynamic_name
                        logger.fdebug("comparing" + comicnm + "..to.." + unlines[cnt].upper())
                        watchcomic = unlines[cnt]

                        logger.fdebug("watchcomic : " + watchcomic)
                        logger.fdebug("comicnm : " + comicnm)

                        if dyn_comicnm == dyn_watchnm:
                            if runtime.current().config.ANNUALS_ON:
                                if "annual" in watchcomic.lower() and "annual" not in comicnm.lower():
                                    logger.fdebug(
                                        "Annual detected in issue, but annuals are not enabled and no series match in wachlist."
                                    )
                                    continue
                                else:
                                    pass
                            else:
                                if ("annual" in comicnm.lower() and "annual" not in watchcomic.lower()) or (
                                    "annual" in watchcomic.lower() and "annual" not in comicnm.lower()
                                ):
                                    logger.fdebug(
                                        "Annual detected in issue, but annuals are not enabled and no series match in wachlist."
                                    )
                                    continue
                                else:
                                    pass
                            logger.fdebug("matched on:" + comicnm + "..." + watchcomic.upper())
                            watchcomic = unlines[cnt]
                        else:
                            continue

                        if ("NA" not in week["ISSUE"]) and ("HC" not in week["ISSUE"]):
                            if week["EXTRA"] is not None and any(
                                ["COMBO PACK" in week["EXTRA"], "2ND PTG" in week["EXTRA"], "3RD PTG" in week["EXTRA"]]
                            ):
                                continue
                            else:
                                pass
                            if futurepull:
                                usedate = datetime.datetime.now().strftime("%Y%m%d")
                            else:
                                usedate = re.sub("[^0-9]", "", week["SHIPDATE"])

                            if "ANNUAL" in comicnm.upper():
                                chktype = "annual"
                            else:
                                chktype = "series"

                            datevalues = loaditup(watchcomic, comicid[cnt], week["ISSUE"], chktype)

                            date_downloaded = None
                            altissuenum = None

                            if datevalues == "no results":
                                if not week["ISSUE"].isdigit() and "." not in week["ISSUE"]:
                                    altissuenum = re.sub("[^0-9]", "", week["ISSUE"])
                                    logger.fdebug("altissuenum is: " + str(altissuenum))
                                    altvalues = loaditup(watchcomic, comicid[cnt], altissuenum, chktype)
                                    if altvalues == "no results":
                                        logger.fdebug(
                                            "No alternate Issue numbering - something is probably wrong somewhere."
                                        )
                                        continue

                                    validcheck = checkthis(altvalues[0]["issuedate"], altvalues[0]["status"], usedate)
                                    if validcheck is False:
                                        if date_downloaded is None:
                                            continue
                                if chktype == "series":
                                    latest_int = configured.issuedigits(latestiss)
                                    weekiss_int = configured.issuedigits(week["ISSUE"])
                                    logger.fdebug("comparing " + str(latest_int) + " to " + str(weekiss_int))
                                    if (latest_int > weekiss_int) and (latest_int != 0 or weekiss_int != 0):
                                        logger.fdebug(
                                            str(week["ISSUE"])
                                            + " should not be the next issue in THIS volume of the series."
                                        )
                                        logger.fdebug(
                                            "it should be either greater than " + str(latestiss) + " or an issue #0"
                                        )
                                        continue

                            else:
                                logger.fdebug("issuedate:" + str(datevalues[0]["issuedate"]))
                                logger.fdebug("status:" + str(datevalues[0]["status"]))
                                datestatus = datevalues[0]["status"]
                                validcheck = checkthis(datevalues[0]["issuedate"], datestatus, usedate)
                                if validcheck is True:
                                    if datestatus != "Downloaded" and datestatus != "Archived":
                                        pass
                                    else:
                                        logger.fdebug("Issue #" + str(week["ISSUE"]) + " already downloaded.")
                                        date_downloaded = datestatus
                                else:
                                    if date_downloaded is None:
                                        continue

                            otot += 1
                            dontadd = "no"
                            if dontadd == "no":
                                tot += 1
                                if "ANNUAL" in comicnm.upper():
                                    watchfndextra.append("annual")
                                    ComicName = str(unlines[cnt]) + " Annual"
                                else:
                                    ComicName = str(unlines[cnt])
                                    watchfndextra.append("none")
                                watchfnd.append(comicnm)
                                watchfndiss.append(week["ISSUE"])
                                ComicID = comicid[cnt]
                                if not runtime.current().config.CV_ONLY:
                                    ComicIssue = str(watchfndiss[tot - 1] + ".00")
                                else:
                                    ComicIssue = str(watchfndiss[tot - 1])
                                ComicDate = str(week["SHIPDATE"])
                                logger.fdebug(
                                    "Watchlist hit for : " + ComicName + " ISSUE: " + str(watchfndiss[tot - 1])
                                )

                                watchlist_match.latest_update(
                                    ComicID=ComicID, LatestIssue=ComicIssue, LatestDate=ComicDate
                                )
                                statusupdate = watchlist_match.upcoming_update(
                                    ComicID=ComicID,
                                    ComicName=ComicName,
                                    IssueNumber=ComicIssue,
                                    IssueDate=ComicDate,
                                    forcecheck=forcecheck,
                                )

                                try:
                                    if statusupdate is not None:
                                        cstatusid = []
                                        cstatus = statusupdate["Status"]
                                        cstatusid = {
                                            "ComicID": statusupdate["ComicID"],
                                            "IssueID": statusupdate["IssueID"],
                                        }

                                    else:
                                        cstatus = None
                                        cstatusid = None
                                except Exception:
                                    cstatusid = None
                                    cstatus = None

                                this_week, this_year = common_dates.current_week()
                                if date_downloaded is None:
                                    watchlist_match.weekly_update(
                                        ComicName=week["COMIC"],
                                        IssueNumber=ComicIssue,
                                        CStatus=cstatus,
                                        CID=cstatusid,
                                        weeknumber=this_week,
                                        year=this_year,
                                        altissuenumber=altissuenum,
                                    )
                                else:
                                    watchlist_match.weekly_update(
                                        ComicName=week["COMIC"],
                                        IssueNumber=ComicIssue,
                                        CStatus=date_downloaded,
                                        CID=cstatusid,
                                        weeknumber=this_week,
                                        year=this_year,
                                        altissuenumber=altissuenum,
                                    )
                        break

                    except Exception as err:
                        exc_type, exc_value, exc_tb = sys.exc_info()
                        filename, line_num, func_name, err_text = traceback.extract_tb(exc_tb)[-1]
                        tracebackline = traceback.format_exc()

                        except_line = {
                            "exc_type": exc_type,
                            "exc_value": exc_value,
                            "exc_tb": exc_tb,
                            "filename": filename,
                            "line_num": line_num,
                            "func_name": func_name,
                            "err": str(err),
                            "err_text": err_text,
                            "traceback": tracebackline,
                            "comicname": None,
                            "issuenumber": None,
                            "seriesyear": None,
                            "issueid": None,
                            "comicid": None,
                            "mode": None,
                            "booktype": None,
                        }

                        configured.log_that_exception(except_line)

                        logger.exception(tracebackline)
                cnt -= 1

        logger.fdebug("There are " + str(otot) + " comics this week to get!")
        logger.info("Finished checking for comics on my watchlist.")
    return {"status": "success"}


def new_pullcheck(weeknumber, pullyear, comic1off_name=None, comic1off_id=None, forcecheck=None, issue=None):
    # Use the same setting to collect annual IDs, match releases and update their status.
    annuals_on = runtime.current().config.ANNUALS_ON
    watchlist = []
    weeklylist = []
    pullist = series_service.listPull(weeknumber, pullyear)
    if comic1off_name:
        stmt = select(comics).where((comics.c.Status == "Active") & (comics.c.ComicID == comic1off_id))
    else:
        stmt = select(comics).where(comics.c.Status == "Active")
    comiclist = db.select_all(stmt)

    if comiclist is None:
        pass
    else:
        for weekly_item in comiclist:
            watchlist.append(
                {
                    "ComicName": weekly_item["ComicName"],
                    "ComicID": weekly_item["ComicID"],
                    "ComicYear": weekly_item["ComicYear"],
                    "ComicPublisher": weekly_item["ComicPublisher"],
                    "ComicPublished": weekly_item["ComicPublished"],
                    "LatestDate": weekly_item["LatestDate"],
                    "LatestIssue": weekly_item["LatestIssue"],
                    "BookType": weekly_item["Type"],
                    "LastUpdated": weekly_item["LastUpdated"],
                    "ForceContinuing": weekly_item["ForceContinuing"],
                    "AlternateSearch": weekly_item["AlternateSearch"],
                    "DynamicName": weekly_item["DynamicComicName"],
                }
            )

    if len(watchlist) > 0:
        for watch in watchlist:
            # Every pull row is compared by ComicVine id with every series kept here.
            if not _is_comicvine_id(watch["ComicID"]):
                continue
            listit = [pls for pls in pullist if str(pls) == str(watch["ComicID"])]
            if _published_now(watch["ComicPublished"]) or watch["ForceContinuing"] == 1 or len(listit) > 0:
                c_date = _latest_issue_date(watch["LatestDate"])
                if c_date is None:
                    logger.fdebug(
                        "[WALKSOFTLY] Unreadable latest date %r for %s; only a pull-list match can include it."
                        % (watch["LatestDate"], watch["ComicName"])
                    )
                    recentchk = None
                else:
                    recentchk = (datetime.date.today() - c_date).days
                chklimit = series_service.publisher_recency_days(watch["ComicPublisher"])
                is_recent = recentchk is not None and recentchk < int(chklimit)
                if is_recent or watch["ForceContinuing"] == 1 or len(listit) > 0:
                    if watch["ForceContinuing"] == 1:
                        logger.fdebug(
                            "Forcing Continuing Series enabled for %s [%s]" % (watch["ComicName"], watch["ComicID"])
                        )
                    Altload = search_service.LoadAlternateSearchNames(watch["AlternateSearch"], watch["ComicID"])
                    if Altload == "no results" or Altload is None:
                        altnames = None
                    else:
                        altnames = []
                        for alt in Altload["AlternateName"]:
                            altnames.append(alt["AlternateName"])

                    annual_ids = []
                    if annuals_on is True:
                        stmt = select(annuals).where((annuals.c.ComicID == watch["ComicID"]) & (annuals.c.Deleted != 1))
                        for an in db.select_all(stmt) or ():
                            if not _is_comicvine_id(an["ReleaseComicID"]):
                                continue
                            if not any(x for x in annual_ids if x["ComicID"] == an["ReleaseComicID"]):
                                annual_ids.append(
                                    {"ComicID": an["ReleaseComicID"], "ComicName": an["ReleaseComicName"]}
                                )

                    weeklylist.append(
                        {
                            "ComicName": watch["ComicName"],
                            "SeriesYear": watch["ComicYear"],
                            "ComicID": watch["ComicID"],
                            "Booktype": watch["BookType"],
                            "latestIssue": watch["LatestIssue"],
                            "DynamicName": watch["DynamicName"],
                            "LastUpdated": watch["LastUpdated"],
                            "AlternateNames": altnames,
                            "AnnualIDs": annual_ids,
                        }
                    )

    if len(weeklylist) >= 1:
        if not comic1off_id:
            logger.fdebug("[WALKSOFTLY] You are watching for: " + str(len(weeklylist)) + " comics")

        weekly_rows = _watched_releases(weeknumber, pullyear)

        for week in weekly_rows:
            # Reported by the except block below, also when a row fails before they are set.
            comicname = comicid = issueid = None
            try:
                annualidmatch = None
                incomp_cv = False
                idmatch = [
                    x for x in weeklylist if week["comicid"] is not None and int(x["ComicID"]) == int(week["comicid"])
                ]
                if annuals_on is True:
                    annualidmatch = [
                        x
                        for x in weeklylist
                        if week["comicid"] is not None
                        and ([xa for xa in x["AnnualIDs"] if int(xa["ComicID"]) == int(week["comicid"])])
                    ]
                    if not annualidmatch:
                        annual_link = week["annuallink"]
                        if annual_link is not None:
                            try:
                                annual_link = int(annual_link)
                            except ValueError:
                                logger.warn(
                                    "[WEEKLY-PULL] %s #%s has an invalid annuallink value (%s): walksoftly data may be invalid; skipping",
                                    week["ComicName"],
                                    week["issue"],
                                    week["annuallink"],
                                )
                                continue
                        annualidmatch = [
                            x for x in weeklylist if annual_link is not None and (int(x["ComicID"]) == annual_link)
                        ]

                namematch = [ab for ab in weeklylist if ab["DynamicName"] == week["dynamicname"]]
                release_the_id = None
                if any([idmatch, namematch, annualidmatch]):
                    if idmatch and not annualidmatch:
                        if all(
                            [
                                any([idmatch[0]["Booktype"] is None, idmatch[0]["Booktype"] == "Print"]),
                                week["format"] is not None,
                            ]
                        ) and (idmatch[0]["Booktype"] != week["format"]):
                            logger.info(
                                "[WEEKLY-PULL] You have %s (%s) on your watchlist, however the pull is showing %s as being released. Not matching."
                                % (week["ComicName"], idmatch[0]["Booktype"], week["format"])
                            )
                            continue
                        comicname = idmatch[0]["ComicName"].strip()
                        latestiss = idmatch[0]["latestIssue"].strip()
                        comicid = idmatch[0]["ComicID"].strip()
                        lastupdated = idmatch[0]["LastUpdated"]
                        logger.fdebug("[WEEKLY-PULL-ID] Series Match to ID --- " + comicname + " [" + comicid + "]")
                    elif annualidmatch:
                        comicname = week["ComicName"]
                        latestiss = annualidmatch[0]["latestIssue"].strip()
                        lastupdated = annualidmatch[0]["LastUpdated"]
                        try:
                            t_comicid = annualidmatch[0]["AnnualIDs"][0]["ComicID"].strip()
                        except Exception:
                            comicid = annualidmatch[0]["ComicID"]
                            logger.fdebug("[%s] setting comicid to: %s" % (comicname, comicid))
                        else:
                            if annuals_on:
                                t_comicid = None
                                for x in annualidmatch[0]["AnnualIDs"]:
                                    if week["comicid"] == x["ComicID"] and week["annuallink"] is not None:
                                        t_comicid = x["ComicID"].strip()
                                        t_comicname = x["ComicName"]
                                if t_comicid:
                                    comicid = t_comicid
                                    comicname = t_comicname
                            if t_comicid:
                                logger.fdebug(
                                    "[WEEKLY-PULL-ANNUAL] Series Match to ID --- " + comicname + " [" + comicid + "]"
                                )
                            else:
                                if week["annuallink"] is not None:
                                    comicid = week["annuallink"]
                                    release_the_id = week["annuallink"]
                                else:
                                    comicid = week["comicid"]
                    else:
                        latestiss = namematch[0]["latestIssue"].strip()
                        lastupdated = namematch[0]["LastUpdated"]
                        try:
                            diff = int(week["issue"]) - int(latestiss)
                        except ValueError:
                            logger.warn(
                                "[WEEKLY-PULL] Invalid issue number detected. Skipping this entry for the time being."
                            )
                            continue
                        if diff >= 0 and diff < 3:
                            comicname = namematch[0]["ComicName"].strip()
                            comicid = namematch[0]["ComicID"].strip()
                            logger.fdebug(
                                "[WEEKLY-PULL-NAME] Series Match to Name --- " + comicname + " [" + comicid + "]"
                            )
                        else:
                            logger.fdebug(
                                "[WEEKLY-PULL] Series ID:"
                                + namematch[0]["ComicID"]
                                + " not a match based on issue number comparison [LatestIssue:"
                                + latestiss
                                + "][MatchIssue:"
                                + week["issue"]
                                + "]"
                            )
                            continue

                    date_downloaded = None
                    todaydate = datetime.datetime.today()
                    try:
                        ComicDate = str(week["shipdate"])
                    except TypeError:
                        ComicDate = todaydate.strftime("%Y-%m-%d")
                        logger.fdebug(
                            "[WEEKLY-PULL] Invalid Cover date. Forcing to weekly pull date of : " + str(ComicDate)
                        )

                    if week["issueid"] is not None:
                        issueid = week["issueid"]
                        logger.fdebug(
                            "[WEEKLY-PULL] Issue Match to ID --- %s #%s [%s/%s]"
                            % (comicname, week["issue"], comicid, week["issueid"])
                        )
                    else:
                        issueid = None

                        if "annual" in comicname.lower():
                            chktype = "annual"
                        else:
                            chktype = "series"

                        datevalues = loaditup(comicname, comicid, week["issue"], chktype)
                        logger.fdebug("datevalues: " + str(datevalues))

                        usedate = re.sub("[^0-9]", "", ComicDate).strip()
                        if datevalues == "no results":
                            if week["issue"].isdigit() is False and "." not in week["issue"]:
                                altissuenum = re.sub("[^0-9]", "", week["issue"])
                                logger.fdebug("altissuenum is: " + str(altissuenum))
                                altvalues = loaditup(comicname, comicid, altissuenum, chktype)
                                if altvalues == "no results":
                                    logger.fdebug(
                                        "No alternate Issue numbering - something is probably wrong somewhere."
                                    )
                                    continue

                                validcheck = checkthis(altvalues[0]["issuedate"], altvalues[0]["status"], usedate)
                                if altvalues[0]["issuedate"] == "00000000":
                                    incomp_cv = True
                                if validcheck is False:
                                    if date_downloaded is None:
                                        continue
                            if chktype == "series":
                                latest_int = configured.issuedigits(latestiss)
                                weekiss_int = configured.issuedigits(week["issue"])
                                logger.fdebug("comparing " + str(latest_int) + " to " + str(weekiss_int))
                                if (latest_int > weekiss_int) and (latest_int != 0 or weekiss_int != 0):
                                    logger.fdebug(
                                        str(week["issue"])
                                        + " should not be the next issue in THIS volume of the series."
                                    )
                                    logger.fdebug("it should be either greater than " + latestiss + " or an issue #0")
                                    continue
                        else:
                            logger.fdebug("issuedate:" + str(datevalues[0]["issuedate"]))
                            logger.fdebug("status:" + str(datevalues[0]["status"]))
                            datestatus = datevalues[0]["status"]
                            validcheck = checkthis(datevalues[0]["issuedate"], datestatus, usedate)
                            if datevalues[0]["issuedate"] == "00000000":
                                incomp_cv = True
                            if validcheck is True:
                                if datestatus != "Downloaded" and datestatus != "Archived":
                                    pass
                                else:
                                    logger.fdebug("Issue #" + str(week["issue"]) + " already downloaded.")
                                    date_downloaded = datestatus
                            else:
                                if date_downloaded is None:
                                    continue

                    logger.fdebug("Watchlist hit for : " + week["ComicName"] + " #: " + str(week["issue"]))
                    statusupdate = watchlist_match.upcoming_update(
                        ComicID=comicid,
                        ComicName=comicname,
                        IssueNumber=week["issue"],
                        IssueDate=ComicDate,
                        forcecheck=forcecheck,
                        weekinfo={"weeknumber": weeknumber, "year": pullyear},
                        releasecomicid=week["annuallink"],
                    )
                    logger.fdebug("statusupdate: %s" % statusupdate)

                    try:
                        if statusupdate is not None:
                            if statusupdate["Status"] != "incorrect_match":
                                if annuals_on:
                                    watchlist_match.latest_update(
                                        ComicID=statusupdate["ComicID"],
                                        LatestIssue=week["issue"],
                                        LatestDate=ComicDate,
                                        ReleaseComicID=comicid,
                                    )
                                else:
                                    watchlist_match.latest_update(
                                        ComicID=comicid, LatestIssue=week["issue"], LatestDate=ComicDate
                                    )
                    except Exception as e:
                        logger.warn("[Warning] %s" % e)

                    mismatched = False
                    try:
                        if statusupdate is not None:
                            if statusupdate["Status"] == "incorrect_match":
                                mismatched = True
                                cstatusid = None
                                cstatus = None
                                issueid = statusupdate["IssueID"]
                                comicid = statusupdate["ComicID"]
                            else:
                                cstatus = statusupdate["Status"]
                                cstatusid = {"ComicID": statusupdate["ComicID"], "IssueID": statusupdate["IssueID"]}
                        else:
                            cstatus = None
                            cstatusid = None
                    except Exception:
                        cstatusid = None
                        cstatus = None

                    logger.fdebug("date_downloaded: " + str(date_downloaded))
                    controlValue = {"rowid": int(week["rowid"])}
                    if mismatched is False and (annualidmatch or (idmatch and not namematch)):
                        if annualidmatch:
                            newValue = {"ComicID": annualidmatch[0]["ComicID"]}
                        else:
                            newValue = {"ComicID": cstatusid["ComicID"]}

                        newValue["COMIC"] = comicname
                        newValue["ISSUE"] = week["issue"]
                        newValue["weeknumber"] = str(int(weeknumber))
                        newValue["year"] = str(pullyear)

                        if issueid:
                            newValue["IssueID"] = issueid

                    else:
                        newValue = {
                            "ComicID": comicid,
                            "COMIC": week["ComicName"],
                            "ISSUE": week["issue"],
                            "weeknumber": str(int(weeknumber)),
                            "year": str(pullyear),
                        }

                    if not issueid:
                        try:
                            if cstatusid["IssueID"]:
                                newValue["IssueID"] = cstatusid["IssueID"]
                        except Exception:
                            pass

                    if any([date_downloaded, cstatus]):
                        if date_downloaded:
                            cst = date_downloaded
                        else:
                            cst = cstatus
                        newValue["STATUS"] = cst
                    elif mismatched is True:
                        if issueid is not None:
                            newValue["IssueID"] = issueid
                        if comicid is not None:
                            newValue["ComicID"] = comicid
                        if incomp_cv is True:
                            newValue["STATUS"] = "Incomplete"
                        else:
                            newValue["STATUS"] = "Mismatched"
                    else:
                        if runtime.current().config.AUTOWANT_UPCOMING:
                            newValue["STATUS"] = "Wanted"
                        else:
                            newValue["STATUS"] = "Skipped"

                    # An update of this pull row, not an upsert: the row already
                    # exists, and weekly's upsert target is (ComicID, IssueID),
                    # not rowid.
                    with db.get_engine().begin() as conn:
                        conn.execute(update(weekly).where(weekly.c.rowid == controlValue["rowid"]).values(**newValue))

                    if mismatched is False and issueid:
                        logger.fdebug("issue id check passed.")
                        if annualidmatch and annuals_on:
                            isschk = db.select_one(
                                select(annuals).where((annuals.c.IssueID == issueid) & (annuals.c.Deleted != 1))
                            )
                        else:
                            isschk = db.select_one(select(issues).where(issues.c.IssueID == issueid))

                        if isschk is None:
                            isschk = db.select_one(
                                select(annuals).where((annuals.c.IssueID == issueid) & (annuals.c.Deleted != 1))
                            )
                            if isschk is None:
                                logger.fdebug("comicid_before: %s" % comicid)
                                if release_the_id:
                                    comicid = release_the_id
                                logger.fdebug(
                                    "[WEEKLY-PULL] Forcing a refresh of the series to ensure it is current ["
                                    + str(comicid)
                                    + "]."
                                )
                                anncid = None
                                seriesyear = week["SeriesYear"]
                                try:
                                    logger.fdebug("week[comicid]: %s" % week["comicid"])
                                    logger.fdebug("week[comicid]: %s" % annualidmatch[0]["AnnualIDs"][0]["ComicID"])
                                    if all(
                                        [
                                            annuals_on is True,
                                            len(annualidmatch[0]["AnnualIDs"]) == 0,
                                        ]
                                    ) or all(
                                        [
                                            annuals_on is True,
                                            annualidmatch[0]["AnnualIDs"][0]["ComicID"] != week["comicid"],
                                        ]
                                    ):
                                        anncid = week["comicid"]
                                        seriesyear = annualidmatch[0]["SeriesYear"]
                                        logger.fdebug("setting anncid: %s [%s]" % (anncid, seriesyear))
                                except Exception:
                                    pass

                                if anncid is None:
                                    watch = {
                                        "r_mode": "updateissuedata",
                                        "comicid": comicid,
                                        "comicname": comicname,
                                        "seriesyear": seriesyear,
                                        "calledfrom": "weeklycheck",
                                        "serieslast_updated": lastupdated,
                                    }
                                else:
                                    watch = {
                                        "r_mode": "manualannual",
                                        "manual_comicid": anncid,
                                        "comicname": comicname,
                                        "seriesyear": seriesyear,
                                        "comicid": comicid,
                                        "forceadd": True,
                                        "serieslast_updated": lastupdated,
                                    }

                                if not watchlist_refresh.refresh_is_queued(
                                    comicid, "updateissuedata", manual_comicid=anncid
                                ):
                                    logger.info(
                                        "[SHIZZLE-WHIZZLE] Now queueing to refresh : %s (%s)" % (comicname, seriesyear)
                                    )
                                    try:
                                        add_workers.queue_refreshes(watch)
                                    except Exception:
                                        pass

                            else:
                                logger.fdebug("annual issue exists in db already: " + str(issueid))

                        else:
                            logger.fdebug("issue exists in db already: " + str(issueid))
                            if isschk["Status"] == newValue["STATUS"]:
                                pass
                            else:
                                if (
                                    all(
                                        [
                                            isschk["Status"] != "Downloaded",
                                            isschk["Status"] != "Snatched",
                                            isschk["Status"] != "Archived",
                                            isschk["Status"] != "Ignored",
                                            isschk["AcquisitionIntent"] not in ("skipped", "ignored"),
                                        ]
                                    )
                                    and newValue["STATUS"] == "Wanted"
                                ):
                                    newStat = {"Status": "Wanted"}
                                    ctrlStat = {"IssueID": issueid}
                                    if all([annualidmatch, annuals_on]):
                                        db.upsert("annuals", newStat, ctrlStat)
                                    else:
                                        db.upsert("issues", newStat, ctrlStat)
                else:
                    continue

            except Exception as err:
                exc_type, exc_value, exc_tb = sys.exc_info()
                filename, line_num, func_name, err_text = traceback.extract_tb(exc_tb)[-1]
                tracebackline = traceback.format_exc()

                except_line = {
                    "exc_type": exc_type,
                    "exc_value": exc_value,
                    "exc_tb": exc_tb,
                    "filename": filename,
                    "line_num": line_num,
                    "func_name": func_name,
                    "err": str(err),
                    "err_text": err_text,
                    "traceback": tracebackline,
                    "comicname": comicname,
                    "issuenumber": week.get("issue"),
                    "seriesyear": None,
                    "issueid": issueid,
                    "comicid": comicid,
                    "mode": None,
                    "booktype": None,
                }

                configured.log_that_exception(except_line)

                logger.exception(tracebackline)

    if runtime.current().config.AUTO_MASS_ADD is True:
        logger.info(
            "[AUTO-MASS-ADD] Auto Mass-Add enabled and triggered for current week %s, %s.." % (weeknumber, pullyear)
        )
        mass_publishers(publishers=runtime.current().config.MASS_PUBLISHERS, weeknumber=weeknumber, year=pullyear)


def mass_publishers(publishers, weeknumber, year):

    watchlibrary = series_service.listLibrary()
    watch = []

    pub_listing = []
    if type(publishers) == list and len(publishers) == 0:
        publishers = None

    if type(publishers) != list:
        try:
            publishers = json.loads(publishers)
        except Exception:
            try:
                tmp_publishers = json.dumps(publishers)
                publishers = json.loads(tmp_publishers)
            except Exception as e:
                logger.warn("[MASS PUBLISHERS] Unable to convert mass publishers value in current state. Error: %s" % e)
                publishers = None

    if len(publishers) == 0:
        publishers = None

    if publishers is None:
        stmt = select(weekly).where((weekly.c.weeknumber == weeknumber) & (weekly.c.year == year))
        watchlist = db.select_all(stmt)
        mass_publishers = []
    else:
        for pb in publishers:
            pub_listing.append(pb)
        mass_publishers = json.loads(json.dumps(pub_listing))
        stmt = select(weekly).where(
            (weekly.c.weeknumber == weeknumber) & (weekly.c.year == year) & (weekly.c.PUBLISHER.in_(publishers))
        )
        watchlist = db.select_all(stmt)

    runtime.current().config.writeconfig(
        values={
            "mass_publishers": json.dumps(mass_publishers),
            "auto_mass_add": runtime.current().config.AUTO_MASS_ADD,
        }
    )

    if watchlist:
        queued = {item["comicid"] for item in queued_series(runtime.current().add_list)}
        for wt in watchlist:
            if wt["ComicID"] not in watchlibrary and wt["ComicID"] is not None:
                # A series with two issues in this week is on the list twice.
                if str(wt["ComicID"]) not in queued and not add_workers.is_being_added(wt["ComicID"]):
                    if wt["PUBLISHER"] in runtime.current().config.IGNORED_PUBLISHERS:
                        logger.info(
                            "[SHIZZLE-WHIZZLE] %s is in your ignored_publishers list skipping %s either it's a configuration issue or a mismatch in the weekly pull-list"
                            % (wt["PUBLISHER"], wt["COMIC"])
                        )
                        continue
                    watch.append({"comicid": wt["ComicID"], "comicname": wt["COMIC"], "seriesyear": wt["seriesyear"]})
                    queued.add(str(wt["ComicID"]))

    if len(watch) > 0:
        logger.info("[SHIZZLE-WHIZZLE] Now queueing to mass add %s new series to your watchlist" % len(watch))
        try:
            add_workers.queue_series_adds(watch)
        except Exception:
            pass

    return {"series_count": len(watch), "publisher_count": len(pub_listing)}


def check(fname, txt):
    try:
        with open(fname) as dataf:
            return any(txt in line for line in dataf)
    except Exception:
        return None


def loaditup(comicname, comicid, issue, chktype):
    issue_number = configured.issuedigits(issue)
    if chktype == "annual":
        typedisplay = "annual issue"
        logger.fdebug(
            "["
            + comicname
            + "] trying to locate "
            + str(typedisplay)
            + " "
            + str(issue)
            + " to do comparitive issue analysis for pull-list"
        )
        issueload = db.select_one(
            select(annuals).where(
                (annuals.c.ComicID == comicid) & (annuals.c.Int_IssueNumber == issue_number) & (annuals.c.Deleted != 1)
            )
        )
    else:
        typedisplay = "issue"
        logger.fdebug(
            "["
            + comicname
            + "] trying to locate "
            + str(typedisplay)
            + " "
            + str(issue)
            + " to do comparitive issue analysis for pull-list"
        )
        issueload = db.select_one(
            select(issues).where((issues.c.ComicID == comicid) & (issues.c.Int_IssueNumber == issue_number))
        )

    if issueload is None:
        logger.fdebug(
            "No results matched for Issue number - either this is a NEW issue with no data yet, or something is wrong"
        )
        return "no results"

    dataissue = []
    releasedate = issueload["ReleaseDate"]
    storedate = issueload["IssueDate"]
    status = issueload["Status"]

    if releasedate == "0000-00-00":
        logger.fdebug(
            "Store date of 0000-00-00 returned for "
            + str(typedisplay)
            + " # "
            + str(issue)
            + ". Refreshing series to see if valid date present"
        )

    if releasedate is not None and releasedate != "None" and releasedate != "":
        logger.fdebug("Returning Release Date for " + str(typedisplay) + " # " + str(issue) + " of " + str(releasedate))
        thedate = re.sub("[^0-9]", "", releasedate)
    else:
        logger.fdebug(
            "Returning Publication Date for issue " + str(typedisplay) + " # " + str(issue) + " of " + str(storedate)
        )
        if storedate is None and storedate != "None" and storedate != "":
            logger.fdebug("no issue data available - both release date & store date. Returning no results")
            return "no results"
        thedate = re.sub("[^0-9]", "", storedate)

    dataissue.append({"issuedate": thedate, "status": status})

    return dataissue


def checkthis(datecheck, datestatus, usedate):

    logger.fdebug("Now checking date comparison using an issue store date of " + str(datecheck))
    logger.fdebug("Using a compare date (usedate) of " + str(usedate))
    logger.fdebug("Status of " + str(datestatus))

    if datecheck == "00000000":
        logger.fdebug(
            "Issue date retrieved as : "
            + str(datecheck)
            + ". This is unpopulated data on CV, which normally means it's a new issue and is awaiting data population"
        )
        valid_check = True
    else:
        dc = datetime.datetime.strptime(datecheck, "%Y%m%d")
        ud = datetime.datetime.strptime(usedate, "%Y%m%d")

        dc_var_st = dc - datetime.timedelta(days=7)
        dc_var_end = dc + datetime.timedelta(days=7)

        if dc_var_st <= ud <= dc_var_end:
            logger.fdebug("Store Date falls within acceptable range - series MATCH")
            valid_check = True
        else:
            logger.fdebug("The issue date of issue was on " + str(datecheck) + " which is prior to " + str(usedate))
            valid_check = False

    return valid_check


def pull_the_file(newrl):
    import requests

    PULLURL = "https://www.previewsworld.com/shipping/newreleases.txt"
    PULL_AGENT = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/42.0.2311.135 Safari/537.36 Edge/12.246"
    }
    try:
        r = requests.get(PULLURL, verify=True, headers=PULL_AGENT, stream=True, timeout=30)
    except requests.exceptions.RequestException as e:
        logger.warn(e)
        return False

    with open(newrl, "wb") as f:
        for chunk in r.iter_content(chunk_size=1024):
            if chunk:
                f.write(chunk)
                f.flush()

    return True


def weekly_check(comicid, issuenum, file=None, path=None, module=None, issueid=None):

    if module is None:
        module = ""
    module += "[WEEKLY-PULL]"

    if issueid is None:
        chkit = db.select_one(select(weekly).where((weekly.c.ComicID == comicid) & (weekly.c.ISSUE == issuenum)))
    else:
        chkit = db.select_one(select(weekly).where((weekly.c.ComicID == comicid) & (weekly.c.IssueID == issueid)))

    if chkit is None:
        logger.fdebug(
            module
            + " "
            + file
            + " is not on the weekly pull-list or it is a one-off download that is not supported as of yet."
        )
        return

    logger.info(module + " Issue found on weekly pull-list.")

    weekinfo = configured.weekly_info(chkit["weeknumber"], chkit["year"])

    if runtime.current().config.WEEKFOLDER:
        weekly_singlecopy(comicid, issuenum, file, path, weekinfo)
    if runtime.current().config.SEND2READ:
        send2read(comicid, issueid, issuenum, pulldate=chkit["SHIPDATE"], file=file)
    return


def weekly_singlecopy(comicid, issuenum, file, path, weekinfo):

    module = "[WEEKLY-PULL COPY]"
    if runtime.current().config.WEEKFOLDER:
        desdir = weekinfo["week_folder"]
        dircheck = directories.validateAndCreateDirectory(desdir, True, module=module)
        if dircheck:
            pass
        else:
            desdir = runtime.current().config.DESTINATION_DIR

    else:
        desdir = runtime.current().config.GRABBAG_DIR

    desfile = os.path.join(desdir, file)
    srcfile = os.path.join(path)

    try:
        shutil.copy2(srcfile, desfile)
    except IOError:
        logger.error(module + " Could not copy " + str(srcfile) + " to " + str(desfile))
        return

    logger.info(module + " Successfully copied to " + desfile.strip())
    return


def send2read(comicid, issueid, issuenum, pulldate=None, file=None):

    module = "[READLIST]"
    if runtime.current().config.SEND2READ:
        logger.info(
            module + " Send to Reading List enabled for new pulls. Adding to your readlist in the status of 'Added'"
        )
        if issueid is None:
            chkthis = db.select_one(
                select(issues).where(
                    (issues.c.ComicID == comicid) & (issues.c.Int_IssueNumber == configured.issuedigits(issuenum))
                )
            )
            annchk = db.select_one(
                select(annuals).where(
                    (annuals.c.ComicID == comicid)
                    & (annuals.c.Int_IssueNumber == configured.issuedigits(issuenum))
                    & (annuals.c.Deleted != 1)
                )
            )
            if chkthis is None and annchk is None:
                logger.warn(module + " Unable to locate issue within your series watchlist.")
                return
            if chkthis is None:
                issueid = annchk["IssueID"]
            elif annchk is None:
                issueid = chkthis["IssueID"]
            else:
                pullcomp = str(pulldate or "0")[:4]
                isscomp = chkthis["ReleaseDate"][:4]
                anncomp = annchk["ReleaseDate"][:4]
                logger.info(
                    module
                    + " Comparing :"
                    + str(pullcomp)
                    + " to issdate: "
                    + str(isscomp)
                    + " to annyear: "
                    + str(anncomp)
                )
                if int(pullcomp) == int(isscomp) and int(pullcomp) != int(anncomp):
                    issueid = chkthis["IssueID"]
                elif int(pullcomp) == int(anncomp) and int(pullcomp) != int(isscomp):
                    issueid = annchk["IssueID"]
                else:
                    if "annual" in (file or "").lower():
                        issueid = annchk["IssueID"]
                    else:
                        logger.info(
                            module
                            + " Unsure as to the exact issue this is. Not adding to the Reading list at this time."
                        )
                        return
        read = readinglist.Readinglist(IssueID=issueid)
        read.addtoreadlist()
    return


def future_check():

    stmt = select(futureupcoming).where((futureupcoming.c.IssueNumber == "1") | (futureupcoming.c.IssueNumber == "0"))
    chkfuture = db.select_all(stmt)
    if chkfuture is None or len(chkfuture) == 0:
        logger.info("There are not any series on your future-list that I consider to be a NEW series")
    else:
        cflist = []
        for cf in chkfuture:
            cflist.append(
                {
                    "ComicName": cf["ComicName"],
                    "IssueDate": cf["IssueDate"],
                    "IssueNumber": cf["IssueNumber"],
                    "Publisher": cf["Publisher"],
                    "Status": cf["Status"],
                }
            )
        logger.fdebug("cflist: " + str(cflist))
        if len(cflist) == 0:
            logger.info("No series have been marked as being on auto-watch.")
        else:
            logger.info(
                "I will be looking to see if any information has been released for "
                + str(len(cflist))
                + " series that are NEW series"
            )
            search_results = []

            for ser in cflist:
                matched = False
                theissdate = ser["IssueDate"][-4:]
                if not theissdate.startswith("20"):
                    theissdate = ser["IssueDate"][:4]
                logger.info(
                    "looking for new data for "
                    + ser["ComicName"]
                    + "[#"
                    + str(ser["IssueNumber"])
                    + "] ("
                    + str(theissdate)
                    + ")"
                )
                searchresults = mb.findComic(
                    ser["ComicName"], mode="pullseries", issue=ser["IssueNumber"], limityear=theissdate
                )
                if len(searchresults) > 0:
                    if len(searchresults) > 1:
                        logger.info(
                            "More than one result returned - this may have to be a manual add, but I'm going to try to figure it out myself first."
                        )
                    matches = []
                    logger.fdebug("Publisher of series to be added: " + str(ser["Publisher"]))
                    for sr in searchresults:
                        logger.fdebug("Comparing " + sr["name"] + " - to - " + ser["ComicName"])
                        tmpsername = re.sub("['\\*\\^\\%\\$\\#\\@\\!\\/\\,\\.\\:\\(\\)]", "", ser["ComicName"]).strip()
                        tmpsrname = re.sub("['\\*\\^\\%\\$\\#\\@\\!\\/\\,\\.\\:\\(\\)]", "", sr["name"]).strip()
                        tmpsername = re.sub(r"\-", "", tmpsername)
                        if tmpsername.lower().startswith("the "):
                            tmpsername = re.sub("the ", "", tmpsername.lower()).strip()
                        else:
                            tmpsername = re.sub(" the ", "", tmpsername.lower()).strip()
                        tmpsrname = re.sub(r"\-", "", tmpsrname)
                        if tmpsrname.lower().startswith("the "):
                            tmpsrname = re.sub("the ", "", tmpsrname.lower()).strip()
                        else:
                            tmpsrname = re.sub(" the ", "", tmpsrname.lower()).strip()

                        tmpsername = re.sub(" and ", "", tmpsername.lower()).strip()
                        tmpsername = re.sub(" & ", "", tmpsername.lower()).strip()
                        tmpsrname = re.sub(" and ", "", tmpsrname.lower()).strip()
                        tmpsrname = re.sub(" & ", "", tmpsrname.lower()).strip()

                        search_results.append({"name": tmpsrname, "comicid": sr["comicid"]})

                        tmpsername = re.sub(r"\s", "", tmpsername).strip()
                        tmpsrname = re.sub(r"\s", "", tmpsrname).strip()

                        logger.fdebug("Comparing modified names: " + tmpsrname + " - to - " + tmpsername)
                        if tmpsername.lower() == tmpsrname.lower():
                            logger.fdebug("Name matched successful: " + sr["name"])
                            if str(sr["comicyear"]) == str(theissdate):
                                logger.fdebug("Matched to : " + str(theissdate))
                                matches.append(sr)

                    if len(matches) == 1:
                        logger.info(
                            "Narrowed down to one series as a direct match: "
                            + matches[0]["name"]
                            + "["
                            + str(matches[0]["comicid"])
                            + "]"
                        )
                        cid = matches[0]["comicid"]
                        matched = True
                    else:
                        logger.info(
                            "Unable to determine a successful match at this time (this is still a WIP so it will eventually work). Not going to attempt auto-adding at this time."
                        )
                        catch_words = ("the", "and", "&", "to")
                        for pos_match in search_results:
                            logger.info(pos_match)
                            length_match = len(pos_match["name"]) / len(ser["ComicName"])
                            logger.fdebug("length match differential set for an allowance of 20%")
                            logger.fdebug(
                                "actual differential in length between result and series title: "
                                + str((length_match * 100) - 100)
                                + "%"
                            )
                            if ((length_match * 100) - 100) > 20:
                                logger.fdebug(
                                    "there are too many extra words to consider this as match for the given title. Ignoring this result."
                                )
                                continue
                            new_match = pos_match["name"].lower()
                            split_series = ser["ComicName"].lower().split()
                            for cw in catch_words:
                                for x in new_match.split():
                                    if x == cw:
                                        new_match = re.sub(x, "", new_match)

                            split_match = new_match.split()
                            word_match = 0
                            i = 0
                            for ss in split_series:
                                try:
                                    matchword = split_match[i].lower()
                                except Exception:
                                    break

                                if any(x == matchword for x in catch_words):
                                    word_match += 0.5
                                elif any(cw == ss for cw in catch_words):
                                    word_match += 0.5
                                else:
                                    try:
                                        if split_match.index(ss) == split_series.index(ss):
                                            word_match += 1
                                    except ValueError:
                                        break
                                i += 1
                            logger.fdebug("word match score of : " + str(word_match) + " / " + str(len(split_series)))
                            if word_match == len(split_series) or (word_match / len(split_series)) > 80:
                                logger.fdebug(
                                    "["
                                    + pos_match["name"]
                                    + "] considered a match - word matching percentage is greater than 80%. Attempting to auto-add series into watchlist."
                                )
                                cid = pos_match["comicid"]
                                matched = True

                    if matched:
                        chkthewanted = []
                        stmt = select(futureupcoming).where(
                            (futureupcoming.c.ComicName == ser["ComicName"])
                            & (futureupcoming.c.IssueNumber != "1")
                            & (futureupcoming.c.Status == "Wanted")
                        )
                        chkwant = db.select_all(stmt)
                        if chkwant is None or len(chkwant) == 0:
                            logger.info("No extra issues to mark at this time for " + ser["ComicName"])
                        else:
                            for chk in chkwant:
                                chkthewanted.append(
                                    {
                                        "ComicName": chk["ComicName"],
                                        "IssueDate": chk["IssueDate"],
                                        "IssueNumber": chk["IssueNumber"],
                                        "Publisher": chk["Publisher"],
                                        "Status": chk["Status"],
                                    }
                                )

                            logger.info(
                                "Marking "
                                + str(len(chkthewanted))
                                + " additional issues as Wanted from "
                                + ser["ComicName"]
                                + " series as requested."
                            )

                        try:
                            future_check_add(cid, ser, chkthewanted, theissdate)
                        except Exception as e:
                            logger.error(
                                "[FUTURE-CHECK] Unable to auto-add "
                                + ser["ComicName"]
                                + " ("
                                + str(cid)
                                + "): "
                                + str(e)
                            )
                            continue

                    else:
                        logger.info(
                            "No series information available as of yet for "
                            + ser["ComicName"]
                            + "[#"
                            + str(ser["IssueNumber"])
                            + "] ("
                            + str(theissdate)
                            + ")"
                        )
                        continue

            logger.info("Finished attempting to auto-add new series.")
    return


def future_check_add(comicid, serinfo, chkthewanted=None, theissdate=None):
    ser = serinfo
    if theissdate is None:
        theissdate = ser["IssueDate"][-4:]
        if not theissdate.startswith("20"):
            theissdate = ser["IssueDate"][:4]

    latestissueinfo = []
    latestissueinfo.append({"latestdate": ser["IssueDate"], "latestiss": ser["IssueNumber"]})
    logger.fdebug("sending latestissueinfo from future as : " + str(latestissueinfo))
    chktheadd = comic_add.add_comic(
        comicid, "no", chkwant=chkthewanted, latestissueinfo=latestissueinfo, calledfrom="futurecheck"
    )

    if chktheadd != "Exists":
        logger.info("Sucessfully imported " + ser["ComicName"] + " (" + str(theissdate) + ")")

    with db.get_engine().begin() as conn:
        conn.execute(delete(futureupcoming).where(futureupcoming.c.ComicName == ser["ComicName"]))
    logger.info(
        "Removed " + ser["ComicName"] + " (" + str(theissdate) + ") from the future upcoming list as it is now added."
    )

    return
