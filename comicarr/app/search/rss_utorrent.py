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

import re
from base64 import b16encode, b32decode

import requests

from comicarr.app.common.torrent_hash import info_hash, info_hash_of_file
from comicarr.app.core import logger, runtime

# Longer than for the other requests: uTorrent can have taken a torrent that timed
# out here, and then the search would send it another release of the same issue.
ADD_TIMEOUT = 120


class utorrentclient(object):
    def __init__(self):

        host = runtime.current().config.UTORRENT_HOST
        if not host.startswith("http"):
            host = "http://" + host

        if host.endswith("/"):
            host = host[:-1]

        if host.endswith("/gui"):
            host = host[:-4]

        self.base_url = host
        self.username = runtime.current().config.UTORRENT_USERNAME
        self.password = runtime.current().config.UTORRENT_PASSWORD
        self.utorrent_url = "%s/gui/" % (self.base_url)
        self.auth = requests.auth.HTTPBasicAuth(self.username, self.password)
        self.token, self.cookies = self._get_token()

    def _get_token(self):
        TOKEN_REGEX = r"<div[^>]*id=[\"\']token[\"\'][^>]*>([^<]*)</div>"
        utorrent_url_token = "%stoken.html" % self.utorrent_url
        try:
            r = requests.get(utorrent_url_token, auth=self.auth, timeout=30)
        except requests.exceptions.RequestException as err:
            logger.debug("URL: " + str(utorrent_url_token))
            logger.debug("Error getting Token. uTorrent responded with error: " + str(err))
            return "fail"

        token = re.search(TOKEN_REGEX, r.text).group(1)
        guid = r.cookies["GUID"]
        cookies = {"GUID": guid}
        return token, cookies

    def addfile(self, filepath=None, filename=None, bytes=None):
        params = {"action": "add-file", "token": self.token}
        try:
            d = open(filepath, "rb")
            tordata = d.read()
            d.close()
        except Exception:
            logger.warn("Unable to load torrent file. Aborting at this time.")
            return "fail"

        files = {"torrent_file": tordata}
        try:
            r = requests.post(
                url=self.utorrent_url,
                auth=self.auth,
                cookies=self.cookies,
                params=params,
                files=files,
                timeout=ADD_TIMEOUT,
            )
        except requests.exceptions.RequestException as err:
            logger.debug("URL: " + str(self.utorrent_url))
            logger.debug("Error sending to uTorrent Client. uTorrent responded with error: " + str(err))
            return "fail"

        if str(r.status_code) == "200":
            logger.info("Successfully added torrent to uTorrent client.")
            hash = self.calculate_torrent_hash(data=tordata)
            if runtime.current().config.UTORRENT_LABEL:
                try:
                    self.setlabel(hash)
                except Exception:
                    logger.warn("Unable to set label for torrent.")
            return hash
        else:
            return "fail"

    def addurl(self, url):
        params = {"action": "add-url", "token": self.token, "s": url}
        try:
            r = requests.post(
                url=self.utorrent_url, auth=self.auth, cookies=self.cookies, params=params, timeout=ADD_TIMEOUT
            )
        except requests.exceptions.RequestException as err:
            logger.debug("URL: " + str(self.utorrent_url))
            logger.debug("Error sending to uTorrent Client. uTorrent responded with error: " + str(err))
            return "fail"

        if str(r.status_code) == "200":
            logger.info("Successfully added torrent to uTorrent client.")
            hash = self.calculate_torrent_hash(link=url)
            if runtime.current().config.UTORRENT_LABEL:
                try:
                    self.setlabel(hash)
                except Exception:
                    logger.warn("Unable to set label for torrent.")
            return hash
        else:
            return "fail"

    def setlabel(self, hash):
        params = {
            "token": self.token,
            "action": "setprops",
            "hash": hash,
            "s": "label",
            "v": str(runtime.current().config.UTORRENT_LABEL),
        }
        r = requests.post(url=self.utorrent_url, auth=self.auth, cookies=self.cookies, params=params, timeout=30)
        if str(r.status_code) == "200":
            logger.info("label " + str(runtime.current().config.UTORRENT_LABEL) + " successfully applied")
        else:
            logger.info("Unable to label torrent")
        return

    def calculate_torrent_hash(self, link=None, filepath=None, data=None):
        thehash = None
        if link is None:
            if filepath:
                thehash = info_hash_of_file(filepath)
            else:
                thehash = info_hash(data)
            logger.info("Hash: " + thehash)
        else:
            if link.startswith("magnet:"):
                torrent_hash = re.findall(r"urn:btih:([\w]{32,40})", link)[0]
                if len(torrent_hash) == 32:
                    torrent_hash = b16encode(b32decode(torrent_hash.upper())).decode("ascii").lower()
                thehash = torrent_hash.upper()

        if thehash is None:
            logger.warn("Cannot calculate torrent hash without magnet link or data")

        return thehash
