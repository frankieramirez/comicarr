---
"comicarr": patch
---

Fix notifications:

- An error in one service no longer keeps the message from the others.
- Boxcar messages are sent again, and Pushover without an API key no longer raises an error.
- Words such as "error" or "snatched" in a series name no longer change the message, and Discord shows the right series name.
