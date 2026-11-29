---
"comicarr": patch
---

The scheduled database update (DB Updater) runs again after a large ComicVine backlog. Before, it stopped every run with "argument must be int or float, not str" once it had saved a resume point, so series stopped picking up new ComicVine changes. It also failed quietly as "CV is having problems" on installs where no resume point was saved. Comicarr now reads the saved point whatever form it is in. If the point can't be read, the update starts from the last run, or from the backfill window on a first run.
