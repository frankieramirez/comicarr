---
"comicarr": patch
---

If Comicarr runs on PostgreSQL, MySQL or MariaDB, one odd entry no longer stops a whole job. Before, a single series without a latest issue left all new issues of the week off your Wanted list, and a single issue with incomplete details stopped Auto-Search for all the others. A series that ComicVine lists without issues now finishes loading. On MySQL and MariaDB, story arcs show how much of them you own instead of 0%, and "Search missing" works for a series with more than about 280 missing issues. Nothing changes on SQLite, which Comicarr uses unless you set up another database.
