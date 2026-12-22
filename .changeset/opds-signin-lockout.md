---
"comicarr": patch
---

OPDS sign-ins now count toward the same lockout as the web login. After five wrong passwords from one address, the feed refuses that address for five minutes. When OPDS is turned off, the feed answers "not enabled" without checking the password.
