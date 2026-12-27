---
"comicarr": patch
---

Finished torrents that hold a single comic file are imported again when local torrent post-processing is on. Comicarr copied the file under a name ending in ".copy", which post-processing does not recognise as a comic, so nothing was imported and the download ended in Needs you after three retries. The copy now keeps the file's name inside its own folder next to the original, and the original stays in place for seeding. If the copy fails, a comic's original file is imported instead, as before, and the Move file operation then takes it out of the torrent folder, so seeding stops. With the Move file operation the copy folder is removed after the import; with the other file operations it stays, like any other download folder. Torrents that hold a folder are handled as before.
