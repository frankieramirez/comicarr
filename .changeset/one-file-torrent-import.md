---
"comicarr": patch
---

Finished torrents that hold a single comic file are imported again when local torrent post-processing is on. Comicarr copied the file under a name ending in ".copy", which post-processing does not recognise as a comic, so nothing was imported and the download ended in Needs you after three retries. The copy now keeps the file's name inside its own folder next to the original, and the original stays in place for seeding. If the copy fails, Comicarr tries to import a comic's original file instead, as before; with the Move file operation, that takes it out of the torrent folder, so seeding stops. After an import with Move, the copy folder is removed if it is empty; with the other file operations it stays, like any other download folder. Torrents that hold a folder are handled as before.
