---
"comicarr": patch
---

Searching a backlog no longer misses releases because an indexer has a limit or stops answering. While the first searches run quickly, an error, a closed connection or a login page now pauses the backlog, as a rate limit already did, and the search that met it runs again. The pause lasts at most about as long as the quick start had saved, which is 5 hours at worst. A search that you start for one issue does not wait for it: your other indexers are asked right away. An indexer that suddenly finds nothing any more gets the full search delay back.
