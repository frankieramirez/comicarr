---
"comicarr": patch
---

Search now reads more ways of writing a release name. These all match like a plain `Series 008 (2025)`: a publisher or reading-order number in front (`Marvel-Series.2024.No.08.2025`, `059 - Series 008`), a `(c2c)` tag, `008.NOW`, a year in square brackets, and `&amp;` instead of `&`. Before, correct releases named this way were rejected. A `[1999]` tag is also checked against the issue's year now, so an old release is no longer accepted for a new issue. Files on disk with `(c2c)` in the name are no longer read as manga chapter 2.
