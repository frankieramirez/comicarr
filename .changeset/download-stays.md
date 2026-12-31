---
"comicarr": patch
---

A finished download that Comicarr may read but not delete is now imported the first time. Before, Comicarr copied the comic into the library, failed to delete the download, called the import failed and copied it again, in some setups every five minutes for hours. This happened when the downloader runs as another user or its folder is mounted read-only. A library share that refuses to change file permissions caused the same. The download now stays where it is, and Activity says so.
