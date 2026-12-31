---
"comicarr": patch
---

With "Enable metadata tagging" on, PDF and CB7 comics are now imported. Before, tagging stopped them: Comicarr tried four times and then said that post-processing couldn't finish. They now go into the library without tags, as they do with tagging off. The same goes for a .cbz or .cbr that is really a PDF or 7-Zip file, for a file without a page Comicarr knows, and for a RAR file that can't be converted because the disk is full.

- When an imported file stays untagged because tagging failed, Activity now shows it and says why.
- Tagging a damaged .cbr could save a .cbz that lacked pages and remove the original. Comicarr now leaves such a file as it is.
- Files that can't be tagged no longer leave copies in the cache folder.
- Settings now says that "Write metadata on import" works only while "Enable metadata tagging" is on.
