---
"comicarr": patch
---

Comicarr now finds and imports comics that are posted under names such as "DC-Series.2024.No.08.2025.HYBRID.COMIC.eBook-GRP". Before, automatic search refused them, because a new installation ignores releases with "ebook" in the name, and a file with such a name was not imported. These releases are taken when no other copy of the issue is found, since they are mostly PDFs. Novels posted as "eBook" or "ePub" are still ignored. Issues of series with a title such as "Sourcebook", "Guidebook" or "The Notebook" are no longer refused either. A torrent whose file has a name that says nothing, such as a row of random letters and digits, is now imported as the issue it was grabbed for, as Usenet downloads already were. If you changed the list of ignored words in the configuration file, it works as before.
