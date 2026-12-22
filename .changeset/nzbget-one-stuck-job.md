---
"comicarr": patch
---

One paused or slow NZBGet download no longer holds up every other NZBGet download. Comicarr watched each NZBGet job until it finished before looking at the next one, so a paused job stopped all other finished downloads from being imported. It now checks each job for up to ten minutes, then moves on and comes back to it.
