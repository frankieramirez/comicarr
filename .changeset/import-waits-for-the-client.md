---
"comicarr": patch
---

A finished download is imported early only once SABnzbd, NZBGet, qBittorrent, Transmission or Deluge says that it is done with it, scripts included. Before, a script of yours that worked on the finished file for more than ten seconds could find the file already imported. While the client still downloads, Comicarr no longer lists the folder every ten seconds. Comicarr cannot follow a script that a torrent client starts, so with such a script, and with rTorrent and uTorrent, the Folder Monitor's own interval applies again.
