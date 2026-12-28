---
"comicarr": patch
---

Tagging a comic no longer compresses its page images a second time. Converting a CBR to a tagged CBZ, and tagging a compressed CBZ, now uses a fraction of the processor time, which is most noticeable on a NAS or a Raspberry Pi. A tagged file can come out slightly larger than before, usually by less than 1%.
