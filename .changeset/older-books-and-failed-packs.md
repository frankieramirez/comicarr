---
"comicarr": patch
---

When SABnzbd or NZBGet gives up on a pack, all its issues are searched for again. Before, only the issue you searched for was handled, and the others stayed Snatched for good. The failed pack is not taken for them again. A search no longer takes a later book of an older series with the same name, such as "Vol. 2 (2009)" for a series from 2015, or an issue whose name says that its series ended before yours began, such as "(1998-2001)". More healthy CBR files pass the check after a download: when the first tool cannot read one, `unar` is tried for every kind of RAR file, not only for solid ones.
