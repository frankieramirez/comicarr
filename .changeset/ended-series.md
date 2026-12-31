---
"comicarr": patch
---

The Library filter "Ended" now finds the series that have ended, and their pages say "Ended" instead of "Continuing". Until now the filter was always empty. A comic counts as ended when its last known issue is more than a year old, and a manga when MangaDex or MyAnimeList says so. Only the word changes: Comicarr still searches for missing issues of these series, refreshes them as before, and shows them as running again once a new issue is known. The filter "Active" no longer lists them. For scripts: `GET /api/series` and `GET /api/series/{id}` now give the status `Ended` for them.
