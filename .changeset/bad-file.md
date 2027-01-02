---
"comicarr": patch
---

One bad file in the downloads folder or the import inbox no longer keeps everything else from being imported. Comicarr skips a file whose name is not valid UTF-8, or one in the downloads folder that it cannot read, and tells you in the log. If a check of the downloads folder does fail, Folder Monitor now shows as failed in the list of jobs, where it used to show as finished.
