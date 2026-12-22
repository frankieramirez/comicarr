---
"comicarr": patch
---

Downloads no longer wait for a restart to finish importing. If post-processing stops partway, for example because the library disk is full or a network share is offline, Comicarr now tries again on its own every so often, waiting longer between each try, and sends the download to Needs you after three tries. A new download for the same release also retries it instead of being skipped as a duplicate. The Retry post-processing button in Activity → In Flight now appears for these downloads whatever client fetched them. Downloads whose torrent client or NZBGet could not be reached while Comicarr was starting are checked again every ten minutes, so they import once the client is back.
