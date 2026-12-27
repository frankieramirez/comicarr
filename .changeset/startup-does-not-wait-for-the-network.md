---
"comicarr": patch
---

Comicarr's web page now opens right after a restart even when the internet, SABnzbd, NZBGet or your torrent client cannot be reached. Before, startup waited for a publisher list download, a SABnzbd version check and an answer about every unfinished download, which could take minutes or never finish. Those now run in the background, so for a short time after a restart an unfinished download can still show its old state in Activity.
