---
"comicarr": patch
---

A file host that stops answering no longer holds up every direct download. Comicarr now gives up on a silent Pixeldrain after 30 seconds instead of waiting forever, and for 15 minutes it tries a host that did not answer after the other mirrors of an issue.
