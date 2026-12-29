---
"comicarr": patch
---

Fix two jobs that skipped work without saying so:

- The daily update refreshes every changed series, also when another series still has to repeat a failed update.
- Tagging more files at once than the ComicVine limit allows now says that nothing was tagged, and why. It used to answer that it worked.
