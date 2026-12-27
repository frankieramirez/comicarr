---
"comicarr": patch
---

The Folder Monitor no longer reads every comic in the monitored folder from start to finish on every scan. A file that passed its damage check is read again only when it changes or Comicarr restarts, so folders full of seeding downloads no longer keep a disk or NAS busy. Damaged files are still rejected and logged on every scan.
