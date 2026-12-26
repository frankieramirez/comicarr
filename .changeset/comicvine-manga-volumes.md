---
"comicarr": patch
---

Manga added from ComicVine is now searched by volume when its monitor mode is Volumes. ComicVine lists the English volumes as issues, so Comicarr searched for "Example 005" and rejected "Example v05 (2004) (Digital)". It now asks for "Example v05" and "Example vol 05", accepts that volume whatever its posting date, also under names such as "VIZ.Media.Example.Vol.05.2025.HYBRID.MANGA", skips single chapters with the same number and omnibus, colossal or 3-in-1 editions the series is not named for, and marks it Downloaded after import or when a refresh finds the file. A download that is one file with a meaningless name, such as "abc6q1.pdf", is imported as the volume it was grabbed for and named "Example v05.pdf", when its release name states that volume or is meaningless too. Wanted volumes older than the search cutoff are looked up in the RSS cache once a day by default.
