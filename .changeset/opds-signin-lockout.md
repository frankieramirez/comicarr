---
"comicarr": patch
---

OPDS sign-ins now lock out like the web login: after five wrong passwords from one address, the feed refuses that address for five minutes. The web login keeps its own count, so a reading app with an old password can't lock you out of Comicarr. When OPDS is turned off, the feed answers "not enabled" without checking the password.
