---
"comicarr": patch
---

Torrents sent to qBittorrent, Transmission or uTorrent are watched again after Comicarr restarts. Until now a restart stopped Comicarr watching them, so they were not imported and could appear in Needs you as "download finished but was never imported into the library". A torrent that is still in the client, downloading or finished, now goes back to the torrent monitor, as it already did for Deluge and rTorrent. Entries already in Needs you are not changed.
