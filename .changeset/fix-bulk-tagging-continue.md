---
"comicarr": patch
---

Bulk and series tagging now finish the whole batch when one issue can't be tagged. A damaged archive or a leftover temporary folder used to stop the run partway, leaving the remaining issues untagged; the failed issue is now logged and the rest are tagged. Tagging also no longer deletes the original file when the tagged copy can't be placed in the library, such as when the archive can't be read or the copy fails.
