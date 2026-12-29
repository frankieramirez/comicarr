---
"comicarr": patch
---

Moving Comicarr from SQLite to PostgreSQL or MySQL with `Comicarr.py migrate` now brings everything along. The Activity history, downloads in progress, waiting searches, AI chats and several other records were left behind, and the check at the end still passed. On PostgreSQL, new entries no longer fail after the move because their number is taken. The command also names every table it leaves behind.

**Want all** on a story arc no longer stops at an issue without a date. The searches of the whole arc were not queued.
