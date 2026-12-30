---
"comicarr": patch
---

New issues no longer lose their searches to older ones when an indexer allows only a few requests a day. Searches for older Wanted issues now run only when no other search waits. After an indexer reached its limit, they skip that indexer for a day, or less when it says it answers again within the hour, and go on at your others. Issues that just came out are also searched for before a large backlog that is still waiting. A series refresh no longer makes old Wanted issues count as new, and an issue that was added long before its release now counts as new when it comes out.
