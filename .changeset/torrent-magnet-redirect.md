---
"comicarr": patch
---

Torrent grabs no longer fail when the download link redirects more than once before reaching a magnet link (for example an indexer manager in front of an indexer proxy). Comicarr now follows each redirect itself, including redirects to a relative address or a name with accented letters, and hands the magnet link or torrent file to the download client instead of marking the release Failed.
