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

"""The folder monitor: scan each monitored folder for finished downloads."""

import os
import time

from comicarr.app.common import dates as common_dates
from comicarr.app.core import job_history, logger, runtime
from comicarr.app.downloads.left_behind import LeftBehind

# After a run, no early run for this many times as long as it took.
_REST = 10


class FolderCheck:
    """The scheduled ``monitor`` job."""

    def __init__(self):
        self.module = "[FOLDER-CHECK]"
        # What the folder watch goes by before it asks for a run ahead of time.
        self.running = False
        self.rest_until = 0.0
        self.left_behind = LeftBehind()

    def run(self):
        began = time.monotonic()
        self.running = True
        try:
            return self._scan()
        finally:
            ended = time.monotonic()
            self.rest_until = ended + _REST * (ended - began)
            self.running = False

    def _scan(self):
        if runtime.current().import_lock:
            logger.info(
                "There is an import currently running. In order to ensure successful import - deferring this until the import is finished."
            )
            return
        if runtime.current().config.CHECK_FOLDER is None:
            logger.warn(
                "%s Unable to initialise folder monitor properly - you need to specify a folder to monitor first"
                % self.module
            )
            runtime.current().scheduler.pause_job("monitor")
            runtime.current().monitor_status = "Paused"
        else:
            job_history.job_management(job="Folder Monitor", current_run=common_dates.utctimestamp(), status="Running")
            runtime.current().monitor_status = "Running"
            from comicarr.app.downloads import postprocessing
            from comicarr.app.downloads.pp_commands import monitored_folders

            finished = self._look_after_grabs(self.left_behind.before_scan) or {}
            failed = None
            for folder in monitored_folders(runtime.current().config):
                if not os.path.isdir(folder) or not os.access(folder, os.R_OK | os.X_OK):
                    logger.warn("%s Skipping monitored folder %s: it is missing or unreadable" % (self.module, folder))
                    continue
                logger.info("%s Checking folder %s for newly snatched downloads" % (self.module, folder))
                outcome = postprocessing.run({"nzb_name": "Manual Run", "nzb_folder": folder, "source": "monitor"})
                if outcome.status == "busy":
                    runtime.current().monitor_status = "Waiting"
                    job_history.job_management(job="Folder Monitor", status="Waiting")
                    return {"status": "IN PROGRESS"}
                if outcome.status == "failed":
                    failed = "Could not check %s: %s" % (folder, outcome.detail)
            self._look_after_grabs(self.left_behind.after_scan, finished)
            logger.info("%s Finished checking for newly snatched downloads" % self.module)
            job_history.job_management(
                job="Folder Monitor",
                last_run_completed=common_dates.utctimestamp(),
                status="Waiting",
                failure=failed is not None,
                failure_message=failed,
            )
            if failed is not None:
                # Else the scheduler notes a good run over it.
                return job_history.FAILED

    def _look_after_grabs(self, step, *args):
        """Run ``step``. A failure there must not keep the folders from being scanned."""
        try:
            return step(*args)
        except Exception as e:
            logger.warn("%s Could not look after unfinished grabs: %s" % (self.module, type(e).__name__))
