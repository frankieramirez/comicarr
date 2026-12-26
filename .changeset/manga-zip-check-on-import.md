---
"comicarr": patch
---

Damaged ZIP archives of manga are no longer imported and marked Downloaded. A ZIP that is cut short, has a checksum error or can't be read (an encrypted one, for example) is skipped, and so is a `.cbz` that turns out to be empty or a saved web page. Skipped files stay in the download folder, and good files in the same download are still imported. If the volume or chapter the download was grabbed for is missing because of that, the download is shown in Needs you. RAR archives are imported as before.
