---
"comicarr": patch
---

Comic files with a March cover date in the name, like `Series V2015 #012 (March 2016).cbz`, are recognized again when you add a series or rescan it. The "ch" in "March" was read as a manga chapter marker, so the file got chapter 2016 instead of issue 12 and the issue stayed Skipped. The same marker fired on series titles ending in "ch", such as "Scarlet Witch 002", which were parsed as manga chapters in search results and on disk. Short month names ending in "v", like "Nov", no longer read as a volume number either.
