---
"comicarr": patch
---

If you moved from Mylar3 with Comicarr 0.41.2 to 0.53, searches are no longer an hour apart. That move turned a search delay of 1 minute into 1 hour, so Comicarr asked each indexer about one issue an hour. The update puts the old delay back when the copy of your settings from that time proves the mistake, and changes nothing else. If you moved with 0.39.0 to 0.41.1, or that copy is gone, check the search delay under Settings → Indexers and search: 60 seconds is the default.
