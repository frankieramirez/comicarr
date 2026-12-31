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

import http.client
import os
import re
import xmlrpc.client
from base64 import standard_b64encode

from comicarr.app.core import logger, runtime
from comicarr.app.downloads import cdh_mapping, retired_scripts


def failure_cause(status):
    """The part of an NZBGet ``FAILURE/<cause>`` history status that names the cause.

    ``FAILURE/PAR`` -> ``par``, ``FAILURE/UNPACK`` -> ``unpack``,
    ``FAILURE/HEALTH`` -> ``health``. None when the status names no cause.
    """
    match = re.match(r"^\s*FAILURE/([A-Za-z0-9_-]{1,32})\s*$", str(status or ""))
    return match.group(1).lower() if match else None


def _retired_script(history_item):
    """Return the retired client-side script this job ran, or None (#1615)."""
    names = [x.get("Name") for x in history_item.get("ScriptStatuses") or []]
    names += [x.get("Name") for x in history_item.get("Parameters") or [] if x.get("Value") == "yes"]
    return retired_scripts.retired_script_in(*names)


def _download_succeeded(status, retired):
    """Whether NZBGet's final status means the files are there to process.

    ``WARNING/SCRIPT`` is a good download whose post-processing script failed.
    A retired script always fails now, so its failure must not hide the
    download from Completed Download Handling.
    """
    if "SUCCESS" in status:
        return True
    return retired is not None and status == "WARNING/SCRIPT"


# A person said that these are good; NZBGet itself checked nothing.
_MARKED_BY_HAND = ("SUCCESS/GOOD", "SUCCESS/MARK")


def _size_is_right(history_item):
    size = history_item["FileSizeMB"]
    return size * 0.95 <= history_item["DownloadedSizeMB"] <= size * 1.05


STILL_DOWNLOADING = "still_downloading"

# Seconds to wait for NZBGet to answer a status call. It builds the whole
# history before it sends the first byte, so this is above the 30 the other
# clients get.
STATUS_TIMEOUT = 60


def _transport(url, timeout):
    """The transport ``ServerProxy`` picks for this URL, with a socket timeout."""
    base = xmlrpc.client.SafeTransport if url.startswith("https") else xmlrpc.client.Transport

    class TimedTransport(base):
        def make_connection(self, host):
            connection = super().make_connection(host)
            connection.timeout = timeout
            return connection

    return TimedTransport()


def submit(filename):
    """Hand one NZB file to NZBGet; a host it can't use counts as a refused hand-off."""
    try:
        client = NZBGet()
    except ValueError as e:
        logger.error("[NZB-GET] %s. Correct it under Settings, Download Clients." % e)
        return {"status": False}
    return client.sender(filename)


class NZBGet(object):
    def __init__(self, timeout=None):
        """``timeout`` is for status calls only.

        Adding an NZB waits without one: NZBGet may have accepted an upload
        that timed out here, and the same release would then be sent again.
        """
        if runtime.current().config.NZBGET_HOST[:5] == "https":
            protocol = "https"
            nzbget_host = runtime.current().config.NZBGET_HOST[8:]
        elif runtime.current().config.NZBGET_HOST[:4] == "http":
            protocol = "http"
            nzbget_host = runtime.current().config.NZBGET_HOST[7:]
        else:
            raise ValueError("The NZBGet host must start with http:// or https://")
        url = "%s://%s:%s"
        val = (protocol, nzbget_host, runtime.current().config.NZBGET_PORT)
        if runtime.current().config.NZBGET_SUB:
            if not runtime.current().config.NZBGET_SUB.startswith("/"):
                runtime.current().config.NZBGET_SUB = "/" + runtime.current().config.NZBGET_SUB
            if runtime.current().config.NZBGET_SUB.endswith("/"):
                runtime.current().config.NZBGET_SUB = runtime.current().config.NZBGET_SUB[:-1]
            url = "%s://%s:%s%s"
            val = val + (runtime.current().config.NZBGET_SUB,)

        logon_info = ""
        if runtime.current().config.NZBGET_USERNAME is not None:
            logon_info = "%s:"
            val = val + (runtime.current().config.NZBGET_USERNAME,)
        if runtime.current().config.NZBGET_PASSWORD is not None:
            if logon_info == "":
                logon_info = ":%s"
            else:
                logon_info += "%s"
            val = val + (runtime.current().config.NZBGET_PASSWORD,)
        if logon_info != "":
            url = url + "/" + logon_info
        url = url + "/xmlrpc"

        if runtime.current().config.NZBGET_SUB:
            self.display_url = "%s://%s:%s%s/xmlrpc" % (
                protocol,
                nzbget_host,
                runtime.current().config.NZBGET_PORT,
                runtime.current().config.NZBGET_SUB,
            )
        else:
            self.display_url = "%s://%s:%s/xmlrpc" % (protocol, nzbget_host, runtime.current().config.NZBGET_PORT)

        self.nzb_url = url % val

        self.server = xmlrpc.client.ServerProxy(
            self.nzb_url, transport=None if timeout is None else _transport(self.nzb_url, timeout)
        )

    def sender(self, filename, test=False):
        if runtime.current().config.NZBGET_PRIORITY:
            if any(
                [
                    runtime.current().config.NZBGET_PRIORITY == "Default",
                    runtime.current().config.NZBGET_PRIORITY == "Normal",
                ]
            ):
                nzbgetpriority = 0
            elif runtime.current().config.NZBGET_PRIORITY == "Low":
                nzbgetpriority = -50
            elif runtime.current().config.NZBGET_PRIORITY == "High":
                nzbgetpriority = 50
            elif runtime.current().config.NZBGET_PRIORITY == "Very High":
                nzbgetpriority = 100
            elif runtime.current().config.NZBGET_PRIORITY == "Force":
                nzbgetpriority = 900
            elif runtime.current().config.NZBGET_PRIORITY == "Paused":
                nzbgetpriority = -100
        else:
            nzbgetpriority = 0

        with open(filename, "rb") as in_file:
            nzbcontent = in_file.read()
            nzbcontent64 = standard_b64encode(nzbcontent).decode("utf-8")

        try:
            logger.fdebug("sending now to %s" % self.display_url)
            if runtime.current().config.NZBGET_CATEGORY is None:
                nzb_category = ""
            else:
                nzb_category = runtime.current().config.NZBGET_CATEGORY
            sendresponse = self.server.append(
                filename, nzbcontent64, nzb_category, nzbgetpriority, False, False, "", 0, "SCORE"
            )
        except http.client.socket.error as e:
            nzb_url = re.sub(runtime.current().config.NZBGET_PASSWORD, "REDACTED", str(e))
            logger.error("Please check your NZBget host and port (if it is running). Tested against: %s" % nzb_url)
            return {"status": False}
        except xmlrpc.client.ProtocolError as e:
            logger.info(
                e,
            )
            if e.errmsg == "Unauthorized":
                err = re.sub(runtime.current().config.NZBGET_PASSWORD, "REDACTED", e.errmsg)
                logger.error("Unauthorized username / password provided: %s" % err)
                return {"status": False}
            else:
                err = "Protocol Error: %s" % re.sub(runtime.current().config.NZBGET_PASSWORD, "REDACTED", e.errmsg)
                logger.error("Protocol error returned: %s" % err)
                return {"status": False}
        except Exception as e:
            logger.warn("uh-oh: %s" % re.sub(runtime.current().config.NZBGET_PASSWORD, "REDACTED", str(e)))
            return {"status": False}
        else:
            if sendresponse <= 0:
                logger.warn("Invalid response received after sending to NZBGet: %s" % sendresponse)
                return {"status": False}
            else:
                return {"status": True, "NZBID": sendresponse}

    def processor(self, nzbinfo):
        nzbid = nzbinfo["NZBID"]
        try:
            logger.fdebug("Now checking the active queue of nzbget for the download")
            queueinfo = self.server.listgroups()
        except Exception as e:
            logger.warn("Error attempting to retrieve active queue listing: %s" % e)
            return {"status": False, "unreachable": True}
        else:
            logger.fdebug("valid queue result returned. Analyzing...")
            queuedl = [qu for qu in queueinfo if str(qu["NZBID"]) == str(nzbid)]
            if len(queuedl) == 0:
                logger.warn("Unable to locate NZBID %s in active queue. Could it be finished already ?" % nzbid)
                return self.historycheck(nzbinfo)

            # The NZB monitor is one thread for every NZBGet job, so this looks
            # once and never waits: the monitor puts an unfinished job at the
            # back of the line and checks the others first. ``unfinished`` tells
            # it which of those this same answer already covers.
            job = queuedl[0]
            logger.fdebug(
                "NZBID %s is still in the NZBGet queue: status %s, %s of %s MB left"
                % (nzbid, job.get("Status"), job.get("RemainingSizeMB"), job.get("FileSizeMB"))
            )
            return {
                "status": STILL_DOWNLOADING,
                "failed": False,
                "unfinished": frozenset(str(qu["NZBID"]) for qu in queueinfo),
            }

    def queuecheck(self, nzbid):
        """True when NZBGet still has the job in its active queue.

        NZBGet reports NZBID as an integer; a saved handoff holds it as a
        string, so compare the two as text (#1263).
        """
        return any(str(qu.get("NZBID")) == str(nzbid) for qu in self.server.listgroups())

    def historycheck(self, nzbinfo):
        nzbid = nzbinfo["NZBID"]
        history = self.server.history(True)
        destdir = None
        hq = [hs for hs in history if str(hs["NZBID"]) == str(nzbid)]
        if len(hq) > 0:
            logger.fdebug("found matching completed item in history. Job has a status of %s" % hq[0]["Status"])
            retired = _retired_script(hq[0])
            if retired is not None:
                retired_scripts.note_seen(retired, "NZBGet")

            # NZBGet leaves the repair files on the server when nothing is broken, so a good
            # download is often smaller than its NZB. Its size says nothing after NZBGet's own checks.
            if _download_succeeded(hq[0]["Status"], retired) and (
                hq[0]["Status"] not in _MARKED_BY_HAND or _size_is_right(hq[0])
            ):
                logger.fdebug("%s has final file size of %sMB" % (hq[0]["Name"], hq[0]["DownloadedSizeMB"]))
                if os.path.isdir(hq[0]["DestDir"]):
                    destdir = hq[0]["DestDir"]
                    logger.fdebug("location found @ %s" % destdir)
                elif runtime.current().config.NZBGET_DIRECTORY is None:
                    logger.fdebug(
                        "Unable to locate path (%s) on the machine that is running Comicarr. If Comicarr and nzbget are on separate machines, you need to set a directory location that is accessible to both"
                        % hq[0]["DestDir"]
                    )
                    return {"status": "file not found", "failed": False}

            elif all(["COPY" in hq[0]["Status"], int(hq[0]["FileSizeMB"]) > 0, hq[0]["DeleteStatus"] == "COPY"]):
                if hq[0]["Deleted"] is False:
                    config = self.server.config()
                    cDestDir = None
                    for x in config:
                        if x["Name"] == "TempDir":
                            cTempDir = x["Value"]
                        elif x["Name"] == "DestDir":
                            cDestDir = x["Value"]
                        if cDestDir is not None:
                            break

                    if cTempDir in hq[0]["DestDir"]:
                        destdir2 = re.sub(cTempDir, cDestDir, hq[0]["DestDir"]).strip()
                        if not destdir2.endswith(os.sep):
                            destdir2 = destdir2 + os.sep
                        destdir = os.path.join(destdir2, hq[0]["Name"])
                        logger.fdebug("NZBGET Destination dir set to: %s" % destdir)
                else:
                    history_del = self.server.editqueue("HistoryMarkBad", "", hq[0]["NZBID"])
                    if history_del is False:
                        logger.fdebug(
                            "[NZBGET] Unable to delete item (%s)from history so I can redownload a clean copy."
                            % hq[0]["NZBName"]
                        )
                        return {"status": "failure", "failed": False}
                    else:
                        logger.fdebug(
                            "[NZBGET] Successfully removed prior item (%s) from history. Attempting to get another version."
                            % hq[0]["NZBName"]
                        )
                        return {
                            "status": True,
                            "name": re.sub(".nzb", "", hq[0]["NZBName"]).strip(),
                            "location": os.path.abspath(os.path.join(hq[0]["DestDir"], os.pardir)),
                            "failed": True,
                            "issueid": nzbinfo["issueid"],
                            "comicid": nzbinfo["comicid"],
                            "apicall": True,
                            "ddl": False,
                            "download_info": nzbinfo["download_info"],
                        }
            elif "FAILURE" in hq[0]["Status"]:
                logger.warn(
                    "item is in a %s status. Considering this a FAILED attempted download for NZBID %s - %s"
                    % (hq[0]["Status"], hq[0]["NZBID"], hq[0]["NZBName"])
                )
                return {
                    "status": True,
                    "name": re.sub(".nzb", "", hq[0]["NZBName"]).strip(),
                    "location": os.path.abspath(os.path.join(hq[0]["DestDir"], os.pardir)),
                    "failed": True,
                    "fail_cause": failure_cause(hq[0]["Status"]),
                    "issueid": nzbinfo["issueid"],
                    "comicid": nzbinfo["comicid"],
                    "apicall": True,
                    "ddl": False,
                    "download_info": nzbinfo["download_info"],
                }
            else:
                logger.warn(
                    "no file found where it should be @ %s - is there another script that moves things after completion ?"
                    % hq[0]["DestDir"]
                )
                return {"status": "file not found", "failed": False}

            if runtime.current().config.NZBGET_DIRECTORY is not None:
                logger.fdebug("DestDir being passed to cdh conversion is: %s" % hq[0]["DestDir"])
                cdh = cdh_mapping.CDH_MAP(hq[0]["DestDir"], nzbget=True, nzbget_server=self.server)
                destdir = cdh.the_sequence()
                if destdir is not None:
                    logger.fdebug("NZBGet Destination folder Successfully set via config to: %s" % destdir)
                else:
                    logger.fdebug(
                        "Unable to locate path (%s) on the machine that is running Comicarr. If Comicarr and nzbget are on separate machines, you need to set a directory location that is accessible to both"
                        % hq[0]["DestDir"]
                    )
                    return {"status": "file not found", "failed": False}

            if destdir is not None:
                return {
                    "status": True,
                    "name": re.sub(".nzb", "", hq[0]["Name"]).strip(),
                    "location": destdir,
                    "failed": False,
                    "issueid": nzbinfo["issueid"],
                    "comicid": nzbinfo["comicid"],
                    "apicall": True,
                    "ddl": False,
                    "download_info": nzbinfo["download_info"],
                }
        else:
            logger.warn("Could not find completed NZBID %s in history" % nzbid)
            return {"status": False}
