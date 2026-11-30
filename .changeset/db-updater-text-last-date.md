---
"comicarr": patch
---

The scheduled DB Updater no longer crashes with `TypeError: 'str' object cannot be interpreted as an integer` when the database stores its last update point as text. It now reads that value and refreshes series as usual.
