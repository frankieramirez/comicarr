---
"comicarr": patch
---

Downloads that are still running no longer land under Needs you as "never imported" when Comicarr starts before your download client, for example after a restart of the whole server. This affected grabs from Newznab and Torznab indexers and Prowlarr. Comicarr now asks SABnzbd, NZBGet or your torrent client again within 10 minutes. Entries you already have disappear once the comic is in the library; for the others, use Search again.
