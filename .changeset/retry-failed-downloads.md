---
"comicarr": patch
---

When a Usenet download fails in SABnzbd or NZBGet, Comicarr now searches for another release by itself. It skips the failed release at every indexer, and after three failed releases of one issue it asks you under "Needs you". It does not do this for a release you picked yourself, a pack or a paused series, and it stops when five downloads in a row fail, which points at your Usenet provider and not at the releases. You can switch it off under Settings, Download clients. If you use failed-download handling from the config file, that works as before.
