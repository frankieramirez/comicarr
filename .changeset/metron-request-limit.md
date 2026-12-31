---
"comicarr": patch
---

With Metron search on, adding a series right after a search works again. Metron takes 20 requests a minute, and one search used them all on covers, so the Add was refused with "has no ComicVine mapping". Comicarr now keeps some requests back for what you do next. A search shows up to 14 new covers instead of 20, and the missing ones come with a later search. When Metron does refuse, the page says so and when to try again, instead of showing no results. A library scan waits for Metron's limit instead of reporting folders as "No match", so a scan of many new folders takes longer: about 15 folders a minute.
