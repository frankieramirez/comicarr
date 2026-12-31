---
"comicarr": patch
---

Settings that needed a restart, or did nothing, now do what the page says:
- AI works as soon as you save the address, key and model. A changed provider, key, model or limit, and switching AI off, count from the next request too. A chat that is already running finishes with the provider it started with.
- Metron search, and a corrected Metron name or password, work as soon as you save them.
- Mattermost gets a message about each grab when "Notify on snatch" is on. It never got one before.
- Series can be added and refreshed again if "Comic Vine Only" was off. With it off, a series stayed on Loading without issues. Comicarr now always reads ComicVine the way that works, and the switch is gone. Refresh a series that is still on Loading.
- "Create series folders" is gone from Settings, because nothing used it. `$Title` is gone from the help for File Format, because it is not filled in and ended up in file names as written. If your File Format holds `$Title`, take it out.
