---
"comicarr": patch
---

An indexer that refuses an NZB because its download limit is reached no longer stops all searching. Comicarr waited as long as the indexer asked, up to a day with a grab limit in Prowlarr, and no other issue was searched in that time. It now waits a few seconds at most. For longer, that indexer gets no download until the time is over, and the search goes on with other releases and other issues. The refused issue stays Wanted, shows "found · download limit reached" under Wanted, and is tried again by a later search. Activity mentions the limit once a day. If you grab a release yourself in the meantime, Comicarr asks the indexer again and tells you at once when it still refuses.
