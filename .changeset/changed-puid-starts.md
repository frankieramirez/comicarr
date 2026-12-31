---
"comicarr": patch
---

Changing `PUID` or `PGID` no longer stops the Docker container. Until now it failed with "Permission denied: config.ini" and restarted for ever. Comicarr now takes over its own files under `/config` once; your library and other folders keep their owner. The container also starts with an id the image already uses, such as 0 or 33, and on a network share that does not allow changing owners. If Comicarr cannot write to `/config`, the log says what to run on the host.
