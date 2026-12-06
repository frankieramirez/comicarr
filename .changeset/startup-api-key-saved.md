---
"comicarr": patch
---

The API key that Comicarr generates at startup when none is set (or the stored one is not 32 characters) now stays the same after a restart. It was not written to `config.ini` when it was generated, so a restart could replace it with a different key and break scripts and apps set up with the first one. A stored key that is still encrypted when Comicarr starts is no longer replaced at startup; the key generated for that run is not saved.
