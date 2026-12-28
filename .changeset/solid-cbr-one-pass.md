---
"comicarr": patch
---

A CBR packed as one solid block is now unpacked once instead of once for every page, both when Comicarr checks a download and when it converts the file. In our test a 40-page file took 9 seconds to check, and now takes about half a second.
