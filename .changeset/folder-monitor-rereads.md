---
"comicarr": patch
---

The Folder Monitor no longer reads every comic in the monitored folder from start to finish on every scan, so folders full of seeding downloads no longer keep a disk or NAS busy. A file that passed its damage check is read again when it changes, right before it is imported, or after a restart. Damaged files are still rejected and logged.
