---
"comicarr": patch
---

A finished SABnzbd, NZBGet or torrent download in a monitored folder is imported seconds after it lands, instead of at the next Folder Monitor run up to five minutes later. Comicarr looks at the folder closely only while a grab is still outstanding, for at most two hours. If you turned the Folder Monitor off or gave it a longer interval than five minutes, nothing changes.
