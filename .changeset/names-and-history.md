---
"comicarr": patch
---

Several fixes for downloads and names. A magnet link with a base32 hash no longer counts as failed with qBittorrent. A second copy named like "Example Tales 001 (2024).1.cbr" is imported as issue 1. Releases with a stray "amp;" in the title match their series again. An imported manga chapter shows as Post-Processed in the history. Needs you names the series of a direct download and says when a file matched no issue. An NZBGet host without http:// gives a clear error, and a torrent that Deluge already has is followed instead of counting as failed. The unused `minseeds` setting is gone.
