---
"comicarr": patch
---

Fix imports that touched the wrong files:

- An issue is no longer saved over another issue's file when the File Format gives both the same name. The new file gets the issue number added to its name, and the log says so.
- A manga file that matches no chapter and does not name the series stays in the download folder. The download appears under Needs you if the chapter you grabbed isn't in the library.
- The temporary folder of a tagged manga file is removed after the import.
