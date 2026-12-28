---
"comicarr": patch
---

With Docker, moving or copying a finished download into the library no longer writes the whole file again when both folders are volumes on the same Btrfs or XFS disk. The file is placed almost at once, and in copy or hardlink mode it no longer takes up the space twice. This needs Linux 5.18 or newer on the host. On other disks files are copied as before.
