---
"comicarr": patch
---

With RSS on, the feed scan now finds releases whose names have dots or underscores instead of spaces, such as "Saga.066.2023.digital.cbz". It also finds series with a full stop, comma, slash, question mark or apostrophe in their name when the release writes it differently. Before, the scan passed these by without a word and they waited for the daily search. The first scans after the update may start more downloads than usual, because releases already stored from the feeds now match too. When the indexer says that a stored release is gone, the scan leaves it alone for an hour, then for longer each time, up to a day. With PostgreSQL the RSS scan of Wanted issues ended in an error every time; it works now.
