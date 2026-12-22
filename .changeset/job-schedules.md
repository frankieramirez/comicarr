---
"comicarr": patch
---

Changing how often the library refreshes now also changes how often manga chapter lists refresh, without a restart. A scheduled search that fails now always tries again after 10 minutes; before, the retry could move a cleanup job instead.
