---
"comicarr": patch
---

Docker no longer calls healthy CBR files damaged. The free unpacker in the image cannot read many solid RAR files made with older versions of WinRAR, so Comicarr refused these downloads. The image now also contains `unar`, and Comicarr uses it when the first unpacker cannot read a solid file. This also applies to converting to CBZ, to covers, and to reading over OPDS. A file that is really damaged is still refused. If you run Comicarr without Docker and use `unrar-free`, install `unar` as well.
