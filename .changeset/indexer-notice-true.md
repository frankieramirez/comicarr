---
"comicarr": patch
---

The "Comicarr needs you" notification says "1 of 3 indexers" when only some of your indexers do not answer. Before, it read as if all of them had failed, and no message came when the others failed too. An indexer that you saved with `http://` and that sends requests on to `https://` no longer counts as down in Activity > Health and in notifications, because searches work with it.
