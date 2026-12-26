---
"comicarr": patch
---

A failed SABnzbd download is now also marked Failed, and searched for again if automatic retry is on, when the scheduled SABnzbd check, startup recovery or "Retry post-processing" handles it. The indexer is read from the download history when it has exactly one entry for that issue and indexer; otherwise the download goes to Needs you as before. Before, handling stopped with an error: the issue stayed Snatched and the download went to Needs you. A failed download whose release name is in the history for several issues, such as a pack, now marks the issue it was grabbed for.
