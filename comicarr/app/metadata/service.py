#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Metadata lookups, artwork, and comic archive access."""

import errno
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

import requests
from PIL import Image

from comicarr.app.core import db, logger, runtime
from comicarr.app.core.workers import start_background_thread
from comicarr.app.library import filers, getimage
from comicarr.app.metadata import cv
from comicarr.app.metadata.comicinfo import is_rar_named_cbz
from comicarr.app.series import rescan as series_rescan


def get_series_image(ctx, series_id):
    """Get cover image URL for a Metron series (lazy loading)."""
    try:
        int(series_id)
    except (ValueError, TypeError):
        return None

    from comicarr.app.metadata import metron

    return metron.get_series_image(series_id)


def get_comic_info(ctx, comic_id):
    """Get comic metadata from database."""
    from sqlalchemy import select

    from comicarr.app.core import db
    from comicarr.app.core.tables import comics as t_comics

    stmt = select(t_comics).where(t_comics.c.ComicID == comic_id)
    results = db.select_all(stmt)
    if results and len(results) == 1:
        return results[0]
    return None


def get_issue_info(ctx, issue_id):
    """Get issue metadata from database (regular issues, then active annuals)."""
    from sqlalchemy import select

    from comicarr.app.core import db
    from comicarr.app.core.tables import annuals as t_annuals
    from comicarr.app.core.tables import issues as t_issues

    stmt = select(t_issues).where(t_issues.c.IssueID == issue_id)
    results = db.select_all(stmt)
    if results and len(results) == 1:
        return results[0]

    annual_stmt = select(t_annuals).where(
        t_annuals.c.IssueID == issue_id,
        t_annuals.c.Deleted != 1,
    )
    annual_results = db.select_all(annual_stmt)
    if annual_results and len(annual_results) == 1:
        return annual_results[0]
    return None


_SAFE_COMIC_ID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]*$")


def _is_safe_comic_id(comic_id):
    """Reject empty, path separators, traversal, and absolute path segments."""
    if comic_id is None:
        return False
    comic_id = str(comic_id)
    if not comic_id or ".." in comic_id:
        return False
    if "/" in comic_id or "\\" in comic_id:
        return False
    return bool(_SAFE_COMIC_ID_RE.fullmatch(comic_id))


def _artwork_cache_path(ctx, comic_id):
    """Return where a series' cover is cached, or None when it cannot have one."""
    from comicarr.app.common.filesystem import is_path_within_allowed_dirs

    if not _is_safe_comic_id(comic_id):
        logger.fdebug("[METADATA-artwork] Rejected unsafe comic_id: %r" % (comic_id,))
        return None

    comic_id = str(comic_id)
    cache_dir = getattr(ctx.config, "CACHE_DIR", None) if ctx.config else None
    if not cache_dir:
        return None

    image_path = os.path.join(cache_dir, comic_id + ".jpg")
    if not is_path_within_allowed_dirs(image_path, [cache_dir]):
        logger.error("[METADATA-artwork] Cache path outside CACHE_DIR for comic_id=%s" % comic_id)
        return None
    return image_path


def cached_artwork(ctx, comic_id):
    """Return the cached cover's path, or None. Never contacts a provider."""
    image_path = _artwork_cache_path(ctx, comic_id)
    if image_path and os.path.isfile(image_path):
        try:
            with Image.open(image_path) as img:
                if img.get_format_mimetype():
                    return image_path
        except Exception as e:
            logger.fdebug("[METADATA-artwork] Cached image unreadable for %s: %s" % (comic_id, e))
    return None


def get_artwork(ctx, comic_id):
    """Get or cache comic artwork. Returns file path or None."""
    from io import BytesIO

    from comicarr.app.common.filesystem import is_path_within_allowed_dirs
    from comicarr.app.metadata.image_fetch import fetch_allowed_image

    cached = cached_artwork(ctx, comic_id)
    if cached:
        return cached
    image_path = _artwork_cache_path(ctx, comic_id)
    if image_path is None:
        return None
    comic_id = str(comic_id)
    cache_dir = ctx.config.CACHE_DIR

    from sqlalchemy import select

    from comicarr.app.core import db
    from comicarr.app.core.tables import comics as t_comics

    comic = db.select_all(select(t_comics).where(t_comics.c.ComicID == comic_id))
    if not comic:
        return None

    img_data = None
    for url_key in ["ComicImageURL", "ComicImageALTURL"]:
        url = comic[0].get(url_key)
        if not url:
            continue
        result = fetch_allowed_image(url)
        if result is not None:
            img_data = result[0]
            break

    if img_data:
        try:
            img = Image.open(BytesIO(img_data))
            if img.get_format_mimetype():
                if not is_path_within_allowed_dirs(image_path, [cache_dir]):
                    logger.error("[METADATA-artwork] Refusing write outside CACHE_DIR for %s" % comic_id)
                    return None
                with open(image_path, "wb") as f:
                    f.write(img_data)
                return image_path
        except Exception as e:
            logger.error("[METADATA-artwork] Failed to cache artwork for %s: %s" % (comic_id, e))

    return None


def manual_metatag(ctx, issue_id, comic_id=None):
    """Tag metadata for a single issue."""
    try:
        if not _do_manual_metatag(issue_id, comicid=comic_id):
            return {"success": False, "error": "Could not tag the issue. Check the activity log for details."}
        return {"success": True}
    except Exception as e:
        logger.error("[METADATA] Metatag error: %s" % e)
        return {"success": False, "error": str(e)}


def bulk_metatag(ctx, comic_id, issue_ids):
    """Tag metadata for multiple issues."""
    try:
        _do_bulk_metatag(comic_id, issue_ids, registry=ctx.background_workers)
        return {"success": True, "count": len(issue_ids)}
    except Exception as e:
        logger.error("[METADATA] Bulk metatag error: %s" % e)
        return {"success": False, "error": str(e)}


def group_metatag(ctx, comic_id):
    """Tag metadata for all issues in a series."""
    try:
        _do_group_metatag(comic_id, registry=ctx.background_workers)
        return {"success": True}
    except Exception as e:
        logger.error("[METADATA] Group metatag error: %s" % e)
        return {"success": False, "error": str(e)}


def cmtag_series_arguments(issueid, comicid, comversion, seriesyear, agerating):
    """Volume label, reading order and age rating for `tagging.run`.

    Shared by manual metatagging and import finalization so an imported file is
    tagged with the same series fields as one tagged from the series page.
    """
    if runtime.current().config.CMTAG_START_YEAR_AS_VOLUME:
        if all([seriesyear is not None, seriesyear != "None"]):
            vol_label = seriesyear
        else:
            logger.warn(
                "Cannot populate the year for the series for some reason. Dropping down to numeric volume label."
            )
            vol_label = comversion
    else:
        vol_label = comversion

    readingorder = None
    if all([issueid is not None, comicid is not None]):
        roders = db.raw_select_all(
            "SELECT StoryArc, ReadingOrder from storyarcs WHERE ComicID=? AND IssueID=?", [comicid, issueid]
        )
        if roders is not None:
            readingorder = []
            for rd in roders:
                readingorder.append((rd["StoryArc"], rd["ReadingOrder"]))
            logger.fdebug("readingorder: %s" % (readingorder))

    return {"comversion": vol_label, "readingorder": readingorder, "agerating": agerating}


def _publish_tagged_archive(tagged, destination, original):
    """Only the issue's original file may be replaced by the tagger."""
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(destination), prefix=".comicarr-tag-", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        shutil.copy(tagged, staged)
        if os.path.normcase(destination) == os.path.normcase(original):
            os.replace(staged, destination)
        else:
            # Publish the complete conversion only if this name is still free.
            os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def _do_manual_metatag(issueid, comicid=None, group=False):
    """Tag metadata for a single issue. Extracted from WebInterface.manual_metatag."""
    module = "[MANUAL META-TAGGING]"
    try:
        issuedata = db.raw_select_one(
            "SELECT a.ComicVersion, a.ComicLocation, a.ComicYear, a.AgeRating, b.* FROM comics a LEFT JOIN issues b ON a.ComicID=b.ComicID WHERE b.IssueID=?",
            [issueid],
        )
        holding_table = "issues"
        if not issuedata:
            holding_table = "annuals"
            issuedata = db.raw_select_one(
                "SELECT a.ComicVersion, a.ComicLocation, a.ComicYear, a.AgeRating, b.* FROM comics a LEFT JOIN annuals b ON a.ComicID=b.ComicID WHERE b.IssueID=? AND b.Deleted != 1",
                [issueid],
            )
            if not issuedata:
                try:
                    from comicarr.app.activity.producers import emit_tag_activity

                    emit_tag_activity(
                        "failed",
                        issueid=issueid,
                        comicid=comicid,
                        reason_code="issue_not_found",
                        reason_detail="Unable to locate corresponding issueid: %s" % issueid,
                    )
                except Exception as e:
                    logger.fdebug("[ACTIVITY] tag.failed emit skipped: %s" % e)
                return False

        comversion = issuedata["ComicVersion"]
        dirName = issuedata["ComicLocation"]
        filename = os.path.join(dirName, issuedata["Location"])
        left_behind = os.path.isabs(issuedata["Location"])
        if left_behind:
            dirName = os.path.dirname(filename)
        if not os.path.exists(filename):
            file_check = list(Path(dirName).rglob("*" + issuedata["Location"]))
            if len(file_check) > 0:
                filename = str(file_check[0])
                dirName = str(Path(filename).parent.absolute())

        if not os.path.exists(filename):
            if all(
                [
                    runtime.current().config.MULTIPLE_DEST_DIRS is not None,
                    runtime.current().config.MULTIPLE_DEST_DIRS != "None",
                ]
            ):
                if os.path.exists(os.path.join(runtime.current().config.MULTIPLE_DEST_DIRS, os.path.basename(dirName))):
                    secondary_folder = os.path.join(
                        runtime.current().config.MULTIPLE_DEST_DIRS, os.path.basename(dirName)
                    )
                else:
                    ff = filers.FileHandlers(ComicID=issuedata["ComicID"])
                    secondary_folder = ff.secondary_folders(dirName)

                if os.path.join(secondary_folder, os.path.basename(filename)):
                    dirName = secondary_folder
                    filename = os.path.join(secondary_folder, os.path.basename(filename))
                    if not os.path.exists(filename):
                        file_check = list(Path(dirName).rglob("*" + issuedata["Location"]))
                        if len(file_check) > 0:
                            filename = str(file_check[0])
                            dirName = str(Path(filename).parent.absolute())

        if not os.path.exists(filename):
            logger.warn(
                "%s %s does not exist in the given location. Cannot metatag this filename due to this."
                % (module, filename)
            )
            try:
                from comicarr.app.activity.producers import emit_tag_activity

                emit_tag_activity(
                    "failed",
                    issueid=issueid,
                    comicid=comicid,
                    reason_code="file_not_found",
                    reason_detail="Unable to locate corresponding filename: %s" % filename,
                )
            except Exception as e:
                logger.fdebug("[ACTIVITY] tag.failed emit skipped: %s" % e)
            return False

        comicid = issuedata["ComicID"]
        seriesyear = issuedata["ComicYear"]
        agerating = issuedata["AgeRating"]
        comicname = issuedata["ComicName"]

        from comicarr.app.metadata import tagging

        metaresponse = tagging.run(
            dirName,
            issueid=issueid,
            filename=filename,
            manualmeta=True,
            **cmtag_series_arguments(issueid, comicid, comversion, seriesyear, agerating),
        )
    except ImportError:
        logger.warn(module + " the tagger could not be loaded.")
        metaresponse = "fail"

    if metaresponse == "fail" or str(metaresponse).startswith("file not found||"):
        logger.fdebug(module + " Unable to write metadata successfully - check comicarr.log file.")
        try:
            from comicarr.app.activity.producers import emit_tag_activity

            emit_tag_activity(
                "failed",
                issueid=issueid,
                comicid=comicid,
                comicname=comicname,
                seriesyear=seriesyear,
                reason_code="rar_named_cbz" if is_rar_named_cbz(filename) else "metadata_write_failed",
            )
        except Exception as e:
            logger.fdebug("[ACTIVITY] tag.failed emit skipped: %s" % e)
        return False
    elif metaresponse == "corrupt":
        logger.error(module + " This is a corrupt archive. The original file is left in place.")
        try:
            from comicarr.app.activity.producers import emit_tag_activity

            emit_tag_activity(
                "failed",
                issueid=issueid,
                comicid=comicid,
                comicname=comicname,
                seriesyear=seriesyear,
                reason_code="bad_archive",
                reason_detail="%s is a corrupt archive." % filename,
            )
        except Exception as e:
            logger.fdebug("[ACTIVITY] tag.failed emit skipped: %s" % e)
        return False
    elif metaresponse == filename:
        # Every selected tag is already in the file, so there is no copy to publish.
        fail = False
    else:
        dst_filename = os.path.basename(metaresponse)
        converted = os.path.basename(filename).lower() != dst_filename.lower()
        if not converted:
            dst_filename = os.path.basename(filename)
        dst = os.path.join(dirName, dst_filename)
        fail = False
        try:
            try:
                _publish_tagged_archive(metaresponse, dst, filename)
            except FileNotFoundError:
                secondary_root = runtime.current().config.MULTIPLE_DEST_DIRS
                if not secondary_root or secondary_root == "None" or not os.path.isfile(metaresponse):
                    raise
                secondary_folder = os.path.join(secondary_root, os.path.basename(dirName))
                if not os.path.isdir(secondary_folder):
                    secondary_folder = filers.FileHandlers(ComicID=comicid).secondary_folders(dirName)
                dst = os.path.join(secondary_folder, dst_filename)
                _publish_tagged_archive(metaresponse, dst, filename)
        except OSError as e:
            logger.warn("%s [%s] Unable to complete metatagging: %s" % (module, dst, e))
            fail = True
        else:
            if left_behind and dst != filename:
                db.upsert(holding_table, {"Location": dst}, {"IssueID": issueid})
            elif converted:
                db.upsert(holding_table, {"Location": dst_filename}, {"IssueID": issueid})

            # Keep the original until both publication and the location update succeeded.
            if converted:
                try:
                    os.remove(filename)
                except OSError as e:
                    logger.warn("%s Unable to remove original archive %s: %s" % (module, filename, e))
            logger.info("%s Successfully wrote metadata to %s" % (module, dst_filename))

        try:
            os.remove(metaresponse)
        except OSError:
            pass
        _remove_empty_cache_dir(module, os.path.dirname(metaresponse))

    if fail is False:
        if group is False:
            series_rescan.rescan_series(comicid)
        try:
            from comicarr.app.activity.producers import emit_tag_activity

            emit_tag_activity(
                "succeeded",
                issueid=issueid,
                comicid=comicid,
                comicname=comicname,
                seriesyear=seriesyear,
            )
        except Exception as e:
            logger.fdebug("[ACTIVITY] tag.succeeded emit skipped: %s" % e)
    else:
        try:
            from comicarr.app.activity.producers import emit_tag_activity

            emit_tag_activity(
                "failed",
                issueid=issueid,
                comicid=comicid,
                comicname=comicname,
                seriesyear=seriesyear,
                reason_code="metatag_copy_failed",
                reason_detail="Metatagging was not successful for %s" % dst_filename,
            )
        except Exception as e:
            logger.fdebug("[ACTIVITY] tag.failed emit skipped: %s" % e)
    return not fail


def _remove_empty_cache_dir(module, cache_dir):
    try:
        os.rmdir(cache_dir)
    except FileNotFoundError:
        return
    except OSError as e:
        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            logger.warn("%s Unable to remove temporary directory %s: %s" % (module, cache_dir, e))


def _tag_each_issue(comicinfo, issueinfo):
    """Tag every issue in a bulk or group run; one that fails does not stop the rest."""
    failed = 0
    started = time.monotonic()
    for position, ginfo in enumerate(issueinfo, start=1):
        if runtime.current().stopping.is_set():
            logger.warn(
                "[SERIES-METATAGGER][%s (%s)] Comicarr is stopping: %s of %s issues are not tagged. Tag the series again."
                % (comicinfo["ComicName"], comicinfo["ComicYear"], len(issueinfo) - position + 1, len(issueinfo))
            )
            break
        try:
            if not _do_manual_metatag(ginfo["IssueID"], group=True):
                failed += 1
        except Exception as e:
            failed += 1
            logger.error(
                "[SERIES-METATAGGER][%s (%s)] Issue %s could not be tagged, continuing with the rest: %s"
                % (comicinfo["ComicName"], comicinfo["ComicYear"], ginfo["IssueID"], e)
            )
        left = len(issueinfo) - position
        if left and cv.limit_reached_since(started):
            failed += left
            logger.warn(
                "[SERIES-METATAGGER][%s (%s)] ComicVine's request limit is reached, so %s more issues were not tried. "
                "Tag them again later." % (comicinfo["ComicName"], comicinfo["ComicYear"], left)
            )
            break
    if failed:
        logger.warn(
            "[SERIES-METATAGGER][%s (%s)] %s of %s issues could not be tagged."
            % (comicinfo["ComicName"], comicinfo["ComicYear"], failed, len(issueinfo))
        )
    return failed


def _thread_bulk_meta(comicinfo, issueinfo):
    """Worker thread for bulk metatag. Extracted from WebInterface.thread_that_bulk_meta."""
    _tag_each_issue(comicinfo, issueinfo)
    series_rescan.rescan_series(comicinfo["ComicID"])
    logger.info(
        "[SERIES-METATAGGER][%s (%s)] Finished (re)tagging of metadata for selected issues."
        % (comicinfo["ComicName"], comicinfo["ComicYear"])
    )
    logger.info(
        "[SERIES-METATAGGER] bulk complete for %s (%s) — %s issues"
        % (comicinfo["ComicName"], comicinfo["ComicYear"], len(issueinfo))
    )


def _do_bulk_metatag(ComicID, IssueIDs, threaded=False, registry=None):
    """Tag metadata for selected issues. Extracted from WebInterface.bulk_metatag."""
    cinfo = db.raw_select_one(
        "SELECT ComicLocation, ComicVersion, ComicYear, ComicName, AgeRating FROM comics WHERE ComicID=?", [ComicID]
    )

    comicinfo = {
        "ComicID": ComicID,
        "ComicName": cinfo["ComicName"],
        "ComicYear": cinfo["ComicYear"],
    }

    if not isinstance(IssueIDs, list):
        IssueIDs = [IssueIDs]

    placeholders = ",".join(["?" for _ in IssueIDs])
    query_params = [ComicID] + IssueIDs
    groupinfo = db.raw_select_all(
        "SELECT IssueID, Location FROM issues WHERE ComicID=? and IssueID IN (%s) and Location IS NOT NULL"
        % placeholders,
        query_params,
    )
    if runtime.current().config.ANNUALS_ON:
        groupinfo += db.raw_select_all(
            "SELECT IssueID, Location FROM annuals WHERE ComicID=? and IssueID IN (%s) and Location IS NOT NULL"
            % placeholders,
            query_params,
        )

    if len(groupinfo) == 0:
        logger.warn("No issues physically exist for me to (re)-tag.")
        return

    if (
        runtime.current().config.CV_BATCH_LIMIT_PROTECTION
        and len(groupinfo) > runtime.current().config.CV_BATCH_LIMIT_THRESHOLD
    ):
        warningMessage = (
            "CV Batch Limit Protection (%s) has been triggered trying to tag %s issues.  This will likely breach ComicVine API Limits."
            % (runtime.current().config.CV_BATCH_LIMIT_THRESHOLD, len(groupinfo))
        )
        logger.warn(
            "[SERIES-METATAGGER][%s (%s)] %s" % (comicinfo["ComicName"], comicinfo["ComicYear"], warningMessage)
        )
        try:
            from comicarr.app.activity.producers import emit_tag_activity

            emit_tag_activity(
                "failed",
                comicid=ComicID,
                comicname=cinfo["ComicName"],
                seriesyear=cinfo["ComicYear"],
                reason_code="cv_batch_limit",
                reason_detail=warningMessage,
                subject_level="series",
            )
        except Exception as e:
            logger.fdebug("[ACTIVITY] tag.failed @series emit skipped: %s" % e)
        return

    issueinfo = []
    for ginfo in groupinfo:
        issueinfo.append({"IssueID": ginfo["IssueID"], "Location": ginfo["Location"]})

    if threaded is False:
        start_background_thread(
            _thread_bulk_meta,
            args=(comicinfo, issueinfo),
            name="BulkMetadata",
            registry=registry,
        )
        return json.dumps({"status": "success"})
    else:
        _thread_bulk_meta(comicinfo, issueinfo)
        return json.dumps({"status": "success"})


def _thread_group_meta(comicinfo, issueinfo):
    """Worker thread for group metatag. Extracted from WebInterface.thread_that_meta."""
    _tag_each_issue(comicinfo, issueinfo)
    series_rescan.rescan_series(comicinfo["ComicID"])
    logger.info(
        "[SERIES-METATAGGER][%s (%s)] Finished complete series (re)tagging of metadata."
        % (comicinfo["ComicName"], comicinfo["ComicYear"])
    )


def _do_group_metatag(ComicID, threaded=False, registry=None):
    """Tag metadata for all issues in a series. Extracted from WebInterface.group_metatag."""
    cinfo = db.raw_select_one(
        "SELECT ComicLocation, ComicVersion, ComicYear, ComicName, AgeRating FROM comics WHERE ComicID=?", [ComicID]
    )

    comicinfo = {
        "ComicID": ComicID,
        "ComicName": cinfo["ComicName"],
        "ComicYear": cinfo["ComicYear"],
    }

    groupinfo = db.raw_select_all(
        "SELECT IssueID, Location FROM issues WHERE ComicID=? and Location IS NOT NULL", [ComicID]
    )
    if runtime.current().config.ANNUALS_ON:
        groupinfo += db.raw_select_all(
            "SELECT IssueID, Location FROM annuals WHERE ComicID=? and Location IS NOT NULL", [ComicID]
        )

    if len(groupinfo) == 0:
        logger.warn("No issues physically exist within the series directory for me to (re)-tag.")
        return

    if (
        runtime.current().config.CV_BATCH_LIMIT_PROTECTION
        and len(groupinfo) > runtime.current().config.CV_BATCH_LIMIT_THRESHOLD
    ):
        warningMessage = (
            "CV Batch Limit Protection (%s) has been triggered trying to tag %s issues.  This will likely breach ComicVine API Limits."
            % (runtime.current().config.CV_BATCH_LIMIT_THRESHOLD, len(groupinfo))
        )
        logger.warn(
            "[SERIES-METATAGGER][%s (%s)] %s" % (comicinfo["ComicName"], comicinfo["ComicYear"], warningMessage)
        )
        try:
            from comicarr.app.activity.producers import emit_tag_activity

            emit_tag_activity(
                "failed",
                comicid=ComicID,
                comicname=cinfo["ComicName"],
                seriesyear=cinfo["ComicYear"],
                reason_code="cv_batch_limit",
                reason_detail=warningMessage,
                subject_level="series",
            )
        except Exception as e:
            logger.fdebug("[ACTIVITY] tag.failed @series emit skipped: %s" % e)
        return

    issueinfo = []
    for ginfo in groupinfo:
        issueinfo.append({"IssueID": ginfo["IssueID"], "Location": ginfo["Location"]})

    if threaded is False:
        start_background_thread(
            _thread_group_meta,
            args=(comicinfo, issueinfo),
            name="GroupMetadata",
            registry=registry,
        )
        return json.dumps({"status": "success"})
    else:
        _thread_group_meta(comicinfo, issueinfo)
        return json.dumps({"status": "success"})


def IssueDetails(filelocation, IssueID=None, justinfo=False, comicname=None):
    from xml.dom.minidom import parseString

    issuetag = None
    if any([filelocation == "None", filelocation is None]):
        issue_data = cv.getComic(None, "single_issue", IssueID)
        IssueImage = getimage.retrieve_image(issue_data["image"])
        metadata_info = {"metadata_source": "ComicVine", "metadata_type": None}
        return {
            "metadata": issue_data,
            "datamode": "single_issue",
            "IssueImage": IssueImage,
            "metadata_source": metadata_info,
        }
    if justinfo is False:
        file_info = getimage.extract_image(filelocation, single=True, imquality="issue", comicname=comicname)
        IssueImage = file_info["ComicImage"]
        data = file_info["metadata"]
        if data:
            issuetag = "xml"
    else:
        IssueImage = "None"
        try:
            with zipfile.ZipFile(filelocation, "r") as inzipfile:
                for infile in sorted(inzipfile.namelist()):
                    if infile == "ComicInfo.xml":
                        logger.fdebug("Found ComicInfo.xml - now retrieving information.")
                        data = inzipfile.read(infile)
                        issuetag = "xml"
                        break
        except Exception:
            metadata_info = {"metadata_source": None, "metadata_type": None}
            logger.info(
                "ERROR. Unable to properly retrieve the cover for displaying. It's probably best to re-tag this file."
            )
            return {"IssueImage": IssueImage, "datamode": "file", "metadata": None, "metadata_source": metadata_info}

    if issuetag is None:
        data = None
        try:
            dz = zipfile.ZipFile(filelocation, "r")
            data = dz.comment
        except Exception:
            metadata_info = {"metadata_source": "ComicVine", "metadata_type": None}
            logger.warn("Unable to extract any metadata from within file.")
            return {"IssueImage": IssueImage, "datamode": "file", "metadata": None, "metadata_source": metadata_info}
        else:
            if data:
                issuetag = "comment"
                metadata_info = {"metadata_source": "ComicVine", "metadata_type": "comicbooklover"}
            else:
                metadata_info = {"metadata_source": None, "metadata_type": None}
                logger.warn("No metadata available in zipfile comment field.")
                return {
                    "IssueImage": IssueImage,
                    "datamode": "file",
                    "metadata": None,
                    "metadata_source": metadata_info,
                }

    logger.info("Tag returned as being: " + str(issuetag))

    if issuetag == "xml":
        dom = parseString(data)
        results = dom.getElementsByTagName("ComicInfo")
        metadata_info = {"metadata_source": None, "metadata_type": "comicinfo.xml"}

        for result in results:
            try:
                issue_title = result.getElementsByTagName("Title")[0].firstChild.wholeText
            except Exception:
                issue_title = "None"
            try:
                series_title = result.getElementsByTagName("Series")[0].firstChild.wholeText
            except Exception:
                series_title = "None"
            try:
                series_volume = result.getElementsByTagName("Volume")[0].firstChild.wholeText
            except Exception:
                series_volume = "None"
            try:
                issue_number = result.getElementsByTagName("Number")[0].firstChild.wholeText
            except Exception:
                issue_number = "None"
            try:
                summary = result.getElementsByTagName("Summary")[0].firstChild.wholeText
            except Exception:
                summary = "None"
            if "*List" in summary:
                summary_cut = summary.find("*List")
                summary = summary[:summary_cut]
            try:
                notes = result.getElementsByTagName("Notes")[0].firstChild.wholeText
            except Exception:
                notes = "None"
            else:
                if "CMXID" in notes:
                    mtype = "Comixology"
                elif any(["cvdb" in notes.lower(), "issue id" in notes.lower(), "comic vine" in notes.lower()]):
                    mtype = "ComicVine"
                else:
                    mtype = None
                metadata_info = {"metadata_source": mtype, "metadata_type": "comicinfo.xml"}
            try:
                year = result.getElementsByTagName("Year")[0].firstChild.wholeText
            except Exception:
                year = "None"
            try:
                month = result.getElementsByTagName("Month")[0].firstChild.wholeText
            except Exception:
                month = "None"
            try:
                day = result.getElementsByTagName("Day")[0].firstChild.wholeText
            except Exception:
                day = "None"
            try:
                writer = result.getElementsByTagName("Writer")[0].firstChild.wholeText
            except Exception:
                writer = None
            try:
                penciller = result.getElementsByTagName("Penciller")[0].firstChild.wholeText
            except Exception:
                penciller = None
            try:
                inker = result.getElementsByTagName("Inker")[0].firstChild.wholeText
            except Exception:
                inker = None
            try:
                colorist = result.getElementsByTagName("Colorist")[0].firstChild.wholeText
            except Exception:
                colorist = None
            try:
                letterer = result.getElementsByTagName("Letterer")[0].firstChild.wholeText
            except Exception:
                letterer = None
            try:
                cover_artist = result.getElementsByTagName("CoverArtist")[0].firstChild.wholeText
            except Exception:
                cover_artist = None
            try:
                editor = result.getElementsByTagName("Editor")[0].firstChild.wholeText
            except Exception:
                editor = None
            try:
                publisher = result.getElementsByTagName("Publisher")[0].firstChild.wholeText
            except Exception:
                publisher = "None"
            try:
                webpage = result.getElementsByTagName("Web")[0].firstChild.wholeText
            except Exception:
                webpage = "None"
            try:
                pagecount = result.getElementsByTagName("PageCount")[0].firstChild.wholeText
            except Exception:
                pagecount = 0

    elif issuetag == "comment":
        logger.info("CBL Tagging.")
        stripline = "Archive:  " + filelocation
        data = re.sub(stripline, "", data.decode("utf-8"))
        if data is None or data == "":
            return {"IssueImage": IssueImage}
        import ast

        ast_data = ast.literal_eval(str(data))
        ast_data["lastModified"]
        dt = ast_data["ComicBookInfo/1.0"]
        try:
            publisher = dt["publisher"]
        except Exception:
            publisher = None
        try:
            year = dt["publicationYear"]
        except Exception:
            year = None
        try:
            month = dt["publicationMonth"]
        except Exception:
            month = None
        try:
            day = dt["publicationDay"]
        except Exception:
            day = None
        try:
            issue_title = dt["title"]
        except Exception:
            issue_title = None
        try:
            series_title = dt["series"]
        except Exception:
            series_title = None
        try:
            issue_number = dt["issue"]
        except Exception:
            issue_number = None
        try:
            summary = dt["comments"]
        except Exception:
            summary = "None"
        editor = None
        colorist = None
        artist = None
        writer = None
        letterer = None
        cover_artist = None
        penciller = None
        inker = None
        try:
            series_volume = dt["volume"]
        except Exception:
            series_volume = None
        try:
            dt["credits"]
        except Exception:
            pass
        else:
            for cl in dt["credits"]:
                if cl["role"] == "Editor":
                    if editor == "None":
                        editor = cl["person"]
                    else:
                        editor += ", " + cl["person"]
                elif cl["role"] == "Colorist":
                    if colorist == "None":
                        colorist = cl["person"]
                    else:
                        colorist += ", " + cl["person"]
                elif cl["role"] == "Artist":
                    if artist == "None":
                        artist = cl["person"]
                    else:
                        artist += ", " + cl["person"]
                elif cl["role"] == "Writer":
                    if writer == "None":
                        writer = cl["person"]
                    else:
                        writer += ", " + cl["person"]
                elif cl["role"] == "Letterer":
                    if letterer == "None":
                        letterer = cl["person"]
                    else:
                        letterer += ", " + cl["person"]
                elif cl["role"] == "Cover":
                    if cover_artist == "None":
                        cover_artist = cl["person"]
                    else:
                        cover_artist += ", " + cl["person"]
                elif cl["role"] == "Penciller":
                    if penciller == "None":
                        penciller = cl["person"]
                    else:
                        penciller += ", " + cl["person"]
                elif cl["role"] == "Inker":
                    if inker == "None":
                        inker = cl["person"]
                    else:
                        inker += ", " + cl["person"]
        try:
            notes = dt["notes"]
        except Exception:
            notes = "None"
        try:
            webpage = dt["web"]
        except Exception:
            webpage = "None"
        try:
            pagecount = dt["pagecount"]
        except Exception:
            pagecount = "None"

    return {
        "metadata": {
            "title": issue_title,
            "series": series_title,
            "volume": series_volume,
            "issue_number": issue_number,
            "summary": summary,
            "notes": notes,
            "year": year,
            "month": month,
            "day": day,
            "writer": writer,
            "penciller": penciller,
            "inker": inker,
            "colorist": colorist,
            "letterer": letterer,
            "cover_artist": cover_artist,
            "editor": editor,
            "publisher": publisher,
            "webpage": webpage,
            "pagecount": pagecount,
        },
        "IssueImage": IssueImage,
        "datamode": "file",
        "metadata_source": metadata_info,
    }


def getImage(comicid, url, issueid=None, thumbnail_path=None, apicall=False, overwrite=False, wait=None):
    """Fetch a cover. ``wait`` replaces the pause before it, which is ComicVine's."""
    if thumbnail_path is None:
        if not os.path.exists(runtime.current().config.CACHE_DIR):
            try:
                os.makedirs(str(runtime.current().config.CACHE_DIR))
                if apicall is False:
                    logger.info("Cache Directory successfully created at: %s" % runtime.current().config.CACHE_DIR)
            except OSError:
                if apicall is False:
                    logger.error(
                        "Could not create cache dir. Check permissions of cache dir: %s"
                        % runtime.current().config.CACHE_DIR
                    )
        coverfile = os.path.join(runtime.current().config.CACHE_DIR, str(comicid) + ".jpg")
    else:
        coverfile = thumbnail_path

    if wait is not None:
        wait()
    elif runtime.current().config.CVAPI_RATE is None or runtime.current().config.CVAPI_RATE < 2:
        time.sleep(2)
    else:
        time.sleep(runtime.current().config.CVAPI_RATE)

    if apicall is False:
        logger.info("Attempting to retrieve the comic image for series")
    try:
        r = requests.get(
            url,
            params=None,
            stream=True,
            verify=runtime.current().config.CV_VERIFY,
            headers=runtime.current().cv_headers,
        )
    except Exception as e:
        if apicall is False:
            logger.warn("[ERROR: %s] Unable to download image from CV URL link: %s" % (e, url))
        coversize = 0
        statuscode = "400"
    else:
        statuscode = str(r.status_code)
        if apicall is False:
            logger.fdebug("comic image retrieval status code: %s" % statuscode)
        if statuscode != "200":
            if apicall is False:
                logger.warn(
                    "Unable to download image from CV URL link: %s [Status Code returned: %s]" % (url, statuscode)
                )
            coversize = 0
        else:
            if os.path.exists(coverfile) and overwrite:
                try:
                    os.remove(coverfile)
                except Exception:
                    pass
            with open(coverfile, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024):
                    if chunk:
                        f.write(chunk)
                        f.flush()
            statinfo = os.stat(coverfile)
            coversize = statinfo.st_size

        try:
            Image.open(coverfile)
        except OSError:
            logger.warn("Truncated image retrieved - trying alternate image file.")
            return {"coversize": coversize, "status": "retry"}
        return {"coversize": coversize, "status": "success"}

    if any([int(coversize) < 10000, statuscode != "200"]) and thumbnail_path is None:
        if apicall is False:
            logger.fdebug("invalid image link is here: %s" % url)
        if os.path.exists(coverfile):
            os.remove(coverfile)
        return {"coversize": coversize, "status": "retry"}
    else:
        return {"coversize": coversize, "status": "failed"}
