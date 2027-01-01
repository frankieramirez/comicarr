#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""qBittorrent, Transmission and Deluge, faked at the library that talks to them.

The adapters run unchanged. Each fake answers in its client's own words:
qBittorrent's Web API states, Transmission's RPC fields (as the library's own
``Torrent``), Deluge's status dictionary.
"""

from types import SimpleNamespace

from transmission_rpc import Torrent

from comicarr.app.downloads.torrent.clients import deluge, qbittorrent, transmission

DOWNLOADING, STALLED, QUEUED, PAUSED, ERROR, FINISHED = "downloading", "stalled", "queued", "paused", "error", "done"
_QBITTORRENT = {
    DOWNLOADING: "downloading",
    STALLED: "stalledDL",
    QUEUED: "queuedDL",
    PAUSED: "stoppedDL",
    ERROR: "error",
    FINISHED: "stalledUP",
}
# (status, error)
_TRANSMISSION = {
    DOWNLOADING: (4, 0),
    # Without seeders a tracker often reports an error of its own as well.
    STALLED: (4, 2),
    QUEUED: (3, 0),
    PAUSED: (0, 0),
    ERROR: (0, 3),
    FINISHED: (6, 0),
}
_DELUGE = {
    DOWNLOADING: "Downloading",
    STALLED: "Downloading",
    QUEUED: "Queued",
    PAUSED: "Paused",
    ERROR: "Error",
    FINISHED: "Seeding",
}
ROUTES = ("qbittorrent", "transmission", "deluge")


class FakeTorrentClient:
    """One client. ``torrents`` maps a hash to its name, folder, files, state and progress (0 to 1)."""

    def __init__(self, route):
        self.route = route
        self.torrents = {}
        self.reachable = True
        self.script = False
        # False when the client runs and has no way to the internet.
        self.online = True
        self.asked = 0

    def install(self, monkeypatch):
        module = {"qbittorrent": qbittorrent, "transmission": transmission, "deluge": deluge}[self.route]
        monkeypatch.setattr(module, "Client", getattr(self, "_%s" % self.route))
        return self

    def add(self, torrent_hash, name, folder, files=()):
        """``files`` are paths inside ``folder``, as the client lists them."""
        self.torrents[torrent_hash] = {
            "name": name,
            "folder": str(folder),
            "files": list(files),
            "state": DOWNLOADING,
            "progress": 0.0,
        }

    def _tracker_answers(self, torrent):
        """Only an active torrent asks its tracker."""
        return self.online and torrent["state"] in (DOWNLOADING, STALLED)

    def _answer(self):
        self.asked += 1
        if not self.reachable:
            raise ConnectionError("refused")

    def _qbittorrent(self, _host):
        def info(torrent_hashes=None, status_filter=None):
            self._answer()
            assert torrent_hashes or status_filter == "downloading"
            return [
                {
                    "hash": key,
                    "name": torrent["name"],
                    "progress": torrent["progress"],
                    "state": _QBITTORRENT[torrent["state"]],
                    "save_path": torrent["folder"],
                    # The last one that answered, whatever it does now.
                    "tracker": "http://tracker/a",
                }
                for key, torrent in self.torrents.items()
                if (key in torrent_hashes.split("|") if torrent_hashes else torrent["progress"] < 1)
            ]

        def trackers(torrent_hash):
            self._answer()
            status = 2 if self._tracker_answers(self.torrents[torrent_hash]) else 4
            return [{"url": "** [DHT] **", "status": 2}, {"url": "http://tracker/a", "status": status}]

        return SimpleNamespace(
            torrents_trackers=trackers,
            auth_log_in=lambda **_login: self._answer(),
            torrents_info=info,
            torrents_files=lambda torrent_hash: [{"name": file} for file in self.torrents[torrent_hash]["files"]],
            app_preferences=lambda: {"autorun_enabled": self.script},
        )

    def _transmission(self, _address, **_login):
        self._answer()

        def fields(key):
            torrent = self.torrents[key]
            status, error = _TRANSMISSION[torrent["state"]]
            return {
                "id": 1,
                "hashString": key,
                "name": torrent["name"],
                "downloadDir": torrent["folder"],
                "percentDone": torrent["progress"],
                "status": status,
                "error": error,
                "uploadedEver": 0,
                "downloadedEver": 0,
                "uploadRatio": 0,
                "sizeWhenDone": 1,
                "startDate": 0,
                "files": [{"name": file, "length": 1, "bytesCompleted": 1} for file in torrent["files"]],
                "fileStats": [{"bytesCompleted": 1, "wanted": True, "priority": 0} for _file in torrent["files"]],
                "priorities": [0 for _file in torrent["files"]],
                "wanted": [1 for _file in torrent["files"]],
            }

        def get_torrents(ids, arguments):
            # Only what was asked for: a field that is not requested is not there.
            asked = {"id", "hashString", *arguments}
            return [
                Torrent(fields={name: value for name, value in fields(key).items() if name in asked})
                for key in ids
                if key in self.torrents
            ]

        return SimpleNamespace(
            get_torrents=get_torrents,
            get_torrent=lambda key: Torrent(fields=fields(key)),
            get_session=lambda: {"script-torrent-done-enabled": self.script},
        )

    def _deluge(self, *_login):
        def call(method, *args):
            self._answer()
            if method == "core.get_enabled_plugins":
                return ["Label", "Execute"] if self.script else ["Label"]
            if method == "daemon.info":
                return "2.1.1"
            if method == "core.get_torrents_status":
                wanted, fields = args
                return {
                    key: {
                        "progress": torrent["progress"] * 100,
                        "tracker_status": "Announce OK" if self._tracker_answers(torrent) else "Error: timed out",
                    }
                    for key, torrent in self.torrents.items()
                    if _DELUGE[torrent["state"]] == wanted["state"] and fields == ["progress", "tracker_status"]
                }
            assert method == "core.get_torrent_status"
            torrent = self.torrents.get(args[0])
            if torrent is None:
                return {}
            status = {
                "hash": args[0],
                "name": torrent["name"],
                "save_path": torrent["folder"],
                "state": _DELUGE[torrent["state"]],
                "progress": torrent["progress"] * 100,
                "is_finished": torrent["progress"] == 1,
                "files": [{"index": n, "path": file, "size": 1} for n, file in enumerate(torrent["files"])],
            }
            return {key: status[key] for key in args[1]} if args[1] else status

        return SimpleNamespace(connect=self._answer, call=call)
