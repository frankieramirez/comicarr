---
"comicarr": patch
---

Comicarr stops reading a comic from disk when a reading app or browser cancels the download or loses its connection. Before, it read the rest of the file for nobody, which slowed other readers down. A comic named `.cbr` that is really a zip file now shows its pages to OPDS reading apps.
