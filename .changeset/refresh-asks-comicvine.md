---
"comicarr": patch
---

Refreshing a series now finds its new issues. A refresh used ComicVine answers that were up to 7 days old, and reported success without the new issues.

The daily DB Updater now asks ComicVine for the changes since its last good run. It stopped on almost every run with "CV is having problems", because it could not read its own last run time. It also refreshes a series when one of its annuals changed, and no longer skips changes from the hours after a refresh. (#1890)

When ComicVine's hourly limit is reached, a queued refresh now waits and tries again for about an hour. A refresh that got no answer is shown as failed instead of succeeded.
