---
"comicarr": patch
---

Torrent grabs no longer fail when the download link redirects more than once before reaching a magnet link (for example an indexer manager in front of an indexer proxy). The magnet link is now handed to the download client instead of the release being marked Failed. A first redirect to a relative address or to a name with accented letters, and a redirect to a magnet link written as `MAGNET:`, are handled too. With a watch folder, which only takes .torrent files, a magnet link now fails the grab cleanly instead of crashing it or stalling.
