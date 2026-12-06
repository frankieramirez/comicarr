---
"comicarr": patch
---

Metatagging an issue now keeps track of the file when tagging saves it under a new name, as when a `.cbr` becomes a `.cbz`. The stored file name used to be updated only if the following series rescan matched the new file to the series by name; otherwise tagging the issue again failed with "does not exist in the given location".
