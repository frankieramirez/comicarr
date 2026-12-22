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
import sys

import requests
from urllib3.util import parse_url

import comicarr
from comicarr.app.common import numbers as common_numbers
from comicarr.app.core import db, logger, runtime
from comicarr.app.downloads.ddl import mega_public
from comicarr.app.library import directories

GETCOMICS_HOSTS = ("getcomics.org", "www.getcomics.org")
GETCOMICS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1",
    "Referer": "https://getcomics.org",
}
MAX_REDIRECTS = 5


def _is_getcomics(link):
    # urllib3's parser is the one requests connects with; urlsplit can read a different host.
    return parse_url(link or "").host in GETCOMICS_HOSTS


def _behind_getcomics(link):
    """Return the address a GetComics redirect link points to; other links come back unchanged.

    Only GetComics is asked. The next address is read from its answer, never requested here.
    """
    if not _is_getcomics(link):
        return link
    with requests.Session() as session:
        if runtime.current().config.ENABLE_PROXY:
            session.proxies.update(
                {"http": runtime.current().config.HTTP_PROXY, "https": runtime.current().config.HTTPS_PROXY}
            )
        for _hop in range(MAX_REDIRECTS):
            with session.get(
                link,
                headers=GETCOMICS_HEADERS,
                allow_redirects=False,
                stream=True,
                timeout=mega_public.TIMEOUT_SECONDS,
            ) as response:
                if response.next is None:
                    raise mega_public.MegaDownloadError(
                        "bad_link", "GetComics did not redirect to a Mega link (HTTP %s)" % response.status_code
                    )
                link = response.next.url
            if not _is_getcomics(link):
                return link
    raise mega_public.MegaDownloadError("bad_link", "GetComics redirected more than %d times" % MAX_REDIRECTS)


class MegaNZ(object):
    def __init__(self, query=None):
        self.query = query
        self.dl_location = os.path.join(runtime.current().config.DDL_LOCATION, "mega")
        self.wrote_tmp = False

    def ddl_download(self, link, filename, id, issueid=None, site=None):
        self.id = id
        if self.dl_location is not None and not os.path.isdir(self.dl_location):
            checkdirectory = directories.validateAndCreateDirectory(self.dl_location, True)
            if not checkdirectory:
                logger.warn("[ABORTING] Error trying to validate/create DDL download directory: %s." % self.dl_location)
                return {"success": False, "filename": filename, "path": None}

        logger.info("trying link: %s" % (link,))
        logger.info("dl_location: %s / filename: %s" % (self.dl_location, filename))

        try:
            info = mega_public.resolve(_behind_getcomics(link))
            logger.info("[MEGA] resolved %s [%s bytes]" % (info.name, info.size))
            db.upsert(
                "ddl_info",
                {
                    "filename": str(info.name),
                    "remote_filesize": str(info.size),
                    "size": common_numbers.human_size(str(info.size)),
                },
                {"ID": self.id},
            )
            filename = info.name
            downloaded = mega_public.download(info, self.dl_location, self._progress)
        except Exception as e:
            logger.warn("[MEGA][ERROR] %s: %s" % (getattr(e, "reason", type(e).__name__), e))
            return {"success": False, "filename": filename, "path": None, "link_type_failure": site}

        logger.info("[MEGA] successfully downloaded %s [%s bytes]" % (downloaded.name, downloaded.size))
        file, ext = os.path.splitext(downloaded.name)
        filename = "%s[__%s__]%s" % (file, issueid, ext)
        filepath = downloaded.path.with_name(filename)
        try:
            filepath = downloaded.path.replace(filepath)
        except Exception:
            logger.warn("unable to rename/replace %s with %s" % (downloaded.path, filepath))
        else:
            logger.info("ddl_linked - filename: %s" % filename)
        if ext == ".zip":
            ggc = comicarr.app.downloads.getcomics.GC()
            return ggc.zip_zip(id, str(filepath), filename)
        return {"success": True, "filename": filename, "path": str(filepath)}

    def _progress(self, written, total, partial_path):
        if not self.wrote_tmp:
            logger.info("[MEGA] writing to db: %s [%s]" % (partial_path, total))
            db.upsert("ddl_info", {"tmp_filename": str(partial_path)}, {"ID": self.id})
            self.wrote_tmp = True


if __name__ == "__main__":
    test = MegaNZ(sys.argv[1])
    test.ddl_search()
