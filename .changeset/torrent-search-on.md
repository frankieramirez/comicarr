---
"comicarr": patch
---

Torrents now work when you add a torrent client. Adding one under **Settings → Download clients** also turns on **Enable torrent search**, which now sits beside the client; before, it was off and only shown under Prowlarr, so torrent indexers were never searched. If you already have a torrent client and torrent indexers with the switch off, nothing changes by itself: the indexer list and System health on the dashboard now say that torrent search is off, with a way to turn it on. Turning a torrent client off now also turns torrent search off, because releases were still sent to it.
