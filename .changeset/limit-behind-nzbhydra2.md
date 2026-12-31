---
"comicarr": patch
---

When you use NZBHydra2 with its redirect mode, one indexer that has reached its download limit no longer stops the downloads from all the others. Comicarr now pauses only the indexer that refused, and takes the next release from another one. Before, every indexer behind NZBHydra2 was skipped for 15 minutes, or for as long as the one indexer asked, up to a day.
