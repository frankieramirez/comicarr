---
"comicarr": patch
---

Imports and grabs no longer wait for Discord, Telegram, email or any other notification service. A service that is slow or down used to hold up every download behind it, for more than two minutes per message; messages now go out in the background, in the same order, and Comicarr gives up on a service that does not answer.
