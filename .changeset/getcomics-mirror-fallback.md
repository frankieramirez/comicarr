---
"comicarr": patch
---

When one GetComics mirror fails, times out or delivers a damaged file, Comicarr now tries the release's other mirrors, "Mirror Download" included, before calling the download failed. A working mirror no longer leaves a red "Couldn't download" entry, a blocklisted release and a wanted issue behind. The issue's history names the mirrors that failed. When every mirror of a pack fails, the pack's other issues that were waiting for it become Skipped; in a post that is split into several downloads they stay Snatched, as before. A failed part of a post that is split into several downloads no longer queues the whole post again.
