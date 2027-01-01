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

import os
import urllib.parse

import requests
from requests.auth import HTTPBasicAuth

import comicarr
from comicarr.app.common import numbers as common_numbers
from comicarr.app.common.remote_artifacts import DOWNLOAD_READ_SIZE, resumable_chunks
from comicarr.app.core import db, logger, runtime
from comicarr.app.downloads import silent_hosts
from comicarr.app.library import directories


class _KeyAuth(HTTPBasicAuth):
    """Send the API key to Pixeldrain alone: the first link of a download can be one on GetComics."""

    def __call__(self, request):
        url = urllib.parse.urlsplit(request.url)
        if url.scheme == "https" and url.hostname == "pixeldrain.com":
            return super().__call__(request)
        return request


class PixelDrain(object):
    def __init__(self):
        self.dl_location = runtime.current().config.DDL_LOCATION
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1",
            "Referer": "https://pixeldrain.com",
        }
        self.session = requests.Session()
        key = (getattr(runtime.current().config, "PIXELDRAIN_API_KEY", None) or "").strip()
        if key and key != "None":
            self.session.auth = _KeyAuth("", key)

        if runtime.current().config.ENABLE_PROXY:
            self.session.proxies.update(
                {"http": runtime.current().config.HTTP_PROXY, "https": runtime.current().config.HTTPS_PROXY}
            )

    def _file_info(self, file_id):
        return self.session.get(
            f"https://pixeldrain.com/api/file/{file_id}/info",
            verify=True,
            headers=self.headers,
            stream=True,
            timeout=(30, 30),
        )

    def ddl_download(self, link, id, issueid):
        self.id = id
        self.url = link
        if self.dl_location is not None and not os.path.isdir(self.dl_location):
            checkdirectory = directories.validateAndCreateDirectory(self.dl_location, True)
            if not checkdirectory:
                logger.warn(
                    "[PixelDrain][ABORTING] Error trying to validate/create DDL download"
                    " directory: %s." % self.dl_location
                )
                return {"success": False, "filename": None, "path": None, "link_type_failure": "GC-Pixel"}

        t = self.session.get(self.url, verify=True, headers=self.headers, stream=True, timeout=(30, 30))

        file_id = os.path.basename(urllib.parse.unquote(t.url))
        logger.fdebug(t.url)
        logger.fdebug(t)
        logger.fdebug("[PixelDrain] file_id: %s" % file_id)

        logger.fdebug("[PixelDrain] retrieving info for file_id: %s" % file_id)
        f_info = self._file_info(file_id)
        if self.session.auth and f_info.status_code in (401, 403):
            # With a key it does not accept, Pixeldrain refuses every file.
            logger.warn(
                "[PixelDrain] Pixeldrain refused the API key from Settings (HTTP %s)."
                " Downloading without it." % f_info.status_code
            )
            self.session.auth = None
            f_info = self._file_info(file_id)
        if f_info.status_code == 200:
            info = f_info.json()
            logger.fdebug("[PixelDrain] pixeldrain_info_response: %s" % info)
            if any(
                [
                    info["availability"] == "file_rate_limited_captcha_required",
                    info["availability"] == "virus_detected_captcha_required",
                ]
            ):
                file_info = None
                file_error = info["availability"]
            else:
                file_info = {
                    "filename": info["name"],
                    "filesize": info["size"],
                    "avail": info["availability"],
                    "can_dl": info["can_download"],
                }
        else:
            file_info = None
            file_error = "not found"

        if not file_info:
            logger.warn("[PIXELDRAIN] Unable to retrieve remote link - %s" % file_error)
            return {"success": False, "filename": None, "path": None, "link_type_failure": "GC-Pixel"}

        logger.info("[PixelDrain] Writing to db: %s [%s]" % (file_info["filename"], file_info["filesize"]))
        db.upsert(
            "ddl_info",
            {
                "filename": str(file_info["filename"]),
                "remote_filesize": str(file_info["filesize"]),
                "size": common_numbers.human_size(file_info["filesize"]),
            },
            {"ID": self.id},
        )
        logger.fdebug(file_info)

        logger.fdebug("[PixelDrain] now threading the send")
        return self.pixel_ddl(file_id, file_info, issueid)

    def pixel_ddl(self, file_id, fileinfo, issueid):
        filename = fileinfo["filename"]
        file, ext = os.path.splitext(os.path.basename(filename))
        filename = "%s[__%s__]%s" % (file, issueid, ext)

        filesize = fileinfo["filesize"]
        filepath = os.path.join(self.dl_location, filename)

        db.upsert(
            "ddl_info",
            {"tmp_filename": filename},
            {"ID": self.id},
        )

        try:
            response = self.session.get(
                "https://pixeldrain.com/api/file/" + file_id,
                verify=True,
                headers=self.headers,
                stream=True,
                timeout=(30, 30),
            )

            logger.fdebug("[PixelDrain] now writing....")
            with open(filepath, "wb") as f:
                for chunk in resumable_chunks(
                    self.session, response, DOWNLOAD_READ_SIZE, verify=True, headers=self.headers, timeout=(30, 30)
                ):
                    if chunk:
                        f.write(chunk)
                        f.flush()

        except Exception as e:
            logger.warn("[PixelDrain][ERROR] %s" % e)
            silent_hosts.note_failure("GC-Pixel", e)
            if "EBLOCKED" in str(e):
                logger.warn("[PixelDrain] Content has been removed - we should move on to the next one at this point.")
            return {"success": False, "filename": filename, "path": None, "link_type_failure": "GC-Pixel"}

        logger.fdebug("[PixelDrain] download completed - donwloaded %s / %s" % (os.stat(filepath).st_size, filesize))

        logger.info("[PixelDrain] ddl_linked - filename: %s" % filename)

        if ext == ".zip":
            ggc = comicarr.app.downloads.getcomics.GC()
            return ggc.zip_zip(self.id, str(filepath), filename)
        else:
            return {"success": True, "filename": filename, "path": str(filepath)}
