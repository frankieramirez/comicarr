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
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

import comicarr
from comicarr.app.common import numbers as common_numbers
from comicarr.app.core import db, logger, runtime
from comicarr.app.downloads import silent_hosts
from comicarr.app.downloads.ddl import mega_public
from comicarr.app.library import directories

GETCOMICS_HOSTS = ("getcomics.org", "www.getcomics.org")
MEGA_HOSTS = ("mega.nz", "mega.co.nz")
GETCOMICS_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1",
    "Referer": "https://getcomics.org",
}
MAX_REDIRECTS = 5


def _parse(link):
    # urllib3's parser is the one requests connects with; urlsplit can read a different host.
    try:
        return parse_url(link or "")
    except LocationParseError:
        # Its message holds the whole address, and with it the key.
        raise mega_public.MegaDownloadError("bad_link", "the link is not a valid address") from None


def _is_getcomics(link):
    url = _parse(link)
    return url.scheme == "https" and url.host in GETCOMICS_HOSTS and url.port in (None, 443)


def _redirect_target(session, link):
    """Ask GetComics for ``link`` and return the address it redirects to, or None."""
    config = runtime.current().config
    # Given per request: a proxy from the environment would override session.proxies.
    proxies = {"http": config.HTTP_PROXY, "https": config.HTTPS_PROXY} if config.ENABLE_PROXY else {}
    request = session.prepare_request(requests.Request("GET", link, headers=GETCOMICS_HEADERS))
    settings = session.merge_environment_settings(request.url, proxies, True, None, None)
    # session.get() reads a redirect's whole body, however slow; the adapter stops at the headers.
    response = session.get_adapter(request.url).send(request, timeout=mega_public.TIMEOUT_SECONDS, **settings)
    try:
        target = session.get_redirect_target(response)
    finally:
        response.close()
    return urllib.parse.urljoin(request.url, target) if target else None


def _behind_getcomics(link):
    """Return the Mega address a GetComics redirect link points to; other links come back unchanged.

    Only GetComics is asked. The next address is read from its answer, never requested here.
    """
    if not _is_getcomics(link):
        return link
    with requests.Session() as session:
        for _hop in range(MAX_REDIRECTS):
            link = _redirect_target(session, link)
            if _parse(link).host in MEGA_HOSTS:
                return link
            if not _is_getcomics(link):
                raise mega_public.MegaDownloadError("bad_link", "GetComics did not redirect to a Mega link")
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

        # What follows "#" is the file's key.
        logger.info("trying link: %s" % (link or "").partition("#")[0])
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
            silent_hosts.note_failure(site, e)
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
