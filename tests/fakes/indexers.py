#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Newznab indexers for Interactive search tests: real engine and database, no network."""

from __future__ import annotations

import threading
import types
from collections import Counter
from urllib.parse import parse_qs, urlsplit

import requests
from sqlalchemy import create_engine

from comicarr.app.core import db, runtime
from comicarr.app.core.tables import comics, issues, metadata, provider_searches
from comicarr.app.search import engine as search
from comicarr.app.search import failures, interactive

ISSUES = {"i1": "1", "i2": "2", "i5": "5"}


class FakeIndexers:
    """``hosts`` maps a provider name to its address, in search order."""

    def __init__(self, monkeypatch, tmp_path, hosts):
        self.requests = []
        self.busiest = Counter()
        # The same for each path, as Prowlarr and Jackett give every indexer its own.
        self.busiest_path = Counter()
        self.before_answer = lambda host, query: None
        self.titles = lambda host, query: ["%s (2024) (Digital) (%s)" % (query, host.split(".")[0])]
        self._in_flight = Counter()
        self._lock = threading.Lock()

        self.engine = create_engine("sqlite:///%s" % (tmp_path / "library.db"), connect_args={"timeout": 20})
        metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                comics.insert(),
                [
                    {
                        "ComicID": "s1",
                        "ComicName": "Example Series",
                        "ComicName_Filesafe": "Example Series",
                        "ComicYear": "2024",
                        "Status": "Active",
                        "Type": "Print",
                    }
                ],
            )
            conn.execute(
                issues.insert(),
                [
                    {
                        "IssueID": issue_id,
                        "ComicID": "s1",
                        "ComicName": "Example Series",
                        "Issue_Number": number,
                        "Int_IssueNumber": int(number) * 1000,
                        "IssueDate": "2024-01-01",
                        "ReleaseDate": "2024-01-01",
                        "Status": "Wanted",
                    }
                    for issue_id, number in ISSUES.items()
                ],
            )
            # Saving the settings writes one row per provider.
            conn.execute(
                provider_searches.insert(),
                [
                    {"id": index, "provider": name, "type": "newznab", "lastrun": 0, "active": False, "hits": 0}
                    for index, name in enumerate(hosts, start=1)
                ],
            )
        self.config = types.SimpleNamespace(
            ANNUALS_ON=False,
            ENABLE_DDL=False,
            ENABLE_GETCOMICS=False,
            ENABLE_EXTERNAL_SERVER=False,
            ENABLE_RSS=False,
            ENABLE_TORRENTS=False,
            ENABLE_TORRENT_SEARCH=False,
            NEWZNAB=True,
            NZB_DOWNLOADER=0,
            EXTRA_NEWZNABS=[
                (name, "http://%s/" % host, "0", "key", "1#7030", "1", index + 1)
                for index, (name, host) in enumerate(hosts.items())
            ],
            EXTRA_TORZNABS=[],
            PROVIDER_ORDER={str(index): name for index, name in enumerate(hosts)},
            IGNORE_COVERS=False,
            IGNORE_SEARCH_WORDS=[],
            USE_MINSIZE=False,
            USE_MAXSIZE=False,
            READ2FILENAME=False,
            SEARCH_DELAY=None,
            USENET_RETENTION=None,
            BLOCKLIST_TIMER=3600,
        )
        monkeypatch.setattr(db, "get_engine", lambda: self.engine)
        monkeypatch.setattr(runtime.current(), "config", self.config)
        monkeypatch.setattr(runtime.current(), "provider_blocklist", [])
        monkeypatch.setattr(runtime.current(), "pack_issueids_dont_queue", {})
        monkeypatch.setattr(search, "_indexer_cooldowns", {})
        monkeypatch.setattr(search, "get_http_session", lambda **_kwargs: types.SimpleNamespace(get=self._get))
        monkeypatch.setattr(interactive.search_routes, "route_health", lambda _ctx: {"success": True, "routes": {}})
        failures.clear()

    @property
    def ctx(self):
        return types.SimpleNamespace(config=self.config, background_workers=None)

    def forget(self):
        """Forget every request and every block, cooldown and failure they led to."""
        self.requests.clear()
        self.busiest.clear()
        self.busiest_path.clear()
        runtime.current().provider_blocklist.clear()
        search._indexer_cooldowns.clear()
        failures.clear()

    def asked(self):
        """How many requests each host received."""
        return Counter(host for host, _query in self.requests)

    def _get(self, url, **_kwargs):
        parts = urlsplit(url)
        host, query = parts.netloc, parse_qs(parts.query)["q"][0]
        path = host + parts.path
        with self._lock:
            self.requests.append((host, query))
            self._in_flight[host] += 1
            self.busiest[host] = max(self.busiest[host], self._in_flight[host])
            self._in_flight[path] += 1
            self.busiest_path[path] = max(self.busiest_path[path], self._in_flight[path])
        try:
            answer = self.before_answer(host, query)
            if isinstance(answer, requests.Response):
                return answer
            response = requests.Response()
            response.status_code = 200
            response._content = self._feed(host, query).encode()
            return response
        finally:
            with self._lock:
                self._in_flight[host] -= 1
                self._in_flight[path] -= 1

    def _feed(self, host, query):
        items = "".join(
            "<item><title>{title}</title><guid>http://{host}/details/{key}</guid>"
            "<link>http://{host}/get/{key}.nzb</link><pubDate>Tue, 02 Jan 2024 00:00:00 +0000</pubDate>"
            "<enclosure url='http://{host}/get/{key}.nzb' length='41943040' type='application/x-nzb'/></item>".format(
                title=title, host=host, key=title.replace(" ", "-").replace("'", "%27")
            )
            for title in self.titles(host, query)
        )
        return "<?xml version='1.0'?><rss version='2.0'><channel><title>x</title>%s</channel></rss>" % items
