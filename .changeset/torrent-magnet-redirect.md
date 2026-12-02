---
"comicarr": patch
---

Fix torrent grabs failing when the download link redirects more than once before reaching a magnet link (for example an indexer manager in front of an indexer proxy). Comicarr now follows each redirect itself and hands the magnet link to the download client instead of marking the release Failed. A link that keeps redirecting fails cleanly after five hops.
