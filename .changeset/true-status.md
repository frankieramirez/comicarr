---
"comicarr": patch
---

- A Wanted issue that is not out yet now shows as Wanted on the series page. It showed as Skipped.
- **Activity > Health** gives the reason when the daily series update failed. A good run no longer shows as failed because a second one was due, or you pressed "Run now", while it ran.
- When the daily series update fails, for example because the network was not up yet after waking, it is tried once more after an hour. It waited a whole day before. "Run now" right after a failed update now asks ComicVine again.
- `POST /api/downloads/process` with neither an issue id nor a series id now answers with an error. It answered "success" and did nothing.
- The MCP tool `add_series` refuses a ComicVine id that is not a number. It left a series named "Fetch failed" in the library.
