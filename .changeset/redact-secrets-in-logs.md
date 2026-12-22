---
"comicarr": patch
---

Logs no longer keep secrets. Comicarr now removes passwords, API keys, tokens, notifier webhook URLs and the database URL from every log line before it is written, so they stay out of `comicarr.log`, Docker logs and the log viewer. The log viewer and log download also hide every configured secret, not only indexer keys. Old log files written before this release still hold whatever they held; rotate them from the log viewer if you plan to share them. A support bundle no longer lists environment variables whose names look like a URL, a database or an auth setting.
