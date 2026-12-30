---
"comicarr": patch
---

- A file whose name starts with "Director's", such as "Director's Notes 001.cbz", no longer stops Comicarr from reading its folder.
- Processing one issue through the API (`POST /api/downloads/process/issue`) now also works for an issue that Comicarr did not download itself. When no file in the folder matches the issue, the answer says so. Both ended in a server error. A downloaded issue also got that error, after its file was already in place.
