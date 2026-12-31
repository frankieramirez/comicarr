---
"comicarr": patch
---

Assistants that use Comicarr over MCP get right answers to more questions, in fewer steps.

- A series says how many of its issues are Wanted, also when Comicarr marked them itself. Before, it could say 0 while the Wanted list had 45.
- A series is found by "Saga (2012)", "The Saga" or "Iron-Kingdom".
- Looking up a new series without a Comic Vine key now says that the key is missing, not that nothing matched.
- An assistant can find issues by number, list the series of one publisher, and count the library by publisher, kind or status in one step.
- With write tools on, the new `set_issues_status` marks a range of issues or a whole series Wanted or Skipped in one step. It says how many it changed, leaves downloaded and running issues alone, and refuses more than 100 changes unless told to go on.
