---
"comicarr": minor
---

The ComicRN and nzbToMylar scripts for SABnzbd and NZBGet are removed, and downloads from a client that still runs one are now imported. The scripts asked Comicarr to import through a request it has not answered since 0.9.0, so they failed on every download, and Completed Download Handling skipped any download it saw one on, which left the files in the client's folder. Completed Download Handling now imports those downloads itself, including a download the client marked as failed only because the script failed. Activity, Health shows a notice once Comicarr sees a download that ran one of the scripts: remove the script from the category in SABnzbd or NZBGet. The files `autoProcessComics.py` and `ComicRN.py` are gone from the `post-processing` folder; the torrent auto-snatch scripts there are unchanged.
