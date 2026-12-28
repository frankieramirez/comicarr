---
"comicarr": patch
---

Comicarr's web page now opens within seconds of a restart even when the internet, SABnzbd, NZBGet or your torrent client cannot be reached. Before, startup waited for a publisher list download, a SABnzbd version check and an answer about every unfinished download, which could take minutes or never finish. The first two now run in the background, and Comicarr waits at most 5 seconds for your download clients. It asks again about any download without an answer within 10 minutes.
