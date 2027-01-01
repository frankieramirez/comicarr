#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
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

"""Provider-specific identity derivation for release candidates."""

import os
import re
import urllib.parse
from urllib.parse import parse_qs, unquote, urlparse

from comicarr.app.core import logger
from comicarr.app.search import prowlarr


def generate_id(nzbprov, link, comicname, guid=None):
    """Return the provider identity used to identify a release candidate.

    ``guid`` is the entry's GUID when ``link`` is its download link.
    """

    if prowlarr.is_download_link(link):
        return prowlarr.release_id(link, guid)

    missing = object()
    nzbid = missing
    if type(nzbprov) != str:
        nzbprov = nzbprov["type"]
        logger.fdebug("[RELEASE-IDENTITY] nzbprov setting to : %s" % nzbprov)
    if nzbprov == "experimental":
        url_parts = urlparse(link)
        path_parts = url_parts[2].rpartition("/")
        nzbtempid = path_parts[0].rpartition("/")
        nzblen = len(nzbtempid)
        nzbid = nzbtempid[nzblen - 1]
    elif "newznab" in nzbprov:
        tmpid = urlparse(link)[4]
        if "searchresultid" in tmpid:
            nzbid = os.path.splitext(link)[0].rsplit("searchresultid=", 1)[1]
        elif tmpid == "" or tmpid is None:
            nzbid = os.path.splitext(link)[0].rsplit("/", 1)[1]
        else:
            nzbinfo = urllib.parse.parse_qs(tmpid)
            nzbid = nzbinfo.get("id", None)
            if nzbid is not None:
                nzbid = "".join(nzbid)
        if nzbid is None:
            findend = tmpid.find("&")
            if findend == -1:
                findend = len(tmpid)
                nzbid = tmpid[findend + 1 :].strip()
            else:
                findend = tmpid.find("apikey=", findend)
                nzbid = tmpid[findend + 1 :].strip()
            if "&id" not in tmpid or nzbid == "":
                tmpid = urlparse(link)[2]
                nzbid = tmpid.rsplit("/", 1)[1]
    elif nzbprov == "torznab":
        url = urlparse(link)
        idtmp = url.query
        if idtmp == "":
            # Any single part, such as "details", can be the same for every release of an
            # indexer, and the same number can stand for two releases of two indexers.
            path = unquote(url.path).strip("/")
            if path:
                nzbid = "%s/%s" % (url.netloc, path) if url.netloc else path
        elif parse_qs(idtmp).get("id"):
            nzbid = parse_qs(idtmp)["id"][0]
        else:
            idpos = idtmp.find("&")
            token = idtmp if idpos == -1 else idtmp[:idpos]
            nzbid = re.sub("id=", "", token).strip()
    if nzbid is missing:
        raise UnboundLocalError("cannot access local variable 'nzbid' where it is not associated with a value")
    return nzbid


def is_plain_number(guid):
    """Whether a GUID only counts a release, as the one some indexer managers make, new in each answer."""
    return re.fullmatch(r"-?[0-9]+", str(guid or "").strip()) is not None
