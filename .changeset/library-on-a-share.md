---
"comicarr": patch
---

Imports, tags, CBR conversion and moving a series now work on a library disk without hard links, such as exFAT, and on a share that belongs to another user and refuses file modes and times. Downloaded comics already arrived there, but the import folder left its files where they were, tagging failed, a series could not be moved to another folder, and manga downloads that Comicarr renames did not arrive. Moving a file that belongs to another user out of the import folder works too. An existing file is still never replaced. The library scan also recognizes a series whose folder name came from a Mac with its accents stored as separate characters.
