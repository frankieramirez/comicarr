---
"comicarr": patch
---

Comicarr saves the scheduler's result for every scheduled job again. Since 0.66.2 each run ended with "Error notifying listener" in the log instead. An RSS check or version check that is turned off now also stays off after a restart, whatever its last run ended with.
