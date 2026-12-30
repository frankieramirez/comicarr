---
"comicarr": patch
---

The Library, the Dashboard and Releases open faster on their first visit after the server restarts, when the database still has to come from the disk. With 150,000 issues on a slow disk the Library waited 1.7 seconds and now waits less than 0.1. The first start of this version adds two small indexes to a SQLite database, after the usual backup. PostgreSQL and MySQL stay as they are.
