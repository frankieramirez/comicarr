---
"comicarr": patch
---

Folder Monitor no longer stops post-processing on a download it has already hardlinked into the library. Seeding downloads stay in the completed folder, so the next scan saw them again, tried to link the same file a second time and aborted with "File exists". When the library file is already the same file as the download, Comicarr now treats it as placed and carries on. A different file with the same name still stops the run, as before, so nothing in the library is overwritten.
