---
"comicarr": patch
---

RSS checks, update checks and the folder monitor now start on the next restart after you turn them on (for the folder monitor, after you set its folder and a scan interval above 0), also when the change is made in `config.ini`. Before, a job that was off at one start stayed paused at every later start, and with RSS the Wanted page kept saying "Backlog checks are off" although RSS was on.
