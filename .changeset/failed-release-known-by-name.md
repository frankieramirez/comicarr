---
"comicarr": patch
---

A Usenet release that failed to download is no longer grabbed again when another indexer offers it under the same name. Failed-download handling knew a failed release only by the ID one indexer gave it, so the next search took the same release from each other indexer in turn. It is now also recognised by its release name for that issue, except with the Blackhole downloader. A failed torrent or DDL download with the same name does not block the Usenet release when Comicarr can tell from the provider stored with it that it was a torrent or DDL download. Other releases of the issue are still tried.
