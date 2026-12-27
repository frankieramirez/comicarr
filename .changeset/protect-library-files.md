---
"comicarr": patch
---

Converting a CBR to CBZ or adding a forced issue tag now stops if the destination file already exists. Both operations require a filesystem that supports hard links. Library cleanup also protects nested library folders and files just moved into place.

SQLite backups now include the latest committed changes, and Mylar imports stop if the backup fails. Rescanning a series keeps issues and annuals with the right series, even in large libraries.

In the import inbox, clicking a checkbox now changes the selection once. Deleting a shelf copy refreshes the list after a successful deletion.
