---
"comicarr": patch
---

Library Scan on the Import page now follows your Folder Format. With `$Publisher/$Series ($Year)`, each series folder inside a publisher folder becomes its own result. Before, the publisher folder ("DC Comics", "Marvel") was treated as one series and matched to an unrelated title. A folder named like `Scott Pilgrim (2004)` is now searched on ComicVine as "Scott Pilgrim", and the year picks the right volume. Libraries with series folders at the top level scan as before.
