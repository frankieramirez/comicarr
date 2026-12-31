---
"comicarr": patch
---

Settings → Download Clients → Torrents: "Watch folder" now works with just the folder. Before, every torrent was refused with "the downloader rejected the submission", because a second switch existed only in config.ini. The file also always ends in `.torrent` and appears in the folder once it is complete, so the torrent client picks it up. A seedbox set up in config.ini is still used.
