---
"comicarr": patch
---

Comicarr now copies a SQLite database before a new version changes its structure. The copy goes to `backups/upgrades/` in the data directory, and the last two are kept, so you can go back to the previous version. Upgrades run on PostgreSQL and MySQL still need your own backup.
