---
"comicarr": patch
---

A SABnzbd download that left several files in its folder, such as a comic with .nfo files, is now found and handed to post-processing. Until now it waited in Needs you as not found on disk, and the issue stayed Snatched.

A repeated download, which SABnzbd puts in a second folder ending in ".1", is now also opened there when a restart or a regular check picks it up, not in the folder of the earlier download.
