# Operator guide

[Back to the README](../README.md) · [Documentation](https://comicarr.com/docs)

Use these controls after completing [initial setup](https://comicarr.com/docs/initial-setup).

## Series content kind

Open a series and use **Catalog this as** to choose **Comic** or **Manga**. It
works independently of the metadata provider, so a series added from ComicVine
can still use manga chapter labels and matching rules. The choice applies to
future searches, refreshes, and post-processing. It won't change the provider or
rewrite existing files and issue history.

## MangaDex chapter dates

In **Settings → Sources and keys → MangaDex**, choose how Comicarr looks up
publication dates when you add or refresh manga that uses MangaDex for chapter
data. Both settings are off by default and can be enabled independently.

- **Include unavailable chapter metadata** includes MangaDex entries in your
  configured languages even when MangaDex cannot serve the chapter. These entries
  can still supply a chapter number and publication date.
- **Use all languages for missing chapter dates** checks every language,
  including unavailable entries, for chapters that still need a date after the
  configured-language lookup. This fallback supplies publication dates only.

Save your settings, then open an existing series and select **Refresh** to fill
in missing dates. The optional lookups fill gaps in recorded dates. An available
upload in the preferred chapter language can still supply a corrected date.
Comicarr keeps chapter statuses and linked files. It uses your configured
language order for chapter titles and volume numbers, preferring an available
entry when several are in the same language.

A publication date can make a Wanted chapter eligible for indexer searches on
or after that date. Check the search results for a release in your preferred
language.

## Interactive release search

Open **Releases**, stay on the **Mine** tab, and choose **Review releases** for
a Wanted issue. Comicarr searches the configured providers and opens a review
sheet with each release candidate's source, age, size, availability, and match
reasons. Results appear as each provider answers, and you can grab one while the
slower providers are still searching. Provider failures remain visible even when
other providers return results.

**Review missing** on a series page runs that same review across every eligible
missing issue at once, and shows which of them each release would satisfy, so a
single grab can close out more than one. Results appear while the search goes on,
which can take minutes. Comicarr picks out the best release when the search is
done, and closing the review stops it. Per-issue review is still there on the
series and story-arc issue rows.

Selecting **Review grab** opens a final confirmation before Comicarr hands the
release to the configured download route. If a candidate was rejected only by an
operator-overridable match rule, you have to acknowledge that separately.
Comicarr never lets this workflow bypass an expired session, missing provider
result, duplicate or in-flight acquisition, unavailable download route, or
ownership check.

## Pack releases

Turn on **Allow packs** under a series' search options and Comicarr will match
multi-issue and multi-volume releases, which otherwise get discarded for
carrying no single issue number. `Solo Leveling v01-14` and
`Invincible #001-144` both qualify. Comicarr checks the pack against what the
series is still missing, and grabbing it marks every issue it covers as
Snatched, so "Search all missing" and **Review missing** stop hunting for those
issues individually.

Packs require torrent search to be enabled. Comicarr takes pack-shaped results
from any indexer, but sends the extra bare-title query that surfaces them only
to Torznab indexers, where pack releases live. Volume packs only ever match
volume-tracked series, so a `v01-14` release can never claim issues 1 through 14
of an issue-tracked comic. On manga series, Comicarr also recognizes numberless
complete-series releases such as `Solo Leveling (2021-2026) (Digital)` and
treats them as covering every issue you do not already have, leaving out any
issue published after the pack's own year span.

## Torrents that do not arrive

Finished torrents are imported from **Settings → Download clients → Completed
downloads folder**. Without one, or when your client saves somewhere else,
nothing is imported. The dashboard says so when no folder is set.

Comicarr asks you under **Needs you** when a torrent:

- finished six hours ago and was not imported
- was removed from the client six hours ago and never imported
- has an error in the client for an hour
- got no further for twelve hours, a day or more after it was sent; a queued or
  paused torrent does not count
- has waited in the client's queue for two days, and no torrent before it moved
  for twelve hours

The third and fourth need qBittorrent, Transmission or Deluge. rTorrent and
uTorrent do not say it. The last one is for Deluge and qBittorrent.

Deluge downloads three torrents at a time. qBittorrent limits them too when its
torrent queueing is on. Both count torrents that nobody shares, so a few of those
can hold up all later ones for good. Remove them in the client, or turn on
**Ignore slow torrents** in Deluge (Preferences, Queue) or **Do not count slow
torrents in these limits** in qBittorrent (Options, BitTorrent). The entries go
away when the queue moves on. Your notifiers get one message for all of them.
Comicarr says nothing when the client is off, paused or offline, when no tracker
answers it, or while anything in the queue still moves.

Comicarr changes nothing in the client and does not search again by itself. If
the comic arrives after all, the entry goes away. **Retry** looks for another
release, and leaves the stuck one alone for a week. A torrent sent to a watch
folder is shown when the issue has not arrived after a day.

## Failed Usenet downloads

When SABnzbd or NZBGet gives up on a download, Comicarr puts that release aside
for the issue and searches again, like Auto-Search does. It does not take the
release again, also not from another indexer; Interactive Search still offers it.
After three failed releases of one issue it asks you under **Needs you**. The
count starts again when you press **Retry** or search for the issue yourself.

When no other release has turned up a day after the failure, the issue shows
under **Needs you** as well, once for each failed release. It stays Wanted and
Comicarr keeps searching: every day for three days, then in turn with your older
Wanted issues. The entry goes away by itself when Comicarr finds a release.

It asks you at once, and does not search again, for:

- a release you picked in Interactive Search, and a pack
- a paused series, or when Auto-Search is off
- a file that is damaged or cannot be found, and a script that failed
- every download after five failures in a row within a day, because then the
  Usenet provider or the disk is the likely cause. The five releases get one
  more chance once a Usenet download arrives again.

Switch it off with **Settings → Download clients → Failed downloads**, or
`RETRY_FAILED_DOWNLOADS` in the config file. `FAILED_DOWNLOAD_HANDLING` and
`FAILED_AUTO` work as before; with the first one on, this setting does nothing.

## Logging verbosity

Set verbosity to **0** for warnings and errors, **1** for normal output (the default), or **2** for debug output. The level applies to the console, log file, and web log viewer.

Set it wherever suits the install. An explicit startup argument takes precedence over the environment variable, which takes precedence over the level saved in Settings:

```bash
docker run -e COMICARR_LOG_LEVEL=2 ...   # Docker only
python3 Comicarr.py --log-level 2        # source install
```

For an existing Docker Compose install, add or uncomment this entry in the
`comicarr` service's `environment` section alongside the existing `PUID`,
`PGID`, and `TZ` entries in `docker-compose.yml`:

```yaml
services:
  comicarr:
    environment:
      - COMICARR_LOG_LEVEL=2
```

Keep the rest of the existing `docker-compose.yml` and apply the change with
`docker compose up -d`.

Changing it in **Settings** takes effect immediately, no restart. Leave `COMICARR_LOG_LEVEL` unset unless you are debugging: setting it wins over Settings on every restart. (`--quiet` still works as an alias for `--log-level 0`, but it is deprecated.)

When you are reproducing a problem, **Settings → Logs → New log** starts a fresh
`comicarr.log` so the viewer shows only what happened after you clicked. It asks
for confirmation first, and the old log is kept as a rotated archive under your
existing retention settings.

## AI agents (MCP)

Comicarr can serve AI agents such as Claude Code, VS Code, Cursor and Codex at `/mcp`. Turn it on in **Settings → System → Agents (MCP)**. Agents sign in with your API key and can only read unless you also turn on **Allow write tools**. Every change an agent makes shows in **Activity** with **via MCP**. Setup for each client, the tool list and troubleshooting are on [Connect an agent (MCP)](https://comicarr.com/docs/api/mcp).
