---
"comicarr": patch
---

A finished NZBGet download is now picked up within about ten seconds, however many other downloads are waiting in NZBGet. Comicarr used to wait ten seconds for each unfinished one first, so with 50 queued a finished download could sit for minutes. If NZBGet accepts a connection but never answers, Comicarr now gives up after 60 seconds and asks again; before, it could stop watching your usenet downloads until you restarted it.
