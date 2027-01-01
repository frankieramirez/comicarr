#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""qBittorrent download client, built on the maintained ``qbittorrent-api`` package."""

import os
import time

import qbittorrentapi

from comicarr.app.common.torrent_hash import info_hash_of_magnet
from comicarr.app.core import logger, runtime
from comicarr.app.downloads.torrent.contracts import connection_failure

# Seconds to wait on any single WebUI call. The monitor polls this client from
# a single-threaded worker, so an unbounded request would stall monitoring for
# every download rather than failing one probe.
DEFAULT_TIMEOUT = 30

# After an add, ask for the torrent's files every ADD_POLL seconds, at most
# ADD_CHECKS times. A magnet has no files until its metadata arrives.
ADD_POLL = 0.25
ADD_CHECKS = 20


def Client(host):
    """Build an API client for ``host``; it does not contact qBittorrent yet."""
    return qbittorrentapi.Client(
        host=host,
        REQUESTS_ARGS={"timeout": DEFAULT_TIMEOUT},
        DISABLE_LOGGING_DEBUG_OUTPUT=True,
    )


class TorrentClient(object):
    def __init__(self):
        self.conn = None
        self.client = None

    def connect(self, host, username, password, test=False):
        if self.conn is not None:
            return self.conn

        if not host:
            return {"status": False, "error": "host not specified"}

        try:
            self.client = Client(host)
        except Exception as e:
            logger.error("Could not create qBittorrent Object %s" % e)
            return connection_failure(e)

        try:
            self.client.auth_log_in(username=username, password=password)
        except qbittorrentapi.LoginFailed:
            logger.error("qBittorrent rejected the login for %s. Check the username and password." % host)
            return connection_failure("qBittorrent login failed. Check the username and password.")
        except qbittorrentapi.Forbidden403Error:
            logger.error("qBittorrent refused the login for %s (too many failed attempts?)." % host)
            return connection_failure("qBittorrent login failed. Check the username and password.")
        except Exception as e:
            logger.error("Could not connect to qBittorrent: %s" % host)
            return connection_failure(e)

        self.conn = self
        if test is True:
            try:
                version = self.client.app_version()
            except Exception as e:
                return connection_failure(e)
            return {"status": True, "version": version}
        return self

    @property
    def authenticated(self):
        return self.conn is not None

    def list_torrents(self, hashes):
        """Torrents whose info hash is in ``hashes`` (one hash, or several joined by ``|``)."""
        return [dict(t) for t in self.client.torrents_info(torrent_hashes=str(hashes).lower())]

    def list_downloading(self):
        """Every torrent in the client that does not have all its data, whoever added it."""
        return [dict(t) for t in self.client.torrents_info(status_filter="downloading")]

    def a_tracker_works(self, hash):
        """True when a tracker of the torrent answers now. Its ``tracker`` field keeps the last one that did."""
        # DHT, PeX and LSD are listed too, as "** [DHT] **", and work without a connection.
        trackers = self.client.torrents_trackers(torrent_hash=hash)
        return any(tracker["status"] == 2 and not str(tracker["url"]).startswith("**") for tracker in trackers)

    def torrent_files(self, hash):
        return [dict(f) for f in self.client.torrents_files(torrent_hash=hash.lower())]

    def find_torrent(self, hash):
        logger.debug("Finding Torrent hash: %s" % hash)
        torrent_info = self.get_torrent(hash)
        if torrent_info:
            return True
        else:
            return False

    def get_torrent(self, hash):
        logger.debug("Getting Torrent info hash: %s" % hash)
        try:
            torrent_info = dict(self.client.torrents_properties(torrent_hash=hash.lower()))
        except qbittorrentapi.NotFound404Error:
            # The answer for every new torrent: it is asked about before it is added.
            logger.fdebug("qBittorrent does not have torrent %s" % hash)
            return False
        except Exception as e:
            logger.error("Could not get torrent info for %s: %s", hash, e)
            return False
        else:
            logger.info("Successfully located information for torrent")
            return torrent_info

    def _wait_for_files(self, hash):
        """Wait until qBittorrent lists the files of the torrent it was just given, about five seconds at most."""
        deadline = time.monotonic() + ADD_POLL * ADD_CHECKS
        for _ in range(ADD_CHECKS):
            time.sleep(ADD_POLL)
            if time.monotonic() >= deadline:
                return
            try:
                if self.torrent_files(hash):
                    return
            except qbittorrentapi.NotFound404Error:
                pass
            except Exception as e:
                # Do not keep asking: each question with a refused login is another
                # failed login, and qBittorrent bans an address after a few.
                logger.fdebug("qBittorrent did not list the files of %s: %s" % (hash, e))
                left = deadline - time.monotonic()
                if left <= 0:
                    raise
                time.sleep(left)
                return

    def load_torrent(self, filepath, comicid=None):
        from comicarr.app.downloads.torrent_routing import qbittorrent_destination

        destination = qbittorrent_destination(runtime.current().config, comicid)

        if not filepath.startswith("magnet"):
            logger.info("filepath to torrent file set to : %s" % filepath)

        if not self.authenticated:
            logger.warning("Torrent was not added: not logged in to qBittorrent")
            return {"status": False, "error": "Not logged in to qBittorrent"}

        logger.info("Checking if Torrent Exists!")

        if filepath.startswith("magnet"):
            hash = info_hash_of_magnet(filepath)
            logger.debug("Magnet (load_torrent) initiating")
        else:
            hash = self.get_the_hash(filepath)
            logger.debug("FileName (load_torrent): %s" % os.path.basename(filepath))

        logger.debug('Torrent Hash (load_torrent): "%s"' % hash)

        if self.find_torrent(hash):
            logger.info("load_torrent: Torrent already exists!")
            return {"status": False, "error": "Torrent already exists"}
        else:
            logger.info("Torrent not added yet, trying to add it now!")

            addargs = {}
            if destination.category is not None:
                addargs.update({"category": destination.category})
                logger.info("Setting download label to: %s" % destination.category)
            if destination.savepath is not None:
                addargs.update({"save_path": destination.savepath})
                logger.info("Forcing download location to: %s" % destination.savepath)
            if runtime.current().config.QBITTORRENT_LOADACTION == "pause":
                addargs.update({"is_paused": True})
                logger.info("Attempting to add torrent in paused state")

            if filepath.startswith("magnet"):
                try:
                    self.client.torrents_add(urls=filepath, **addargs)
                except Exception as e:
                    logger.error("Torrent not added - %s" % e)
                    return {"status": False, "error": e}
                else:
                    logger.debug("Successfully submitted for add as a magnet. Verifying item is now on client.")
            else:
                try:
                    with open(filepath, "rb") as torrent_content:
                        self.client.torrents_add(torrent_files=torrent_content.read(), **addargs)
                except Exception as e:
                    logger.error("Torrent not added - %s" % e)
                    return {"status": False, "error": e}
                else:
                    logger.debug("Successfully submitted for add via file. Verifying item is now on client.")

        if runtime.current().config.QBITTORRENT_LOADACTION == "force_start":
            logger.info("Attempting to force start torrent")
            try:
                self.client.torrents_set_force_start(enable=True, torrent_hashes=hash.lower())
            except Exception as e:
                logger.warning("Unable to force start torrent: %s", e)
        else:
            logger.info("Client default add action selected. Doing nothing.")

        try:
            self._wait_for_files(hash)
            tinfo = self.get_torrent(hash)
        except Exception as e:
            logger.warning("Torrent was not added! Please check logs")
            return {"status": False, "error": e}
        if not tinfo:
            logger.warning("Torrent was not added: qBittorrent does not list it after submission")
            return {"status": False, "error": "Torrent not found on qBittorrent after adding it"}
        else:
            logger.info("Torrent successfully added!")
            filelist = self.torrent_files(hash)
            if len(filelist) == 1:
                to_name = filelist[0]["name"]
            else:
                to_name = tinfo["save_path"]

            torrent_info = {
                "hash": hash,
                "files": filelist,
                "name": to_name,
                "total_filesize": tinfo["total_size"],
                "folder": tinfo["save_path"],
                "time_started": tinfo["addition_date"],
                "label": destination.category,
                "status": True,
            }

            return torrent_info

    def get_the_hash(self, filepath):
        from comicarr.app.common.torrent_hash import info_hash_of_file

        thehash = info_hash_of_file(filepath)
        return thehash
