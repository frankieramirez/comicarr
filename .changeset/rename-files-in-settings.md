---
"comicarr": patch
---

Settings → Folders and naming now has "Rename downloaded files". It decides whether downloaded issues of comic series in your library are named with the File Format pattern. Until now it could only be changed in config.ini. Renaming a file for a story arc folder, or a file in the older mass import with "Rename files on import", no longer stops with an error when the file is a PDF or the issue has no cover date. Import Inbox kept the old name in those cases and now renames the file. An issue without a cover date is named with its release date, then its digital date, then the series year. `$monthname` in File Format is left empty when there is no month from 1 to 12 to name; it could leave the word "name" in the file name, for series downloads too. "Replace spaces with underscores" now uses an underscore. No character was set, so renaming a file or creating a series folder with it failed.
