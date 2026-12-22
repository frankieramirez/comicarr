#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The operator's on-snatch script, and the ``comicarr_*`` variables it receives."""

import json
import os
import re
import shlex
import subprocess
import sys

from comicarr.app.core import logger, runtime


def run_snatch_script(vars):
    """Run the operator's SNATCH_SCRIPT with the snatch described in its environment.

    Returns True once the script has run, False when it could not be started.
    """
    comicarr_env = os.environ.copy()
    shell_cmd = sys.executable
    runscript = runtime.current().config.SNATCH_SCRIPT
    if runtime.current().config.SNATCH_SHELL_LOCATION is not None:
        shell_cmd = runtime.current().config.SNATCH_SHELL_LOCATION
    if "torrentinfo" in vars:
        if "hash" in vars["torrentinfo"]:
            comicarr_env["comicarr_release_hash"] = vars["torrentinfo"]["hash"]
        if "torrent_filename" in vars["torrentinfo"]:
            comicarr_env["comicarr_torrent_filename"] = vars["torrentinfo"]["torrent_filename"]
        if "name" in vars["torrentinfo"]:
            comicarr_env["comicarr_release_name"] = vars["torrentinfo"]["name"]
        if "folder" in vars["torrentinfo"]:
            comicarr_env["comicarr_release_folder"] = vars["torrentinfo"]["folder"]
        if "label" in vars["torrentinfo"]:
            comicarr_env["comicarr_release_label"] = vars["torrentinfo"]["label"]
        if "total_filesize" in vars["torrentinfo"]:
            comicarr_env["comicarr_release_filesize"] = str(vars["torrentinfo"]["total_filesize"])
        if "time_started" in vars["torrentinfo"]:
            comicarr_env["comicarr_release_start"] = str(vars["torrentinfo"]["time_started"])
        if "filepath" in vars["torrentinfo"]:
            comicarr_env["comicarr_torrent_file"] = str(vars["torrentinfo"]["filepath"])
        else:
            try:
                comicarr_env["comicarr_release_files"] = "|".join(vars["torrentinfo"]["files"])
            except TypeError:
                comicarr_env["comicarr_release_files"] = "|".join(json.dumps(vars["torrentinfo"]["files"]))
    elif "nzbinfo" in vars:
        comicarr_env["comicarr_release_id"] = vars["nzbinfo"]["id"]
        if "client_id" in vars["nzbinfo"]:
            comicarr_env["comicarr_client_id"] = vars["nzbinfo"]["client_id"]
        comicarr_env["comicarr_release_nzbname"] = vars["nzbinfo"]["nzbname"]
        comicarr_env["comicarr_release_link"] = vars["nzbinfo"]["link"]
        comicarr_env["comicarr_release_nzbpath"] = vars["nzbinfo"]["nzbpath"]
        if "blackhole" in vars["nzbinfo"]:
            comicarr_env["comicarr_release_blackhole"] = vars["nzbinfo"]["blackhole"]
    comicarr_env["comicarr_release_provider"] = vars["provider"]
    if "comicinfo" in vars:
        try:
            if vars["comicinfo"]["comicid"] is not None:
                comicarr_env["comicarr_comicid"] = vars["comicinfo"]["comicid"]
            else:
                comicarr_env["comicarr_comicid"] = "None"
        except Exception:
            pass
        try:
            if vars["comicinfo"]["issueid"] is not None:
                comicarr_env["comicarr_issueid"] = vars["comicinfo"]["issueid"]
            else:
                comicarr_env["comicarr_issueid"] = "None"
        except Exception:
            pass
        try:
            if vars["comicinfo"]["issuearcid"] is not None:
                comicarr_env["comicarr_issuearcid"] = vars["comicinfo"]["issuearcid"]
            else:
                comicarr_env["comicarr_issuearcid"] = "None"
        except Exception:
            pass
        comicarr_env["comicarr_comicname"] = vars["comicinfo"]["comicname"]
        comicarr_env["comicarr_issuenumber"] = str(vars["comicinfo"]["issuenumber"])
        try:
            comicarr_env["comicarr_comicvolume"] = str(vars["comicinfo"]["volume"])
        except Exception:
            pass
        try:
            comicarr_env["comicarr_seriesyear"] = str(vars["comicinfo"]["seriesyear"])
        except Exception:
            pass
        try:
            comicarr_env["comicarr_issuedate"] = str(vars["comicinfo"]["issuedate"])
        except Exception:
            pass

    comicarr_env["comicarr_release_pack"] = str(vars["pack"])
    if vars["pack"] is True:
        if vars["pack_numbers"] is not None:
            comicarr_env["comicarr_release_pack_numbers"] = vars["pack_numbers"]
        if vars["pack_issuelist"] is not None:
            comicarr_env["comicarr_release_pack_issuelist"] = vars["pack_issuelist"]
    comicarr_env["comicarr_method"] = vars["method"]
    comicarr_env["comicarr_client"] = vars["clientmode"]

    logger.fdebug("Initiating on-snatch script detection.")
    with open(runscript, "r") as f:
        first_line = f.readline()

    if runscript.endswith(".sh"):
        shell_cmd = re.sub("#!", "", first_line)
        if shell_cmd == "" or shell_cmd is None:
            shell_cmd = "/bin/bash"

    curScriptName = shell_cmd + " " + runscript
    logger.fdebug("snatch script detected...enabling: " + str(curScriptName))

    script_cmd = shlex.split(curScriptName)
    logger.fdebug("Executing command " + str(script_cmd))
    try:
        subprocess.call(script_cmd, env=dict(comicarr_env))
    except OSError:
        logger.warn("Unable to run extra_script: " + str(script_cmd))
        return False
    except TypeError as e:
        bad_environment = False
        for key, value in comicarr_env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                bad_environment = True
                if key in os.environ:
                    logger.error("Invalid global environment variable: {k!r} = {v!r}".format(k=key, v=value))
                else:
                    logger.error("Invalid Comicarr environment variable: {k!r} = {v!r}".format(k=key, v=value))
        if not bad_environment:
            raise e
    else:
        return True
