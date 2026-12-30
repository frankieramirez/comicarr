---
"comicarr": patch
---

- Manga files named with the word for chapter, such as "Night Garden Chapter 001.cbz" or "Night Garden Ch.001.cbz", are now matched to their series. They were left behind in the download folder.
- When Comic Vine's request limit is used up, or Comic Vine does not answer, the search page now says so. It showed "0 results".
- The Wanted page opens again with more than 32,766 Wanted issues.
- An OPDS reader that opens an issue without a file now gets "Issue Not Found" and no server error.
- A series that already waits to be added or refreshed is no longer queued a second time by the pull list or the daily update.
- Matching against the pull list now follows the current week on a server that runs for longer than a week. It kept using the week in which Comicarr was started.
- The Comic Vine connection check on the Health page now waits its turn with the other Comic Vine requests. It also tells a used-up request limit apart from a rejected API key.
