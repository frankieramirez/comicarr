#!/usr/bin/python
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

import ntpath
import os
import re
import time

import requests
from packaging.version import parse as parse_version

from comicarr.app.common.redaction import redact_sensitive_text
from comicarr.app.core import logger, pacing, runtime
from comicarr.app.downloads import cdh_mapping, client_state, retired_scripts

# ``SABnzbd.processor``'s status when it left a wait because the app stops.
STOPPING = "stopping"


def _stage_action_text(actions):
    """Join SAB stage_log actions so 'Failed' / 'moving' match list or string values."""
    if isinstance(actions, str):
        return actions
    if not actions:
        return ""
    return " ".join(str(part) for part in actions)


_RELEASE_NAME_KEYS = ("nzbname", "nzb_name", "name", "filename")


_ARCHIVE_EXTENSION = re.compile(r"\.(?:cbr|cbz|zip|rar|7z|pdf)$", re.IGNORECASE)


def normalize_release_name(value):
    """Compare SAB history names with the release name Comicarr stored.

    SAB keeps the ``nzbname`` it was given, while ``storage`` is often the
    archive (``.cbr`` / ``.cbz``) with dots or underscores instead of spaces.
    Issue numbers such as ``.013`` are part of the name, not an extension.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    text = os.path.basename(text)
    text = re.sub(r"\.nzb$", "", text, flags=re.IGNORECASE)
    text = _ARCHIVE_EXTENSION.sub("", text)
    text = text.replace("_", " ").replace(".", " ")
    return re.sub(r"\s+", " ", text).strip().casefold()


def release_names(*sources):
    """Return raw release-name strings from nzbinfo, journal payloads, or slots."""
    found = []
    seen = set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        blobs = [source]
        download_info = source.get("download_info")
        if isinstance(download_info, dict):
            blobs.append(download_info)
        for blob in blobs:
            for key in _RELEASE_NAME_KEYS:
                raw = blob.get(key)
                normalized = normalize_release_name(raw)
                if normalized and normalized not in seen:
                    seen.add(normalized)
                    found.append(raw)
    return found


def match_completed_slot(slots, names):
    """Return the single Completed history slot whose name matches, or None.

    More than one distinct ``nzo_id`` is ambiguous — importing the wrong
    archive is worse than leaving the row snatched for a manual retry.
    """
    wanted = {normalize_release_name(name) for name in names or ()}
    wanted.discard("")
    if not wanted:
        return None
    matches = []
    seen_ids = set()
    for slot in slots or []:
        if not isinstance(slot, dict) or slot.get("status") != "Completed":
            continue
        slot_names = {normalize_release_name(slot.get(key)) for key in ("nzb_name", "filename", "name")}
        storage = slot.get("storage") or ""
        if storage:
            base = os.path.basename(str(storage))
            slot_names.add(normalize_release_name(base))
        slot_names.discard("")
        if not (wanted & slot_names):
            continue
        nzo_id = slot.get("nzo_id")
        if nzo_id in seen_ids:
            continue
        seen_ids.add(nzo_id)
        matches.append(slot)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        logger.warn("[SABNZBD] %d completed history jobs match this release name; not choosing one." % len(matches))
    return None


def _accepted_nzo_id(sendresponse):
    """The client id from an addfile response. One job, one id.

    Joining every id concatenates them into a value that matches nothing in
    history. A missing id stays empty so acceptance can refuse the handoff.
    """
    raw_ids = sendresponse.get("nzo_ids")
    if isinstance(raw_ids, str):
        return raw_ids.strip()
    if isinstance(raw_ids, list):
        for raw in raw_ids:
            text = str(raw or "").strip()
            if text:
                return text
        return ""
    return str(sendresponse.get("nzo_id") or "").strip()


def _status_in_queue(response, nzo_id):
    """The status of ``nzo_id`` in an answer of SABnzbd's queue, or None when it is not listed."""
    queue = response.get("queue") if isinstance(response, dict) else None
    slots = queue.get("slots") if isinstance(queue, dict) else None
    for slot in slots or ():
        if isinstance(slot, dict) and slot.get("nzo_id") == nzo_id:
            return slot.get("status") or "Queued"
    return None


def _file_not_found(expected_file):
    """A completed job whose file Comicarr cannot see, with the folder it expected."""
    folder = os.path.dirname(str(expected_file)) if expected_file else None
    return {"status": "file not found", "failed": False, "expected_folder": folder or None}


def _job_folder(slot):
    """The job's own folder when SABnzbd reports a folder instead of a file.

    SABnzbd's ``storage`` is the file only when the job left exactly one. With
    more (a comic plus .nfo files) it is the folder. Only a folder named after
    the job is taken: a category that makes no job folders reports the folder
    it shares with other jobs. It must also hold a comic at its top level, or
    completed-download handling would call a good download failed. Returns
    None when there is no such folder here.
    """
    from comicarr.app.downloads.postprocess_pipeline import DEFAULT_EXTENSIONS

    storage = str(slot.get("storage") or "").rstrip("/\\")
    name = ntpath.basename(storage)
    jobs = {normalize_release_name(slot.get(key)) for key in ("name", "nzb_name")} - {""}
    # SABnzbd appends ".1", ".2" when the folder already exists.
    if not jobs & {normalize_release_name(name), normalize_release_name(re.sub(r"\.\d{1,3}$", "", name))}:
        return None
    config = runtime.current().config
    if config.SAB_DIRECT_UNPACK and config.SAB_DIRECTORY not in (None, "None"):
        folder = os.path.join(config.SAB_DIRECTORY, name)
    else:
        folder = storage
    try:
        entries = os.listdir(folder)
    except OSError:
        return None
    comics = (entry for entry in entries if entry.lower().endswith(DEFAULT_EXTENSIONS))
    return folder if any(os.path.isfile(os.path.join(folder, comic)) for comic in comics) else None


def _file_left_by_failed_script(slot):
    """The downloaded file of a job SABnzbd failed only because its script failed.

    With SABnzbd's "post-processing script can flag job as failed" switch on, a
    script that exits non-zero fails a job whose download and unpack were
    fine. SABnzbd then reports the script's last line as the failure message,
    keeps the job's final folder (a failed download gets a ``_FAILED_`` folder
    or stays in the incomplete folder beside its ``__ADMIN__`` data), and does
    not collapse a one-file folder to the file as it does for a completed job.
    Returns that one file, or None when the job failed for any other reason.
    """
    message = str(slot.get("fail_message") or "").strip()
    if not message or message != str(slot.get("script_line") or "").strip():
        return None
    folder = str(slot.get("storage") or "")
    if os.path.basename(folder.rstrip("/\\")).startswith("_FAILED_"):
        return None
    try:
        entries = os.listdir(folder)
    except OSError:
        return None
    if len(entries) != 1:
        return None
    path = os.path.join(folder, entries[0])
    return path if os.path.isfile(path) else None


class SABnzbd(object):
    def __init__(self, params):
        self.sab_url = runtime.current().config.SAB_HOST + "/api"
        self.params = params

    def sender(self, nzbpath=None, chkstatus=False):
        """Hand an NZB to SABnzbd, or query the queue when chkstatus is set.

        ``nzbpath`` is the .nzb already cached by search.py. It is uploaded as
        multipart content (``mode=addfile``), so the handoff completes inside
        this one request and SAB never reaches back into Comicarr for the file.
        See docs/adr/0002-handoff-no-callback.md.
        """
        try:
            from requests.packages.urllib3 import disable_warnings

            disable_warnings()
        except Exception:
            logger.warn("Unable to disable https warnings. Expect some spam if using https nzb providers.")

        files = None
        if chkstatus is not True:
            if not nzbpath:
                logger.error("No nzb file path was provided to send to SABnzbd.")
                return {"status": False}
            try:
                with open(nzbpath, "rb") as nzb_file:
                    nzb_content = nzb_file.read()
            except OSError as e:
                logger.error("Unable to read the cached nzb at %s: %s" % (nzbpath, e))
                return {"status": False}
            files = {"name": (os.path.basename(nzbpath), nzb_content, "application/x-nzb")}

        try:
            if chkstatus is True:
                sendit = requests.get(
                    self.sab_url, params=self.params, verify=runtime.current().config.SAB_VERIFY, timeout=30
                )
            else:
                tmp_apikey = self.params.pop("apikey")
                logger.fdebug("parameters set to %s" % self.params)
                self.params["apikey"] = tmp_apikey
                logger.fdebug("sending now to %s" % self.sab_url)
                sendit = requests.post(
                    self.sab_url,
                    data=self.params,
                    files=files,
                    verify=runtime.current().config.SAB_VERIFY,
                    timeout=30,
                )
            sendresponse = sendit.json()
            if chkstatus is True:
                queueinfo = sendresponse["queue"]
                if str(queueinfo["status"]).lower() == "paused":
                    return {"status": True}
                return {"status": False}
        except Exception as e:
            logger.warn(
                "[SAB-SEND] Failed to send to client. Error returned: %s"
                % redact_sensitive_text(e, secrets=(getattr(runtime.current().config, "SAB_APIKEY", None),))
            )
            return {"status": False}

        nzo_id = _accepted_nzo_id(sendresponse)
        if sendresponse["status"] is True and nzo_id:
            queue_params = {
                "status": True,
                "nzo_id": nzo_id,
                "queue": {
                    "mode": "queue",
                    "search": nzo_id,
                    "output": "json",
                    "apikey": runtime.current().config.SAB_APIKEY,
                },
            }
        else:
            queue_params = {"status": False}

        return queue_params

    def queuecheck(self, nzo_id, ignore_category=False):
        """Return True when ``nzo_id`` is still in SAB's active queue.

        Startup recovery passes ``ignore_category=True`` so a job moved via
        SAB's ``change_cat`` is still visible. Other callers keep the
        configured category filter.
        """
        if not nzo_id:
            return False
        params = {
            "mode": "queue",
            "nzo_ids": nzo_id,
            "output": "json",
            "apikey": runtime.current().config.SAB_APIKEY,
        }
        if not ignore_category and runtime.current().config.SAB_CATEGORY is not None:
            params["category"] = runtime.current().config.SAB_CATEGORY
        response = requests.get(
            self.sab_url,
            params=params,
            verify=getattr(runtime.current().config, "SAB_VERIFY", False),
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        queue = payload.get("queue") if isinstance(payload, dict) else None
        if not isinstance(queue, dict):
            return False
        for slot in queue.get("slots") or []:
            if isinstance(slot, dict) and slot.get("nzo_id") == nzo_id:
                return True
        return False

    def processor(self):
        nzo_id = self.params["nzo_id"]
        try:
            logger.fdebug("sending now to %s" % self.sab_url)
            tmp_apikey = self.params["queue"].pop("apikey")
            self.params["queue"].pop("search", None)  # gone when the job is watched again
            self.params["queue"]["nzo_ids"] = self.params["nzo_id"]
            # A known nzo_id is unique. SAB's category filter hides a job that
            # change_cat or sorting moved out of SAB_CATEGORY, so the monitor
            # never sees it finish (#1129).
            self.params["queue"].pop("category", None)
            logger.fdebug("[SAB-QUEUE] parameters set to %s" % self.params)
            self.params["queue"]["apikey"] = tmp_apikey
            if pacing.stopped_within(5):
                return {"status": STOPPING, "failed": False}
            h = requests.get(
                self.sab_url, params=self.params["queue"], verify=runtime.current().config.SAB_VERIFY, timeout=30
            )
        except Exception as e:
            logger.fdebug(
                "[SAB-QUEUE] uh-oh: %s"
                % redact_sensitive_text(e, secrets=(getattr(runtime.current().config, "SAB_APIKEY", None),))
            )
            return self.historycheck(self.params, ignore_category=True)
        else:
            queueresponse = h.json()
            logger.fdebug("successfully queried the queue for status")
            try:
                if queueresponse["noofslots"] == 1:
                    queueinfo = queueresponse["queue"]["slots"][0]
                    logger.info(
                        "monitoring ... detected download - %s [%s]" % (queueinfo["filename"], queueinfo["status"])
                    )
            except Exception:
                logger.warn("Unable to locate item within sabnzbd active queue - it could be finished already?")
                queueinfo = queueresponse["queue"]
            try:
                logger.fdebug("SABnzbd Queued item status : %s" % queueinfo["status"])
                logger.fdebug("SABnzbd Queued item mbleft : %s" % queueinfo["mbleft"])
                if str(queueinfo["status"]) == "Paused":
                    logger.warn("[WARNING] SABnzbd has the active queue Paused. CDH will not work in this state.")
                    return {"status": "queue_paused", "failed": False}
                while (
                    any(
                        [
                            str(queueinfo["status"]) == "Downloading",
                            str(queueinfo["status"]) == "Idle",
                            str(queueinfo["status"]) == "Queued",
                        ]
                    )
                    and float(queueinfo["mbleft"]) > 0
                ):
                    tmp_queue = self.params["queue"]
                    tmp_queue["nzo_ids"] = self.params["nzo_id"]
                    queue_resp = requests.get(
                        self.sab_url, params=tmp_queue, verify=runtime.current().config.SAB_VERIFY, timeout=30
                    )
                    queueresponse = queue_resp.json()
                    try:
                        queueinfo = queueresponse["queue"]["slots"][0]
                    except Exception:
                        # This nzo_id has left the active queue. Watching the
                        # whole queue's mbleft blocks every other completed job
                        # until SAB is idle, which is how a finished download
                        # stays Snatched (#1129).
                        break

                    logger.fdebug(
                        "status: %s -- mb_left: %s -- time_left: %s"
                        % (queueinfo["status"], queueinfo["mbleft"], queueinfo["timeleft"])
                    )
                    if pacing.stopped_within(5):
                        return {"status": STOPPING, "failed": False}
            except Exception as e:
                logger.warn("error: %s" % e)

            waiting = _status_in_queue(queueresponse, nzo_id)
            if waiting is not None:
                # Paused, checked before the download, held back, or fetching repair
                # files. A job that is in the queue is not in the history, which
                # would call it removed.
                return {"status": "unhandled status of: %s" % waiting, "failed": False}
            logger.info("File has now downloaded!")
            answer = self.historycheck(self.params, ignore_category=True)
            if answer["status"] == "nzb removed" and self.queuecheck(nzo_id, ignore_category=True):
                # A repair sent it back to the queue while the history was read.
                return {"status": "unhandled status of: Fetching", "failed": False}
            return answer

    def historycheck(self, nzbinfo, roundtwo=False, extract_counter=1, ignore_category=False, keep_history=False):
        """Look up one job in SABnzbd history and return its completion status.

        ``keep_history`` makes this a read-only probe: SAB_REMOVE_COMPLETED and
        SAB_REMOVE_FAILED are not applied here, so a caller that has not yet
        recorded the result durably (the completed-download sweep, the In
        Flight retry) can remove the history entry itself once it has.
        """
        sendresponse = nzbinfo["nzo_id"]
        hist_params = {"mode": "history", "failed": 0, "output": "json", "apikey": runtime.current().config.SAB_APIKEY}

        if not ignore_category and runtime.current().config.SAB_CATEGORY is not None:
            hist_params["category"] = runtime.current().config.SAB_CATEGORY

        sab_check = None
        if runtime.current().config.SAB_VERSION is None:
            sab_check = self.sab_versioncheck()

        if sab_check == "some value":
            hist_params["limit"] = 200
        else:
            try:
                min_sab = "3.2.0"
                sab_vers = runtime.current().config.SAB_VERSION
                if parse_version(sab_vers) >= parse_version(min_sab):
                    logger.fdebug("SABnzbd version is higher than 3.2.0. Querying history based on nzo_id directly.")
                    hist_params["nzo_ids"] = sendresponse
                else:
                    logger.fdebug("SABnzbd version is less than 3.2.0. Querying history based on history size of 200.")
                    hist_params["limit"] = 200
            except Exception as e:
                logger.warn(
                    "[SABNZBD-VERSION-CHECK] Exception encountered trying to compare installed version [%s] to [%s]. Setting history length to last 200 items. (error: %s)"
                    % (runtime.current().config.SAB_VERSION, min_sab, e)
                )
                hist_params["limit"] = 200

        found = {"status": False}
        nzo_exists = False
        hq = None

        try:
            hist = requests.get(
                self.sab_url, params=hist_params, verify=runtime.current().config.SAB_VERIFY, timeout=30
            )
            historyresponse = hist.json()
            histqueue = historyresponse["history"]
            for hq in histqueue["slots"]:
                logger.fdebug("nzo_id: %s --- %s [%s]" % (hq["nzo_id"], sendresponse, hq["status"]))
                retired = retired_scripts.retired_script_in(hq.get("script"))
                if hq["nzo_id"] == sendresponse and hq["status"] == "Failed" and retired is not None:
                    # A retired script always fails now (#1615); its failure
                    # must not turn a good download into a failed one.
                    rescued = _file_left_by_failed_script(hq)
                    if rescued is not None:
                        hq = dict(hq, status="Completed", storage=rescued)
                if hq["nzo_id"] == sendresponse and any([hq["status"] == "Completed", hq["status"] == "Running"]):
                    if hq["storage"] == "" and not roundtwo:
                        logger.fdebug(
                            f"[{hq['status']}] Storage entry was empty for Completed job.  Sleeping for {runtime.current().config.SAB_MOVING_DELAY}s to allow the process to fully finish before trying again."
                        )
                        time.sleep(runtime.current().config.SAB_MOVING_DELAY)
                        return self.historycheck(
                            nzbinfo, roundtwo=True, ignore_category=ignore_category, keep_history=keep_history
                        )

                    nzo_exists = True
                    logger.info("found matching completed item in history. Job has a status of %s" % hq["status"])
                    if retired is not None:
                        retired_scripts.note_seen(retired, "SABnzbd")

                    landed = hq["storage"] if os.path.isfile(hq["storage"]) else _job_folder(hq)
                    if landed is not None:
                        logger.fdebug("location found @ %s" % landed)
                        found = {
                            "status": True,
                            "name": ntpath.basename(landed),
                            "location": landed
                            if os.path.isdir(landed)
                            else os.path.abspath(os.path.join(landed, os.pardir)),
                            "failed": False,
                            "issueid": nzbinfo["issueid"],
                            "comicid": nzbinfo["comicid"],
                            "apicall": True,
                            "ddl": False,
                            "download_info": nzbinfo["download_info"],
                            "nzo_id": hq["nzo_id"],
                        }
                        self._consume_history(hq, keep_history)
                        break

                    elif all(
                        [
                            runtime.current().config.SAB_DIRECT_UNPACK,
                            runtime.current().config.SAB_DIRECTORY is not None,
                            runtime.current().config.SAB_DIRECTORY != "None",
                        ]
                    ):
                        try:
                            np = cdh_mapping.CDH_MAP(hq["storage"], sab=True)
                            new_path = np.the_sequence()
                        except Exception as e:
                            logger.warn(
                                "[ERROR] error returned during attempt to map [%s] --> root dir:[%s]. Error: %s"
                                % (hq["storage"], runtime.current().config.SAB_DIRECTORY, e)
                            )
                            self._consume_history(hq, keep_history)
                            return _file_not_found(hq["storage"])
                        else:
                            if new_path is None:
                                logger.warn(
                                    "[ERROR] Unable to remap the directory from SAB to Comicarr's configuration."
                                )
                                self._consume_history(hq, keep_history)
                                return _file_not_found(hq["storage"])
                            elif not os.path.isfile(new_path):
                                logger.fdebug(
                                    "[ERROR] Unable to locate path (%s) on the machine that is running Comicarr. If Comicarr and sabnzbd are on separate machines, you need to set a directory location that is accessible to both"
                                    % (new_path)
                                )
                                self._consume_history(hq, keep_history)
                                return _file_not_found(str(new_path))

                        logger.fdebug("location found @ %s" % new_path)
                        found = {
                            "status": True,
                            "name": ntpath.basename(new_path),
                            "location": os.path.abspath(os.path.join(new_path, os.pardir)),
                            "failed": False,
                            "issueid": nzbinfo["issueid"],
                            "comicid": nzbinfo["comicid"],
                            "apicall": True,
                            "ddl": False,
                            "download_info": nzbinfo["download_info"],
                            "nzo_id": hq["nzo_id"],
                        }
                        self._consume_history(hq, keep_history)
                        break

                    else:
                        logger.error(
                            "no file found where it should be @ %s - is there another script that moves things after completion ?"
                            % hq["storage"]
                        )
                        self._consume_history(hq, keep_history)
                        return _file_not_found(hq["storage"])

                elif hq["nzo_id"] == sendresponse and hq["status"] == "Failed":
                    nzo_exists = True
                    stage = hq["stage_log"]
                    logger.fdebug("stage: %s" % (stage,))
                    failed_stage_name = None
                    failed_action_text = None
                    for x in stage:
                        action_text = _stage_action_text(x.get("actions"))
                        if "Failed" in action_text:
                            failed_stage_name = x.get("name")
                            failed_action_text = action_text
                            if failed_stage_name in ("Unpack", "Repair"):
                                break
                    if "moving" in (failed_action_text or ""):
                        logger.warn(
                            "There was a failure in SABnzbd during the unpack/repair phase that caused a failure: %s"
                            % (failed_action_text,)
                        )
                    elif failed_stage_name in ("Unpack", "Repair"):
                        logger.warn(
                            "Failure occured during the Unpack/Repair phase of SABnzbd. This is probably a bad file: %s"
                            % (failed_action_text,)
                        )
                    else:
                        logger.warn(
                            "Failure returned from SABnzbd outside Unpack/Repair (stage=%s): %s"
                            % (failed_stage_name, failed_action_text)
                        )
                    failed_job = {
                        "name": re.sub(".nzb", "", hq["nzb_name"]).strip(),
                        "location": os.path.abspath(os.path.join(hq["storage"], os.pardir)),
                        "failed": True,
                        "issueid": nzbinfo.get("issueid"),
                        "comicid": nzbinfo.get("comicid"),
                        "apicall": True,
                        "ddl": False,
                        "download_info": nzbinfo.get("download_info"),
                        "nzo_id": hq["nzo_id"],
                    }
                    if runtime.current().config.FAILED_DOWNLOAD_HANDLING is True:
                        found = {"status": True, **failed_job}
                    else:
                        gave_up = client_state.sabnzbd_state(hq) == client_state.FAILED
                        found = {"status": "failed_no_auto_handling", "client_gave_up": gave_up, **failed_job}
                    self._consume_history(hq, keep_history)
                    break
                elif hq["nzo_id"] == sendresponse:
                    nzo_exists = True
                    logger.fdebug(
                        "nzo_id: %s found while processing queue in an unhandled status: %s"
                        % (hq["nzo_id"], hq["status"])
                    )
                    if (
                        hq["status"] in ["Queued", "Moving", "Extracting", "QuickCheck", "Repairing", "Verifying"]
                        and not roundtwo
                    ):
                        logger.fdebug(
                            "[%s(%s)] sleeping for %ss to allow the process to finish before trying again.."
                            % (hq["status"], extract_counter, runtime.current().config.SAB_MOVING_DELAY)
                        )
                        time.sleep(runtime.current().config.SAB_MOVING_DELAY)
                        if hq["status"] == "Extracting":
                            try:
                                to_delay = int(int(hq["bytes"]) / 25000000) + 2
                            except Exception:
                                to_delay = 4

                            if extract_counter < to_delay:
                                extract_counter += 1
                                return self.historycheck(
                                    nzbinfo,
                                    roundtwo=False,
                                    extract_counter=extract_counter,
                                    ignore_category=ignore_category,
                                    keep_history=keep_history,
                                )
                        return self.historycheck(
                            nzbinfo, roundtwo=True, ignore_category=ignore_category, keep_history=keep_history
                        )
                    else:
                        # Leave the job in SABnzbd: removing one that is still being
                        # processed cancels it, and with del_files deletes its data.
                        logger.warn(
                            "[SABNZBD] %s is still %s in SABnzbd; leaving it there instead of removing it."
                            % (hq["nzo_id"], hq["status"])
                        )
                        return {"failed": False, "status": "unhandled status of: %s" % (hq["status"])}

            if not nzo_exists:
                if not ignore_category:
                    logger.fdebug(
                        "[SABNZBD] %s was not in the category-filtered history; "
                        "retrying without the category filter." % sendresponse
                    )
                    return self.historycheck(
                        nzbinfo,
                        roundtwo=roundtwo,
                        extract_counter=extract_counter,
                        ignore_category=True,
                        keep_history=keep_history,
                    )
                matched = None if nzbinfo.get("_name_matched") else self.match_completed_history(nzbinfo)
                if matched and matched.get("nzo_id") and matched.get("nzo_id") != sendresponse:
                    logger.info(
                        "[SABNZBD] %s was not in history; matched completed job %s by release name."
                        % (sendresponse, matched.get("nzo_id"))
                    )
                    renamed = dict(nzbinfo)
                    renamed["nzo_id"] = matched.get("nzo_id")
                    renamed["_name_matched"] = True
                    return self.historycheck(renamed, roundtwo=True, ignore_category=True, keep_history=keep_history)
                logger.error("Cannot find nzb %s in the queue.  Was it removed?" % sendresponse)
                logger.fdebug(
                    "sleeping for %ss to allow the process to finish before trying again.."
                    % (runtime.current().config.SAB_MOVING_DELAY)
                )
                time.sleep(runtime.current().config.SAB_MOVING_DELAY)
                if roundtwo is False:
                    return self.historycheck(
                        nzbinfo, roundtwo=True, ignore_category=ignore_category, keep_history=keep_history
                    )
                else:
                    return {"status": "nzb removed", "failed": False}
        except requests.RequestException:
            raise
        except (ValueError, KeyError, TypeError) as e:
            logger.warn("error %s" % (e,))
            if hq and not keep_history:
                try:
                    self.remove_history(hq["nzo_id"], hq["status"])
                except Exception as remove_error:
                    logger.warn("Unable to remove SAB history after historycheck error: %s" % remove_error)
            return {"status": False, "failed": False}

        return found

    def _consume_history(self, slot, keep_history):
        """Apply the remove-from-history settings unless the caller is only probing."""
        if keep_history:
            return
        self.remove_history(slot["nzo_id"], slot["status"])

    def list_history_slots(self, search=None, limit=200):
        """Completed-download history without a category filter.

        ``nzo_ids`` plus ``category`` hides a job SAB moved. Name reconciliation
        needs the slot itself, so this listing does not filter by category.
        """
        params = {
            "mode": "history",
            "output": "json",
            "limit": str(limit),
            "apikey": runtime.current().config.SAB_APIKEY,
        }
        if search:
            params["search"] = search
        response = requests.get(
            self.sab_url,
            params=params,
            verify=getattr(runtime.current().config, "SAB_VERIFY", False),
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        history = payload.get("history") if isinstance(payload, dict) else None
        slots = history.get("slots") if isinstance(history, dict) else None
        if not isinstance(slots, list):
            return []
        return [slot for slot in slots if isinstance(slot, dict)]

    def match_completed_history(self, nzbinfo):
        """Find one Completed history slot by release name. None if ambiguous."""
        names = release_names(nzbinfo)
        if not names:
            return None
        search_limit = 50
        slots = self.list_history_slots(search=names[0], limit=search_limit)
        if len(slots) >= search_limit:
            # A full page can hide a second job with the same name, so one
            # match there is not proof the name is unambiguous.
            return None
        # SAB's search is a literal substring match, so a job whose name is
        # spelled differently (dots vs. spaces) is missing from the search
        # page. Check the recent listing too before calling one match unique.
        return match_completed_slot(slots + self.list_history_slots(limit=200), names)

    def remove_history(self, nzo_id, status):
        config = runtime.current().config
        if config.SAB_REMOVE_FAILED if status == "Failed" else config.SAB_REMOVE_COMPLETED:
            logger.info("[Sabnzbd Completed History Removal] Download is complete - removing item from history..")
            hist_params = {
                "mode": "history",
                "name": "delete",
                "value": nzo_id,
                "output": "json",
                "apikey": runtime.current().config.SAB_APIKEY,
            }

            if status == "Failed":
                hist_params["del_files"] = 1

            try:
                rh = requests.get(
                    self.sab_url, params=hist_params, verify=runtime.current().config.SAB_VERIFY, timeout=30
                )
                rhistory = rh.json()
            except Exception as e:
                logger.warn("[Sabnzbd Completed History Removal] Unable to remove item - error returned: %s" % e)
            else:
                if rhistory["status"] is True:
                    logger.info("[Sabnzbd Completed History Removal] Item successfully removed from history..")
                else:
                    logger.warn("[Sabnzbd Completed History Removal] Unable to remove item from history..")

    def sab_versioncheck(self):
        params = {"mode": "version", "output": "json", "apikey": runtime.current().config.SAB_APIKEY}
        try:
            response = requests.get(
                self.sab_url,
                params=params,
                verify=runtime.current().config.SAB_VERIFY,
                timeout=30,
            )
        except Exception as e:
            logger.warn(
                "[SABNZBD-VERSION-TEST] Exception encountered trying to retrieve SABnzbd version: %s. Setting history length to last 200 items."
                % e
            )
            return "some value"

        if response.status_code != 200:
            logger.warn(
                "[SABNZBD-VERSION-TEST] SABnzbd version endpoint returned status %s. Setting history length to last 200 items."
                % response.status_code
            )
            return "some value"

        try:
            payload = response.json()
        except (TypeError, ValueError):
            version = response.text.strip()
        else:
            version = payload.get("version") if isinstance(payload, dict) else response.text.strip()

        if not version:
            logger.warn("[SABNZBD-VERSION-TEST] SABnzbd returned no version. Setting history length to last 200 items.")
            return "some value"

        runtime.current().config.SAB_VERSION = str(version)
        logger.fdebug("[SABNZBD-VERSION-TEST] Detected SABnzbd version: %s" % runtime.current().config.SAB_VERSION)
        return None
