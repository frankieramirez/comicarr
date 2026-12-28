---
"comicarr": patch
---

Reading a `.cbr` that was packed as a solid archive in an OPDS reading app now turns pages at once. Before, Comicarr unpacked the comic from its first page again for every page. While you read, the unpacked pages take up to 1 GB in the cache folder, and only when at least 2 GB is free there.
