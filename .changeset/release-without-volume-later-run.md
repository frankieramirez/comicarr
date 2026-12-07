---
"comicarr": patch
---

Automatic search now grabs releases whose name has no volume, such as `Scarlet Witch 002 (2024) (Digital)`, for series on their second or later volume. They used to be rejected as "Series volume does not match" because a missing volume was read as v1. The release year now tells the runs apart, so a same-named series from another year is still skipped.
