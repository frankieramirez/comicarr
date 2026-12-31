---
"comicarr": patch
---

Times under Needs you, In flight, Direct downloads and History are now right when your browser is in another time zone than the server. In a container that runs in UTC, a download that had just failed read "in 8 hours" in Los Angeles and "13 hours ago" in Auckland. For scripts that read these times from Comicarr, and for MCP clients: they now end with the UTC offset, such as "2026-07-10 12:00:00+00:00". The date and time before it are the same as before.
