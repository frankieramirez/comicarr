---
"comicarr": patch
---

The quick start of the Wanted search loses fewer releases when an indexer blocks Comicarr for an hour without saying so. Such an indexer answers every search with an empty list, so Comicarr took the issues for not available until the next daily search. When it now gets unusually many empty answers in a row, it repeats a search that had releases before. If that one is empty too, it waits for an hour and then goes on at the slower pace. A block that lasts for a day can still hide releases until the next daily search.
