---
"comicarr": patch
---

Fix three download problems:

- A GetComics download that waits in the queue stays there after a restart. It was marked as failed and its issue set back to Wanted.
- A CBR file with no readable pages now fails the check for damaged files, and so does a RAR 5 file that was cut off after a page.
- The log no longer repeats the state of a running torrent at every check unless debug logging is on.
