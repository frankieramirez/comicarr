#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Folder rescan: re-read a series folder and reconcile issue status and totals.

Moved from ``comicarr/updater.py`` (#1459). ``app/series/rescan.py`` is the
seam other modules call; postprocessing reads ``totals`` from here.
"""

import datetime
import os
import re
from collections import Counter

from sqlalchemy import bindparam, func, select, update

from comicarr.app.common import configured as configured
from comicarr.app.common import dates as common_dates
from comicarr.app.common import series_kind
from comicarr.app.core import db, logger, runtime
from comicarr.app.core.tables import annuals, comics, issues, snatched
from comicarr.app.library import directories, filechecker, filers
from comicarr.app.library.presence import library_is_missing
from comicarr.app.series.bare_files import bare_files


def _status(table):
    """The status of a row, for a query that already names the series.

    SQLite without statistics may choose a status index over the series index
    and then read every issue of that status in the library. No index fits this.
    """
    return func.coalesce(table.c.Status, "")


def _bulk_update_issue_rows(table, rows, fields, *, comic_id=None):
    """Persist issue updates without colliding with SQLAlchemy's SET bind names."""
    if not rows:
        return

    params = [
        {
            **{f"_value_{field}": row[field] for field in fields},
            "_issue_id": row["IssueID"],
        }
        for row in rows
    ]
    stmt = (
        update(table)
        .where(table.c.IssueID == bindparam("_issue_id"))
        .values(**{field: bindparam(f"_value_{field}") for field in fields})
    )
    if comic_id is not None:
        stmt = stmt.where(table.c.ComicID == comic_id)
    if table is annuals:
        stmt = stmt.where(table.c.Deleted != 1)
    with db.get_engine().begin() as conn:
        conn.execute(stmt, params)


_ANNUAL = re.compile(r"\bannual\b", re.I)


def _wrongly_linked(rows, roster, annual_files):
    """The ids of the issues that an earlier rescan gave the file of an annual.

    A file that was downloaded for its issue or assigned by hand stays.
    """
    assigned = {row["IssueID"] for row in roster if row["forced_file"]}
    linked = {row["IssueID"] for row in rows if row["Location"] in annual_files} - assigned
    if not linked:
        return set()
    grabs = db.select_all(select(snatched.c.IssueID).where(snatched.c.IssueID.in_(linked)))
    return linked - {row["IssueID"] for row in grabs}


def _roster_by_number(roster):
    """The issues under each number, in roster order; empty when a number cannot be read."""
    by_number = {}
    try:
        for row in roster:
            by_number.setdefault(configured.issuedigits(row["Issue_Number"]), []).append(row)
    except Exception:
        return {}
    return by_number


def force_rescan(ComicID, archive=None, module=None, recheck=False, files=None):
    if module is None:
        module = ""
    module += "[FILE-RESCAN]"
    rescan = db.select_one(select(comics).where(comics.c.ComicID == ComicID))
    if rescan and (series_kind.is_manga(rescan) or series_kind.provider_of(ComicID) in series_kind.MANGA_PROVIDERS):
        from comicarr.app.manga.rescan import rescan_manga_series

        rescan_manga_series(rescan, directory=archive or rescan.get("ComicLocation"), files=files)
        return
    from comicarr.app.acquisition.evidence import has_verified_library_file
    from comicarr.app.series.location import retained_locations

    if archive is None and library_is_missing(rescan["ComicLocation"]):
        # Its comics are not gone, only out of reach.
        logger.warn("%s Not checking %s until its library is back" % (module, rescan["ComicName"]))
        return
    retained = retained_locations(rescan)

    if rescan["AlternateSearch"] is not None:
        altnames = rescan["AlternateSearch"] + "##"
    else:
        altnames = ""

    pause_status = False
    if rescan["Status"] == "Paused":
        pause_status = True

    if (
        all(
            [
                rescan["Type"] != "Print",
                rescan["Type"] != "Digital",
                rescan["Type"] != "None",
                rescan["Type"] is not None,
            ]
        )
        and rescan["Corrected_Type"] != "Print"
    ) or any(
        [
            rescan["Corrected_Type"] == "TPB",
            rescan["Corrected_Type"] == "HC",
            rescan["Corrected_Type"] == "GN",
            rescan["Corrected_Type"] == "One-Shot",
        ]
    ):
        if rescan["Type"] == "One-Shot" and rescan["Corrected_Type"] is None:
            booktype = "One-Shot"
        else:
            if rescan["Type"] == "GN" and rescan["Corrected_Type"] is None:
                booktype = "GN"
            elif rescan["Type"] == "HC" and rescan["Corrected_Type"] is None:
                booktype = "HC"
            else:
                booktype = "TPB"
    else:
        booktype = "Print"

    annscan = db.select_all(select(annuals).where((annuals.c.ComicID == ComicID) & (annuals.c.Deleted != 1)))
    if annscan is None:
        pass
    else:
        for ascan in annscan:
            if ascan["ReleaseComicName"] not in altnames:
                altnames += ascan["ReleaseComicName"] + "!!" + ascan["ReleaseComicID"] + "##"
        altnames = altnames[:-2]
    logger.info(
        module
        + " Now checking files for "
        + rescan["ComicName"]
        + " ("
        + str(rescan["ComicYear"])
        + ") in "
        + rescan["ComicLocation"]
    )
    fca = []
    if archive is None:
        tval = filechecker.FileChecker(
            dir=rescan["ComicLocation"],
            watchcomic=rescan["ComicName"],
            Publisher=rescan["ComicPublisher"],
            AlternateSearch=altnames,
        )
        tmpval = tval.listFiles()
        comiccnt = int(tmpval["comiccount"])
        fca.append(tmpval)
        try:
            if all(
                [
                    runtime.current().config.MULTIPLE_DEST_DIRS is not None,
                    runtime.current().config.MULTIPLE_DEST_DIRS != "None",
                ]
            ):
                if os.path.exists(
                    os.path.join(runtime.current().config.MULTIPLE_DEST_DIRS, os.path.basename(rescan["ComicLocation"]))
                ):
                    secondary_folders = os.path.join(
                        runtime.current().config.MULTIPLE_DEST_DIRS, os.path.basename(rescan["ComicLocation"])
                    )
                else:
                    ff = filers.FileHandlers(ComicID=ComicID)
                    secondary_folders = ff.secondary_folders(rescan["ComicLocation"])

                logger.fdebug(module + "multiple_dest_dirs:" + runtime.current().config.MULTIPLE_DEST_DIRS)
                logger.fdebug(module + "dir: " + rescan["ComicLocation"])
                logger.fdebug(module + "os.path.basename: " + os.path.basename(rescan["ComicLocation"]))
                logger.info(
                    module
                    + " Now checking files for "
                    + rescan["ComicName"]
                    + " ("
                    + str(rescan["ComicYear"])
                    + ") in :"
                    + secondary_folders
                )
                mvals = filechecker.FileChecker(
                    dir=secondary_folders,
                    watchcomic=rescan["ComicName"],
                    Publisher=rescan["ComicPublisher"],
                    AlternateSearch=altnames,
                )
                tmpv = mvals.listFiles()
                logger.fdebug(module + "tmpv filecount: " + str(tmpv["comiccount"]))
                comiccnt += int(tmpv["comiccount"])
                fca.append(tmpv)
        except Exception:
            pass
    else:
        arcval = filechecker.FileChecker(
            dir=archive,
            watchcomic=rescan["ComicName"],
            Publisher=rescan["ComicPublisher"],
            AlternateSearch=rescan["AlternateSearch"],
            only=files,
        )
        files_arc = arcval.listFiles()
        fca.append(files_arc)
        comiccnt = int(files_arc["comiccount"])

    fcb = []
    roster = db.select_all(select(issues).where(issues.c.ComicID == ComicID))
    iscnt = len(roster)
    # The annuals of a series are on record even with annuals off, so the
    # parser knows their names, and reads "Series Annual 002" as issue 2.
    own_names = "%s %s" % (rescan["ComicName"], rescan["AlternateSearch"] or "")
    skip_annuals = not runtime.current().config.ANNUALS_ON and not _ANNUAL.search(own_names)
    annual_files = set()
    for ca in fca:
        for cla in ca.get("comiclist", []):
            if skip_annuals and _ANNUAL.search(cla.get("ComicName") or ""):
                annual_files.add(cla["ComicFilename"])
                comiccnt -= 1
                continue
            try:
                if (booktype in ("TPB", "GN", "HC") and iscnt > 1) or (
                    booktype == "One-Shot" and iscnt == 1 and cla["JusttheDigits"] is None
                ):
                    if cla["SeriesVolume"] is not None:
                        just_the_digits = re.sub("[^0-9]", "", cla["SeriesVolume"]).strip()
                    elif cla["JusttheDigits"] is None:
                        just_the_digits = None
                    else:
                        just_the_digits = re.sub("[^0-9]", "", cla["JusttheDigits"]).strip()
                else:
                    just_the_digits = cla["JusttheDigits"]
            except Exception as e:
                logger.warn(
                    "[Exception: %s] Unable to properly match up/retrieve issue number (or volume) for this [CS: %s]"
                    % (e, cla)
                )
            else:
                fcb.append(
                    {
                        "ComicFilename": cla["ComicFilename"],
                        "ComicLocation": cla["ComicLocation"],
                        "sub": cla.get("sub"),
                        "ComicSize": cla["ComicSize"],
                        "JusttheDigits": just_the_digits,
                        "AnnualComicID": cla["AnnualComicID"],
                    }
                )
    if annual_files:
        logger.info("%s Left out %s annuals of %s: annuals are off" % (module, len(annual_files), rescan["ComicName"]))
    if comiccnt and not fcb:
        logger.warn(module + " No files could be parsed. Skipping reconciliation.")
        return
    if archive is None and booktype == "Print":
        fcb += bare_files(
            rescan,
            roster,
            annscan,
            tval.failed_files,
            fcb,
            lambda location: has_verified_library_file(rescan["ComicLocation"], location, retained),
        )
    elif archive is None:
        from comicarr.app.library.book_names import unread_books

        fcb += unread_books(rescan, tval.failed_files)

    havefiles = 0
    if runtime.current().config.ANNUALS_ON:
        an_cnt = db.select_one(
            select(func.count()).select_from(annuals).where((annuals.c.ComicID == ComicID) & (annuals.c.Deleted != 1))
        )
        anncnt = list(an_cnt.values())[0] if an_cnt else 0
    else:
        anncnt = 0
    issuedupechk = []
    annualdupechk = []
    mc_annual = []
    mc_annualnumber = []

    if runtime.current().config.ANNUALS_ON:
        mult_ann_check = db.select_all(
            select(annuals.c.Int_IssueNumber)
            .where((annuals.c.ComicID == ComicID) & (annuals.c.Deleted != 1))
            .group_by(annuals.c.Int_IssueNumber)
            .having(func.count(annuals.c.Int_IssueNumber) > 1)
            .order_by(annuals.c.Int_IssueNumber)
        )

        if len(mult_ann_check) == 0:
            logger.fdebug(
                "[ANNUAL-CHK] No annuals with identical issue numbering across annual volumes were detected for this series"
            )
            mc_annualnumber = None
        else:
            logger.fdebug(
                "[ANNUAL-CHK] Multiple annuals with identical numbering were detected across multiple annual volumes. Attempting to accomodate."
            )
            for mc in mult_ann_check:
                mc_annualnumber.append({"Int_IssueNumber": mc["Int_IssueNumber"]})

        if mc_annualnumber is not None:
            for mcann in mc_annualnumber:
                achk = db.select_all(
                    select(annuals).where(
                        (annuals.c.ComicID == ComicID)
                        & (annuals.c.Int_IssueNumber == mcann["Int_IssueNumber"])
                        & (annuals.c.Deleted != 1)
                    )
                )
                for ack in achk:
                    mc_annual.append(
                        {
                            "Int_IssueNumber": ack["Int_IssueNumber"],
                            "IssueYear": (ack["IssueDate"] or "")[:4],
                            "IssueID": ack["IssueID"],
                            "ReleaseComicID": ack["ReleaseComicID"],
                        }
                    )

    d_annuals = []
    d_issues = []
    # A manual assignment overrides filename parsing, including when the
    # filename would match an earlier issue number. Keep assignments that
    # FileChecker cannot parse, without counting the ones it finds twice.
    forced_by_path = {}
    forced_by_name = {}
    forced_without_path = []
    reissues = []
    for row in roster:
        if not row["forced_file"]:
            reissues.append(row)
            continue
        if not row["Location"]:
            forced_without_path.append(row)
            continue
        forced = {
            "IssueID": row["IssueID"],
            "Location": row["Location"],
            "ComicSize": row["ComicSize"],
            "Status": "Archived" if archive else "Downloaded",
        }
        path = os.path.join(rescan["ComicLocation"], row["Location"])
        if os.path.isfile(path):
            d_issues.append(forced)
            forced_by_path.setdefault(os.path.normcase(os.path.realpath(path)), []).append(forced)
        elif not archive and not os.path.dirname(row["Location"]) and not os.path.lexists(path):
            name = os.path.normcase(row["Location"])
            forced_by_name[name] = forced if name not in forced_by_name else None
    # A forced issue without a saved path wins a tie on its number, but
    # cannot claim an unrelated file or count as a holding on its own.
    reissues[:0] = forced_without_path
    # A legacy bare name may refer to a secondary folder or subdirectory.
    # Only fall back when one assignment and one scanned file share that name.
    if forced_by_name:
        counts = Counter(os.path.normcase(item["ComicFilename"]) for item in fcb)
        forced_by_name = {name: match for name, match in forced_by_name.items() if match and counts[name] == 1}
    forced_count = len(d_issues)

    # A manually assigned issue still distinguishes volumes with the same number.
    numbers = Counter(row["Int_IssueNumber"] for row in roster if row["Int_IssueNumber"] is not None)
    by_number = _roster_by_number(reissues)
    seen_ids = set()
    a_start = datetime.datetime.now()
    for tmpfc in fcb:
        ANNComicID = None
        haveissue = "no"
        if forced_by_path or forced_by_name:
            path = os.path.join(tmpfc["ComicLocation"], tmpfc["sub"] or "", tmpfc["ComicFilename"])
            assigned = forced_by_path.get(os.path.normcase(os.path.realpath(path)))
            if assigned:
                for forced in assigned:
                    forced["ComicSize"] = str(tmpfc["ComicSize"])
                continue
            fallback = forced_by_name.get(os.path.normcase(tmpfc["ComicFilename"]))
            if fallback:
                fallback["ComicSize"] = str(tmpfc["ComicSize"])
                d_issues.append(fallback)
                forced_count += 1
                continue

        if tmpfc["JusttheDigits"] is not None:
            temploc = tmpfc["JusttheDigits"].replace("_", " ")
            if "Director's Cut" not in temploc:
                temploc = re.sub("[\\#']", "", temploc)
            logger.fdebug("temploc: %s" % temploc)
        else:
            if booktype in ("TPB", "GN", "HC", "One-Shot"):
                temploc = "1"
            else:
                temploc = None
                logger.warn(
                    "The filename [%s] does not have a valid issue number, and the Edition of the series is %s. You might need to Forcibly Mark the Series as TPB/GN and try this again."
                    % (tmpfc["ComicFilename"], rescan["Type"])
                )
                continue

        is_annual = "annual" in temploc.lower() or "special" in temploc.lower()
        if not is_annual:
            extensions = (".cbr", ".cbz", ".cb7")
            if temploc.lower().endswith(extensions):
                logger.fdebug(module + " Removed extension for issue: " + temploc)
                temploc = temploc[:-4]
            fcdigit = configured.issuedigits(temploc)
            for reiss in by_number.get(int(fcdigit), ()) if by_number else reissues:
                int_iss = configured.issuedigits(reiss["Issue_Number"])
                issyear = (reiss["IssueDate"] or "")[:4]

                if int(fcdigit) == int_iss and configured.same_words(fcdigit, temploc, reiss["Issue_Number"]):
                    logger.fdebug(
                        module
                        + " ["
                        + str(reiss["IssueID"])
                        + "] Issue match - fcdigit: "
                        + str(fcdigit)
                        + " ... int_iss: "
                        + str(int_iss)
                    )

                    if "-" in temploc and temploc.find(reiss["Issue_Number"]) > temploc.find("-"):
                        logger.fdebug(module + " I have detected a possible Title in the filename")
                        logger.fdebug(
                            module + " the issue # has occured after the -, so I assume that it is part of the Title"
                        )
                        break

                    if reiss["Int_IssueNumber"] == int_iss and numbers[int_iss] > 1:
                        if any(reiss["IssueID"] == d["issueid"] for d in issuedupechk):
                            continue
                        if not reiss["forced_file"] and (not issyear or issyear not in tmpfc["ComicFilename"]):
                            continue

                    issuedupe = "no"
                    for di in issuedupechk if reiss["IssueID"] in seen_ids else ():
                        if di["fcdigit"] == fcdigit and di["issueid"] == reiss["IssueID"]:
                            logger.fdebug(
                                "[DUPECHECK] Duplicate issue detected ["
                                + di["filename"]
                                + "] ["
                                + tmpfc["ComicFilename"]
                                + "]"
                            )
                            logger.fdebug(
                                "[DUPECHECK] Based on duplication preferences I will retain based on : "
                                + runtime.current().config.DUPECONSTRAINT
                            )
                            removedupe = False
                            if (
                                "cbr" in runtime.current().config.DUPECONSTRAINT
                                or "cbz" in runtime.current().config.DUPECONSTRAINT
                            ):
                                if "cbr" in runtime.current().config.DUPECONSTRAINT:
                                    if tmpfc["ComicFilename"].endswith(".cbz"):
                                        logger.fdebug(
                                            "[DUPECHECK-CBR PRIORITY] [#"
                                            + reiss["Issue_Number"]
                                            + "] Retaining currently scanned in file : "
                                            + di["filename"]
                                        )
                                        issuedupe = "yes"
                                        break
                                    else:
                                        logger.fdebug(
                                            "[DUPECHECK-CBR PRIORITY] [#"
                                            + reiss["Issue_Number"]
                                            + "] Retaining newly scanned in file : "
                                            + tmpfc["ComicFilename"]
                                        )
                                        removedupe = True
                                elif "cbz" in runtime.current().config.DUPECONSTRAINT:
                                    if tmpfc["ComicFilename"].endswith(".cbr"):
                                        logger.fdebug(
                                            "[DUPECHECK-CBZ PRIORITY] [#"
                                            + reiss["Issue_Number"]
                                            + "] Retaining currently scanned in filename : "
                                            + di["filename"]
                                        )
                                        issuedupe = "yes"
                                        break
                                    else:
                                        logger.fdebug(
                                            "[DUPECHECK-CBZ PRIORITY] [#"
                                            + reiss["Issue_Number"]
                                            + "] Retaining newly scanned in filename : "
                                            + tmpfc["ComicFilename"]
                                        )
                                        removedupe = True

                            if runtime.current().config.DUPECONSTRAINT == "filesize":
                                if tmpfc["ComicSize"] <= di["filesize"]:
                                    logger.fdebug(
                                        "[DUPECHECK-FILESIZE PRIORITY] [#"
                                        + reiss["Issue_Number"]
                                        + "] Retaining currently scanned in filename : "
                                        + di["filename"]
                                    )
                                    issuedupe = "yes"
                                    break
                                else:
                                    logger.fdebug(
                                        "[DUPECHECK-FILESIZE PRIORITY] [#"
                                        + reiss["Issue_Number"]
                                        + "] Retaining newly scanned in filename : "
                                        + tmpfc["ComicFilename"]
                                    )
                                    removedupe = True

                            if removedupe:
                                issuedupe_temp = []
                                tmphavefiles = 0
                                for x in issuedupechk:
                                    if x["filename"] != di["filename"]:
                                        issuedupe_temp.append(x)
                                        tmphavefiles += 1
                                issuedupechk = issuedupe_temp
                                havefiles = tmphavefiles + len(annualdupechk)
                                break

                    if issuedupe == "no":
                        logger.fdebug(
                            module
                            + " Matched...issue: "
                            + rescan["ComicName"]
                            + "#"
                            + reiss["Issue_Number"]
                            + " --- "
                            + str(int_iss)
                        )
                        havefiles += 1
                        haveissue = "yes"
                        isslocation = tmpfc["ComicFilename"]
                        issSize = str(tmpfc["ComicSize"])
                        logger.fdebug(module + " .......filename: " + isslocation)
                        logger.fdebug(module + " .......filesize: " + str(tmpfc["ComicSize"]))
                        seen_ids.add(reiss["IssueID"])
                        issuedupechk.append(
                            {
                                "fcdigit": fcdigit,
                                "filename": tmpfc["ComicFilename"],
                                "filesize": tmpfc["ComicSize"],
                                "issueyear": issyear,
                                "issueid": reiss["IssueID"],
                            }
                        )
                    break
        else:
            if tmpfc["AnnualComicID"]:
                ANNComicID = tmpfc["AnnualComicID"]
                logger.fdebug(
                    module
                    + " Forcing ComicID to "
                    + str(ANNComicID)
                    + " in case of duplicate numbering across volumes."
                )
                reannuals = db.select_all(
                    select(annuals).where(
                        (annuals.c.ComicID == ComicID)
                        & (annuals.c.ReleaseComicID == ANNComicID)
                        & (annuals.c.Deleted != 1)
                    )
                )
            else:
                reannuals = db.select_all(
                    select(annuals).where((annuals.c.ComicID == ComicID) & (annuals.c.Deleted != 1))
                )
                ANNComicID = ComicID

            for reann in reannuals:
                int_iss = configured.issuedigits(reann["Issue_Number"])
                issyear = (reann["IssueDate"] or "")[:4]

                year_check = re.findall(r"(\d{4})(?=[\s]|annual\b|$)", temploc, flags=re.I)
                if year_check:
                    ann_line = "%s annual" % year_check[0]
                    logger.fdebug("ann_line: %s" % ann_line)
                    fcdigit = configured.issuedigits("1")
                else:
                    fcdigit = configured.issuedigits(re.sub("annual", "", temploc.lower()).strip())
                if fcdigit == 999999999999999:
                    fcdigit = configured.issuedigits(re.sub("special", "", temploc.lower()).strip())

                if int(fcdigit) == int_iss and ANNComicID is not None:
                    logger.fdebug(module + " [" + str(ANNComicID) + "] Annual match - issue : " + str(int_iss))

                    multiplechk = False
                    annualdupe = "no"

                    if len(mc_annual) > 1:
                        for ma in mc_annual:
                            if ma["Int_IssueNumber"] == int_iss:
                                if ma["IssueID"] == reann["IssueID"]:
                                    logger.fdebug(
                                        module
                                        + " IssueID matches to multiple issues : "
                                        + str(ma["IssueID"])
                                        + ". Checking dupe."
                                    )
                                    logger.fdebug(
                                        module
                                        + " maISSUEYEAR: "
                                        + str(ma["IssueYear"])
                                        + " -- issyear : "
                                        + str(issyear)
                                    )
                                    if any(ma["IssueID"] == d["issueid"] for d in annualdupechk):
                                        logger.fdebug(
                                            module + " IssueID already within dupe. Checking next if available."
                                        )
                                        multiplechk = True
                                        break
                                    if (
                                        ma["IssueYear"]
                                        and issyear
                                        and ma["IssueYear"] in tmpfc["ComicFilename"]
                                        and issyear == ma["IssueYear"]
                                    ):
                                        vchk = tmpfc["ComicFilename"].find(ma["IssueYear"])
                                        if tmpfc["ComicFilename"][vchk - 1].lower() == "v":
                                            multiplechk = True
                                        else:
                                            logger.fdebug(module + " Matched to year within filename : " + str(issyear))
                                            multiplechk = False
                                            ANNComicID = ma["ReleaseComicID"]
                                            break
                                    else:
                                        logger.fdebug(
                                            module + " Did not match to year within filename : " + str(issyear)
                                        )
                                        multiplechk = True
                    if multiplechk:
                        continue

                    for di in annualdupechk:
                        if di["fcdigit"] == fcdigit and di["issueid"] == reann["IssueID"]:
                            logger.fdebug(
                                "[DUPECHECK] Duplicate issue detected ["
                                + di["filename"]
                                + "] ["
                                + tmpfc["ComicFilename"]
                                + "]"
                            )
                            logger.fdebug(
                                "[DUPECHECK] Based on duplication preferences I will retain based on : "
                                + runtime.current().config.DUPECONSTRAINT
                            )
                            removedupe = False
                            if (
                                "cbr" in runtime.current().config.DUPECONSTRAINT
                                or "cbz" in runtime.current().config.DUPECONSTRAINT
                            ):
                                if "cbr" in runtime.current().config.DUPECONSTRAINT:
                                    if tmpfc["ComicFilename"].endswith(".cbz"):
                                        logger.fdebug(
                                            "[DUPECHECK-CBR PRIORITY] [#"
                                            + reann["Issue_Number"]
                                            + "] Retaining currently scanned in file : "
                                            + di["filename"]
                                        )
                                        annualdupe = "yes"
                                        break
                                    else:
                                        logger.fdebug(
                                            "[DUPECHECK-CBR PRIORITY] [#"
                                            + reann["Issue_Number"]
                                            + "] Retaining newly scanned in file : "
                                            + tmpfc["ComicFilename"]
                                        )
                                        removedupe = True
                                elif "cbz" in runtime.current().config.DUPECONSTRAINT:
                                    if tmpfc["ComicFilename"].endswith(".cbr"):
                                        logger.fdebug(
                                            "[DUPECHECK-CBZ PRIORITY] [#"
                                            + reann["Issue_Number"]
                                            + "] Retaining currently scanned in filename : "
                                            + di["filename"]
                                        )
                                        annualdupe = "yes"
                                        break
                                    else:
                                        logger.fdebug(
                                            "[DUPECHECK-CBZ PRIORITY] [#"
                                            + reann["Issue_Number"]
                                            + "] Retaining newly scanned in filename : "
                                            + tmpfc["ComicFilename"]
                                        )
                                        removedupe = True

                            if runtime.current().config.DUPECONSTRAINT == "filesize":
                                if tmpfc["ComicSize"] <= di["filesize"]:
                                    logger.fdebug(
                                        "[DUPECHECK-FILESIZE PRIORITY] [#"
                                        + reann["Issue_Number"]
                                        + "] Retaining currently scanned in filename : "
                                        + di["filename"]
                                    )
                                    annualdupe = "yes"
                                    break
                                else:
                                    logger.fdebug(
                                        "[DUPECHECK-FILESIZE PRIORITY] [#"
                                        + reann["Issue_Number"]
                                        + "] Retaining newly scanned in filename : "
                                        + tmpfc["ComicFilename"]
                                    )
                                    removedupe = True

                            if removedupe:
                                annualdupe_temp = []
                                tmphavefiles = 0
                                for x in annualdupechk:
                                    logger.fdebug("Comparing x: " + x["filename"] + " to di:" + di["filename"])
                                    if x["filename"] != di["filename"]:
                                        annualdupe_temp.append(x)
                                        tmphavefiles += 1
                                annualdupechk = annualdupe_temp
                                havefiles = tmphavefiles + len(issuedupechk)
                                break

                    if annualdupe == "no":
                        logger.fdebug(
                            module
                            + " Matched...annual issue: "
                            + rescan["ComicName"]
                            + "#"
                            + str(reann["Issue_Number"])
                            + " --- "
                            + str(int_iss)
                        )
                        havefiles += 1
                        haveissue = "yes"
                        isslocation = tmpfc["ComicFilename"]
                        issSize = str(tmpfc["ComicSize"])
                        logger.fdebug(module + " .......filename: " + isslocation)
                        logger.fdebug(module + " .......filesize: " + str(tmpfc["ComicSize"]))
                        annualdupechk.append(
                            {
                                "fcdigit": int(fcdigit),
                                "anncomicid": ANNComicID,
                                "filename": tmpfc["ComicFilename"],
                                "filesize": tmpfc["ComicSize"],
                                "issueyear": issyear,
                                "issueid": reann["IssueID"],
                            }
                        )
                    break

        if haveissue == "yes" and (not is_annual or runtime.current().config.ANNUALS_ON):
            matched = reann if is_annual else reiss
            updates = d_annuals if is_annual else d_issues
            updates.append(
                {
                    "Status": "Archived" if archive else "Downloaded",
                    "ComicSize": issSize,
                    "Location": isslocation,
                    "IssueID": matched["IssueID"],
                }
            )
    logger.fdebug("[haves] issue_status_generation took %s" % (datetime.datetime.now() - a_start))

    b_start = datetime.datetime.now()
    file_fields = ("Status", "ComicSize", "Location")
    # Most files are where the last scan left them, and each update is a round
    # trip on a database server. Read again: reading the folder can take minutes,
    # and an issue changed meanwhile must still be set to what the scan found.
    stored = {}
    if d_issues:
        stmt = select(issues.c.IssueID, *(issues.c[field] for field in file_fields)).where(issues.c.ComicID == ComicID)
        for row in db.select_all(stmt):
            stored.setdefault(row["IssueID"], []).append([row[field] for field in file_fields])
    # An issue matched twice keeps its last match.
    changed = [
        row
        for row in {row["IssueID"]: row for row in d_issues}.values()
        if stored.get(row["IssueID"]) != [[row[field] for field in file_fields]]
    ]
    _bulk_update_issue_rows(issues, changed, file_fields, comic_id=ComicID)
    _bulk_update_issue_rows(annuals, d_annuals, ("Status", "ComicSize", "Location"), comic_id=ComicID)
    logger.fdebug("[haves] issue_status_writing took %s" % (datetime.datetime.now() - b_start))

    # Reconcile each table once. The series ID is independent of the number
    # of matches, and a file matched anywhere in this scan is never missing.
    retainedfiles = 0
    # A file this scan gave to one issue is no longer that of another.
    claimed = {row["Location"] for row in (*d_issues, *d_annuals)}
    if not pause_status:
        for table, matches in ((issues, d_issues), (annuals, d_annuals)):
            matched_ids = {row["IssueID"] for row in matches}
            stmt = select(table.c.IssueID, table.c.Location, table.c.Issue_Number).where(
                table.c.ComicID == ComicID, _status(table) == "Downloaded"
            )
            if table is annuals:
                stmt = stmt.where(table.c.Deleted != 1)
            held = [row for row in db.select_all(stmt) if row["IssueID"] not in matched_ids]
            unheld = _wrongly_linked(held, roster, annual_files) if table is issues else ()
            missing = []
            for row in held:
                if row["IssueID"] in unheld:
                    continue
                # A file on record that is still there is not missing. An import may have placed it after
                # the folder was read, or its name does not say its issue: a grab is filed as it came.
                location = row["Location"]
                if location not in claimed and has_verified_library_file(rescan["ComicLocation"], location, retained):
                    # With annuals off the total has no annuals either.
                    retainedfiles += table is issues or runtime.current().config.ANNUALS_ON
                    continue
                missing.append({"IssueID": row["IssueID"], "Status": "Archived"})
            if unheld:
                nothing = {"Status": "Skipped", "ComicSize": None, "Location": None}
                _bulk_update_issue_rows(
                    table, [{"IssueID": issue_id, **nothing} for issue_id in unheld], file_fields, comic_id=ComicID
                )
                logger.info("%s %s issues of %s had the file of an annual" % (module, len(unheld), rescan["ComicName"]))
            if missing:
                _bulk_update_issue_rows(table, missing, ("Status",), comic_id=ComicID)
                logger.info(
                    "%s Archived %s missing %s for %s" % (module, len(missing), table.name, rescan["ComicName"])
                )
    havefiles += forced_count + retainedfiles
    logger.info("%s Total files located: %s" % (module, havefiles))

    foundcount = havefiles
    arcfiles = 0
    arcanns = 0
    arcissues_row = db.select_one(
        select(func.count()).select_from(issues).where((issues.c.ComicID == ComicID) & (_status(issues) == "Archived"))
    )
    arcissues_cnt = list(arcissues_row.values())[0] if arcissues_row else 0
    if int(arcissues_cnt) > 0:
        arcfiles = arcissues_cnt
    arcannuals_row = db.select_one(
        select(func.count())
        .select_from(annuals)
        .where((annuals.c.ComicID == ComicID) & (annuals.c.Status == "Archived") & (annuals.c.Deleted != 1))
    )
    arcannuals_cnt = list(arcannuals_row.values())[0] if arcannuals_row else 0
    if int(arcannuals_cnt) > 0:
        arcanns = arcannuals_cnt

    if havefiles == 0:
        if arcfiles > 0 or arcanns > 0:
            arcfiles = arcfiles + arcanns
            havefiles = havefiles + arcfiles
            logger.fdebug(
                "%s Adjusting have total to %s because of %s files already"
                " in an Archive status" % (module, havefiles, arcfiles)
            )
    else:
        if (arcfiles + arcanns) > 0:
            logger.fdebug(
                "%s %s issue(s) are in an Archive status already."
                " Increasing Have total from %s to include these archives." % (module, arcfiles + arcanns, havefiles)
            )
            havefiles = havefiles + (arcfiles + arcanns)

    ignorecount = 0
    if runtime.current().config.IGNORE_HAVETOTAL:
        ignoresi_row = db.select_one(
            select(func.count())
            .select_from(issues)
            .where((issues.c.ComicID == ComicID) & (_status(issues) == "Ignored"))
        )
        ignoresa_row = db.select_one(
            select(func.count())
            .select_from(annuals)
            .where((annuals.c.ComicID == ComicID) & (annuals.c.Status == "Ignored") & (annuals.c.Deleted != 1))
        )
        ignoresi = list(ignoresi_row.values())[0] if ignoresi_row else 0
        ignoresa = list(ignoresa_row.values())[0] if ignoresa_row else 0
        ignorecount = int(ignoresi) + int(ignoresa)
        if ignorecount > 0:
            havefiles = havefiles + ignorecount
            logger.fdebug(
                "%s Adjusting have total to %s because of %s Ignored files." % (module, havefiles, ignorecount)
            )

    snatchedcount = 0
    if runtime.current().config.SNATCHED_HAVETOTAL:
        snatches_row = db.select_one(
            select(func.count())
            .select_from(issues)
            .where((issues.c.ComicID == ComicID) & (_status(issues) == "Snatched"))
        )
        snatches_cnt = list(snatches_row.values())[0] if snatches_row else 0
        if int(snatches_cnt) > 0:
            snatchedcount = snatches_cnt
            havefiles = havefiles + snatchedcount
            logger.fdebug(
                "%s Adjusting have total to %s because of %s Snatched files." % (module, havefiles, snatchedcount)
            )

    combined_total = iscnt + anncnt
    if runtime.current().config.IGNORE_TOTAL:
        ignoresa_row = db.select_one(
            select(func.count())
            .select_from(issues)
            .where((issues.c.ComicID == ComicID) & (_status(issues) == "Ignored"))
        )
        ignoresb_row = db.select_one(
            select(func.count())
            .select_from(annuals)
            .where((annuals.c.ComicID == ComicID) & (annuals.c.Status == "Ignored") & (annuals.c.Deleted != 1))
        )
        ignoresa_cnt = list(ignoresa_row.values())[0] if ignoresa_row else 0
        ignoresb_cnt = list(ignoresb_row.values())[0] if ignoresb_row else 0
        ignorecnt = ignoresa_cnt + ignoresb_cnt

        if ignorecnt > 0:
            combined_total -= ignorecnt
            logger.fdebug(
                "%s Reducing total comics in series from %s to %s because of %s ignored files."
                % (module, (iscnt + anncnt), combined_total, ignorecnt)
            )

    if havefiles > combined_total:
        logger.warn(
            module
            + " It looks like you have physical issues in the series directory, but are forcing these issues to an Archived Status. Adjusting have counts."
        )
        havefiles = havefiles - arcfiles

    totals(ComicID, havefiles, combined_total, module, recheck=recheck)
    totalarc = arcissues_cnt + arcannuals_cnt

    if runtime.current().config.ENFORCE_PERMS:
        logger.fdebug(module + " Ensuring permissions/ownership enforced for series: " + rescan["ComicName"])
        directories.setperms(rescan["ComicLocation"])
    logger.info(
        module
        + " I have physically found "
        + str(foundcount)
        + " issues, ignored "
        + str(ignorecount)
        + " issues, snatched "
        + str(snatchedcount)
        + " issues, and accounted for "
        + str(totalarc)
        + " in an Archived state [ Total Issue Count: "
        + str(havefiles)
        + " / "
        + str(combined_total)
        + " ]"
    )


def totals(ComicID, havefiles=None, totalfiles=None, module=None, issueid=None, file=None, recheck=False):
    if module is None:
        module = "[FILE-RESCAN]"
    filetable = "issues"
    if any([havefiles is None, havefiles == "+1"]):
        if havefiles is None:
            hf = db.select_one(select(comics.c.Have, comics.c.Total).where(comics.c.ComicID == ComicID))
            havefiles = int(hf["Have"])
            totalfiles = int(hf["Total"])
        else:
            hf = db.select_one(
                select(comics.c.Have, comics.c.Total, issues.c.Status.label("IssStatus"))
                .select_from(comics.join(issues, comics.c.ComicID == issues.c.ComicID))
                .where(issues.c.IssueID == issueid)
            )
            if hf is None:
                hf = db.select_one(
                    select(comics.c.Have, comics.c.Total, annuals.c.Status.label("IssStatus"))
                    .select_from(comics.join(annuals, comics.c.ComicID == annuals.c.ComicID))
                    .where((annuals.c.IssueID == issueid) & (annuals.c.Deleted != 1))
                )
                filetable = "annuals"
            totalfiles = int(hf["Total"])
            logger.fdebug("totalfiles: %s" % totalfiles)
            logger.fdebug("status: %s" % hf["IssStatus"])
            if hf["IssStatus"] != "Downloaded":
                try:
                    havefiles = int(hf["Have"]) + 1
                    if havefiles > totalfiles and recheck is False:
                        recheck = True
                        return force_rescan(ComicID, recheck=recheck)
                except TypeError:
                    if totalfiles == 1:
                        havefiles = 1
                    else:
                        logger.warn(
                            "Total issues for this series [ComiciD:%s/IssueID:%s] is not 1 when it should be. This is probably a mistake and the series should be refreshed."
                            % (ComicID, issueid)
                        )
                        havefiles = 0
                logger.fdebug("incremented havefiles: %s" % havefiles)
            else:
                havefiles = int(hf["Have"])
                logger.fdebug("untouched havefiles: %s" % havefiles)
    controlValueStat = {"ComicID": ComicID}
    newValueStat = {"Have": havefiles, "Total": totalfiles, "FilesUpdated": common_dates.now()}

    db.upsert("comics", newValueStat, controlValueStat)
    if file is not None:
        controlValueStat = {"IssueID": issueid, "ComicID": ComicID}
        newValueStat = {"ComicSize": os.path.getsize(file)}
        db.upsert(filetable, newValueStat, controlValueStat)
