---
"comicarr": patch
---

Searches and series refreshes that wait in line are no longer lost when the database cannot be used for a while, for example because the disk is full, another program has locked it, or a PostgreSQL server restarts. Before, Comicarr dropped the whole line within a second and searched for those issues again only a day later or after a restart. Now it waits, says so in the log every ten minutes, and goes on where it stopped. Downloads that Comicarr was watching at that moment are watched on too.
