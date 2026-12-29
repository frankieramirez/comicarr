---
"comicarr": patch
---

The connection check in Activity > Health asks different indexers and clients at the same time, so a silent one no longer holds up the rest. Indexers behind the same Prowlarr or Jackett are still asked one after another. After a Prowlarr sync, all of its indexers are checked once instead of some of them several times and others not until the next hour.
