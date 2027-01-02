# Changelog

## 0.69.2

### Patch Changes

- 7f37f10: One bad file in the downloads folder or the import inbox no longer keeps everything else from being imported. Comicarr skips a file whose name is not valid UTF-8, or one in the downloads folder that it cannot read, and tells you in the log. If a check of the downloads folder does fail, Folder Monitor now shows as failed in the list of jobs, where it used to show as finished.
- 94ee003: Comicarr now finds older issues of well-known comics, such as Batman #1 of 2011. An indexer lists only the newest 100 releases for a search, and a release after those was never seen. When the list was cut and has nothing for the issue, Comicarr asks once more with the year. Also, when Interactive search finds more than 200 releases, it now keeps the ones that match instead of the first 200.
- 6536017: Releases of a mini-series named with dots, such as "Nightfall.03.of.05.2026.Digital", are now found by the search. Comicarr read "2026" as the issue number and refused them.
  Manga chapters named with dots, such as "Nightfall.c048.2026.Digital", are now filed after the download. Comicarr read "048.2026" as the chapter number, so the download ended up in Needs you.
- 52489e6: Searching GetComics for an issue of a well-known comic that is not there no longer holds up every other search for so long. "Batman 5" finds every post with a Batman and a 5 in its text, and Comicarr read all of them in pages of 20 with a 15 second pause before each. A long list is now read in pages of 100, up to 1,000 posts, and then Comicarr looks for a pack by the year of the series and of the issue.
- 677a78d: New chapters of a manga you follow are now always marked Wanted. Comicarr left a new chapter on Skipped for good when it came out in another language first, or when the series was refreshed before the daily check for new chapters.
- bd6a13d: Story Arcs in the OPDS catalog now lists every story arc you have a file of. Before, the folder was empty in reading apps for most arcs, such as arcs you had just added and arcs that came from Mylar3. Issues you took out of an arc are no longer in its OPDS list.
- c97943a: A downloaded comic is now filed when the pull list names its series in another way than your library, such as "Wolverine" for "Wolverine: Deep Cut", or does not list a series that started this year. Comicarr said "no issue in the library matches the downloaded file" and left the comic under Needs you.
- 65fe045: "Search missing" now works for a series with more than about 1,000 missing issues or chapters, such as a long manga. Before, it ended with an error and searched for nothing.

## 0.69.1

### Patch Changes

- 5b5a240: Books and manga volumes named with dots, such as "Nightfall.v02.2013.Digital", are now found by the search and filed after the download. Comicarr read "02.2013" as the volume number, so the search refused the book, and a manga volume was downloaded and then not filed.
  The automatic search now takes names with a dash before the number, such as "Scarlet Witch - 008 (2025)". It refused many of them as "alternate name only".
- 5051599: Search on a single issue now starts at once while an automatic search runs. Before, it waited until the issue being searched was finished, which took up to six minutes after an indexer had reached its limit. The interrupted search is made again afterwards.
- 3bf6022: The import folder now reads comic names that are written in other common ways: "Batman.050.2018.Digital-Group", "Batman_050_(2018)" and "Batman 050 - The Wedding (2018)". Until now such files waited for a pick without a suggestion. A year with its month, such as "(Feb 1996)" or "(1996-02)", now counts as a year. Until now it was not seen, and issue 1 from 1940 could be imported as issue 1 of a run from 2016. Files already waiting under such names are imported at the next scan.
- f75f706: The import folder now also takes files from folders that are not one series, such as "DC Comics/Batman (2016)", a folder for a week, a pack called "Batman 041-052 (2018)", or one folder per file. Until now every file in such a folder waited for a pick. A file is imported when its name has the exact title of a series in your library, a number and a year, and only one series has that issue from that year. Files already waiting in such folders are imported at the next scan. Folders for annuals or books, for another run or another language, recycle bins, and folders you picked a series for work as before.
- b91a6b9: Saving an indexer in Settings no longer removes or puts back indexers that Prowlarr added or changed while the page was open, and the list shows them when you come back to the page.
- 5f65b2e: Refreshing a comic with more than 100 issues no longer drops its later issues when a server between you and ComicVine sends an error page instead of one page of the issue list. Comicarr took that page for the end of the list, and the next refresh listed the lost issues as Skipped.
  A series no longer stays on "Loading" when its refresh or its add stops with an error, for example because a cover arrived incomplete. The weekly release list leaves out a series on "Loading". Series that are on "Loading" now are refreshed by the next daily update.
  A refresh that failed is done again by the next daily updates, up to three times. Until now its new issues could stay unlisted until the series changed on ComicVine again. A series whose add failed can be added again.
- 648b585: On MySQL and MariaDB, Health no longer calls a running search worker stopped, the times of jobs are right to about a minute, and a download type with one indexer no longer stays paused for up to 83 minutes too long after that indexer failed.
- 04a333f: A weekly release list that Comicarr cannot read no longer ends the whole update. This happens when the site answers with a web page, or when one entry has no name or number. Comicarr now goes on with the saved weeks, or asks the backup sources for a week it has not saved. When only the saved list is left, **Background jobs** still shows the update as failed, with the reason.
- 8e7efad: Auto-Search no longer misses its daily run when another search is under way at that moment. Before, it queued nothing and tried again 24 hours later. "Run now" for Auto-Search in Activity → Health works during a search too. A long backlog is still searched to its end before it starts over; only issues that just came out are searched again meanwhile.
- 8800c77: Saving Settings changes only the fields that you edited. A page that was open for a while no longer puts back old values over changes made on another device.
- 836c11c: Searches, series adds, and the weekly release list no longer stop until a restart when an indexer, ComicVine, or the release list accepts a request and then never answers. Comicarr gives up after a while and goes on.
  A cover that arrives incomplete, or a web page that arrives in its place, is no longer saved as the cover of a series. The next refresh tries again.
- 69f7a83: An issue that you skip, ignore, pause or grab by hand while Comicarr is still searching for it is no longer downloaded by that search.
- dd2cb07: Setting a selection to Wanted no longer downloads the issues you already have a second time when it also holds missing ones. This applies to a series page and to Mark Wanted in Releases. On a series page, a bulk action also no longer changes ticked issues that the current filter hides.
- db58afc: Annuals that carry their year in the title, such as "Batman 2025 Annual" or "Ghostbusters Annual 2018", are now imported after the download. Before, Comicarr found and downloaded them, but left the file in the completed download folder and listed it under Needs attention.

## 0.69.0

### Minor Changes

- 4be7937: You can now save a Pixeldrain API key under Settings → Download clients → Direct download. If you have a paid Pixeldrain account, Comicarr then downloads from Pixeldrain with it, so large backlogs are not slowed down by the free daily limit. Without a key nothing changes. If Pixeldrain refuses the key, the log says so and the download goes on without it.

### Patch Changes

- ec6d81c: With annuals on, a new issue of a series no longer changes its annuals. When the pull list brought one, Comicarr set every annual of that series to Skipped, or to Wanted with "want all" on: also those you had downloaded, skipped or wanted, and those on their way. Some were then downloaded a second time. The pull list check also no longer undoes what you press on an issue, or a grab, while it refreshes the series.
- 8d98abb: Comicarr no longer sends "DDL Queue Stuck!" for a large direct download that is still running. The message now comes only when nothing arrived for 30 minutes.
- dcdabf2: Imports, tags, CBR conversion and moving a series now work on a library disk without hard links, such as exFAT, and on a share that belongs to another user and refuses file modes and times. Downloaded comics already arrived there, but the import folder left its files where they were, tagging failed, a series could not be moved to another folder, and manga downloads that Comicarr renames did not arrive. Moving a file that belongs to another user out of the import folder works too. An existing file is still never replaced. The library scan also recognizes a series whose folder name came from a Mac with its accents stored as separate characters.
- 20a66c2: The log no longer shows a warning each time the completed downloads folder is empty, or an error for each new torrent sent to qBittorrent. Both are normal, and they hid real problems under "Warnings and errors".
- b755389: Refreshing a manga no longer empties its chapters after MangaDex took them down, or when MangaDex does not answer for a moment. Such a refresh removed their names, dates and volumes. Chapters inside the volumes you own then counted as missing, and Wanted ones were not searched any more. Comicarr now keeps what MangaDex said before, and still takes over every correction. When part of the chapter list does not arrive, Activity says that the refresh failed, and you can press Refresh again at once. A MyAnimeList series also no longer loses its link to MangaDex, which the daily check for new chapters needs.
- b4a8133: The filters on Library and Releases and the command palette now find "Spider-Man" when you type "spiderman" or "spider man". Spaces, punctuation and accents no longer matter, so "pokemon" finds "Pokémon" and "batman and robin" finds "Batman & Robin".
- 63263dc: Next and Previous in the Library, Wanted and the download history now open the other page at its top. Back still returns to the place you left.
- cd837bf: Searching for a comic from before mid-2017 is quick again when Prowlarr added your Usenet indexers to Comicarr and you also use GetComics or torrents. One click could still take more than a minute.
- a9c8e7f: With RSS on and two or more Usenet indexers, an RSS run now downloads a comic once. Until now each indexer that wrote the title in its own way led to one more download of the same issue.
- da032c1: Skip and Want in Releases ("Only my library") and in Wanted (by issue) now grey out only the row you pressed, so you can press several in a row without waiting. Slow devices no longer stall after a press or once a minute with a long list, and times such as "12m ago" keep moving on their own. If one of them fails, the message names the issue.
- fad0ef0: Skipping many issues at once on the Releases page is now a single request. Skipping 70 issues over a slow connection takes a third of a second instead of eleven seconds.
- f4fc115: On a phone held sideways the lists of the Library, Wanted and Releases can be read again: the page scrolls down to them. The buttons of the "Library folder" window of a series can be reached there too.
- 806decb: Setting the status of many issues at once on a long series now answers right away. On a series of 900 issues, the page used to stand still for up to half a second on a computer and about two seconds on a slow device.
- 882d353: Comicarr no longer says that SABnzbd has lost a download while SABnzbd pauses it, checks it, holds it back or fetches repair files for it. Such a comic was put under Needs you and never imported. This concerns installs where Comicarr asks SABnzbd itself for finished downloads (`sab_client_post_processing` in config.ini, which an import from Mylar3 copies).
- f3bcca4: An issue you own is no longer downloaded again when ComicVine lists it a second time. When ComicVine removes an entry and lists the issue under a new id, the issue keeps its state: Archived, Skipped, Ignored or Wanted. This applies only when the number, the date and the title fit; two different comics that share a number are still both wanted. A refresh also no longer removes issues when ComicVine's count of a series is behind its list of issues.
- 7b53704: A refresh no longer empties a series when Comic Vine has moved its issues to another volume. The issues you have or want stay, new ones still arrive, and Activity says once what Comic Vine changed. If Comic Vine was right to remove them, set them to Skipped and refresh again. Issues that move into another series of your library keep their state there, so they are not downloaded again. A series whose name and year were corrected together is no longer paused. If that happened to one of yours, resume it once. An annual that Comic Vine deleted no longer stops the refresh of its series.
- ce3942a: Releases with "Only my library" no longer rebuilds its whole list once a minute, and Skip or Want on one row no longer rebuilds every row there and in Wanted. An open row menu stays open, a checkbox you are pressing still gets ticked, selected text stays selected, the keyboard keeps its place, and slow devices stall less.
- f03fbb6: Wanted, the whole week in Releases and Story arcs show the names of series again on a tablet held upright and in other narrow windows. The columns left them no room beside the menu.
- 7e2328c: Comicarr now tells you under Needs you when your torrents wait in Deluge or qBittorrent behind others that do not move. Deluge starts three downloads at a time and counts torrents that nobody shares, so three of those could hold up all later comics for good, and Comicarr said nothing. The entry names the client setting to change, goes away when the queue moves on, and sends one notification however many comics wait.
- e0cf6e2: On a touch tablet the Want and shelf buttons in the issue list of a series are visible now. They used to appear only under a mouse pointer.
- b139865: "Add" on the Releases page now adds the series of the row you pressed when the page was open while Comicarr refreshed the release list. Before, it could add another series or refuse. The list is also no longer briefly short during that refresh, or left short after a restart.

## 0.68.7

### Patch Changes

- fe045dd: On a phone or in a low window, the Activity timeline is no longer squeezed into a slit, or out of sight, while something needs you. The whole view scrolls now. The Change links on the Import page and all buttons for selected series in the Library are back on the screen of a phone. Text fields on touch screens use larger text, so that an iPhone does not zoom in when you tap one.
- ba1a53d: Downloads that are still running no longer land under Needs you as "never imported" when Comicarr starts before your download client, for example after a restart of the whole server. This affected grabs from Newznab and Torznab indexers and Prowlarr. Comicarr now asks SABnzbd, NZBGet or your torrent client again within 10 minutes. Entries you already have disappear once the comic is in the library; for the others, use Search again.
- fd88ada: The Library filter "Ended" now finds the series that have ended, and their pages say "Ended" instead of "Continuing". Until now the filter was always empty. A comic counts as ended when its last known issue is more than a year old, and a manga when MangaDex or MyAnimeList says so. Only the word changes: Comicarr still searches for missing issues of these series, refreshes them as before, and shows them as running again once a new issue is known. The filter "Active" no longer lists them. For scripts: `GET /api/series` and `GET /api/series/{id}` now give the status `Ended` for them.
- c302cac: When GetComics refuses a search, answers with a bot check or does not answer, you can see it. Activity says "no search provider answered" instead of "provider returned no match", Interactive search marks GetComics as failed, and the direct download route in Settings → Acquisition health shows the reason until GetComics answers again. Searches are made as often as before.
- ed268d9: "Rename files on import" no longer turns a manga volume into a chapter. "Example v01" was renamed to "Example 1" and counted as chapter 1, or as nothing. Manga files now keep their names on import. A renamed annual has the word once: "Batman Annual 1 (2016)" instead of "Batman Annual Annual 1 (2016)". Annuals that you already have keep their names and are still found.
- 7d7314c: If you moved from Mylar3 with Comicarr 0.41.2 to 0.53, searches are no longer an hour apart. That move turned a search delay of 1 minute into 1 hour, so Comicarr asked each indexer about one issue an hour. The update puts the old delay back when the copy of your settings from that time proves the mistake, and changes nothing else. If you moved with 0.39.0 to 0.41.1, or that copy is gone, check the search delay under Settings → Indexers and search: 60 seconds is the default.
- 68a870a: The import folder now files a comic whose name carries the year of the issue. "Batman 050 (2018)" goes into the series Batman (2016), if that is the only Batman in your library with an issue 50 from 2018. Until now such a file waited for a pick by hand, also when Comicarr itself had named it. When two runs could be meant, when the issue has no date, or when the name says that it is a book, the file still waits. Manga is not affected.
- 8f4d38c: The "Comicarr needs you" notification says "1 of 3 indexers" when only some of your indexers do not answer. Before, it read as if all of them had failed, and no message came when the others failed too. An indexer that you saved with `http://` and that sends requests on to `https://` no longer counts as down in Activity > Health and in notifications, because searches work with it.
- 0b93019: When you use NZBHydra2 with its redirect mode, one indexer that has reached its download limit no longer stops the downloads from all the others. Comicarr now pauses only the indexer that refused, and takes the next release from another one. Before, every indexer behind NZBHydra2 was skipped for 15 minutes, or for as long as the one indexer asked, up to a day.
- 8f192f4: New manga from MangaDex and MyAnimeList now follow the whole Folder Format in Settings. With "$Publisher/$Series ($Year)" the folder used to be called "$Publisher-Example (2018)"; now it is "Example Author/Example (2018)", with the author as the publisher. A manga without a known year no longer gets "(0000)" in its folder name. "Replace spaces with underscores" works for manga folders too. Existing manga stay where they are, a folder that is already there is used again, and two manga of the same name no longer share a folder. A comic publisher whose name has no Latin letters keeps its own folder instead of putting the series outside the library.
- e44fd87: Manga is now found on Nyaa when your indexers come from Prowlarr and the categories are still the default 7030. Prowlarr lists everything from Nyaa under Books (7000), so nothing from there ever came back. For a manga volume or chapter Comicarr now asks its torrent indexers for Books too, and refuses light novels of the same name. From Books it takes only what says "Digital", "Scan", "CBZ" or a chapter number, and no volume below 30 MB. Categories you changed yourself stay as they are; add 7000 there if you want this too.
- 560b374: With "es" or "pt" as MangaDex language, chapters that MangaDex lists only for Latin America (es-la) or Brazil (pt-br) now get their name and date, and so are searched when you want them. Before, such chapters stayed "Chapter 12" without a date. A chapter in a language you entered always goes first. Series names and folders do not change.
- d6793e3: NZBGet: a finished download is taken when NZBGet says it is good, also when its repair files were not fetched. Before, a comic whose file name can't be read ended under Needs you as "download finished but was never imported into the library". Downloads that NZBGet reports as damaged or failed are handled as before.
- 60ff710: Searching for a comic from before mid-2017 is quick again when you use Usenet together with GetComics or torrents. Such a search asked every other source before it took a Usenet release, because the release might be too old for your Usenet server, so one click could take more than a minute. Comicarr now asks your indexers on which day a release was posted, and takes one posted in the last nine years at once. If an indexer does not give that day, nothing changes.
- 836b7c8: "Recent Additions" in the OPDS catalog now also lists comics that Comicarr did not download itself, such as an imported library, and downloaded manga volumes. Before, it stayed empty after an import. It still holds up to 120 entries, and none of your downloads leave it to make room. Imported files are sorted by the day their issue or series was added to Comicarr. Reading apps also get a cover for each series, and the cover of the series for manga volumes, chapters and annuals.
- 3845ba0: Reading apps connected over OPDS can now open manga volumes page by page, as they already do with chapters and comics. Before, a volume had only a download link, so the app had to fetch the whole file before you saw the first page. This works for CBZ volumes. CBR, CB7 and PDF volumes are still downloaded whole.
- 007b336: Releases now shows how far a running download is, and the percentage moves while the page is open. Until now it never showed one, whichever download client you use. This works with SABnzbd, NZBGet, qBittorrent, Transmission and Deluge. The page does not wait for the client: the number appears about two seconds after the page. Direct downloads, watch folders, uTorrent and rTorrent still show "Downloading" without a number.
- 00d23da: The library scan now finds series in folders like "DC Comics/Batman", without a year in the name. Until now such a library became one entry per publisher, and none of its series was found. This needs a well-known publisher as the upper folder and files that carry the name of the series, such as "Batman 001". Without a year the scan can take the wrong run of a title, so check the ones it marks "Not certain" before you import.
- 4d210d4: Releases and "This week" on Home now open on the week of your own calendar when your browser is in another time zone than the server. With a server in UTC, Releases showed next week from Saturday evening in New York, and last week for the first nine hours of Sunday in Tokyo. Links to a certain week still open that week.
- db901cb: You can now select issues on a series page on a phone. Press Select beside the filters to show the tick boxes, then set the status of all of them at once. To want every old issue of a new series you no longer tap Want once per issue. Wider screens show the tick boxes as before.
- d924502: Older Wanted issues are no longer passed over for months because your indexers are at their request limit. When it is the turn of such an issue and no indexer can be asked, it comes up again within the next days instead of waiting for its next turn, which often fell on the same busy day of the week. The most searches for older issues in a day (100) and the request limits stay as they are.
- 5c7b048: Settings → Download Clients → Torrents: "Watch folder" now works with just the folder. Before, every torrent was refused with "the downloader rejected the submission", because a second switch existed only in config.ini. The file also always ends in `.torrent` and appears in the folder once it is complete, so the torrent client picks it up. A seedbox set up in config.ini is still used.
- fe40043: Transmission on another machine or in another container: with the directory left empty in Settings → Download Clients, Comicarr no longer asks Transmission for a folder it does not have. The torrent goes to Transmission's own download folder instead of stopping with an error.
- 0c830a9: The connection test for uTorrent asks the same address as a grab. Before, it failed with "400 Client Error" for `http://host:port` although downloads were sent fine.
- 8f4d38c: A download that was sent to a watch folder leaves Needs you once its comic is in your library, also when you have no completed downloads folder set. You are no longer notified a day later about comics that did arrive. The same now works for annuals.

## 0.68.6

### Patch Changes

- 3fbfea6: Searching for a comic from before mid-2017 is quick again when you use Usenet indexers. Since 0.68.4, such a search asked every indexer with every way to write the issue number before it took the first good release, so one click could take half a minute and use up to nine requests. Now it takes the first good release as soon as no other kind of source is left to ask, like a search for a newer comic. The release that is taken is the same.
- 4825149: Adding several series from the search page is no longer interrupted. If you go on after clicking "Add", no series page opens; "Adding…" becomes "In library" with an "Open" link, in the list and on the covers. If you wait, the series still opens by itself. An add keeps its state when the list is sorted again or you leave the page and come back. When an add fails, a message says so and "Add" comes back, also for adds that stopped early on the server and until now were only mentioned in the log.

## 0.68.5

### Patch Changes

- 6dd91a6: A damaged manga CBR is no longer imported and marked Downloaded. Like a damaged CBZ, it stays in the download folder, and the volume or chapter is not counted as yours. Good files in the same download are still imported. When Comicarr has no working tool to read RAR files, CBR files are imported as before.
- 02ce5ec: An import no longer costs you a comic you already have. A download replaces only the file that Comicarr has on record for that issue. A file you copied into the series folder yourself is kept, and the download is saved beside it with "(another file)" in its name. The same goes for manga when "Rename downloaded files" is off. A bigger file replaces a comic only when it is the same edition: a name that says another language, "Covers Only", "Facsimile" or a year from before the series no longer does. The duplicate folder keeps every file it gets. When the library file of an issue is gone, a new copy is imported instead of refused as a duplicate. Series with the same name and year always get a folder of their own.
- 82e8ac5: When SABnzbd or NZBGet gives up on a pack, all its issues are searched for again. Before, only the issue you searched for was handled, and the others stayed Snatched for good. The failed pack is not taken for them again. A search no longer takes a later book of an older series with the same name, such as "Vol. 2 (2009)" for a series from 2015, or an issue whose name says that its series ended before yours began, such as "(1998-2001)". More healthy CBR files pass the check after a download: when the first tool cannot read one, `unar` is tried for every kind of RAR file, not only for solid ones.

## 0.68.4

### Patch Changes

- 278854c: With "Include annuals" off, a rescan no longer counts the file of an annual as the issue of the same number. Before, "Green Lantern Annual 002.cbz" in the series folder made issue 2 show as downloaded when you did not have it, and with both files there the row of issue 2 could point to the annual. An issue that was counted this way goes back to Skipped at the next rescan of its series, so set it to Wanted if you want it. An issue whose file was downloaded for it is left alone. No file is moved or deleted.
- 6f8a679: The buttons of a story arc now work right after you add it. **Want all** said "0 issues marked as Wanted" and searched for nothing. Now it searches for every issue you do not have. **Mark as Wanted** on one issue starts its search too, **Add what's missing** appears, and the arc counts the issues that are already in your library. An issue you own is not downloaded again.
  
  - Deleting several series says how many were deleted. A series that is still being added stays, and the message no longer counts it.
  - **Search** on an issue of a paused series says that the series is paused. Before, it said "Queued" and nothing happened.
- c999cdd: Files named only by their issue number, such as "001.cbz", "Issue 001.cbz" or "001 - Title.cbz", now count as downloaded when they are in their series' own folder. So do files with Kapowarr's default names. Before, Comicarr did not see them, and with "want all issues" on it downloaded those issues again. They are found the next time the series is refreshed or rescanned. The folder or the file has to name the year of the series. When a folder may hold more than one series or run, these files are left alone and the log says why. A file named by a year alone, such as "2000.cbz", no longer stops the rescan of its folder.
- 8c88faa: A file named only by a number, such as "01.cbz", is no longer counted as an issue when it is a collected book, or when its tags name another series, issue or year. Comicarr looks inside each such file once before it counts it. Files it leaves alone are named in the log with the reason. A few number-only files as long as a book, or in PDF format, are also left alone until the folder holds more of the series.
- 2e62c3d: Books that ComicVine lists under their own name, such as "Green Lantern Corps: Fearsome", are now found when the release puts the volume number in the middle: "Green Lantern Corps v01 - Fearsome (2012)". Before, search refused these releases and a rescan did not link such files. This applies to trade paperbacks, hardcovers and graphic novels with one issue. The full name and the year still have to fit. A release that says TPB is still refused for a series that is a hardcover, and the other way around.
- e574b23: Changing `PUID` or `PGID` no longer stops the Docker container. Until now it failed with "Permission denied: config.ini" and restarted for ever. Comicarr now takes over its own files under `/config` once; your library and other folders keep their owner. The container also starts with an id the image already uses, such as 0 or 33, and on a network share that does not allow changing owners. If Comicarr cannot write to `/config`, the log says what to run on the host.
- f1b6c6a: Comicarr now imports finished downloads as soon as you set the Completed downloads folder in Settings. Until now nothing was imported before the first restart, and Health showed no problem. A changed folder is checked right away, and an empty one stops the Folder Monitor at once. A folder that came with an import from Mylar3 works once you resume automatic work. "Check for updates" in Settings → About also starts and stops without a restart.
- 70f279d: The setup list on the dashboard has a fifth step: the Completed downloads folder. Without it, comics from Usenet and torrents were downloaded but never reached your library, and the dashboard said "Nothing needs you". If a download already waits for that folder, "Needs you" now says so. The step is marked as done if you only use direct downloads.
- 4d5eb20: Covers appear sooner the first time you see them. This helps most for manga under Releases, for MyAnimeList search results, and for library covers that Comicarr has not saved yet. How much depends on the distance to the image host.
- 234f4ed: A GetComics post whose files are gone is no longer downloaded again at every search. After a second failure Comicarr leaves it alone for a while, at most a week at a time, and the search goes on to your next provider. Before, that provider was never asked. You can still pick the post yourself in Interactive Search.
- 0101a9e: When a Usenet download fails and no other release turns up within a day, the issue now shows under "Needs you". Comicarr keeps searching, and the entry goes away by itself when it finds a release. After three days it searches for such an issue less often, together with your older Wanted issues. Releases that failed while your Usenet provider was down get one more chance once downloads work again. The issue page now names the release that failed.
- 2c13d47: Direct downloads now go on after Comicarr restarts. Before, a stop or an update during direct downloads sent the one that was running to **Needs you**, and often the next one too. Now Comicarr starts that file again and works through the rest. If Comicarr stops four times during the same download, it leaves that one alone and asks you under **Needs you**. A download that you stop yourself stays stopped.
- fb74512: Turning off Direct downloads in Settings now stops them after the file that is coming in. The issues that were still waiting are Wanted again, so that your other sources can be searched for them. Before, everything in the queue was still downloaded, and turning the switch off and on again stopped direct downloads until a restart. GetComics is now searched after your indexers when no search order was ever saved. Requeue on a failed direct download now says that they are off and leaves it in the list.
- 9dcc78b: - A file whose name starts with "Director's", such as "Director's Notes 001.cbz", no longer stops Comicarr from reading its folder.
  - Processing one issue through the API (`POST /api/downloads/process/issue`) now also works for an issue that Comicarr did not download itself. When no file in the folder matches the issue, the answer says so. Both ended in a server error. A downloaded issue also got that error, after its file was already in place.
- 0487724: An indexer that refuses an NZB because its download limit is reached no longer stops all searching. Comicarr waited as long as the indexer asked, up to a day with a grab limit in Prowlarr, and no other issue was searched in that time. It now waits a few seconds at most. For longer, that indexer gets no download until the time is over, and the search goes on with other releases and other issues. The refused issue stays Wanted, shows "found · download limit reached" under Wanted, and is tried again by a later search. Activity mentions the limit once a day. If you grab a release yourself in the meantime, Comicarr asks the indexer again and tells you at once when it still refuses.
- 8b9c060: A finished download that Comicarr may read but not delete is now imported the first time. Before, Comicarr copied the comic into the library, failed to delete the download, called the import failed and copied it again, in some setups every five minutes for hours. This happened when the downloader runs as another user or its folder is mounted read-only. A library share that refuses to change file permissions caused the same. The download now stays where it is, and Activity says so.
- 255c160: Comicarr now notices within about a minute when SABnzbd or NZBGet gives up on a download. With the settings as shipped the issue stayed Snatched and nothing told you until the next restart. A failed download that needs you shows under "Needs you" with Retry and Stop wanting. If you retry it in the download client and the comic arrives, it leaves "Needs you" by itself.
- 87dc205: The quick start of the Wanted search loses fewer releases when an indexer blocks Comicarr for an hour without saying so. Such an indexer answers every search with an empty list, so Comicarr took the issues for not available until the next daily search. When it now gets unusually many empty answers in a row, it repeats a search that had releases before. If that one is empty too, it waits for an hour and then goes on at the slower pace. A block that lasts for a day can still hide releases until the next daily search.
- c696d6b: The Library, the Dashboard and Releases open faster on their first visit after the server restarts, when the database still has to come from the disk. With 150,000 issues on a slow disk the Library waited 1.7 seconds and now waits less than 0.1. The first start of this version adds two small indexes to a SQLite database, after the usual backup. PostgreSQL and MySQL stay as they are.
- 7256b65: Tell when series still use the folders from before the library moved, and change them with one click. After a move to another machine or path, or an import with other paths, set the library folders in Settings. Comicarr then shows how many series it found there. No file is moved, and nothing changes until you click. The notice is in Settings > Folders and naming, and on the dashboard when files are out of reach.
- 8abd13a: The **Direct downloads** switch under Settings → Download clients now turns on GetComics. Until now it did nothing on a new install, because GetComics needed a second setting that only `config.ini` had. **If the switch is already on, Comicarr starts to search GetComics and download from it after this update**, after your other providers. Turn the switch off if you don't want that. If you use an external server for direct downloads, nothing changes. A GetComics post with an unusual download button or a size such as "40-60 MB" no longer ends the search or the download.
- 355d2eb: Loose files in the import folder are now all imported when matched files stay in that folder. Before, one file blocked the next, and the rest waited under Confident on the Import page although nothing was a duplicate. Files that waited for this reason are imported at the next scan, and files you ignored stay ignored.
  
  When you set an import folder for the first time, Settings now asks what happens to files that match a series: file them into the library, or leave them in the import folder. This replaces the "Place imported files in the library" checkbox. If you already have an import folder, your choice stays as it is. When you choose later to file them, files that stayed in the import folder are filed at the next scan too. The Import page now says where matched files end up, and says so when a file waits because its issue already has another file.
  
  Manga chapters imported in place no longer mark chapters of the same number in another series as downloaded.
- e6d4da8: A comic that is still being copied to the import inbox is no longer imported half-finished when the clock of that share is more than half an hour behind.
- 4fb48eb: The import inbox no longer takes a comic that is still being copied. Before, a scan at that moment could file a comic that was cut short, delete the original and mark the issue as Downloaded. "Scan now" tells you how many files are still being copied. New files are also picked up about half a minute after they land, not at the next 30-minute scan. An import folder that you set while Comicarr runs now works without a restart.
- 60e83a9: The log lines on the page of issue #1 no longer include lines about issues #10, #100 or #1.5 of the same series.
- 60e83a9: An issue page now shows its attempts, last search and log lines much sooner on a server whose log file has grown large. Settings → Logs also opens and searches faster.
- c3c6c8b: Going back in the browser returns you to where you were. In the Library, on a series page, on Wanted and in the Activity history, the list is at the same place again, with the same page and the same filters. Before, the list started at the top, a series showed all issues again, and page 4 of the history became page 1. A page that you open anew still starts at the top.
- c45529e: Pausing or resuming a series while it is being refreshed now holds. A folder or a kind that you choose for the series during that time is kept too.
- 196580e: Comicarr no longer writes beside your library when its disk or share is not connected. An unmounted share leaves an empty folder, and Comicarr made the series folders again in it and moved finished downloads there, where they were hidden once the share was back. A refresh of a series also marked its comics as Archived. Now downloads wait, the dashboard asks if the disk is connected, and everything is imported by itself when it is back. If you emptied the library folder on purpose, put any file or folder in it and Comicarr goes on.
- 95695c9: The scan of an existing comic library now also finds series in folders such as "Batman (2011-2016)", "Batman [2011]", "Batman (2011) (Digital)", "Batman V2011", "Batman Vol. 2 (2011)" and "2011 - Batman", and in dated folders below a publisher or a letter, such as "DC Comics/Batman (2011)". It offers a series for such a folder only when the title and the year agree.
- a9e0d02: When a library scan is not certain which series a folder holds, you can now choose it from a list of the series with that name, with year, publisher and number of issues.
- f9eeb06: A library scan finds the right series among those of the same name. It reads up to 100 search results for each folder instead of 5, and looks further for well-known titles. The year of the folder or of the first issue, and the issue numbers on disk, decide between them. Matches that these do not settle, such as "Batman" without a year, are listed first and are not selected: select them if they are right. A large library still needs several scans, one an hour, and each scan now goes on with the folders that were not searched for yet.
- 63c70d0: Wanted no longer says that nothing is wanted when the last page became empty, for example after you skipped or found everything on it. It shows the page before instead. A series you delete, pause or resume is also right on Wanted, My releases and Home at once, not minutes later. If the connection drops while you change a status, Comicarr looks up whether the change arrived, so the page does not keep the old status.
- 7982ce4: Automatic search now finds manga chapters whose release is named like "Series c023", "Series Ch. 23", "Series - Chapter 023" or "[Group] Series - c023v2". It used to refuse them as another series, so they stayed Wanted. Interactive search and RSS accept the same names. A release that states a volume, such as "Series v03 c023", is accepted when the chapter belongs to that volume. A release of a sequel, such as "Series 2 c023", is no longer taken for "Series".
- 85206ab: A new series whose title has no Latin letters, such as "鬼滅の刃", now gets a folder with its title. Before, the folder was named only by the year, such as "(2016)", so several of these series shared one folder and Comicarr marked their chapters as downloaded for each other. Series you already have keep their folder. Where two manga already share such a folder, a rescan no longer counts a file that belongs to the other one, but it does not undo what is already marked wrong. New folders also no longer contain "|", "<" or ">", which Windows refuses.
- 8d82413: An imported manga now sends a message through your notifiers, as an imported comic does. Before, you were told that a chapter or volume was grabbed, but never that it arrived. A download with many chapters or volumes sends one message for all of them, such as "Sakamoto Days (2020) #21-80". In Gotify, clicking a message about manga no longer opens a wrong page at ComicVine.
- 356fc6c: Manga searches find more of what is there. A release may now write the title without its accents or signs, such as "Spy x Family", "Pokemon" or "Cant" for "Can't". A volume is recognized when the series has a number in its name ("Kaiju No. 8 v01") and when the release says " - Volume 01". Of the other titles MangaDex lists, Comicarr now searches the English and romaji ones first, and leaves out those in languages you do not read. This applies to a series you already have after its next refresh. A volume that arrives as "Title Vol. 2" no longer marks chapter 2 as downloaded at the next rescan.
- eb7920a: With metadata tagging on, manga chapters from MangaDex and MyAnimeList now get their chapter number and title in ComicInfo.xml. Before, that file held only the page list, so Komga numbered the chapters by their position in the folder: chapter 1100 became number 2 when only two chapters were there. Files that already have a ComicInfo.xml keep it, so chapters that Comicarr tagged earlier change only when you tag them again with overwriting on.
- 4016ac4: Assistants that read only the text part of a tool answer now get the data when they use Comicarr over MCP. Before, they saw a single line such as "25 of 400 series; next page at offset 25", without names or ids, and could answer very little. Gemini CLI is one of them. Claude Code works as before.
- 7e42ac9: Assistants that use Comicarr over MCP get right answers to more questions, in fewer steps.
  
  - A series says how many of its issues are Wanted, also when Comicarr marked them itself. Before, it could say 0 while the Wanted list had 45.
  - A series is found by "Saga (2012)", "The Saga" or "Iron-Kingdom".
  - Looking up a new series without a Comic Vine key now says that the key is missing, not that nothing matched.
  - An assistant can find issues by number, list the series of one publisher, and count the library by publisher, kind or status in one step.
  - With write tools on, the new `set_issues_status` marks a range of issues or a whole series Wanted or Skipped in one step. It says how many it changed, leaves downloaded and running issues alone, and refuses more than 100 changes unless told to go on.
- 94216e3: With Metron search on, adding a series right after a search works again. Metron takes 20 requests a minute, and one search used them all on covers, so the Add was refused with "has no ComicVine mapping". Comicarr now keeps some requests back for what you do next. A search shows up to 14 new covers instead of 20, and the missing ones come with a later search. When Metron does refuse, the page says so and when to try again, instead of showing no results. A library scan waits for Metron's limit instead of reporting folders as "No match", so a scan of many new folders takes longer: about 15 folders a minute.
- fabe6df: An import from Mylar3 no longer changes how you reach and sign in to Comicarr. The login that you just made keeps working, and the port, address, URL root and HTTPS certificate stay as they are here. Before, the Mylar3 login replaced yours, the port moved at the next restart, and a certificate or address that does not exist here stopped Comicarr from starting. If you want the port or certificate of Mylar3, set it in `config.ini`. An API key that worked in Mylar3 still comes along, so apps that use it keep their key.
  
  Imported passwords work right away. The wizard now says when `mylar.db` is damaged, empty or in use, instead of showing 0 series. It finds the database one folder down, as in the linuxserver.io image, and it offers the import again after a stop in the middle.
- a7d01c6: Needs you now gives the reason for each problem in the language you use, on its own page and on the cards above the Activity timeline. It was in English in every language. The filter there now looks for the words you see.
- 5b89db0: Your notifiers now tell you when something needs you: a download under "Needs you", or an indexer, a download client or a library folder that has been away for an hour. You get one message for all of it, once an hour at most, and nothing about a problem that is over within the hour. Each problem is told once. **This is on for everyone who uses a notifier.** The switch is "Tell me when something needs me" in Settings, Notifications. Messages about a new Comicarr version now begin with "Update available" on Slack, Mattermost, Discord and Matrix too.
- 3c871c8: New issues of the series you follow are no longer set to Skipped behind your back. The weekly pull list did that to a Wanted issue whenever ComicVine had no store date for it yet, even right after you pressed Want. Such an issue is now searched for from the day on the pull list. An issue that ComicVine lists up to 60 days after it came out is Wanted too, if it came out after you added the series. An issue of this or last week that you skip or ignore now stays that way. A refresh no longer changes the day a series was added, so "recently added" shows the series you added.
- 42ec3bd: Comicarr now finds issue 1 of a new run. When ComicVine listed only the first issue and described the series as, for example, "Volume 8", Comicarr took it for a book, refused every release of the issue and could download a collected edition instead. Series that are already stored that way are corrected at their next refresh. An older annual or one-shot with the same name is no longer accepted for a new one. A name like "Blade Runner 2029 (2020) 006 (2021)" no longer stops a search or a folder scan, and a GetComics title like "#-1" no longer stops a GetComics search.
- 4c370d5: Comicarr now tells you when a comic you follow starts again with a new #1. Comic Vine lists a restart as another series, so the one in your library got no more issues and nothing said why. Releases and the page of the old series now show "Avengers (2026) is a new run of a series you follow", with Add and Hide. Add puts it in the same library root as the old run and marks its issues Wanted, if new issues are marked Wanted by themselves in your settings. Hide is remembered on the server. A run that comes back under another title is not found.
- 82d7c6c: The Releases page keeps this week's comics on the first days of January. Before, the update counted January 1 and 2 as a new week, and most comics of the last week of December left the page. After January 3 the update now also reads that last week once more, so late changes to it show up.
- 22505e7: **Import** and **Search again** now solve a download under **Needs you** that matched no issue. When the download holds one comic, Import shows the file and the issue, and files it as that issue whatever its name says. The file then gets the issue's own name, so that a later scan does not take it for another one. With several comics you say which file it is. Importing many entries at once still goes by the file names. Search again passes over the release that did not fit and takes another one, and you can still pick the old one in Interactive Search. A damaged download now says that it is damaged. After a full disk, entries go away by themselves once the comics are in the library.
- 6f9fe1e: When many comics are imported at once, all of their messages now arrive. Telegram, Discord, Slack, Matrix and others refuse messages that come too fast and say how long to wait. Comicarr threw those messages away, so of 60 at once only 14 to 30 arrived. It now waits as long as the service asks, up to two minutes for a message, and sends again in the same order. Imports do not wait for this. A message to a service that is down for a moment is also sent again. If Comicarr stops meanwhile, the waiting messages go out after the next start. Slack, Mattermost and Gotify no longer log "notifications sent" after a failure.
- 1f38cc7: One issue with a number Comicarr cannot read, such as "FCBD" or "One-Shot", no longer stops its whole series. Such a series could not be added, and every refresh of it failed, so its later issues never arrived. The odd issue is now listed under its own words, after the numbered issues. It is Wanted like any other, takes only a release that says the same words, and its file is named after them.
  
  Downloads of issues named by a word or a single letter, such as "Alpha" or "A", are now put in the library. Before, they were left in the download folder.
- 7d3c011: If Comicarr runs on PostgreSQL, MySQL or MariaDB, one odd entry no longer stops a whole job. Before, a single series without a latest issue left all new issues of the week off your Wanted list, and a single issue with incomplete details stopped Auto-Search for all the others. A series that ComicVine lists without issues now finishes loading. On MySQL and MariaDB, story arcs show how much of them you own instead of 0%, and "Search missing" works for a series with more than about 280 missing issues. Nothing changes on SQLite, which Comicarr uses unless you set up another database.
- 271e5d0: Older comics on Usenet are found now. Comicarr skipped every post older than about nine and a half years, also in Interactive Search, and did not say so. Settings → Indexers and search → Usenet retention is now 0, no limit, and an update changes the old defaults of 3500 and 1500 days to 0. Any other number stays. Older issues that are Wanted may start to download after the update. An automatic search takes a Usenet post of an issue from before that time only when no other source has one, and waits up to a day while the last five Usenet downloads failed. If your Usenet server keeps posts for fewer days and older comics keep failing, enter that number there. Usenet then keeps its place in your search order.
- 44655c5: New issues no longer lose their searches to older ones when an indexer allows only a few requests a day. Searches for older Wanted issues now run only when no other search waits. After an indexer reached its limit, they skip that indexer for a day, or less when it says it answers again within the hour, and go on at your others. Issues that just came out are also searched for before a large backlog that is still waiting. A series refresh no longer makes old Wanted issues count as new, and an issue that was added long before its release now counts as new when it comes out.
- fea7631: Auto-Search now finds releases that are posted late, also with RSS off. Wanted issues added more than 14 days ago take turns for a search, each about once a week, up to 100 a day. Before, they were only searched for as long as Comicarr was not restarted, and the daily search grew the longer it ran. Issues added in the last 14 days are still searched on every run. The Wanted page says how often older issues come up.
- 7d9a79e: Settings → General now has a switch for the OPDS catalog, so you can read your library in an app such as Panels, Chunky or KOReader without editing `config.ini`. It stays off until you turn it on. The page shows the address to enter in the app, and you sign in with your Comicarr username and password. Reading apps can now search the catalog by series name, and an issue without a title no longer ends in "- None".
- 66eabfe: Automatic search now prefers a release in your language. A result that says it is in another language, such as "(French)", "[ES]" or "(Spanish)", is tried last, after every other result and every other indexer. Before, it was taken like an English one when it was listed first. It is never refused, so an issue that only exists in another language still arrives. The languages under Settings → MangaDex count as yours, for comics too, and a series with a French, German, Italian, Portuguese or Spanish title keeps its releases in that language. With RSS turned on, new results from the feeds are still taken as they come.
- 1b2c2bd: When a download brings a sample or a file with only the covers next to the comic, Comicarr imports the comic. Before, the small file could take its place in the library. A comic that NZBGet leaves in a folder inside the download is imported too. Before, Comicarr called such a download failed.
- 01385df: A comic that arrived under a name that does not say which issue it is stays Downloaded when its series is scanned or refreshed again. A restart right after a comic was moved into the library no longer leaves its issue at Snatched.
- 099711b: A download that Comicarr asked for no longer stays in the monitored folder without a word. When the file has a random name, only a number or only the title, Comicarr goes by the release it grabbed and imports the file as the issue it was grabbed for. It does this only when the download holds one comic and nothing in the file name or in its ComicInfo.xml speaks for another issue. Every other finished download that cannot be imported shows up under Needs you within a few hours. Before, that took a restart. Completed download handling reads such names the same way. A manga file called "Vol. 14" that was grabbed as volume 14 is no longer filed as chapter 14.
- 71a1acb: When a pack from GetComics fails, is stopped, or does not hold every issue its name promises, the issues that did not arrive are Wanted again and Comicarr looks for them one by one. Before, they stayed "Skipped" or "Snatched" for good. Issues that you had skipped, ignored or archived now keep that status when a pack names them.
- 23d525d: A page shows changes that it used to miss. When something was grabbed or imported while a page was still loading, the page kept the old status until you reloaded it. When you come back to a tab, it now also shows what you changed on another device or in another tab in the meantime. And when your session has ended, a tab you come back to opens the sign-in page instead of showing old data, unless you have typed something on that page.
- c0c7a92: A paused series stays paused when Comicarr stops or crashes while the series is being refreshed. Before, the next refresh made it active again and its missing issues were searched for.
- fd720cf: Searches now find releases that leave out the apostrophe of a title. For "World's Finest" Comicarr also asks each indexer for "Worlds Finest", once, and only while it has found nothing yet. Interactive search shows the releases of both spellings. Before, such a release was accepted when Comicarr saw it, but no indexer was ever asked for it. Titles with "&" or ":" inside a word, such as "MI:13", and titles with "!" are asked for in a way that finds more releases too. An alternate name with "!!" in front that only leaves out the punctuation of the title no longer turns the search for that series off.
- 6779088: "Search with Prowlarr" works again when it searches both torrents and Usenet. With both switched on in Settings, only the first search worked. Every later one stopped with an error until Comicarr was restarted, and the issues stayed Wanted. Nothing has to be done after the update. Comicarr now also asks Prowlarr for torrents and Usenet separately, so an indexer no longer gets searches whose results were thrown away.
- 1ab5978: A series you refresh yourself no longer waits behind the daily update. While that update was refreshing 30 series, the refresh of one series could take four minutes to begin. It now goes next, after the series being refreshed at that moment. A Comic Vine search or a single add also waits less while the daily update or a library import is running. If you ask for more than ten refreshes at once, the rest are done in their usual order.
- 7a606e0: What you do to an issue while its series is being refreshed now stays. Before, an issue that you marked Wanted or Skipped, or that Comicarr grabbed or imported during the refresh, went back to its old status when the refresh ended. A refresh that fails half way no longer sets known annuals to Skipped. A comic that arrives while its series folder is being scanned is no longer marked Archived.
- ed3ee30: On Releases, a new series that the pull list has no ComicVine ID for now has an Add button too. It opens the search with the title filled in. A coming week that you have opened before now fills in as publishers announce more comics; until now it kept the list from your first look.
- ff15123: After an import from Mylar3, searching, downloading, importing and refreshing stay paused, and until now nothing in the interface could end that pause. The last page of the import now shows how many Wanted issues Comicarr will search for, how often, and whether your series folders are where it expects them, and has a button to resume. If you skip it, or imported with an earlier version, Needs you on the dashboard leads to the same button in Settings. The import is also offered right after your first sign in, not only after you reload the page. An empty or misspelled number in Mylar3's config.ini no longer stops the import of the settings after it.
- 546431c: When a Usenet download fails in SABnzbd or NZBGet, Comicarr now searches for another release by itself. It skips the failed release at every indexer, and after three failed releases of one issue it asks you under "Needs you". It does not do this for a release you picked yourself, a pack or a paused series, and it stops when five downloads in a row fail, which points at your Usenet provider and not at the releases. You can switch it off under Settings, Download clients. If you use failed-download handling from the config file, that works as before.
- 62df8ae: With only one Usenet indexer, Review releases and Search all Wanted work again within about two minutes after the indexer is back from an outage. Before, one failed search could stop them for an hour. The hour still applies when an indexer says that its daily limit is reached. A search that no indexer answered now says so, where it said that nothing matched.
- e19c6cd: Review releases for one issue finishes sooner when several of your indexers come from the same Prowlarr or Jackett. Comicarr now asks up to four of them at the same time. Before, it asked them one after another.
- febc912: A release that you grab from "Review missing" is now always filed under the issue that you saw next to it. While the search was still running, a release could move from one issue to another between your click on Grab and the confirmation, and Comicarr then used the new issue without saying so. Now it asks you to choose the release again.
- 0e98a61: Times under Needs you, In flight, Direct downloads and History are now right when your browser is in another time zone than the server. In a container that runs in UTC, a download that had just failed read "in 8 hours" in Los Angeles and "13 hours ago" in Auckland. For scripts that read these times from Comicarr, and for MCP clients: they now end with the UTC offset, such as "2026-07-10 12:00:00+00:00". The date and time before it are the same as before.
- 7f95362: With RSS on, the feed scan now finds releases whose names have dots or underscores instead of spaces, such as "Saga.066.2023.digital.cbz". It also finds series with a full stop, comma, slash, question mark or apostrophe in their name when the release writes it differently. Before, the scan passed these by without a word and they waited for the daily search. The first scans after the update may start more downloads than usual, because releases already stored from the feeds now match too. When the indexer says that a stored release is gone, the scan leaves it alone for an hour, then for longer each time, up to a day. With PostgreSQL the RSS scan of Wanted issues ended in an error every time; it works now.
- 6283636: Daily jobs now run on a computer that sleeps. When the computer was asleep at the time Auto-Search, the series update or the manga chapter check was due, Comicarr skipped that run and waited for the same time the next day. On a computer that is only awake in the evening this could happen every day, so new chapters and missing issues were never found. A run that was due during sleep now happens once, soon after the computer wakes up, and Activity > Health shows the time it really ran.
- 7713b54: A second library scan no longer moves a series into the folder of another run with the same title. With "Batman (2016)" in your library and an older run in a folder called "Batman", the scan now leaves the series where its comics are and offers the other folder on its own. When two folders hold the same run, the series keeps one of them, and issues that are only in the other one count as Archived. A folder that you moved or renamed is still found. After "Select All", the page says how many of the selected matches are guesses, and it tells you when more than one folder is set to the same series. A match that looks like a translated edition is no longer selected by itself.
- 9e483f1: Comicarr now finds and imports comics that are posted under names such as "DC-Series.2024.No.08.2025.HYBRID.COMIC.eBook-GRP". Before, automatic search refused them, because a new installation ignores releases with "ebook" in the name, and a file with such a name was not imported. These releases are taken when no other copy of the issue is found, since they are mostly PDFs. Novels posted as "eBook" or "ePub" are still ignored. Issues of series with a title such as "Sourcebook", "Guidebook" or "The Notebook" are no longer refused either. A torrent whose file has a name that says nothing, such as a row of random letters and digits, is now imported as the issue it was grabbed for, as Usenet downloads already were. If you changed the list of ignored words in the configuration file, it works as before.
- 6b0f2f7: Searches and series refreshes that wait in line are no longer lost when the database cannot be used for a while, for example because the disk is full, another program has locked it, or a PostgreSQL server restarts. Before, Comicarr dropped the whole line within a second and searched for those issues again only a day later or after a restart. Now it waits, says so in the log every ten minutes, and goes on where it stopped. Downloads that Comicarr was watching at that moment are watched on too.
- 5a6bf03: New issues and chapters are found hours sooner. An issue that the pull list, the updater or the manga sync marked Wanted waited for the next daily search. Comicarr now searches for it within about 20 minutes, and again every eight hours until the day after its release. It does this for the 50 newest missing issues only, so an indexer gets a few more searches on release days. Nothing extra is searched while the daily search is off, or while RSS is on, which already finds new releases within minutes.
- 2d72b48: **Review missing** on a series page shows releases as soon as the first provider that has some answers, instead of after every provider was asked for every issue. You can grab one while the search goes on. Closing the review stops the search, and a review that runs out of time keeps the results it found on screen.
- 105d0a4: Add a series now shows the series called exactly what you typed on top of the first page. Comic Vine lists its results by the age of the entry, so a newer series with a common name could be many pages away. Every result that was on the first page is still there, and the other pages did not change. When a well-known title has more than 100 results, the button "Look in more results" checks the newer ones too. A search that finds nothing, such as "batman 2016", "xmen" or "salt and stone" for "Salt & Stone", is repeated without the year or in the other spelling, and the page says so.
- 39403e5: Changing the status of one issue on a series page now shows right away, also in a series with hundreds of issues. Only that row waits for the save, so you can go on with the next issue. If a save fails, the row goes back to its old status and a message says so. With the keyboard, you stay in the row you changed.
- bbfd1d1: Settings that needed a restart, or did nothing, now do what the page says:
  - AI works as soon as you save the address, key and model. A changed provider, key, model or limit, and switching AI off, count from the next request too. A chat that is already running finishes with the provider it started with.
  - Metron search, and a corrected Metron name or password, work as soon as you save them.
  - Mattermost gets a message about each grab when "Notify on snatch" is on. It never got one before.
  - Series can be added and refreshed again if "Comic Vine Only" was off. With it off, a series stayed on Loading without issues. Comicarr now always reads ComicVine the way that works, and the switch is gone. Refresh a series that is still on Loading.
  - "Create series folders" is gone from Settings, because nothing used it. `$Title` is gone from the help for File Format, because it is not filled in and ended up in file names as written. If your File Format holds `$Title`, take it out.
- 2110ff9: - An open page now takes you to the sign-in page when your sign-in is over. That is when the session ends, when you signed out on another device, or when the sign-in proxy in front of Comicarr wants a new sign-in. The page used to stay as it was and say "online". After you sign in you are back on the page where you were.
  - If you typed something on that page, it stays open and says "You are signed out". Sign in to Comicarr in another tab, then go on where you were.
  - The browser now asks before you leave Settings with changes that are not saved. Until now it asked only for changes to indexers and provider order.
- e18ac5b: With RSS on, new issues are now also searched for soon after they come out when you use Torznab or Prowlarr's own search, which have no RSS feed. Before, they waited for the daily Auto-Search. Only the providers without a feed get these extra searches. ComicVine requests also no longer stop for as long as the server's clock was set back.
- a06bf45: The pictures on **Library → Story arcs** appear much sooner over a slow connection. The page downloaded every picture at full size, also the ones further down. It now asks for small copies, only near the part you are looking at, and does not download a picture again that has not changed.
- afedd8e: Changing the status of an issue in a story arc now shows right away, also in an arc with hundreds of issues. A long arc opens sooner too: the first 100 issues are there at once and the rest follow. With the keyboard, you stay in the row you changed.
- b4f12d5: Comicarr now takes releases and files that write a title without its accents, such as "Asterix" for "Astérix" or "What If..." for "What If…". Each indexer is also asked for the plain spelling, once, and only while nothing was found. Before, such a release was refused, or its files did not reach the series. If your library has a series of each spelling, such as "Pokémon" and "Pokemon", every name still goes only to the series that writes it that way.
- 8980fcc: Torrents now work when you add a torrent client. Adding one under **Settings → Download clients** also turns on **Enable torrent search**, which now sits beside the client; before, it was off and only shown under Prowlarr, so torrent indexers were never searched. If you already have a torrent client and torrent indexers with the switch off, nothing changes by itself: the indexer list and System health on the dashboard now say that torrent search is off, with a way to turn it on. Turning a torrent client off now also turns torrent search off, because releases were still sent to it.
- 7921849: A torrent that goes wrong no longer stays Snatched without a word. You now see it under "Needs you" when the client reports an error, when nothing more arrives for a day (both with qBittorrent, Transmission and Deluge), or when the torrent was removed. A finished torrent whose file name says nothing is imported as the issue it was grabbed for, and one that cannot be imported is shown after six hours. If the comic arrives after all, the entry goes away by itself. Grabs sent to a watch folder no longer show up under "Needs you" right away, only when nothing arrived within a day. The dashboard now tells you when finished torrents are not imported because no completed downloads folder is set.
- 57d80b9: Automatic search no longer picks a torrent that nobody shares while there is a better one. A result that your indexer lists with 0 seeders is now tried last, after every other result and every other indexer, and Review shows the number of seeders. When the download link of a torrent or an NZB turns out to be dead, the search goes on with the next result from that indexer instead of giving up on it. An error page is no longer sent to your torrent client as if it were a torrent.
- 173ff67: - A Wanted issue that is not out yet now shows as Wanted on the series page. It showed as Skipped.
  - **Activity > Health** gives the reason when the daily series update failed. A good run no longer shows as failed because a second one was due, or you pressed "Run now", while it ran.
  - When the daily series update fails, for example because the network was not up yet after waking, it is tried once more after an hour. It waited a whole day before. "Run now" right after a failed update now asks ComicVine again.
  - `POST /api/downloads/process` with neither an issue id nor a series id now answers with an error. It answered "success" and did nothing.
  - The MCP tool `add_series` refuses a ComicVine id that is not a number. It left a series named "Fetch failed" in the library.
- a18d1f7: With "Enable metadata tagging" on, PDF and CB7 comics are now imported. Before, tagging stopped them: Comicarr tried four times and then said that post-processing couldn't finish. They now go into the library without tags, as they do with tagging off. The same goes for a .cbz or .cbr that is really a PDF or 7-Zip file, for a file without a page Comicarr knows, and for a RAR file that can't be converted because the disk is full.
  
  - When an imported file stays untagged because tagging failed, Activity now shows it and says why.
  - Tagging a damaged .cbr could save a .cbz that lacked pages and remove the original. Comicarr now leaves such a file as it is.
  - Files that can't be tagged no longer leave copies in the cache folder.
  - Settings now says that "Write metadata on import" works only while "Enable metadata tagging" is on.
- 9aed9b7: Interactive Search, "Search missing", "Search all wanted", and Retry and Search again under "Needs you" now work with NZBGet, and with SABnzbd when its Download directory is empty or is a path only SABnzbd knows. They were refused with "path_not_ready", although automatic downloads were imported. Comicarr now goes by the completed downloads folder it reads. If that folder is missing, or none is set, the dashboard says that finished Usenet downloads may not be imported. When a search is refused, Interactive Search gives the reason in a sentence.
- 3ffaf4e: An issue you put back on Wanted after the Folder Monitor imported it is downloaded again from the same indexer. Before, every release of that indexer was refused until a restart, and only the log said so. This was the case with SABnzbd, NZBGet, qBittorrent, Transmission and Deluge. Such downloads also no longer stay under In flight on the Activity page after their comic is in the library, and a restart no longer reports them as imported a second time. A download that is still running keeps its place, so an issue is not downloaded twice at once.
- d3b2859: An import that stops half way through copying a comic to another volume, because the disk filled up or Comicarr was killed, no longer leaves half a comic in your library or damages the file that was there before.
- 15a1d04: Comicarr checks the name of a file from GetComics before it imports it. A file that clearly belongs to another series, issue number or year is no longer filed as the issue you wanted. It shows up under Needs you, where you can still import it. The Import Inbox no longer files annuals and spin-offs, such as "City Stories Annual" or "City Stories Unlimited", as issues of the main series. They wait for your review.

## 0.68.3

### Patch Changes

- 8b81e84: "Want all" on a story arc now searches right away for every issue the arc still needs, also for issues whose series is not in your library. Before, those issues were marked as Wanted but never found. Pressing it again searches the ones that found nothing. A finished download of such an issue goes to the story arc folder, or to the Grabbag folder when story arc folders are off, and the issue shows as Downloaded. On a large arc this can start many downloads at once.
- 8b33197: Moving Comicarr from SQLite to PostgreSQL or MySQL with `Comicarr.py migrate` now brings everything along. The Activity history, downloads in progress, waiting searches, AI chats and several other records were left behind, and the check at the end still passed. On PostgreSQL, new entries no longer fail after the move because their number is taken. The command also names every table it leaves behind.
  
  **Want all** on a story arc no longer stops at an issue without a date. The searches of the whole arc were not queued.
- e25c877: - Manga files named with the word for chapter, such as "Night Garden Chapter 001.cbz" or "Night Garden Ch.001.cbz", are now matched to their series. They were left behind in the download folder.
  - When Comic Vine's request limit is used up, or Comic Vine does not answer, the search page now says so. It showed "0 results".
  - The Wanted page opens again with more than 32,766 Wanted issues.
  - An OPDS reader that opens an issue without a file now gets "Issue Not Found" and no server error.
  - A series that already waits to be added or refreshed is no longer queued a second time by the pull list or the daily update.
  - Matching against the pull list now follows the current week on a server that runs for longer than a week. It kept using the week in which Comicarr was started.
  - The Comic Vine connection check on the Health page now waits its turn with the other Comic Vine requests. It also tells a used-up request limit apart from a rejected API key.

## 0.68.2

### Patch Changes

- 30a3e9e: Importing a manga library asks MangaDex a little less often. When MangaDex refuses requests, Comicarr now pauses and goes on more slowly, instead of asking on and leaving out chapters. A comic library import makes fewer needless ComicVine requests when the answers for several series cannot be used.
- dca7d61: The connection check in Activity > Health asks different indexers and clients at the same time, so a silent one no longer holds up the rest. Indexers behind the same Prowlarr or Jackett are still asked one after another. After a Prowlarr sync, all of its indexers are checked once instead of some of them several times and others not until the next hour.
- a2287f2: The Docker image starts about a third faster. It now ships its Python code ready to run, where before the container prepared most of it again at every start.
- c4ae3ab: Activity → In flight now has a Refresh button, like History and Direct downloads. It is there when the list is empty too, so you can check for new work without waiting for the next automatic update.
- b3768eb: With "Rename downloaded files" on and the file operation "Move", a new manga PDF or CBR is no longer deleted by mistake because it looks like one imported before. This could happen, in rare cases, if both had the same path, size and modification time.
- 17dd2b2: Reading comics over OPDS with resized pages no longer takes so much memory that a small container is stopped, and the memory is given back when you stop reading. The other pages of Comicarr keep answering while a reading app asks for many pages at once.
- 05f8409: Refreshing or importing a series takes less work on large libraries. On some databases each folder scan read every downloaded issue in the library to find the ones in that series.
- 6d90854: Comicarr starts faster and uses about 30 MB less memory when AI and MCP are off, because it now loads them only when they are used. The first page after a start is quicker too. Both help most on a small server. After you switch on MCP in Settings, the first request from an agent takes a moment longer.
- 04d065a: **Stop wanting** under Needs you now covers everything you selected after one confirmation, instead of 25 issues at a time. The page shows how far it is, you can move to another page meanwhile, and if the connection breaks it says how many issues are done and how many are left. Retry, Search again and Import still take 25 at a time.

## 0.68.1

### Patch Changes

- 80134b1: Docker no longer calls healthy CBR files damaged. The free unpacker in the image cannot read many solid RAR files made with older versions of WinRAR, so Comicarr refused these downloads. The image now also contains `unar`, and Comicarr uses it when the first unpacker cannot read a solid file. This also applies to converting to CBZ, to covers, and to reading over OPDS. A file that is really damaged is still refused. If you run Comicarr without Docker and use `unrar-free`, install `unar` as well.
- b4af641: Importing a library keeps each series in the folder the scan found it in, instead of making a second, empty folder beside one without a year, and links the files of manga series right away. When ComicVine's hourly request limit is reached, a library import now waits and goes on, instead of failing every series that is left.
- d175476: Several fixes for downloads and names. A magnet link with a base32 hash no longer counts as failed with qBittorrent. A second copy named like "Example Tales 001 (2024).1.cbr" is imported as issue 1. Releases with a stray "amp;" in the title match their series again. An imported manga chapter shows as Post-Processed in the history. Needs you names the series of a direct download and says when a file matched no issue. An NZBGet host without http:// gives a clear error, and a torrent that Deluge already has is followed instead of counting as failed. The unused `minseeds` setting is gone.
- 67b2434: Refreshing a series now finds its new issues. A refresh used ComicVine answers that were up to 7 days old, and reported success without the new issues.
  
  The daily DB Updater now asks ComicVine for the changes since its last good run. It stopped on almost every run with "CV is having problems", because it could not read its own last run time. It also refreshes a series when one of its annuals changed, and no longer skips changes from the hours after a refresh. (#1890)
  
  When ComicVine's hourly limit is reached, a queued refresh now waits and tries again for about an hour. A refresh that got no answer is shown as failed instead of succeeded.
- 3bd1845: Downloads that wait while SABnzbd is paused are followed again after you resume it. They were listed under Needs you as missing from SABnzbd.
  
  Moving a series to a new folder can be finished after the first try was cut off between two steps. Every later try said that the file already exists in the new folder.
  
  AI chat no longer holds up the rest of Comicarr while the database is locked.
- 08bcd06: Interactive Search also asks your indexers for a collected edition by its name alone, because these releases usually have no number in the name. Releases shows the new list after "Refresh releases", also when you were on Health before. The search box on Add a series shows the search that you start from the sidebar. The import page goes back to a page with groups when you clear the last page.
- 7558707: Several fixes for downloads that hold up an issue. After **Stop** under Activity, the issue goes back to Wanted, and automatic searches skip the release that you stopped. You can still pick it in Interactive Search. The end of a stopped torrent or Usenet download no longer breaks the next download of the same issue. A download with an internal conflict no longer blocks new downloads from that indexer. The issues of a GetComics pack that fails after a restart are released. A damaged download is recognized when its file isn't named like the release, and the log says why the file was refused.

## 0.68.0

### Minor Changes

- 23b0407: Enable torrent search from the Prowlarr settings without editing the configuration file.

### Patch Changes

- 73c5c05: The AI requests per minute and daily token limits now count every AI feature. Suggestions, file name parsing, metadata help, search terms and reading orders used to go uncounted. An AI server on your own network, such as Ollama, no longer needs an API key. The connection test shows the server's answer or error, the AI activity list shows what each entry did, and the links to the AI settings open the right page.
- 4e9b2e1: Show errors that arrive as a normal answer. A wrong API key or a sign-in page now appears under the provider failures in Interactive Search. When ComicVine's request limit is reached, the log says so and tagging many issues stops.
- 6c5bd39: After a restart, a search no longer waits up to 5 hours because one indexer is down or has a limit while the others could answer. Comicarr now counts only the searches it has sent since the restart, unless the restart interrupted a backlog.
- 7e3a6f0: Downloading a comic to a reading app or the browser takes less processor time, so it is faster on a small server and while Comicarr is scanning or searching.
- 36030c4: Direct downloads from the GetComics main server, Pixeldrain and MediaFire use much less processor time. On a small computer with a fast line they finish sooner, and pages stay quick while a file downloads.
- 6d564c3: Failed and stopped downloads are tracked correctly. A download you stopped can be grabbed again from the same indexer. Torrent problems show their real reason for every torrent client. A failed annual is found even when its release name does not say "annual". An issue is not marked Wanted while another download for it is still running. SABnzbd's failed jobs are removed only when the setting for failed jobs is on.
- c36a469: Comicarr stops reading a comic from disk when a reading app or browser cancels the download or loses its connection. Before, it read the rest of the file for nobody, which slowed other readers down. A comic named `.cbr` that is really a zip file now shows its pages to OPDS reading apps.
- 6d564c3: An import that places no file no longer reads as done. Import under Needs you keeps the entry there with its reason, and the `retry_post_processing` MCP tool says that nothing was imported. A manga volume with a later year in its file name, such as a 2026 digital release of a 2025 volume, now imports instead of being refused as the wrong series.
- 2af72fa: Searching a backlog no longer misses releases because an indexer has a limit or stops answering. While the first searches run quickly, an error, a closed connection or a login page now pauses the backlog, as a rate limit already did, and the search that met it runs again. The pause lasts at most about as long as the quick start had saved, which is 5 hours at worst. A search that you start for one issue does not wait for it: your other indexers are asked right away. An indexer that suddenly finds nothing any more gets the full search delay back.
- 6d564c3: Searches find more and stop less. Feed releases numbered 001 match issue 1, a GetComics pack in the feed no longer ends the search, and neither does a GetComics post with a four-digit issue number and no year. On a new install, the first library update, search and feed check run one interval after the first start, and restarting no longer pushes them back. ComicVine requests keep the spacing you set.
- 310f946: Adding a series to a folder you choose, changing a series folder, or importing files of a new series is much faster when the library is large and on a network share. Before, Comicarr first asked the share about the folder of every other series, one at a time.
- f33b3c7: The Folder Monitor now imports volume files of MangaDex and MyAnimeList series, such as `Example v029.cbz`, as volumes. It used to look up volume 29 as chapter 29 and skip the file.
- 34ae062: A finished SABnzbd, NZBGet or torrent download in a monitored folder is imported seconds after it lands, instead of at the next Folder Monitor run up to five minutes later. Comicarr looks at the folder closely only while a grab is still outstanding, for at most two hours. If you turned the Folder Monitor off or gave it a longer interval than five minutes, nothing changes.
- 11104ff: Importing manga from a folder that is the library itself under a second path, such as a second Docker volume, no longer deletes the file from the library when tagging is on.
- ecd6558: A finished download is imported early only once SABnzbd, NZBGet, qBittorrent, Transmission or Deluge says that it is done with it, scripts included. Before, a script of yours that worked on the finished file for more than ten seconds could find the file already imported. While the client still downloads, Comicarr no longer lists the folder every ten seconds. Comicarr cannot follow a script that a torrent client starts, so with such a script, and with rTorrent and uTorrent, the Folder Monitor's own interval applies again.
- 83e80b8: Fix imports that touched the wrong files:
  
  - An issue is no longer saved over another issue's file when the File Format gives both the same name. The new file gets the issue number added to its name, and the log says so.
  - A manga file that matches no chapter and does not name the series stays in the download folder. The download appears under Needs you if the chapter you grabbed isn't in the library.
  - The temporary folder of a tagged manga file is removed after the import.
- 6d564c3: Files no longer overwrite each other or get left behind. Issue 1½ is now named 001.5 (it was named like ½, so one could replace the other), and moving a manga series to a new folder moves its volume files too, not only its chapters. If you leave the files where they are, Comicarr keeps the old folder on record so the volumes still count as owned.
- 50a1e3c: Importing an existing comic library now completes your Library page several times faster. Comicarr asks ComicVine about many of the picked series at once, checks the answer, and goes back to asking for each series by itself if anything in it does not add up. Covers follow while the series are being added, and annuals are searched for once all the series are in, also after a restart. Comicarr never asks ComicVine more often than before.
- 5fe7ea4: During a long run of imports, open tabs send far fewer requests and catch up at once on a slow connection, and the Library list stays on your page instead of going back to page 1 at each import. A restart no longer opens a download again that you ignored or retried over a year ago.
- e6664a5: An open page now shows by itself that an issue was grabbed or imported, usually within a second. Series and issue pages, the Library and Dashboard counts and your own releases update without a reload, and Activity lists an import at once instead of after up to 30 seconds. While a large pack is imported, a page updates every 15 seconds or so instead of for every file.
- 0cf7187: Importing many loose comic files from the import folder is several times faster when the series they belong to already have many files.
- c4fd929: Importing a manga library from MangaDex is several times faster. Comicarr now reads the next series while it adds the current one and no longer makes ComicVine's pause before MangaDex covers. It still sends MangaDex no more than five requests a second. Stopping Comicarr during such an import takes a few seconds, and the import goes on at the next start.
- f6f24f9: Changing the folder of a manga series that has many volume files is much faster, most of all on a network share. A manga library scan also uses less processor time for a series with many chapters.
- 460805b: The first time Releases reads manga, manhwa and manhua from MangaUpdates, popular series now show up within seconds instead of after several minutes. The rest of the list, types and covers fill in while the page is open.
- cd22855: With "Rename downloaded files" on, a downloaded manga volume or chapter is now named like "Example v05" or "Example c012", so library apps can group it under its series. Until now it kept its file name, such as "Example.Vol.05.2026.Digital-GRP". The name is kept if it says more, such as a range, a part, an edition or language Comicarr recognises, or a number without v or c. It is also kept if a different file already has the new name. If its own name is taken too, "(another file)" is added, so no different file is replaced.
- 2c6786c: Needs you now works for manga volumes. "Search again" searches for the volume, and "Stop wanting" marks it Ignored so no search looks for it. A new "Want again" button on the series' Volumes tab brings an ignored volume back.
- 4e9b2e1: Fix notifications:
  
  - An error in one service no longer keeps the message from the others.
  - Boxcar messages are sent again, and Pushover without an API key no longer raises an error.
  - Words such as "error" or "snatched" in a series name no longer change the message, and Discord shows the right series name.
- 96f5ce6: Imports and grabs no longer wait for Discord, Telegram, email or any other notification service. A service that is slow or down used to hold up every download behind it, for more than two minutes per message; messages now go out in the background, in the same order, and Comicarr gives up on a service that does not answer.
- f6236c0: Notifications that are still waiting when Comicarr stops or crashes now go out after the next start, unless they are more than a day old. Any number of downloads can import while a notification service is down.
- 4836275: A server with years of search history starts faster after a reboot, most of all on a hard disk. The daily cleanup of old history now also runs on a server that is restarted every day, no longer blocks other work while it deletes, and also removes the records that watching a torrent leaves behind. A new install with RSS on no longer restarts over and over when the first feed titles have no series name.
- c206d0a: Finished torrents that hold a single comic file are imported again when local torrent post-processing is on. Comicarr copied the file under a name ending in ".copy", which post-processing does not recognise as a comic, so nothing was imported and the download ended in Needs you after three retries. The copy now keeps the file's name inside a folder of its own next to the original, so another torrent with the same file name cannot replace it, and the original stays in place for seeding. If the copy fails, Comicarr tries to import a comic's original file instead, as before; with the Move file operation, that takes it out of the torrent folder, so seeding stops. After an import with Move, the copy folder is removed if it is empty; with the other file operations it stays, and other imports, the Folder Monitor, the Import Inbox and library scans skip it. Torrents with several files are handled as before. If SABnzbd (with direct unpack and a folder set) or NZBGet (with a folder set) is your Usenet client, Comicarr looks for the copy in that folder, so torrents saved elsewhere are still not imported.
- 5e2b3b7: A pack of single issues is now refused when its years show that it belongs to another run of the series. Search used to accept "Example Vol. 1 #1 - 25 (1972-1976)" for a series that began in 2011, because it compared only the name and the issue numbers. The pack's years must now include the wanted issue's release or cover year, and the pack can't start before the series did, if its start year is known. A single year in the title counts as the first year of the pack. A pack without years is still accepted. Collected editions, one-shots, manga and series with loose year matching are not affected. Interactive Search can still grab a refused pack.
- 83e80b8: When a download holds several issues or chapters, it now counts as finished only once the one you grabbed is in the library. Before, any other file in it could close the download early.
- 90d80ea: Fix pages that stayed empty or failed on PostgreSQL. Releases and the dashboard show the pull list again, and story arcs, the reading list, tagging, the download history and the questions of the chat about your library work.
- bdf08bf: Your browser now keeps the manga covers in Releases and in manga search for a day, so opening the page again shows them at once instead of downloading them all again.
- c67ae11: Stopping, restarting or updating Comicarr takes a few seconds instead of up to 30 while SABnzbd, NZBGet or a torrent client downloads, while series are refreshed, during a library scan and during the manga chapter check. Watched downloads, waiting refreshes and the chapter check go on after the next start. A library scan or a tagging run that was cut short has to be started again.
- a6ea75b: When many slow requests run at once, the sign-in check, live updates and saving settings no longer wait for them. Many pages also answer a little sooner while Comicarr is busy with a scan or another heavy task.
- 90d80ea: Fix two jobs that skipped work without saying so:
  
  - The daily update refreshes every changed series, also when another series still has to repeat a failed update.
  - Tagging more files at once than the ComicVine limit allows now says that nothing was tagged, and why. It used to answer that it worked.
- 83e80b8: Fix three download problems:
  
  - A GetComics download that waits in the queue stays there after a restart. It was marked as failed and its issue set back to Wanted.
  - A CBR file with no readable pages now fails the check for damaged files, and so does a RAR 5 file that was cut off after a page.
  - The log no longer repeats the state of a running torrent at every check unless debug logging is on.
- 328d5eb: Review releases is no longer held up by an indexer that does not answer. When three searches wait for such an indexer, a further search now shows the results of your other providers as usual, and grabbing a release waits at most 30 seconds for an indexer that is busy with another search. Starting the same search again also stops the earlier one, instead of asking your remaining providers twice.
- e31d678: When Comic Vine's hourly request limit is used up during a comic library scan, the scan now stops asking and shows the remaining folders as not checked instead of "No match". Requests to Comic Vine now keep the full configured pause; before, they went out in pairs at up to twice that rate.
- e97c5d1: Scanning a comic library that is tagged with Comic Vine data is much faster. Folders named "Series (Year)" are identified by the tag in one of their files, up to 100 folders in two requests, instead of one Comic Vine search per folder.
- 73c5c05: Paste a MangaDex link or ID in the search to find that exact series. The search page now names the provider it really asked: ComicVine, Metron, MangaDex or MyAnimeList.
- 4e9b2e1: Fix four search problems:
  
  - A collected edition release with a year from before the series is no longer accepted. One without a volume in its name is matched by its year.
  - Two torrents of the same indexer are no longer taken for the same release.
  - **Grab** works when an indexer changes the token in its release links with each answer.
  - When you start an interactive search again, the earlier one stops asking your indexers right away.
- 18ad072: Reading a `.cbr` that was packed as a solid archive in an OPDS reading app now turns pages at once. Before, Comicarr unpacked the comic from its first page again for every page. While you read, the unpacked pages take up to 1 GB in the cache folder, and only when at least 2 GB is free there.
- 73c5c05: Story arcs count an issue you marked as read as owned only when its file is there, "Mark as Unread" brings back the status from before instead of always asking for a new download, and "Want all" leaves read issues alone. Arc pictures show again.
- 83e80b8: Fix torrents with several files when Comicarr imports from a copy. Only the comics of that torrent are copied, not everything in the client's download folder. If the copy fails, the torrent's own files are left alone and the download appears under Needs you.
- 73c5c05: On the Wanted page, a new filter starts at the first page again and Refresh also refreshes the list grouped by series. In the qBittorrent settings, you can type spaces in a library folder, category or save path. The help for the search interval shows the real default of 1440 minutes.

## 0.67.8

### Patch Changes

- aaf96b2: When a damaged copy of a manga volume arrives and the volume's own file is no longer in the library, the download is now shown in Needs you instead of being closed without a message. A damaged copy of a chapter whose file was left in the old folder when its series was moved no longer ends in Needs you.
- d28af57: Sorting a Comic Vine search by year or number of issues now works, across every page of results. Comic Vine ignores these two sorts, so Comicarr shows the best of the first results at once and reads the rest while you look, which can take a minute or two for a search with thousands of results. The page says how many results the order covers so far. With more than 5,000 results it sorts only the first ones and asks you to narrow the search.
- fd9b272: Torrents sent to qBittorrent, Transmission or uTorrent are watched again after Comicarr restarts. Until now a restart stopped Comicarr watching them, so they were not imported and could appear in Needs you as "download finished but was never imported into the library". A torrent that is still in the client, downloading or finished, now goes back to the torrent monitor, as it already did for Deluge and rTorrent. Entries already in Needs you are not changed.

## 0.67.7

### Patch Changes

- d01ddcc: Auto-Search no longer queues a Wanted issue again while its last search is still waiting, so a long backlog stops growing with every scan and newly wanted issues get their turn sooner. Queueing thousands of issues now takes a second or two instead of about a minute. Activity shows one entry for each scan instead of one for each issue.
- c2aa19d: Sending photos in Library Chat no longer freezes the rest of Comicarr while the photos are prepared. Pages, downloads and reading apps keep working for everyone else.
- 5b46b8c: Comicarr stays usable when a network share stops answering. Before, no page opened while a download folder was on that share, and after a few dozen page views sign-in stopped working too until a restart.
- 85c4db3: Searching a backlog of Wanted issues starts much faster at the default search delay of 60 seconds. The first 300 searches of each indexer are now 5 seconds apart, and this allowance refills by one per minute. An indexer that reports a limit or an error gets the full delay again. Set any other search delay in Settings → Search to keep that delay from the first search.
- 3f25d3a: Comicarr now opens in a few seconds after a restart when thousands of searches are waiting. Before, a backlog of 14,000 searches kept the web page closed for more than half a minute.
- 283198c: Adding, refreshing and rescanning a series with many issues finishes much sooner when Comicarr uses a PostgreSQL or MySQL database, and saving the issues is also quicker on the built-in database. A series refresh that is cut off, for example by a restart, no longer loses issues or their statuses.
- 06bdf0c: When a Newznab or Torznab indexer answers that its request limit is reached, the issue is now shown as not searched instead of "no match". If the indexer also says how long to wait, Comicarr stops asking it for that long.
- 41859f9: Scanning the manga library no longer looks up series you already have on MangaDex when their folder is the one Comicarr uses for them, such as "Title (2020)". A scan of a library that is already imported finishes in seconds, and those series are no longer listed as new.
- e1a5e58: With "Only my library" on, typing in the Releases filter box no longer freezes on each key in a busy week. The letters appear at once and the list follows. Ticking a release in a long list is also quicker.
- 75f29ff: One unreachable indexer no longer blocks Interactive and Force search on your other indexers for an hour, and Activity → Health now shows which indexer failed. A search that no indexer could be asked for is recorded as blocked instead of "no match".
- 41f7a53: Library, series pages, Wanted and Releases stay quick while Comicarr is busy in the background, for example while it scans the import folder. Before, a page with a few hundred entries could take a second or much longer to open.
- 5dc2fb5: Adding a series from search now opens its page about a second after you click Add, instead of after every cover and issue is stored. The cover and issues fill in by themselves, and you are still told if the add fails. If you click, type, scroll or point at another result first, the page opens when the add is done, as before. A series you pause while it is being added now stays paused.
- ed6cfca: Stopping or restarting Comicarr no longer takes 30 seconds or more while it waits between two indexer or GetComics searches. It now stops within about a second, and the interrupted search runs again at the next start.
- f98c9d1: A direct download whose connection drops now goes on where it stopped, up to three times, when the host can confirm that the file is still the same. Before, it started again on another mirror, or failed when there was none.
- 30420a3: Review releases for an issue now searches your providers at the same time and shows each one's results as soon as it answers, so one slow indexer no longer keeps you waiting for the rest. Providers that share an address, such as several indexers behind one Prowlarr, are still asked one at a time.
- fc8b4dd: With Docker, moving or copying a finished download into the library no longer writes the whole file again when both folders are volumes on the same Btrfs or XFS disk. The file is placed almost at once, and in copy or hardlink mode it no longer takes up the space twice. This needs Linux 5.18 or newer on the host. On other disks files are copied as before.
- 3381c2c: Grabbing a release through qBittorrent usually finishes about five seconds sooner, and Refresh on a series starts at once instead of after three seconds.
- bd8d739: With local torrent post-processing on, a finished torrent in qBittorrent, Transmission, rTorrent or uTorrent is picked up within about ten seconds even when many others are still downloading. Before, it could wait several minutes, about five seconds for each unfinished torrent.

## 0.67.6

### Patch Changes

- 8d41477: Comicarr now sees that Deluge accepted a torrent, and with local torrent post-processing on it sees when the download has finished. Before, every torrent sent to Deluge was reported as not sent, although Deluge had added it.
- 574ed77: After a restart or a dropped connection, an open Comicarr tab now reconnects within a few seconds, where it could wait up to a minute. A page that could not load during the outage now loads by itself, without a click on Try again.
- 229d86f: Skipping many issues at once on the Wanted page is now a single request. Skipping 50 issues over a slow connection takes well under a second instead of several seconds.
- 3e86e65: Import Selected on the Import page now answers at once and adds the series in the background, so a large import no longer fails when the browser or a proxy times out. The page shows how many series are left and which ones could not be added and why, with buttons to stop the import or retry the failed ones. An import interrupted by a restart or a database outage carries on.
- 6dc7759: Reading apps that use the OPDS feed open a list of comics again much faster when the library is on a network share or a slow disk, most of all for CBR files. Comicarr now counts the pages of a comic once and counts again only when the file changes.
- 693384e: On PostgreSQL and MySQL you can search ComicVine, add a comic and refresh a series again: these used to stop with a database error and leave the new series on Loading. The story arc list, folder rescans with annuals turned on, and post-processing with torrents turned on work there too.
- f8d9de8: Confirming a grab in Review releases is much quicker with several search providers. Comicarr now re-checks the release with the provider it came from, and no longer searches all the others again first.
- 41bc6dc: An issue that no indexer could search because of a rate limit is no longer recorded as "no match". It now shows as blocked and stays Wanted, so you can tell it was never searched and search it again later.
- 3f13c44: Comicarr checks for a new release when it starts again. The check had been failing at every start, so an update could go unnoticed until Comicarr had been running for six hours.
- f07d3b3: Re-tagging a series no longer copies comics whose existing tags are being kept. Comicarr reads their tags in place and leaves the files untouched, so an already tagged series on a network share finishes in seconds.
- 9b52424: With RSS turned on, Comicarr no longer uses a little more memory after every RSS scan, about 12 MB a day.
- cbb93c7: Searching for one issue no longer waits behind a long "Search now" run. It starts after a search or two, and the long run carries on in the same order.
- 3dc8878: Opening a series page is much faster when your library is on a network share: a series with more than a thousand files opened in about a second in our test instead of about four.
- 23b4b04: A file host that stops answering no longer holds up every direct download. Comicarr now gives up on a silent Pixeldrain after 30 seconds instead of waiting forever, and for 15 minutes it tries a host that did not answer after the other mirrors of an issue.
- 6c6163b: A CBR packed as one solid block is now unpacked once instead of once for every page, both when Comicarr checks a download and when it converts the file. In our test a 40-page file took 9 seconds to check, and now takes about half a second.
- a470e12: Comicarr's web page now opens within seconds of a restart even when the internet, SABnzbd, NZBGet or your torrent client cannot be reached. Before, startup waited for a publisher list download, a SABnzbd version check and an answer about every unfinished download, which could take minutes or never finish. The first two now run in the background, and Comicarr waits at most 5 seconds for your download clients. It asks again about any download without an answer within 10 minutes.
- 26b9cef: Adding a story arc from the arc search works again. It used to fail for every arc with "Failed to add story arc".
- f9c2b7d: Tagging a .cbz that is really a RAR archive, or that is damaged, now leaves the file as it is and says why in Activity. Before, it stopped with an error in the log only. To tag a RAR archive named .cbz, rename it to .cbr and rescan the series. A downloaded RAR named .cbz is now imported without tags instead of stopping in Needs you.
- cf96a34: Tagging a comic no longer compresses its page images a second time. Converting a CBR to a tagged CBZ, and tagging a compressed CBZ, now uses a fraction of the processor time, which is most noticeable on a NAS or a Raspberry Pi. A tagged file can come out slightly larger than before, usually by less than 1%.
- 9b52424: One followed manga marked as ongoing, one series without a publisher or one annual without an ID no longer stops the weekly pull list from updating the rest of your library.

## 0.67.5

### Patch Changes

- 82e9be1: Setting the status of many selected issues on a series page now takes one request for every 100 issues instead of one for each issue, so large selections finish much sooner, most of all over a slow connection.
- 76a6ae7: Import inbox scans finish much sooner when the inbox holds many loose files or the library has many series. Matches and the review queue stay the same.
- 5f010eb: Adding or refreshing a series with hundreds of issues finishes sooner, and other pages respond faster while it runs.
- 6262522: The Folder Monitor no longer reads every comic in the monitored folder from start to finish on every scan, so folders full of seeding downloads no longer keep a disk or NAS busy. A file that passed its damage check is read again when it changes, right before it is imported, or after a restart. Damaged files are still rejected and logged.
- 8698497: Opening a large library, a long series, or the full Wanted or history list no longer holds up other pages and requests while the answer is prepared.
- 216270b: A finished NZBGet download is now picked up within about ten seconds, however many other downloads are waiting in NZBGet. Comicarr used to wait ten seconds for each unfinished one first, so with 50 queued a finished download could sit for minutes. If NZBGet accepts a connection but never answers, Comicarr now gives up after 60 seconds and asks again; before, it could stop watching your usenet downloads until you restarted it.
- 329bb00: Refreshing a series that ComicVine lists no issues for now finishes, so it no longer stays on Loading. If a refresh hits an unexpected error, the Timeline now shows it as failed and the log says where it went wrong.
- 887f56d: Typing in the Releases filter box no longer freezes for a moment on each key in a busy week. The letters appear at once and the list follows.
- c3321aa: Re-tagging a series no longer asks ComicVine about files whose existing tags are being kept, so an already tagged series finishes in seconds instead of over a minute. Those files also no longer count as failed when ComicVine cannot be reached.
- 329bb00: The scheduled RSS search scan no longer fails on every run when Prowlarr's Usenet indexers are the only search provider. It used to stop with `'Config' object has no attribute 'TORZNAB'`.
- c53db45: Search now on the Wanted page answers in about a second or two for thousands of wanted issues, instead of up to a minute or more.
- 5f1e2ab: The series page opens and responds much faster for long series. The first issues show at once and the rest are added right after, and ticking an issue, selecting all or switching filters no longer freezes the page.
- f20c209: An AI assistant that lists your series over MCP now gets each page quickly in a large library. The last pages could take more than ten seconds with 150,000 issues.
- 570a422: Comicarr's web page now opens much sooner after a restart when you have a long download history. Before, every start looked up each past download again, one at a time, which could take a minute or more on a small server.

## 0.67.4

### Patch Changes

- 3286ee3: Issues from direct downloads now reach your library as soon as the download finishes. Each one used to wait 10 to 20 seconds, one after another, so a batch could sit for minutes. Files from a download client or a monitored folder still wait until they are ten seconds old, where they could wait up to twenty before.
- 3a5aab3: Reading a comic page by page in an OPDS app is much faster when the app signs in with your Comicarr login. Comicarr used to repeat its slow password check for every page and every list; now it does that check once every five minutes per login. Changing your password, changing your username or turning OPDS off still takes effect at once, and wrong passwords still lock the address out.
- f8d8f18: Library, Wanted, Releases and dashboard pages load much faster on slow connections, because Comicarr now sends small copies of covers instead of full-size ones. The copies are kept in the cache folder and are renewed when a cover changes. A cover site that is down no longer slows the rest of Comicarr.

## 0.67.3

### Patch Changes

- 45026c9: Pages load much faster over a slow connection, such as a phone away from home: Comicarr now compresses its scripts and library data before sending them.
- b1fd7b0: You can now keep more than five Comicarr tabs open in one browser. Before, the sixth tab never loaded and the others stopped responding. A tab you are not looking at now closes its live connection after five seconds, and catches up when you return to it. If something started to need your attention in the meantime, you see one message about it then. Six or more Comicarr windows visible at the same time still need a reverse proxy with HTTP/2.
- b1fd7b0: Settings, Wanted, Activity, series pages and other pages that do not list your library no longer download all of it when they open. The command palette loads only the series names, the first time you open it, and shows a short loading message while it does. Refreshing one series no longer reloads another series page you have open, and a run of series updates refreshes the Library list at most every two seconds.
- 0503def: Refreshing a series no longer loses issues when ComicVine stops answering partway or reports a rate limit. Comicarr used to save the part of the issue list it had received, which removed the other issues and their statuses. The refresh now fails and leaves the series as it was, including a paused one, so you can refresh again later.
  
  Annuals that ComicVine's annual search does not list also keep their place and status after a refresh.

## 0.67.2

### Patch Changes

- 50750b3: Rescanning a manga series now recognises files with a title after the number, such as `Chapter 52 - The Name.cbr` or `Series - v001 - The Name.cbz`. Before, they were left out and the series showed nothing owned.
- 26f0ef8: Converting a CBR to CBZ or adding a forced issue tag now stops if the destination file already exists. Both operations require a filesystem that supports hard links. Library cleanup also protects nested library folders and files just moved into place.
  
  SQLite backups now include the latest committed changes, and Mylar imports stop if the backup fails. Rescanning a series keeps issues and annuals with the right series, even in large libraries.
  
  In the import inbox, clicking a checkbox now changes the selection once. Deleting a shelf copy refreshes the list after a successful deletion.

## 0.67.1

### Patch Changes

- b5947b7: GetComics RSS checks now log a single count of indexed posts, including empty feeds. The INFO log no longer lists every release title and link.

## 0.67.0

### Minor Changes

- 910033c: OPDS readers can browse and download owned manga volumes, including series that have only volume files. Volumes and standalone chapters share the same series feed.

### Patch Changes

- 9198eb5: Manga added from ComicVine is now searched by volume when its monitor mode is Volumes. ComicVine lists the English volumes as issues, so Comicarr searched for "Example 005" and rejected "Example v05 (2004) (Digital)". It now asks for "Example v05" and "Example vol 05", accepts that volume whatever its posting date, also under names such as "VIZ.Media.Example.Vol.05.2025.HYBRID.MANGA", skips single chapters with the same number and omnibus, colossal or 3-in-1 editions the series is not named for, and marks it Downloaded after import or when a refresh finds the file. A download that is one file with a meaningless name, such as "abc6q1.pdf", is imported as the volume it was grabbed for and named "Example v05.pdf", when its release name states that volume or is meaningless too. Wanted volumes older than the search cutoff are looked up in the RSS cache once a day by default.
- 343f33c: The Direct download card under Settings → Download clients now shows the GetComics mirror order, with arrows to change it. When a GetComics post offers several download links, Comicarr tries them in this order. Until now the order could only be changed in config.ini. With the GetComics server first, a post with no usable main link now moves on to the next mirror instead of failing the download.
- a8575a0: A failed SABnzbd download is now also marked Failed, and searched for again if automatic retry is on, when the scheduled SABnzbd check, startup recovery or "Retry post-processing" handles it. The indexer is read from the download history when it has exactly one entry for that issue and indexer; otherwise the download goes to Needs you as before. Before, handling stopped with an error: the issue stayed Snatched and the download went to Needs you. A failed download whose release name is in the history for several issues, such as a pack, now marks the issue it was grabbed for.
- ae10aa4: GetComics posts with several links that are all HD now download when ddl_prefer_upscaled is turned off in config.ini. Comicarr failed on these posts instead of using one of the links. SD and unlabelled links are still chosen first. With the setting on, posts where only HD "Mirror Download" links are left now download too.
- ad7c130: Comicarr can now download from GetComics Mega buttons that go through a getcomics.org redirect address. Until now it refused those links as "not a Mega public file link".
- 8fa44b7: When one GetComics mirror fails, times out or delivers a damaged file, Comicarr now tries the release's other mirrors, "Mirror Download" included, before calling the download failed. A working mirror no longer leaves a red "Couldn't download" entry, a blocklisted release and a wanted issue behind. The issue's history names the mirrors that failed. When every mirror of a pack fails, the pack's other issues that were waiting for it become Skipped; in a post that is split into several downloads they stay Snatched, as before. A failed part of a post that is split into several downloads no longer queues the whole post again.
- 66e2a32: Search no longer picks video releases for a comic. A release tagged WEB-DL, BluRay, BDRip, DVDRip, HDTV, x264/x265 or h264/h265 is skipped, and so is a WebRip that also names a video resolution. A plain `(Webrip)` tag is still accepted, because comic scans use it too. In Interactive Search you can still pick a skipped release yourself.
- b0b97f7: Damaged ZIP archives of manga are no longer imported and marked Downloaded. A ZIP that is cut short, has a checksum error or can't be read (an encrypted one, for example) is skipped, and so is a `.cbz` that turns out to be empty or a saved web page. Skipped files stay in the download folder, and good files in the same download are still imported. If the volume or chapter the download was grabbed for is missing because of that, the download is shown in Needs you. RAR archives are imported as before.
- 66e2a32: Finished downloads from a Newznab indexer whose name ends in `[nzbhydra]` or `[local]` are imported again. Comicarr treated the name with and without that ending as two different indexers, so the file stayed in the download client's folder and the issue went back to Wanted.
- 66e2a32: Search now reads more ways of writing a release name. These all match like a plain `Series 008 (2025)`: a publisher or reading-order number in front (`Marvel-Series.2024.No.08.2025`, `059 - Series 008`), a `(c2c)` tag, `008.NOW`, a year in square brackets, and `&amp;` instead of `&`. Before, correct releases named this way were rejected. A `[1999]` tag is also checked against the issue's year now, so an old release is no longer accepted for a new issue. Files on disk with `(c2c)` in the name are no longer read as manga chapter 2.
- e1a8058: Settings → Folders and naming now has "Rename downloaded files". It decides whether downloaded issues of comic series in your library are named with the File Format pattern. Until now it could only be changed in config.ini. Renaming a file for a story arc folder, or a file in the older mass import with "Rename files on import", no longer stops with an error when the file is a PDF or the issue has no cover date. Import Inbox kept the old name in those cases and now renames the file. An issue without a cover date is named with its release date, then its digital date, then the series year. `$monthname` in File Format is left empty when there is no month from 1 to 12 to name; it could leave the word "name" in the file name, for series downloads too. "Replace spaces with underscores" now uses an underscore. No character was set, so renaming a file or creating a series folder with it failed.
- 766a44f: An old failed download no longer sets its issue back to Wanted at every start of Comicarr after you marked the issue Skipped, Ignored or Archived, or while another download recorded for that issue is still open. Without another open download, an issue left at Snatched by a failed download still goes back to Wanted. A dead release is still blocklisted.
- 7324b0b: A SABnzbd download that left several files in its folder, such as a comic with .nfo files, is now found and handed to post-processing. Until now it waited in Needs you as not found on disk, and the issue stayed Snatched.
  
  A repeated download, which SABnzbd puts in a second folder ending in ".1", is now also opened there when a restart or a regular check picks it up, not in the folder of the earlier download.
- d19cd51: Comicarr saves the scheduler's result for every scheduled job again. Since 0.66.2 each run ended with "Error notifying listener" in the log instead. An RSS check or version check that is turned off now also stays off after a restart, whatever its last run ended with.
- f714a29: Searching for a Comic Vine issue ID (4000-12345) or issue link now finds the series it belongs to. Before, it was searched as a title and found nothing.
- f8e436f: The Search page can now show 20, 50 or 100 results per page. The choice is part of the page's address, so a reload or a shared link keeps it. It starts at 20, as before. Later pages of a Metron search now show the right results, and a MyAnimeList search no longer stops early when some entries on a page are left out. With Metron, a search looks up at most 20 new covers, so the rest of a page of 50 or 100 fills in when you reload it, a minute or more apart. As before, a cover that Metron's limit of 30 requests a minute refused can stay missing until a restart.
- da80209: On a narrow or zoomed-in series page, each issue's status and search button now stay in view without scrolling sideways. When space is short, the type label moves beside the title and the arc or volume column is hidden. Narrower still, the list uses the phone layout.
- 153a0c7: Ticking a checkbox in Settings no longer scrolls the page down to an empty area, and the extra page scrollbar is gone. Scrollbars are now dark in the dark theme.
- 79885c7: The Activity timeline and an issue's What happened list now say in plain words why something failed. Until now many failures read "something went wrong" followed by an internal code such as submission_rejected, even when Needs you had a clear sentence for the same problem. Long reasons in the timeline now wrap onto several lines instead of being cut off after one.
- bdf1eec: Settings → Indexers and search now shows Usenet retention, so you can see and change it. Comicarr skips Usenet results posted longer ago than this many days, and until now the value could only be changed in config.ini. Upgraded Mylar3 configs often carry 1500, which quietly hides releases older than about four years.
- 66e2a32: A release named `Series v1 012 (1965)` is no longer accepted for issue 12 of a run that started in 2023. A "v1" in the name used to skip the year check. The year must now be the issue's year or the year the series started. Collected editions and manga are not affected, because there "v1" is the book number.
- 9b64d7b: Wanted scans skip manga chapters already covered by volumes in the library. Chapters outside owned volumes remain eligible for search.

## 0.66.3

### Patch Changes

- a4dd125: Interactive Search no longer fails with "Another search is running" while a background search is busy. Searching and grabbing a release now run beside the background search instead of being refused.

## 0.66.2

### Patch Changes

- c257bf8: Testing an AI connection against a slow server no longer freezes the rest of Comicarr until it answers.
- c257bf8: Comicarr now copies a SQLite database before a new version changes its structure. The copy goes to `backups/upgrades/` in the data directory, and the last two are kept, so you can go back to the previous version. Upgrades run on PostgreSQL and MySQL still need your own backup.
- 65aa819: Clearing a number in Settings, such as the auto-import confidence or the SMTP port, now asks for a whole number instead of saving a default. Problems with a download client or a file size limit are also shown next to the field.
- 65aa819: Copy buttons now work when you open Comicarr over plain HTTP on your network, and tell you when a copy fails.
- 0c2d22a: A failed annual download now marks the annual as Failed. It used to mark a non-existent regular issue instead, which added an empty issue row and left the annual stuck at Snatched, so searches skipped it.
- 55f7b20: Folder Monitor no longer stops post-processing on a download it has already hardlinked into the library. Seeding downloads stay in the completed folder, so the next scan saw them again, tried to link the same file a second time and aborted with "File exists". When the library file is already the same file as the download, Comicarr now treats it as placed and carries on. A different file with the same name still stops the run, as before, so nothing in the library is overwritten.
- 0c2d22a: An issue is now marked Downloaded before its download is recorded as finished. If marking the issue failed, or Comicarr stopped right after moving the file, the issue could stay Snatched with nothing showing it. A failure now shows in Needs you, and after a restart Comicarr rescans the series to record the moved file.
- 27eeb46: Changing how often the library refreshes now also changes how often manga chapter lists refresh, without a restart. A scheduled search that fails now always tries again after 10 minutes; before, the retry could move a cleanup job instead. Activity also keeps the last run time of every job after a restart.
- 98f35c6: Library Scan on the Import page now follows your Folder Format. With `$Publisher/$Series ($Year)`, each series folder inside a publisher folder becomes its own result. Before, the publisher folder ("DC Comics", "Marvel") was treated as one series and matched to an unrelated title. A folder named like `Scott Pilgrim (2004)` is now searched on ComicVine as "Scott Pilgrim", and the year picks the right volume. Libraries with series folders at the top level scan as before.
- 0c2d22a: Sorting the Library list by Status works again when the interface is in a language other than English.
- 65aa819: Screen readers now announce each page change, read the library, issue, volume and weekly release lists as tables, and say how many results a filter leaves. The browser tab shows the name of the page you are on, a "Skip to content" link jumps past the sidebar, and filter boxes show their focus outline again.
- e50daee: `Comicarr.py maintenance --importdatabase` and `--fixslashes` work again. The import did nothing, and the slash repair stopped with an error.
- e50daee: The app no longer ships the made-up library that developers use, so adding `?mock=1` to the address can't replace your library with sample data.
- 98f35c6: Comic files with a March cover date in the name, like `Series V2015 #012 (March 2016).cbz`, are recognized again when you add a series or rescan it. The "ch" in "March" was read as a manga chapter marker, so the file got chapter 2016 instead of issue 12 and the issue stayed Skipped. The same marker fired on series titles ending in "ch", such as "Scarlet Witch 002", which were parsed as manga chapters in search results and on disk. Short month names ending in "v", like "Nov", no longer read as a volume number either.
- 0c2d22a: One paused or slow NZBGet download no longer holds up every other NZBGet download. Comicarr watched each NZBGet job until it finished before looking at the next one, so a paused job stopped all other finished downloads from being imported. It now checks each job once, then moves on and comes back to it, so a finished download is picked up within a few seconds of its turn.
- 65aa819: Every "are you sure?" question now uses the same dialog, in your theme and language, instead of the browser's own pop-up. Searching for one selected issue on the Wanted page starts right away, without a question.
- 32070a6: OPDS sign-ins now lock out like the web login: after five wrong passwords from one address, the feed refuses that address for five minutes. The web login keeps its own count, so a reading app with an old password can't lock you out of Comicarr. When OPDS is turned off, the feed answers "not enabled" without checking the password.
- 55f7b20: Post-processing no longer crashes on an issue with no cover date, which is common for manga volumes. The file is named with the issue's release or digital date instead, or the series year when the issue has no date at all. 0.66.0 fixed the same crash in the folder matcher; this fixes the step after it.
- 32070a6: Prowlarr sync can now change or remove only the indexers Prowlarr added, the same rule it already followed when adding them. Moving an indexer to a different server through the sync also needs that indexer's API key again, as it does in Settings.
- 65aa819: Success, warning and "in library" messages, sidebar tooltips and keyboard hints are easier to read, most of all in the light theme.
- 32070a6: Logs no longer keep secrets. Comicarr now removes passwords, API keys, tokens, notifier webhook URLs and the database URL from every log line before it is written, so they stay out of `comicarr.log`, Docker logs and the log viewer. The log viewer and log download also hide every configured secret, not only indexer keys. Old log files written before this release still hold whatever they held; rotate them from the log viewer if you plan to share them. A support bundle no longer lists environment variables whose names look like a URL, a database or an auth setting.
- 65aa819: Page transitions and spinners now stay still when your system asks for reduced motion.
- 0c2d22a: Refreshing a series no longer undoes an issue you skipped or ignored. A refresh rebuilds the series' issue list, and an upcoming issue you had skipped came back as Wanted, so Comicarr searched for it anyway. Your Want, Skip and Ignore choices now carry over.
- 0c2d22a: Downloads no longer wait for a restart to finish importing. If post-processing stops partway, for example because the library disk is full or a network share is offline, Comicarr now tries again on its own every so often, waiting longer between each try, and sends the download to Needs you after three tries. A new download for the same release also retries it instead of being skipped as a duplicate. The Retry post-processing button in Activity → In Flight now appears for these downloads whatever client fetched them. Downloads whose torrent client or NZBGet could not be reached while Comicarr was starting are checked again every ten minutes, so they import once the client is back.
- 7645bec: The API key that Comicarr generates at startup when none is set (or the stored one is not 32 characters) now stays the same after a restart. It was not written to `config.ini` when it was generated, so a restart could replace it with a different key and break scripts and apps set up with the first one. A stored key that is still encrypted when Comicarr starts is no longer replaced at startup; the key generated for that run is not saved.
- 65aa819: Settings, series, issue and story arc pages no longer jump sideways when they finish loading, and their "not found" pages all look the same and offer a way back. The Shelf tab lines up with the other Library tabs.
- 65aa819: "Try Again" buttons now show that a retry is running, and the Library page retries without reloading the whole app.

## 0.66.1

### Patch Changes

- af15185: Automatic search now grabs releases whose name has no volume, such as `Scarlet Witch 002 (2024) (Digital)`, for series on their second or later volume. They used to be rejected as "Series volume does not match" because a missing volume was read as v1. The release year now tells the runs apart, so a same-named series from another year is still skipped.

## 0.66.0

### Minor Changes

- fb168ef: The ComicRN and nzbToMylar scripts for SABnzbd and NZBGet are removed, and downloads from a client that still runs one are now imported. The scripts asked Comicarr to import through a request it has not answered since 0.9.0, so they failed on every download, and Completed Download Handling skipped any download it saw one on, which left the files in the client's folder. Completed Download Handling now imports those downloads itself, including a download the client marked as failed only because the script failed. Activity, Health shows a notice once Comicarr sees a download that ran one of the scripts: remove the script from the category in SABnzbd or NZBGet. The files `autoProcessComics.py` and `ComicRN.py` are gone from the `post-processing` folder; the torrent auto-snatch scripts there are unchanged.

### Patch Changes

- a1210be: The Folder Monitor and manual post-processing no longer stop partway through a folder when an issue or chapter has no dates. One issue with an empty release, digital and cover date used to end the whole scan with an error, so nothing else in the folder was imported. Such an issue is now matched without the year check when its series is the only volume of that name in your library. With more than one volume, the file is left for you to import by hand, because there is no date to tell the volumes apart.
- a1210be: Adding or importing a manga from MyAnimeList no longer fails with "The request was invalid" when one of the MangaDex search results has no external links. Berserk was one example. Opening such a manga from MangaDex search also works now.
- 4c6a842: Activity → Needs you now says why an action failed. When Retry, Search again, Import or Stop wanting could not be applied, the message lists each reason with the number of issues it covers, in place of "No rows could be resolved". A batch that worked for only some issues adds the reasons for the rest. The same reasons show on the dashboard's Needs you list, on an issue's page, and in the Import manually dialog.
- fc86796: Settings → Indexers and search now has the Enable RSS switch that the Wanted page's "Backlog checks are off" banner tells you to turn on. Turning it on runs the RSS check right away, unless background acquisition is blocked, and turning it off pauses it. Neither needs a restart.

## 0.65.5

### Patch Changes

- 37cfa70: A Usenet release that failed to download is no longer grabbed again when another indexer offers it under the same name. Failed-download handling knew a failed release only by the ID one indexer gave it, so the next search took the same release from each other indexer in turn. It is now also recognised by its release name for that issue, except with the Blackhole downloader. A failed torrent or DDL download with the same name does not block the Usenet release when Comicarr can tell from the provider stored with it that it was a torrent or DDL download. Other releases of the issue are still tried.

## 0.65.4

### Patch Changes

- c825a12: Metatagging an issue now keeps track of the file when tagging saves it under a new name, as when a `.cbr` becomes a `.cbz`. The stored file name used to be updated only if the following series rescan matched the new file to the series by name; otherwise tagging the issue again failed with "does not exist in the given location".
- 79c9a9e: Ignored publishers survive a Mylar3 config import. The import rewrote `[CV] ignored_publishers` in config.ini as single characters, which switched the filter off.
- 5bb7e7c: GetComics results whose title has no year are now matched on the year shown in the post. An issue of a later-volume series is no longer rejected with "Series year does not match", and a same-named series from another year is no longer grabbed.
- f854999: RSS checks, update checks and the folder monitor now start on the next restart after you turn them on (for the folder monitor, after you set its folder and a scan interval above 0), also when the change is made in `config.ini`. Before, a job that was off at one start stayed paused at every later start, and with RSS the Wanted page kept saying "Backlog checks are off" although RSS was on.
- 8e4f654: Post-processing started by a manual import, the API or a finished download now logs `No matches for <name> ... exiting.` when none of the files match. Before, only a folder scan said so. The reason each file was rejected is still in the Debug log.
- 9fb6ebb: A Usenet or pack release found through Prowlarr that was marked as failed is now skipped on later searches instead of being grabbed again. Its release ID could change with every search, so failed-download handling did not recognise it.
- ea56443: Post-processing a RAR archive (usually a `.cbr`) with metatagging on no longer logs `[AI-ENRICH] Cannot read CBZ ...` as an error. Any other file that cannot be read as a CBZ still does.
- 49119bf: Torrent grabs no longer fail when the download link redirects more than once before reaching a magnet link (for example an indexer manager in front of an indexer proxy). The magnet link is now handed to the download client instead of the release being marked Failed. A first redirect to a relative address or to a name with accented letters, and a redirect to a magnet link written as `MAGNET:`, are handled too. With a watch folder, which only takes .torrent files, a magnet link now fails the grab cleanly instead of crashing it or stalling.

## 0.65.3

### Patch Changes

- f88a223: Manga series whose chapters come in parts (1.1, 1.2, ...) no longer get extra chapters that don't exist. Comicarr now stops placeholder chapters at the series' last chapter on MangaDex instead of at the number of chapter entries it lists, and refreshing such a series removes the extra Skipped or Wanted placeholders it made before. Chapters you have a file for, or that were snatched, are kept.

## 0.65.2

### Patch Changes

- 2f3c9f2: The scheduled DB Updater no longer crashes with `TypeError: 'str' object cannot be interpreted as an integer` when the database stores its last update point as text. It now reads that value and refreshes series as usual.

## 0.65.1

### Patch Changes

- c1fec1d: Adding or refreshing a series no longer fails and leaves it stuck at "Loading". The annual lookup that runs on every add and refresh passed the wrong option name to the ComicVine search and crashed before the series finished loading.
- 035ae6a: Bulk and series tagging now finish the whole batch when one issue can't be tagged. A damaged archive or a leftover temporary folder used to stop the run partway, leaving the remaining issues untagged; the failed issue is now logged and the rest are tagged. Tagging also no longer deletes the original file when the tagged copy can't be placed in the library, such as when the archive can't be read or the copy fails.
- 7e445bf: Background jobs on Activity → Health no longer show "Scheduled run was missed" when Comicarr is busy. A job that starts a little late now runs instead of being skipped.

## 0.65.0

### Minor Changes

- a76f799: See how a manga series is held without opening it. Point at a manga's Have count in the Library list (or tap it) and a small panel shows how many volumes you have, how many chapters sit inside those volumes and how many are separate chapter files, with the same coverage bar as the series page. Pointing at any series title shows a preview with the cover, publisher, year, status, description and latest release date.

## 0.64.1

### Patch Changes

- e18223b: Fix the Library list showing 0% for manga you hold as volumes. A series where every volume is in the library could read 0 / 120, because a refresh reset the count and a rescan only brought it back when it found a new file. A chapter now counts when you have its file or when it sits inside a volume you have, the same as the series page, and Comicarr corrects the stored counts the first time it starts after the upgrade. The list column is now headed Have instead of Issues, since it counts chapters for manga.

## 0.64.0

### Minor Changes

- 12550f0: You can now act on your releases from a phone. On Releases > Mine, each row has a menu with Review releases, Want, Skip, and a link to the issue. Before, phones showed the list with no way to change anything.

### Patch Changes

- cb58ad2: Three API routes that duplicated other routes are removed. A script that called one should switch: `POST /api/metadata/search` to `POST /api/search/comics`, `POST /api/metadata/search/manga` to `POST /api/search/manga` (same request body for both), and `POST /api/ai/chat/stream` to `POST /api/ai/chat/turns/stream`. The Comicarr web app never used the removed routes, so nothing changes there.
- 9744563: Fix searches stopping early when the old Experimental search setting is still on. Comicarr removed Experimental (NZBIndex) search in an earlier release, but a saved setting still put it in the search order, and reaching it ended the whole search for that issue before any provider after it ran. Comicarr now ignores the setting, so every other provider is searched again. Activity > Health still shows the notice that Experimental search is gone; add a Usenet indexer through Prowlarr or as a Newznab provider instead.

## 0.63.0

### Minor Changes

- 32a4226: Activity → Needs you now lists problems that stop work for the whole library: a scheduled job whose last run failed, no indexer, no download client, and no Comic Vine API key. Each has a link to fix it, so the page no longer says "Nothing needs your attention" while the RSS check fails every run. Run now on a job now tells you whether that run finished or failed, and a long job error can be opened in full on the Health tab and on Needs you.

### Patch Changes

- 18eb85d: Screen reader and voice control users hear the same words they see on issue status badges, the series filter chips (All, Have, Wanted) and the dashboard's In flight line. The test suite now runs an automated accessibility check (WCAG 2.2 AA) on the main pages in light, dark and phone layouts.
- 56047d7: A GetComics TPB download whose page lists its parts under a "TPBs" heading no longer fails. Comicarr now queues each listed part along with the main link, as it was meant to.
- 764238f: Activity → Health no longer makes a partly failed job look like a success. When a search, RSS check, import or library refresh had some failures, or a connection did not answer, the job shows a warning with the counts (for example "1 grabbed of 3 searched, 2 failed"). A job that reports nothing now says so instead of "Finished without errors". Releases stops waiting after 30 seconds and shows an error with Retry instead of loading forever, and the page heading names the week you are looking at.
- 9777196: An issue's page now offers the next step that fits it: Search now for a wanted or failed issue, and Mark wanted for a skipped one. Its Details column lists only what is known (release date, file, size) instead of empty rows. Adding a story arc from arc search works again; it used to fail every time. Muted text in light mode is a little darker so it meets WCAG AA contrast on every surface, and the API key copy button has a name screen readers can announce.
- 5892115: `Comicarr.py maintenance --exportjson` writes the series list to the JSON file again. It used to stop with a "bytes-like object is required" error before writing anything.
- 89f43e0: Manga searches on Usenet indexers are faster. Alternate titles with no Latin letters, such as Japanese, Chinese or Persian titles, are no longer searched there, because Usenet posts name manga in Latin script. The series' own name is always searched, and torrent indexers still search every alternate title.
- 09df48a: Sending an RSS torrent to uTorrent no longer fails when the magnet link carries its hash in the 32-character base32 form.
- 32a4226: With no Comic Vine API key, Add a series now points to Settings → Sources and keys, and its button opens that page. It no longer says it searched Comic Vine and Metron when no search ran. Story arc search says the same.
- dedafba: One Wanted issue that hits an error during a search scan no longer ends the whole scan. Comicarr logs that issue and goes on to the next one.
- 32a4226: Settings no longer changes a value behind your back. A search interval, RSS check interval, database update interval, search delay or AI requests-per-minute below its minimum is now refused with a message under the field, instead of being saved as the minimum while the page said "Saved". Each of those fields shows its minimum. Settings also refuses unknown MangaDex language codes or content ratings, and turning on Discord without a webhook URL.
- 606a7d3: Setup is easier to get right. Add a series shows a visible Search button, and warns next to the search box when comic search has no Comic Vine API key, with a link to add one. The completed downloads folder the Folder Monitor watches can now be set in Settings → Download clients instead of only in config.ini. Indexers and Prowlarr are at the top of Indexers and search, above the pacing and quality settings. When the Mylar3 import can't find the folder you entered, it names that path, says whether it looked inside the Docker container, and links to the volume example.
- b6e05a1: Several small fixes from an outside walkthrough. Clicking a Settings section right after the page loads always opens it now. The log level picker shows its name (Info, Debug) instead of a number. A mistyped or old link shows a "This page doesn't exist" page with the address you tried, instead of quietly opening the dashboard. Reloading Search on Manga stays on Manga. Library filters ignore spaces at the ends of what you type. The Blackhole folder and Watch folder download clients can be set up in Settings → Download clients. The SABnzbd Test button works right after saving, without a reload. A failed settings save shows one error, not two. A missing series shows a friendly not-found page, and the Releases page no longer names an internal data source when the release calendar is down.
- 79c0948: Story arcs imported from Mylar3, or added from search, no longer vanish from the Story Arcs page, and Want all now counts their issues. Searching for a wanted story arc issue no longer adds an empty arc row each time; the upgrade removes the empty rows earlier searches left behind. Story arc search results you don't have yet show Add Arc again instead of a disabled Added button.
- 51101e5: Send to Reading List now works for a new pull-list download when the series has both an issue and an annual with the same number. Before, Comicarr hit an error and added neither.

## 0.62.0

### Minor Changes

- 2165179: Library and import folders are now set in one place: Settings, Folders and naming. The library folder, manga library folder, comic and manga folders to scan, and the import folder can all be changed there; each must be a full path to a folder that exists, and the import folder cannot sit inside, or contain, a library or download folder. Import now scans the library folder when no separate comic folder is set, so the dashboard and Import agree on where your comics are. Manga scans fall back to the manga library folder only, never the comic one.
- 039cbc6: The dashboard now says a download client or indexer is ready only after it has answered a connection check. Before, "Ready to download" and "indexers responding" only meant the settings were filled in, so an unreachable SABnzbd could show as ready. A failed check now shows its reason with a link to fix it, and Comicarr checks again right after you save client or indexer settings. Each Newznab and Torznab indexer has its own Test button in Settings, and adding an indexer switches its group on, so a new indexer is never saved unused.

### Patch Changes

- 042edb0: Running Comicarr in maintenance mode with `--update` now updates it. Before, the update step failed every time and Comicarr restarted on the same version, logging "Comicarr failed to update".
- f0b5a05: Manga chapter searches for chapters 1 to 99 are much faster. Each "c002" and "chapter 002" query now runs once per indexer as written, instead of being repeated with extra issue numbers tacked on (such as "c002 02") that never match anything.
- 6c2596b: MangaDex lookups work again when the ComicVine User-Agent in Settings is set to a browser string. MangaDex, MyAnimeList and MangaUpdates now always identify as Comicarr, so MangaDex no longer answers with a bot check page and the error "Expecting value: line 1 column 1".
- 0b8e41c: Releases fills the week from Metron when Walksoftly is down and a Metron login is set in Settings. ComicVine stays the last fallback, since it often lists almost nothing for the current week. When no source has the week, Releases now says why for each source (unreachable, not set up, or nothing listed yet) instead of only saying the list is empty.
- 36bdc8a: Torrent searches are no longer blocked with "the download directory is not reachable" when your torrent client's save folder only exists on the client's side, as it often does in Docker. Comicarr now checks the folder it actually reads, the Folder Monitor folder when that is on. When it can't tell, Settings shows the path as unknown instead of not ready.

## 0.61.0

### Minor Changes

- 50a97bb: Manga series now show volumes and chapters side by side, so you can own volumes 1–20 as books and later chapters as single files.
  
  - A new **Volumes** tab lists every volume, the chapters it holds, and its file.
  - On the **Chapters** tab, a chapter inside a volume you have reads **Covered · in vol N**, separate from a chapter you have as its own file. A new "In a volume" filter lists them, and a Vol column shows each chapter's volume.
  - A coverage bar above the tabs runs from chapter 1 to the latest. It shows what you have, what's missing before your latest chapter, and what's wanted.
  - MangaDex lists the chapters of only some volumes. For long series, many volumes have no chapter list. Comicarr now estimates those ranges from the volumes around them and marks them "estimated". A volume you have covers the chapters in its estimated range, and automatic search skips them. If an estimate is off, set the chapter that volume ends at, and the volumes around it adjust.
  - In the default blended search mode, a missing chapter that falls inside a released volume is now left to that volume, including volumes with an estimated range. Before, chapters MangaDex files under no volume were searched one by one.
- 6130327: You can now record the print copies you own. Turn on **Track print copies** in Settings → Interface. It is off by default.
  
  - Each issue on a series page, and each volume on a manga series' Volumes tab, gets a shelf mark. Click it to add a copy and note its variant, grade, what you paid, where you keep it, and anything else. Two covers of the same issue are two copies.
  - Select several issues and choose **Mark on shelf** to add a whole run at once. A **Not on shelf** filter then shows the gaps.
  - A new **Shelf** tab in the Library lists every copy. Search it by series, variant, storage or notes, see the total you paid, and export the list as CSV.
  - Copies stay on your shelf when you remove a series, and attach to it again if you add it back.
  
  The shelf is a record only. It never changes an issue's status or what Comicarr searches for and downloads.

### Patch Changes

- 6234e92: "Import" on "A finished download was not found on disk" works now. These rows never saved where your usenet client put the download, so Import, and Import all, always failed with "No rows could be resolved". Comicarr now records the folder it expected. For rows already waiting, Import looks for the job by name in your SABnzbd or NZBGet folder and check folder. Fix the folder mapping between Comicarr and your client first, then Import picks them up.
- ce2ed1b: Adding a manga series no longer creates a second, empty folder next to the one you already have. If your manga library has a folder named just for the title, such as "One Piece", Comicarr now uses it instead of creating "One Piece (1997)" beside it. If the formatted folder already exists, it is still used. To merge folders that were already doubled, change the series folder from its page and choose to move the files.
- cebed9c: A manga volume file found by a library scan or a series rescan is now recorded as a volume, the same way a downloaded volume is. Before, a scan marked each chapter in that volume as its own download, so automatic search kept looking for the volume you already had. A volume file was also skipped completely when MangaDex lists no chapters for that volume, which happens for many long series.
  
  After your next rescan, the chapters inside a volume you own show as Covered, and the series' Have count includes them.
- d4ab638: An RSS feed entry whose title is wrapped in square brackets, such as `[Series, Tome 1 - Title.cbz]`, no longer stops the RSS check. Before, one such entry ended every run with "list index out of range", so RSS grabbed nothing while it stayed in the feed. Comicarr now reads the title inside the brackets, skips any title it still can't read, and logs the cause when a scheduled job fails.
- 92a7e65: Two crashes in ComicVine refreshes are fixed:
  - With the ComicVine-only setting (`cv_only`) switched off, refreshing a series' issue list no longer fails.
  - Writing `series.json` for a series with no known start year no longer stops the refresh. If you have set a corrected year for that series, it is used. Otherwise Comicarr skips the file for that series and logs a warning.

## 0.60.0

### Minor Changes

- 86facca: Removed four integrations that only worked through hand-edited `config.ini` settings and whose sites no longer work: the 32P torrent tracker, Experimental NZB search through NZBIndex, series data from the Grand Comics Database, and the PreviewsWorld pull-list scraper. If your install still had 32P, Experimental search or the Grand Comics Database switched on, Activity → Health now shows a row saying so. Series added from the Grand Comics Database no longer refresh; add them again from ComicVine to keep them up to date.
- 284bd52: The web UI is now available in Arabic, and it lays itself out right to left when an Arabic (or other right-to-left) language is active: the sidebar moves to the right, spacing and alignment mirror, menus and tooltips open toward the reading direction, and arrows point the way the text flows. Comicarr opens in Arabic when your browser's preferred language is Arabic, and you can switch languages from the Language picker in the account menu. Some messages written by the server, such as the reasons shown under Needs you, are still in English for now.
- 1643893: The web UI is now available in Brazilian Portuguese. Comicarr opens in Portuguese when your browser's preferred language is Portuguese, and you can switch languages from the Language picker in the account menu. The choice is saved per browser. Some messages written by the server, such as the reasons shown under Needs you, are still in English for now.
- de8641a: The web UI is now available in French. Comicarr opens in French when your browser's preferred language is French, and you can switch languages from the Language picker in the account menu. The choice is saved per browser. Some messages written by the server, such as the reasons shown under Needs you, are still in English for now.
- 9154044: The web UI is now available in German. Comicarr opens in German when your browser's preferred language is German, and you can switch languages from the Language picker in the account menu. The choice is saved per browser. Some messages written by the server, such as the reasons shown under Needs you, are still in English for now.
- 4703ce4: The web UI is now available in Simplified Chinese. Comicarr opens in Simplified Chinese when your browser's preferred language is Chinese, and you can switch languages from the Language picker in the account menu. The choice is saved per browser. Some messages written by the server, such as the reasons shown under Needs you, are still in English for now.
- 8be058d: The web UI is now available in Spanish. Comicarr opens in Spanish when your browser's preferred language is Spanish, and you can switch between English and Spanish from the Language picker in the account menu. The choice is saved per browser, so people sharing one Comicarr can each use their own language. Some messages written by the server, such as the reasons shown under Needs you, are still in English for now.

### Patch Changes

- aa3b923: Comicarr now writes comic tags itself instead of running the bundled ComicTagger. Your tagging settings stay the same: ComicRack (`ComicInfo.xml`) and Comic Book Lover tags, CBR to CBZ conversion, the overwrite setting and the volume options all work as before, and the tags still come from ComicVine.
  
  What changes:
  - A CBZ that already has tags, with overwriting off, is now left as it is and placed normally. Before, it was reported as a tagging failure.
  - When overwriting is on, fields Comicarr does not manage, such as a GTIN or a translator credit, are now kept instead of dropped.
  - The Notes field now reads "Tagged by Comicarr". It still ends with `[Issue ID 12345]` (or `[CVDB12345]`), so other library tools can still find the ComicVine issue.
  - Comicarr no longer creates a `.ComicTagger` folder in your home directory. The old `cmtagger_path` and `ct_settingspath` settings are ignored.
- 67b1ecc: Deluge now connects through the maintained `deluge-client` package instead of an old bundled copy. Nothing changes in your settings.
- 6137f22: Searches now run when Prowlarr's **Include Usenet indexers** is your only search source. Before, Auto-Search, forced searches and the RSS check logged "There are no search providers enabled" and searched nothing, even though Activity → Health showed a working route, unless at least one Newznab indexer was also turned on. You can now turn your Newznab indexers off and search them through Prowlarr alone. The RSS check still has nothing to match for Prowlarr, because Prowlarr has no RSS feed; its results come from the regular searches.
- e6a79b2: qBittorrent now connects through the maintained `qbittorrent-api` library instead of an old bundled copy. Nothing changes in your settings. If qBittorrent refuses the login because of too many failed attempts, Comicarr now reports a login failure instead of a generic connection error.
- 2b43980: rTorrent now connects through a small client built into Comicarr instead of an old bundled library. Your settings stay the same: HTTP, HTTPS, SCGI and ruTorrent's HTTPRPC URLs all still work, with basic or digest login.
  
  Two fixes come with it:
  - If rTorrent can't be reached, the download monitor now reports it as unreachable instead of stopping.
  - A magnet whose details are still loading is no longer reported as a failed send.
- d4ce2fa: Sending a torrent to a seedbox over SFTP now gives up after three failed uploads instead of retrying forever, and logs an error when the `paramiko` package it needs is missing. A torrent that had not finished writing no longer crashes the upload.
- f35d00f: In the library table, a series that could not be loaded from its metadata provider now reads "Error". It read "error", in lowercase, before. "Error" on a series and "Covered" on a manga chapter are now part of the translated status vocabulary, so they follow your language once a translation for it exists.
- 83a13a6: Transmission now connects through the maintained `transmission-rpc` package instead of an old bundled copy. A Transmission host entered as `http://host:9091` with no path now reaches the standard `/transmission/rpc` endpoint. Torrent files are sent to Transmission directly, so Transmission no longer has to see Comicarr's folders to add them.

## 0.59.0

### Minor Changes

- e67789e: Dates, times and numbers in the web UI now follow your browser's regional format instead of always using US format. With a browser set to English (UK), for example, release days and timestamps read day-first with a 24-hour clock. This is the groundwork for translating Comicarr: when a translation is available, the account menu offers a Language picker and Comicarr opens in your browser's language.

### Patch Changes

- 3b1802c: Files with a four-digit chapter or issue number below 1900, such as "One Piece 1195.cbz", import as that number again. The filename reader took the number for a year, fell back to issue 1, and could import the file over the first chapter of the series. Numbers from 1900 on are still read as years when they look like one, so "Action Comics 1050 (2023)" is unchanged.

## 0.58.2

### Patch Changes

- 91bcc52: Downloaded manga chapters get imported again. Manga series saved their name in a different format from comics, so the folder check never matched a finished chapter to its series, and every manga download sat in your downloads folder as Snatched. New chapters added by the MangaDex check were also missing the number the folder check matches on. Both are fixed. Chapters already waiting are picked up on the next folder check. If a recently added chapter still is not, refresh its series once.

## 0.58.1

### Patch Changes

- cd3cfda: **Only my library** on Releases no longer goes blank when the comics pull list for the week isn't available. It now also lists your series' own release dates for the week, and says so when the pull list is missing. Your manga chapters that MangaUpdates lists this week now show there too.
- 320c4b8: The "Comicarr updated" dialog and the release notes archive now show a change's sub-points as a list instead of running them together into one paragraph.

## 0.58.0

### Minor Changes

- 48e4557: Releases now shows this week's manga, manhwa and manhua alongside comics, so you can find new series to add as well as track your own. They come from MangaUpdates, need MangaDex or MyAnimeList turned on, and fill in about a minute after you first open the page.
  
  - Mine and Industry are now one list. Turn on **Only my library** for the old Mine view, with Needs you, In progress, Downloaded, Coming up and Search wanted.
  - Format chips (All, Comics, Manga, Manhwa, Manhua) narrow the list. Manga formats also get a day strip, because they come out every day of the week.
  - **Popular only** (on by default) keeps manga to MangaUpdates' weekly top 500 plus your own series. Turn it off to see every release, about 1,500 series a week.
  - Every row shows its cover when one is available. **Add** on a manga row finds the series on MangaDex or MyAnimeList so you can confirm the match before it is added.
  - With Only my library off, your own releases still show even when the comics pull source is down.

## 0.57.2

### Patch Changes

- f1eefd6: Retrying a download your torrent or usenet client rejected now actually tries that release again. When the client refused a submission, Comicarr also marked the release itself as a bad download, so every retry found the same release, skipped it as "known bad", and reported no match. Retry from Needs you now clears that mark for the issue and indexer first. Downloads that failed for other reasons keep their mark.

## 0.57.1

### Patch Changes

- 79a1b81: Needs you no longer blames your settings for downloads it can't identify. Records that never saved which release they were, mostly left over from older versions, used to sit under "Post-processing is misconfigured" with a settings link that couldn't clear them. They now show as "Old downloads with no release name", and you can search again or stop wanting them from there.
- 7732c2c: New issues of the series you follow get added from the weekly pull list again. One followed series with missing publication details (for example a series whose metadata never finished loading) made every pull-list check fail with "argument of type 'NoneType' is not iterable", so new issues such as this week's releases never appeared or got searched. That series is now skipped and the rest are matched as normal.
- 354c622: RSS checks pick up new releases from Prowlarr indexers again. Comicarr asked each Prowlarr indexer for an `/rss` page that Prowlarr doesn't have. Prowlarr answered with its own web page, so every pass logged "0 entries indexed" and never tried the indexer's API. Comicarr now notices when a response isn't a feed and uses the API instead. A GetComics post in an unexpected layout no longer stops the RSS check before it looks for your wanted issues.

## 0.57.0

### Minor Changes

- 2036d98: A fresh install now shows a "Finish setting up" checklist in Needs you on the dashboard. It lists the four steps to a first download: library folder, ComicVine API key, indexer, and download client. Each step shows whether it's done, and if not, gives one button that opens the right setting. The checklist goes away once you've added a series and every step is done. The "Start fresh" welcome screen lists the same four steps instead of saying none are required. You can now choose the library folder in Settings, General, instead of editing config.ini, and Comicarr refuses a folder that doesn't exist on the server.
- 38a99b6: When Comicarr has no indexer or no download client, every screen now says so instead of showing progress that can't happen. The dashboard's Needs you lists each missing step with a button that opens the right settings page, rather than "Nothing needs you". System health reads "Search paused: no indexer" instead of "Search running". On Releases, issues that are out show "Can't search" under Needs you instead of "Searching", and upcoming ones say "search paused". Wanted shows "Search paused" instead of "Queued". Both pages show one banner with the fix. On a series page, the main button becomes "Add an indexer to search". Everything goes back to normal as soon as an indexer and a client are set up.
- 5c3763f: "Wanted" now means the same thing everywhere. Before, the dashboard counted every gap as wanted, the series page counted Skipped issues as missing, and only the Wanted page counted what Comicarr would actually search for. Now the series page splits gaps into Wanted and Not wanted chips, the progress bar and "Search N wanted" button count only wanted issues, and the dashboard's Most wanted ranks series by the same count as the Wanted page. A not-wanted issue has a Want button on its row. Issues marked Skipped or Ignored, including ones carried over from Mylar, are no longer picked up by "Search missing" or automatic search; mark them Wanted to search for them again.

### Patch Changes

- e635a92: Deluge works again on the Docker image and any Python 3.12+ install. Before this fix, Test in Settings and every Deluge handoff failed with "module 'ssl' has no attribute 'wrap_socket'". The connection now requires TLS 1.2 or newer.

## 0.56.1

### Patch Changes

- 88e8de4: Activity → Health no longer shows the hourly Connection check as failing on every install; the check worked, but the job crashed while saving its one-line result. The dashboard's Recently added panel now shows your newest series instead of "No series yet", and Most wanted no longer says "Every series is complete" on an empty library or when only paused series have gaps. Settings and Settings → About now show where this install keeps its config file, data folder and Python version, instead of /config/config.ini on every install. On the Releases page, Review releases no longer appears on a release whose issue isn't in your library yet, where it did nothing. The sign-in screen shows this server's address instead of the placeholder "HOME.LAN", and the first-run setup screen loads its theme and logo again. Release notes in Settings → About and What's new show bold text and code as formatting instead of raw asterisks and backticks.

## 0.56.0

### Minor Changes

- daddbfb: Prowlarr search can now include your Usenet indexers. Turn on **Include Usenet indexers** under Settings → Search → Prowlarr, and NZB results come from a provider named Prowlarr (Usenet) and go to your Usenet download client, so Prowlarr counts Comicarr's searches toward each indexer's limits. Results grabbed through Prowlarr, torrent or Usenet, are now told apart correctly in your download history: before this, every Prowlarr result shared one ID.
- daddbfb: You can now set the order Comicarr searches your providers in, under Settings → Search → Search order. The new order applies from the next search, including issues already on your Wanted list, and a series with its own provider order keeps it. Installs with more than ten providers also stop searching them out of order (the eleventh and later ones were searched before the third).

## 0.55.0

### Minor Changes

- 27af866: Prowlarr can now sync its Usenet and torrent indexers into Comicarr. In Prowlarr, add Comicarr under Settings → Apps as a **Mylar** application with Comicarr's URL and API key (Settings → API). Prowlarr adds, updates and removes its indexers in Settings → Search as Newznab and Torznab entries named "… (Prowlarr)" with the Comics categories, and turns on Newznab or Torznab search if it was off (torrent indexers still need torrent search and a torrent client). Indexers you added yourself are left alone.

### Patch Changes

- 4b6f096: Creating your account on first run now takes you straight to the sign-in page. The setup screen used to wait a minute for a restart that never happened and then say "Server restart timed out". Stopping the container (`docker stop`, or an update in Unraid or Portainer) also no longer stalls until Docker force-kills Comicarr when it happens while the weekly pull-list check is waiting to retry a pull-list source that is down.
- dce7921: Import no longer matches two series just because they share a generic word. Words like "Magazine", "Comics" and "The" now count only when nothing else tells the names apart, so `Wizard Magazine 090.cbz` is no longer suggested or auto-imported as MAD Magazine. These words never raise a match score, so series that matched before still match, at the same or a lower confidence.
- 1b4b920: OPDS reader apps (Panels, Chunky, KyBook and others) can open Recent Additions again when your download history includes a series you have since deleted or an issue whose file is gone; that feed used to fail outright. Recent Additions now lists each issue once even if it was downloaded more than once, and one corrupt archive no longer stops its whole series from loading in the reader.
- d4c3255: At log level 2 (Debug), a search now says exactly what it did. Each provider request logs a `[SEARCH-QUERY]` line with the series and issue IDs, the provider name, the query text, and how many results came back. Each batch of results logs an `[EVALUATION]` summary, and each release gets a line with its verdict and reason code, such as `reason=rejected.series_mismatch`. Search the Logs page for `issue=<IssueID>` or `reason=` to see why an issue was not grabbed. These lines never include provider URLs or API keys, and searching works the same at every log level.
- 74fa3c2: The bar that appears when you select issues on Wanted and Releases now follows your light or dark theme instead of always showing bright blue. Success ticks and "Owned"/"Wanted" labels in the import match dialog, AI settings and story-arc generator now use the same status colours as the rest of the app in both themes.

## 0.54.0

### Minor Changes

- 2531486: A downloaded manga volume is now owned as a volume. The chapters it contains show as Covered on the series page instead of one chapter showing Downloaded, and manga RSS stops searching for a volume you already have or have just grabbed.

### Patch Changes

- 41a1f0d: A story-arc file moved into its arc folder is no longer lost track of when Comicarr restarts mid-way: on startup the arc issue is marked Downloaded from where the file landed. One-off story-arc downloads also no longer fail with a `ComicVersion` error while labelling the file.
- fe27018: A refresh that cannot reach the metadata provider no longer renames a series that has no folder set to "Comic ID: <id>" (and then "Fetch failed…" with a failed-add entry in Activity), and no longer un-pauses it. The series keeps its name and status, and the next refresh tries again.
- c675751: Grabs for recent ComicVine issues (IssueID 900000 and up) no longer show up twice after a restart. Comicarr used to mistake those issues for one-off downloads and track the same grab under two names.
- 29bba74: Grabbing a manga volume now shows up in download history as Snatched. Before, recording the grab failed with an error after the release had already gone to the download client.
- aac3ddc: Adding a MangaDex series that is already in your library under its MyAnimeList id now says it is already there and points to that series, for the Add button and for AI agents using `add_series`. Before, the add reported success and then quietly did nothing.
- a492105: When MangaDex can't be reached, manga search now says so instead of showing an empty "no results" list, both in the app and for AI agents using `find_series` (which now get a retryable "provider unavailable" answer). This also covers searches that fall back to MangaDex after MyAnimeList fails.
- 2f8af85: A series you add right as Comicarr finishes its previous batch of adds now always gets added. Before, it could sit in the queue until the next time you added something.
- ffe472c: Importing from Mylar3 no longer turns settings left unset in Mylar3 into the literal value "None". Unset passwords and API keys stay empty instead of becoming a stored password of "None", and the web login no longer accepts "None" as the password. The import also stops copying Mylar3's own config version, so the first restart after an import no longer turns a 1-minute search delay into 1 hour or switches update checks back on.
- 6c92bad: A failed NZBGet download now records what NZBGet says went wrong (par repair, unpack, or missing articles), so a failure reads `download_failed_researching:par` instead of the same reason for every case.
- 9f8616e: When annuals are on, a series refresh now gives each newly found annual its Wanted or Skipped status from the annual's own release date. Before, new annuals kept no status and a stray annual entry could appear under one of the series' issues.
- 6a3e831: Adding a comic series that fails to load from ComicVine now shows up as a failed add in Activity. Before, the add quietly left a "Fetch failed, try refreshing." series in your library with nothing in Activity to explain it. That series still stays so you can retry the add.
- 55d363a: On PostgreSQL and MySQL, grabbing a release larger than 2 GiB (common for packs) no longer fails when its size is recorded. The upgrade widens the stored size column; SQLite installs are unaffected.
- fdf7179: Updates the HTML parsing library Comicarr uses to read provider pages (Soup Sieve 4.1.1), closing four reported denial-of-service flaws where a crafted page could stall parsing. Source installs now need Python 3.11.5 or newer; the Docker image is unaffected.

## 0.53.0

### Minor Changes

- 4ecd4fd: AI agents connected over MCP can now see what Comicarr has been doing: the Activity timeline for everything or for one series or issue (`list_activity`), what is searching, downloading or post-processing and what is stuck (`list_in_flight`), what Needs attention and which actions would clear it (`list_attention`), download history (`list_download_history`) and the direct-download queue (`list_download_queue`). Download folders, links and hashes are left out.
- 43fcb83: With MCP writes allowed, AI agents can now add a series by its ComicVine, Metron, MangaDex or MyAnimeList id, optionally marking every issue Wanted, and refresh a series' metadata. Adding a series that is already in your library just returns it. Both run in the background like the same actions in the app, and Activity shows "via MCP" beside them.
- c048e57: Comicarr can now serve AI agents over MCP at `/mcp`. It is off by default: set `mcp_enabled = True` in the `[MCP]` section of `config.ini` to turn it on. Agents sign in with your existing API key, sent as `Authorization: Bearer <key>` or `X-Api-Key`, and five wrong keys lock that address out for five minutes, as on the login page. This first version has one read-only tool, `list_series`, which lists your library by name, kind and status.
- f743601: AI agents connected over MCP can now read more of your library: one series with its folder, issue counts and next announced issue (`get_series`), a series' issues filtered by state (`list_issues`), what is Wanted, issue by issue or grouped by series (`list_wanted`), and why an issue is not here yet, with what its last search found and rejected (`get_issue_story`). These are read-only and work with MCP writes off.
- fc37bd6: With MCP writes allowed, AI agents can now unstick work: retry post-processing of a finished download, retry, search again for or stop wanting a needs-attention item, and cancel a queued search or download. Agents never pass a folder path. A retry waits its turn while post-processing is busy and refuses during acquisition maintenance.
- 47e9ba6: With MCP writes allowed, AI agents can now start searches: one Wanted issue, every Wanted issue of a series, or a retry of a search run that stalled before it reached a worker. The agent's own approval prompt is the confirmation. No search starts while acquisition maintenance is running. Searches an agent starts show in Activity with "via MCP" beside them.
- 4089312: Settings → System → Agents (MCP) turns the MCP server and its write tools on and off, with no restart, and shows the endpoint URL to copy into your agent. When MCP is on, Settings → Sources and keys warns that regenerating the API key disconnects every connected agent.
- bae9112: AI agents connected over MCP can now make changes, once you allow it. Set `mcp_write_enabled = True` in the `[MCP]` section of `config.ini` and agents can mark an issue or annual Wanted or Skipped, and pause or resume automatic searching for a series. While it is off, agents don't see these tools at all. Every change an agent makes shows in Activity with "via MCP" beside it.
- d619044: AI agents connected over MCP can now see this week's releases (or another week's) and which series you follow (`get_weekly_releases`), check whether Comicarr can search and download, with each route, indexer, client check and background job (`get_system_health`, which never includes passwords or API keys), look a series up on ComicVine, Metron, MyAnimeList or MangaDex before adding it (`find_series`), and follow a search run's progress (`get_search_run`).

### Patch Changes

- 76247a4: **Settings → System → Agents (MCP)** now links to the new [Connect an agent (MCP)](https://comicarr.com/docs/api/mcp) guide, which has setup steps for Claude Code, VS Code, Cursor and Codex.

## 0.52.0

### Minor Changes

- 8ec2eaf: Two story-arc features are now deprecated: downloading an arc issue whose series is not in your library straight into the arc folder, and matching files from a manual folder scan to an arc when their series is not in your library. Both still work, and neither is removed before 1.0.0. Use **Add what's missing** on the story arc instead: it adds the arc's series to your library and marks just the issues the arc needs as Wanted, so they download, import and copy to the arc folder the normal way. If your install uses either feature, Comicarr logs one warning for it at startup. Details are on the [Deprecations page](https://comicarr.com/docs/deprecations).

### Patch Changes

- 16b91a5: Activity → Health now lists any deprecated feature your install still uses, with what to use instead, the earliest release that may remove it, and a link to the details. Installs that use none see nothing new.
- 1d7d2b5: Importing a Mylar3 library now works when Comicarr runs on PostgreSQL or MySQL. Before, the import wrote to a SQLite file beside the install instead of your configured database, so it reported success and your library stayed empty. The automatic pre-import backup still runs only on SQLite; back up a PostgreSQL or MySQL database with `pg_dump` or `mysqldump` before importing.
- 16fab61: Restarting Comicarr no longer marks open NZBGet downloads as gone and blocklists them. Comicarr saved NZBGet's job ID as text but NZBGet reports it as a number, so the restart check never found the job. It now matches the job, and a download that is still running is picked up from NZBGet's queue instead of only its history, so monitoring resumes where it left off.
- 117107c: The SABnzbd connection check in Settings and Activity → Health now says "SABnzbd rejected the API key" when the key is wrong. Before, SABnzbd 5's answer to a wrong key was read as a success, so the check showed Reachable while every grab sent to SABnzbd was refused.
- 416161d: Library scans no longer show raw error text in the browser. A series that fails during a comic or manga scan, or during import from the scan results, now shows a short message pointing you to the server log, and the log keeps the full error and traceback.

## 0.51.0

### Minor Changes

- d789af4: Activity has a new Health tab. It lists every background job with when it last ran, when it runs next, and whether its last run worked, with a Run now button for the jobs that can be started early. Below that, Connections shows whether your download clients and indexers are ready. The tab shows how many jobs are failing so a broken job is visible from anywhere in Activity. On phones, page tabs now scroll sideways instead of wrapping.
- 7d8fb4c: The dashboard now groups what needs you by cause, and splits downloads into moving and stuck.
  
  - Each row under Needs you is one problem, with every series it affects. For example, "Post-processing is misconfigured" lists all 23 affected issues once, with a button that opens the setting that fixes them. "Retry all 12" retries every issue with that cause in one go. Causes past the first three fold into one line that says how many series and issues remain.
  - The Downloads panel shows how many downloads are moving now and how many haven't changed in over 7 days, with a bar that shows the split.
- 4b7d4d3: Settings → Download clients now shows one card for each kind of client Comicarr sends releases to: your usenet client, your torrent client and direct downloads. Each card shows the client, its server, and whether Comicarr last reached it, with a switch to stop sending that kind of release without losing its settings. Expand a card to change the client or edit its connection, then **Test connection** after saving. NZBGet, qBittorrent, Deluge and Transmission can now be set up here instead of in `config.ini`, including qBittorrent's per-library category and save-path routes. **Add client** turns on a kind you don't use yet. When you change a client's server address, Comicarr asks for its password again, so a saved password is never sent to a new server.
- f37acd5: Activity > Health now answers "is it working?" in more detail.
  
  - Each background job says what its last run did, such as "1 grabbed of 40 searched", "Nothing to import" or "202 series up to date", instead of only "Finished without errors".
  - Connections lists each download client, your indexers as one row, and ComicVine, Metron and MangaDex. Each one shows how long it took to answer and when it was last checked.
  - A Test button checks one connection on the spot, and Test all checks every indexer. A new Connection check job also checks everything once an hour. A check only asks a question, so a failed check never pauses an indexer.
- f0629a2: Import now splits the review queue into **Needs a pick**, **Confident** and **Ignored** tabs, each with its count, and has a filter box. Clicking a group opens a pick panel beside the table. It lists the series the files could be, each scored the same way the inbox scan scores it and marked as in your library or not. When your library has no close match, it also searches ComicVine or MangaDex. The panel says why the group stopped for you: two series share the title, the best guess fell under your auto-import bar, or the files name more than one year. It also shows each file's size and when the files were found, and lets you edit issue numbers in place. **Import as …** settles the group; for a series that isn't in your library yet, it adds the series first.
  
  When you match an inbox folder, Comicarr remembers the series you picked, and new files that later land in that same folder import as that series. Groups that clear your auto-import bar but didn't import on their own wait under Confident, and **Import N confident matches** in the header imports all of them at once. This release adds a database migration for the remembered folder picks.
- a995a4c: The issue page now shows what its last search actually saw. "What happened" says how many results came back, how many were rejected and why (wrong issue, wrong series, too small and so on), and the Details panel lists the acceptable candidates with the one Comicarr chose, the rejected ones on request, how many times each step ran, and the log lines that mention the issue with a link to the full log. When a finished download couldn't be found, **Import manually** on the issue page and in Needs you lets you point Comicarr at the folder and file so it can import it. The search history is kept per issue and replaced by each new search; it starts filling in after you upgrade.
- be119cc: An issue's page now tells its story. "What happened" lists every search, grab, download and import for that issue, oldest first, in plain sentences. When the issue is in Needs you, the page names the likely cause, links to the setting that usually fixes it, and puts Retry and Search again next to the title. The title now reads as the series and number, such as "Absolute Flash #18", with the issue's own name underneath.
- f051867: Releases now groups your week by release day. Mine shows each issue or chapter under its day with its publisher, comic or manga label, and where it stands, and tabs for Needs you, In progress, Downloaded, and Coming up. Issues with an open Needs attention problem say so in the row. The week picker in the header now steps both Mine and Industry through past and future weeks, and Industry gains a Publisher filter.
- 373e8a5: Releases now shows where each of this week's downloads stands. A release that's downloading shows a progress bar and its percentage when the client is SABnzbd, NZBGet or qBittorrent. Other clients still show "Downloading" without a percentage. Once the file is with Comicarr, the row says "Importing". Downloaded releases say when they landed, for example "2h ago", "yesterday" or "Tue 21:40". When a release needs you and its cause has a one-click fix, such as **Open post-processing**, the button sits on the row. "See why" now opens the issue's own page instead of the series.
- db926d0: The sign-in page can show a wall of your own covers behind the sign-in card. Turn it on in Settings > Interface with "Cover wall on sign-in". It is off by default because anyone who can reach the sign-in page sees the covers. Series rated Mature, Adult or explicit are never shown, and the wall mixes comics and manga.
  
  The sign-in card is simpler and no longer shows the Comicarr version. It has a "Keep me signed in" box, ticked by default. Ticked, you stay signed in for your login timeout, as before. Unticked, the sign-in ends when you close the browser and lasts at most 12 hours. The "forgot password" and "sso" links, which did nothing, are gone.
- fd0e69c: Comicarr has a new look. Every main screen was redesigned around a calmer, denser layout that works the same in light and dark mode.
  
  - The Dashboard now leads with what needs you, with system health, downloads, this week's releases and recent activity in a side column. Recently added series and your most-wanted series sit below.
  - Series pages have one header with the cover, progress and a single "Search N missing" button. Everything else moved into a menu, and folder, provider and matching options moved to a Settings tab.
  - Library is a two-tab page for Series and Story arcs, with a cover-first grid and a list view.
  - Releases shows the week as a strip of days. The Industry view groups releases by publisher and can filter to series you follow.
  - Activity is one page with tabs for Timeline, In flight, Direct downloads, History and Needs you. The timeline filters by Failures, Downloads or Library.
  - Import shows where it looks (inbox and library folders) at the top, and each file group shows its best guess with a match meter.
  - Settings groups its sections under Library, Getting files, Metadata, You and System, and the save bar no longer covers the sidebar.
  - Press ⌘K (Ctrl+K) anywhere to open a command palette that finds a series, adds a new one, or jumps to any page.
- e69f75a: The Wanted page now shows one row per series instead of one row per issue.
  
  - Each row says how many issues the series is missing, which ones (for example "#1-249"), why they're still missing (not found, searching or queued) and when the series was last searched. Open a row to see its issues, each with Search and Skip.
  - Tabs at the top filter by why issues are missing, and each tab shows its issue count. You can also pick comics or manga and sort with problems first, by most missing, or by name.
  - The old one-row-per-issue table is still there under "By issue".
  - On a phone, each row puts which issues and why on their own lines under the series name.
- f655d74: Wanted now shows how auto-search is pacing itself. A banner above the series list shows how many issues an hour the backlog check gets through, measured from recent runs. It also shows how long until every Wanted issue has been checked once, with a progress bar, and when the next batch runs. It explains that issues added in the last couple of weeks also get a full search on your indexers. Each queued series shows roughly when its turn comes, for example "Queued · ~2 days". If RSS is off, the banner says that only recent issues are searched automatically and links to Search settings. **Search now** moves from the page header into the banner.

### Patch Changes

- fca0ea2: Add a series now matches the rest of the new look. Results show each series' cover, publisher or author, year, issue count and source on one line. A series you already have says "In library" and opens it, instead of offering Add. On a short screen, a series page now keeps a compact bar with the title, progress and Search missing at the top once you scroll past the header.
- 76b455b: The redesign's typefaces, Inter Tight and JetBrains Mono, now ship with Comicarr and load on every install. Before, they came from Google Fonts, which Comicarr's own security policy blocked, so most browsers fell back to system fonts. The script that sets light or dark mode before the page draws had the same problem and could flash the wrong theme; it now loads as its own file.
  
  The Import pick panel now offers a library series even when the files name a different year than the one the series started in, since files usually carry the issue's cover year. Such a series scores lower than a full match and the panel says why, so it is never auto-imported on that guess alone.
- 61eae20: When **Import N confident matches** can't import a group, the message now says which step failed, such as "the files could not be moved", instead of showing the raw error. The full error is still written to the log.
- 1e6b582: On a phone, Comicarr now has a tab bar at the bottom of the screen with Home, Library, Wanted, Activity and More. Activity shows how many things need you, and More opens the full menu.
  
  - The top bar on phones is gone, so each page starts with its own title.
  - On a phone, each Needs you row on the dashboard shows the whole problem and puts its button underneath.
  - On a phone, a series page shows the cover next to the title, with a Library back link above.
- 6306970: The account menu is simpler and opens upward over the button you clicked, at the same width, instead of off to the side. It no longer repeats your name or says which theme is on. Theme is now one row with Light, Dark and System, and System follows your device's setting as it changes. Settings shows its G S shortcut.
- ec7ea3a: The last three screens now match the new look.
  
  - Issue pages have the same header as series pages, with the cover, the issue's status (click it to change it) and an Activity button. Release date, file size, story arc and file path are listed below.
  - Story arc pages have the same header, with a progress bar and Want all, Refresh and Delete buttons. Series the arc needs but you don't track sit in their own section, and the reading order uses the same table as the rest of the app. Each issue in it links to its issue page.
  - Chat uses the new colors and controls, and its "Connect an AI provider" screen matches the rest of the app.

## 0.50.7

### Patch Changes

- 6b56582: Comicarr can send torrents to qBittorrent 5.2 again. Grabs had been failing with "Torrent was not added! Please check logs" even though qBittorrent logged a successful login. A wrong qBittorrent username or password now shows as a login failure in the connection test and in the grab error, instead of "Connected to qBittorrent!" followed by a failed add.

## 0.50.6

### Patch Changes

- d1b3d57: Review releases now reports each search provider failure once, in plain words, instead of repeating a raw connection error for every search variant. When a provider's host can't be reached (for example, a stopped Prowlarr), Comicarr stops trying that provider's other variants and skips other providers on the same host for two minutes, so a search with Prowlarr down finishes in seconds. Providers that fail the same way share one card.

## 0.50.5

### Patch Changes

- 2a3aaa0: Comicarr starts again on Docker and other fresh installs. Version 0.50.4 stopped at launch with "Comicarr could not import six" and restarted in a loop; the Transmission client no longer needs that package.

## 0.50.4

### Patch Changes

- 74d0133: Library Scan import for comics now reports a series that could not be added (for example when ComicVine is unreachable) as a failure and keeps the scan results so you can retry, instead of counting it as imported. The refresh buttons on Wanted, My Releases, and Settings → Acquisition Health now spin and disable while a refresh is running. The copy button in the update guidance returns to its normal state after a few seconds, and the sidebar search, sort menu, API key field, and current-page link are now announced by screen readers.

## 0.50.3

### Patch Changes

- 8d1a98c: OPDS works again in reader apps such as Panels. The catalog no longer fails to load, readers now show a sign-in prompt, and Publishers, series, issues, Story Arcs, Read List, One-Offs and Next/Previous pages all open. Page streaming works in readers that support it.

## 0.50.2

### Patch Changes

- 5ea90ed: Activity → In Flight can retry post-processing for a SABnzbd download that finished but stayed Snatched. Comicarr also picks those completed jobs up on its own and imports them once. A finished download it cannot import now shows in Needs Attention instead of staying Snatched, and Retry is not offered while post-processing is turned off.

## 0.50.1

### Patch Changes

- 5e5358a: Comicarr now uses Pillow 13, which fixes a batch of security bugs in how cover images inside downloaded comic archives are read. Installs running from source now need Python 3.11 or newer; the Docker image already uses Python 3.12.

## 0.50.0

### Minor Changes

- b99dbec: The old Needs attention API routes are gone. If a script or integration still calls `GET /api/activity/band`, `POST /api/downloads/needs-attention/batch`, or `POST /api/downloads/needs-attention/{release_key}/retry`, `/search-again`, `/stop-wanting` or `/import`, switch it to `GET /api/attention` to read the queue and `POST /api/attention/resolve` to act on it. The resolve route takes an `action` (`retry`, `search_again`, `stop_wanting` or `import`) and a list of `release_keys`, so one call handles one item or many. The Comicarr web UI already uses these routes, so nothing changes in the app itself. An unknown path under `/api` now returns a 404 error instead of the web UI's HTML page, so a call to a removed or mistyped route fails clearly.
- 6212704: Releases → Industry now works as a week-by-week pull list. Use the arrows to step back up to a year or ahead up to four weeks, and "This week" to return. A week Comicarr has not saved yet is fetched when you open it, from Walksoftly or, if that fails, from ComicVine. Opening a week only saves its list and never changes the status of any issue. Each release shows whether it is Wanted, Downloaded, In library, or Not in library, with a count of each above the list. You can filter by title or publisher and sort by title, publisher, or issue number. For a series you don't have, Add can add the series alone or also mark that issue Wanted once the series finishes adding. For a series you have, Want marks that issue Wanted and starts a search. Titles open the series in your library, or its ComicVine page when you don't have it.

## 0.49.0

### Minor Changes

- 762d93e: The Folder Monitor can now watch more than one completed-download folder. Add extra folders, one per line, under Settings → Download Clients → Completed downloads. Each pass scans the main monitored folder first, then each extra folder, and imports with the same file operation (copy, hardlink or move), so seeding torrents keep their files. A missing or unreadable extra folder is logged and skipped without stopping the others. The extra folders only apply while the main monitored folder (`CHECK_FOLDER`) is set.
- 6841ff8: A Series can now be cataloged as a Magazine, alongside Comic and Manga, from the "Catalog this as" control on its page. Magazines search, download and import exactly like comics. Set a Magazine destination under Settings → Media Management → Series Folders, and cataloging a Series as Magazine moves it to its automatic folder there. Files already on disk stay where they are and are still read from their old folder. A Series whose folder you chose yourself keeps it.
- 43a9a82: The library can show magazines on their own. Once a series is cataloged as a magazine, the library's type filter offers a magazine option, and the comic filter no longer includes magazines. The dashboard counts magazines separately from comics and lists them next to the comic and manga totals.
- 4fa460a: Comicarr can search through Prowlarr directly. Under Settings → Search → Prowlarr, turn on "Search with Prowlarr" and enter your Prowlarr URL and API key. Test Connection then reports how many torrent indexers Prowlarr has enabled. Comicarr sends one search to Prowlarr, which asks all of its indexers and skips any it knows are failing, so one broken indexer no longer holds up a search. Prowlarr appears as a single provider named Prowlarr, which you can exclude for a Series like any other provider. Only torrent results are used; keep usenet indexers as Newznab indexers. Torrent search must be on, as it already must be for Torznab indexers. The default category is 7030 (comics); add 7010 to include magazines. An existing indexer named "Prowlarr" must be renamed before Prowlarr search can be turned on.
- 4092b1d: qBittorrent can now send torrents for Series in a chosen library root to their own category and save path. For example, magazines under `/comics/Magazines` can download to a `magazines` category in `/downloads/Magazines`. Set this up under Settings → Download Clients → qBittorrent categories by library root, with one `library root | category | save path` line per root. Series outside those roots keep the global qBittorrent category and folder.

## 0.48.0

### Minor Changes

- 14f4ea4: In the Import Match dialog, paste a ComicVine volume ID or a ComicVine or Metron series URL to select that exact volume. Changing the search clears the previous selection, and provider failures stay visible instead of selecting another volume.
- a0660ea: Add an Auto-import setting under Settings → Media Management. Turn it off to review every Import Inbox file while keeping suggested matches. Existing settings keep auto-import on by default, and confidence values above 100 still require review.

### Patch Changes

- 423a417: Import Inbox keeps hyphenated titles and numbered suffixes distinct, uses filename years to avoid the wrong volume, and sends ambiguous matches or issues with an existing file to manual review.
- 5e2ad51: The Import Match dialog can now add a missing series and import its books in one confirmed action. It shows the series name, year, publisher, and unmonitored outcome. Metadata and every issue must be ready before files are placed; failures leave files pending for retry. Import-driven adds never start downloads, and automatically matched inbox files still require an existing library series.
- 6b64266: Searches now skip rate-limited Newznab and Torznab providers until their retry window expires, so one indexer cannot stall the search queue for hours.
- f0a832c: Series pages now scroll the issues list into view when a long description or settings leave too little room below the header. Short headers keep the independently scrolling list.

## 0.47.1

### Patch Changes

- b0e814c: The Import Inbox no longer auto-imports a file into a series that doesn't have that issue number. A file like `Wizard Magazine 090.cbz` that fuzzy-matches MAD Magazine now goes to review with MAD as the suggestion, instead of landing untagged in the MAD folder. Files without an issue number still auto-import on confidence alone.
  
  The auto-import confidence threshold is now a setting: Settings → Media Management → Import Behavior → Auto-import confidence. It defaults to 80. Set it above 100 to send everything to review.

## 0.47.0

### Minor Changes

- b54d2d9: You can now choose which search providers a single series uses, and in what order. On the series page, Search providers → Change providers lists your enabled providers. Move one up to try it first for that series, or untick one to skip it, so a magazine like Wizard can try a particular torrent indexer before GetComics, or skip GetComics entirely. Every other series keeps the global order. Providers you didn't move still follow the global order. A series can't turn on a provider that's disabled in Settings. Manga series still skip DDL providers. Use global order removes the series' custom order. The choice applies to automatic search and to Interactive Search for that series. RSS matching still uses the global order.

### Patch Changes

- ee4793c: The import inbox now reads the issue number from filenames written with a `#`, such as `Midnight X-Men #001 (2026).cbz`. These files now get matched to their issue, renamed, and tagged with metadata, the same as `Midnight X-Men 001 (2026).cbz`. Before this fix they were moved into the series folder untagged.

## 0.46.0

### Minor Changes

- 81cc570: Settings → Logs can download the whole current or retained log file, with secrets redacted, as `<file>.redacted.txt`. Copy now reads Copy results and still copies only the records on screen. If the log rotates or disappears partway through, the downloaded file ends with a `DOWNLOAD INCOMPLETE` line, so it can't be mistaken for a complete file.

## 0.45.1

### Patch Changes

- c4e2cc9: Screen readers now hear timeline severity, table sort direction, and which Library view is active. Those states were previously colour or icons only.
- 6174727: Deprecated Activity preview and Downloads needs-attention compatibility routes stay until 0.50.0. Custom scripts that still call them keep working; move to GET /api/attention and POST /api/attention/resolve before then.
- 2b1a791: Error and warning banners on login, logs, onboarding, library scan, and route load now share one status-coloured callout, including a consistent border mix.
- 36bfd7b: Table row checkboxes, the Match dialog close button, collapsed sidebar Search, story-arc Delete, and the login/setup forms now expose names to assistive technology instead of announcing only "checkbox" or a placeholder.
- caa800f: Page actions (library scan, release refresh, search submit, series tools, and onboarding) now share the same dense button: consistent height, focus ring, and disabled state instead of each page inventing its own.
- 083e253: Delete and other destructive buttons now keep readable text in both themes, instead of inheriting whatever colour sat behind them.
- fa858e8: Search, weekly Releases, and series issue lists now keep the title (and status) readable on a phone instead of squeezing them into a few pixels.
- bc358c0: NZB and torrent monitors keep working after one download hits an unexpected error, instead of going silent until you restart Comicarr or save settings. Completed torrents with local post-processing copy the file instead of requiring an auto-snatch script.
- af5b6bb: Pause, resume, Want, and Skip now fail with not-found when the series or issue is already gone, instead of creating an empty library row. Changing or removing a story-arc issue does the same. Needs Attention re-want and stop-wanting report not-found when the issue row is already gone.
- 3df1c12: Reclassifying a MangaDex or MyAnimeList series as comic from the series page now stops manga sync, RSS chapter search, and manga library stats from treating it as manga. Series that still have a MangaDex or MyAnimeList id but were never reclassified that way stay in manga surfaces, even if an old upgrade stamped them as comic.
- 8ef85b3: Library list rows, Wanted series names, and Import match results can be opened or selected with the keyboard, not only a mouse click.
- 5a22f4a: Adding a manga that is already in the library under the other source (MangaDex vs MyAnimeList) is refused, with the existing series named in the error, instead of creating a second Wanted copy.
- 3345db4: Import matching and story-arc issue actions now use the shared dialog and menu primitives, so keyboard users stay inside the match dialog, Escape closes it, and the arc row menu can be moved with the arrow keys.
- e153928: SABnzbd jobs that finish with a missing file, a job SAB no longer has, or a failure while Failed download handling is off now go to Needs Attention. Failures while handling is on retry as usual. A job still Repairing or Moving is checked again without stalling the rest of the NZB monitor.
- 9584001: Every page now has a real heading, so screen-reader heading navigation can jump to Activity, Settings, Library, and the rest of the app instead of finding a blank outline.
- 679dc30: Dashboard, Library, and Releases now share the same page header and view tabs, so those titles line up and the Releases Mine/Industry toggle is keyboard-reachable with a pressed state.
- f3fb352: A post-processing stop no longer stays in flight forever. Comicarr retries it a few times on restart, then moves it to Needs attention instead of blocking newer work.
- b0f4e22: Failed post-migration gate refreshes now block automatic search and downloads in both the scheduler and the operator-facing status. Previously only one copy of that flag updated, so acquisition could keep running after a migration error.
- 7dca128: When SABnzbd reports a failed job (Unpack, Repair, moving, or another stage), Comicarr now honors the Failed download handling setting: retries run when it is on, and the snatched job is marked failed instead of being polled forever when it is off. Restart recovery closes those rows the same way.
- efd9cb7: Restarting Comicarr while SABnzbd is still downloading, repairing, or extracting a release no longer marks that download complete. Comicarr checks SAB's active queue first (including jobs moved to another SAB category), and a completed job without a usable folder is sent to Needs attention instead of a failed post-processing command.
- 19d73f0: Settings fields with the same label, such as Notify on snatch on more than one notifier, now each keep their own control so clicking a label no longer toggles the wrong checkbox.
- 0ffcc59: Keyboard focus is now visible on Settings checkboxes. Tabbing through a Settings tab outlines the toggle that currently has focus.
- 257a7ad: Wanted and Downloaded now use the same status colours on Releases, Activity, and the library. Queue rows keep the provider's own status text (Downloading stays Downloading). Library and health chips use the compact uppercase dot, and Acquisition Health chips are now that same dot instead of a bordered pill.
- dd7e9f2: Skip and Want on Wanted and My Releases now show an error toast if the request fails. What's New "Got it" and "Mark as read" show an on-screen alert instead of failing silently.
- a5eea72: Filter and section chips (Releases, Settings on a phone, Import ignored, Needs attention stages) now share one pressed control, so a screen reader can tell which chip is selected.
- e214bad: If the torrent client is briefly unreachable while Comicarr is watching a download, the monitor now retries with growing backoff for about 30 minutes instead of dropping the item. After that it appears in Needs attention as an unreachable-client review rather than sitting as Snatched until restart. A bad torrent hash or a broken auto-snatch script is reported as that failure, not as a client outage.

## 0.45.0

### Minor Changes

- 1fac072: Settings → Logs can search the current file or a retained log file by text, logger function, and minimum severity. Searches include older entries and complete tracebacks, show match counts and truncation, and keep provider secrets redacted in the viewer and Copy.

### Patch Changes

- df8729b: Success and info toasts are now announced to screen readers, and they stay on screen while hovered or focused. Failed sign-in and first-run setup errors are announced as alerts.
- 9cc1f76: Retry, Search again, and Stop wanting on Needs attention now update the annual or story-arc they belong to, instead of creating a nameless issue and searching that. A band row with no matching library item can still be dismissed with Stop wanting.
- 7ca5dd5: Import on Needs attention queues post-processing against that row's own journal key, then marks the band row imported when the worker finishes. A previous import of the same issue no longer silently drops the new one, and a failed or retried import no longer stacks duplicate band rows.
- 74cccc9: Deleting a series now also removes its annuals. Annuals left behind by earlier deletes are no longer picked up by search. Story-arc issues whose series isn't in the library stay searchable.
- b1cf9e7: Failed AI suggestions, AI activity, and What's New notes now say they are unavailable and offer retry instead of looking like there is simply nothing to show.
- 98fb6d4: Re-wanting an issue after you delete or replace its file can grab it again from the same provider. A completed copy that is still in the library continues to block that provider.
- 6dad72d: Series, issue, story arc, and Settings pages now show a Try Again control when a load fails, instead of a dead-end error. Missing records still show a not-found message without retry.
- 02dab27: Discover and Needs attention now pin their page headers while the body scrolls, matching Wanted.
- 4bbac1b: Want all on a story arc now wants skipped or ignored library issues, and still searches issues whose series isn't in the library. Add-missing leaves an earlier Skip or Ignore in place.
- 19f9f4e: Skip and Want on Releases → Mine now update the row immediately and confirm with a toast, instead of leaving the Wanted badge in place.

## 0.44.0

### Minor Changes

- 02b5be7: Import Inbox can now place files independently of the download file operation. Settings → Media Management has a new Import file operation control (copy, move, hardlink, or softlink). Existing installs keep following the post-processing setting until you change it, so torrent users can keep downloads on copy for seeding and set imports to move. The setting covers Import Inbox only. The "Move files on import" checkbox is now called "Place imported files in the library", because it decides whether files go to the series folder, not how they get there.

## 0.43.0

### Minor Changes

- 3424583: You can now choose the library folder for a single series. On the series page, Library folder → Change folder takes a server path, so a magazine like Wizard can live under a Magazines folder while everything else stays under your comics destination. You can also pick a folder when adding a series from search with the folder button next to Add. The folder must sit inside a library root. Your destination and manga destination are always roots, and Settings → Media → Additional library roots lets you add more, one path per line. When you change an existing series, you choose whether to leave its files where they are or move them. Left files stay readable and keep counting as downloaded. A move only touches that series' files, and nothing moves if a file with the same name is already in the new folder. New downloads and imports are placed, renamed and tagged in the chosen folder. Refresh, rescans and switching a series to manga keep your choice. Use automatic folder returns the series to the folder Comicarr would pick. Downloads and OPDS can now also serve files stored under the manga destination or an additional root.

## 0.42.1

### Patch Changes

- ab85f5b: When post-processing, a file move, a DDL download, or a hand-off to your download client fails, the log now says which step failed, names the release, provider or client, and the source and destination paths, and includes the full traceback. Passwords, API keys, and credentials in URLs are redacted from these lines.
- 453b621: Imported files are tagged when Settings → Media Management → Write metadata on import is on. Inbox auto-import and manual import match now write ComicInfo.xml (and convert CBR to CBZ) the same way post-processed downloads do. A tagging failure leaves the imported file in place. With `cbr2cbz_only` set in config.ini, downloads and imports are now converted to CBZ; before, that setting left the CBR unchanged.

## 0.42.0

### Minor Changes

- 893e29c: When Walksoftly is unavailable, the weekly pull list now fills from ComicVine instead of staying empty, as long as a ComicVine API key is set. ComicVine adds store dates after issues come out, so the current week fills in over the week, usually from Wednesday.

## 0.41.4

### Patch Changes

- 1c98644: Search no longer fills the log with one Info line per provider and alternate name. At the default Info level you get one summary per issue, naming the providers and alternate names tried and whether it was found, and new installs keep 50 MB per log file so a few hours of history survive rotation. Set the log level to Debug (2) to see the per-provider and per-alternate-name lines again.

## 0.41.3

### Patch Changes

- 33089d0: Direct downloads that were abandoned mid-transfer no longer sit in Downloading forever. Once a stuck download passes the stuck threshold and no download is running for it, Comicarr closes it out. A download it can't match to a snatch goes to Manual Review. A dead source link is marked Failed and the issue is searched again. A link that still works but stopped transferring is marked Failed and the issue goes back to Wanted. If the link can't be checked, the download is left alone and checked again later. The download that is running is never interrupted; Comicarr only notifies about it, once. Stuck notifications no longer repeat after a restart.

## 0.41.2

### Patch Changes

- 1d86693: Scheduled manga RSS searches no longer pin a CPU core on large libraries. A manga series with no matching RSS entries is now skipped outright, and repeated RSS lookups for the same series run once per pass instead of once per chapter. The scheduled RSS watchlist scan now checks the Wanted list in bounded passes that resume where they left off, re-checks recent releases on every pass, and no longer blocks a manual search while it runs. Optional INI knobs `wanted_search_pass_items` (default 250) and `wanted_search_pass_seconds` (default 120) cap each watchlist pass; `0` disables that cap.

## 0.41.1

### Patch Changes

- 7d1d36c: Series pages on a phone, in either orientation, now scroll past the cover and action buttons so the issue list is reachable. Long overviews stay in a short scrollable block instead of filling the window.

## 0.41.0

### Minor Changes

- 9c4e042: Search results can now be shown as a grid of cover cards as well as the existing list. Use the list/grid toggle beside the Sort menu on the Search page. Each card shows the cover, year, issue or chapter count, publisher, source and an Add button. The choice is remembered for next time and applies to both comic and manga search.

### Patch Changes

- e06024c: Manga chapters now display in your preferred language. When more than one language is enabled in Settings → MangaDex, a chapter that exists in several languages no longer shows up (or gets overwritten) in a language you did not pick — Comicarr keeps the earliest language in your configured list and falls back to the others only for chapters that language does not have.

## 0.40.1

### Patch Changes

- 5758047: Finishing the onboarding dialog on a new install now sticks. Before, the "Let's get your library set up" dialog came back on every page reload until the library had a series in it, because closing it was never saved.
- 87d9476: Snatching an issue that is on this week's pull list no longer stops partway with an error. The pull list now shows it as Snatched, and then Downloaded once post-processing finishes, including one-off downloads.
- 8c5f8b7: Comicarr no longer removes a SABnzbd download that is still unpacking or repairing when it stops waiting for it, so the job isn't cancelled and its files aren't deleted. "Remove failed" in SABnzbd settings now asks SABnzbd to delete files only for downloads that actually failed.
- b1d7ff1: The weekly pull list no longer fails when a series you follow has an issue out that week. Those issues are matched to your series again, and with auto-want on they are marked Wanted.

## 0.40.0

### Minor Changes

- 67bac6b: New Discover page suggests series you might enjoy based on the library you already track. Each card shows the reason it was picked, the series it follows from, and provider metadata (year, publisher, issue count, cover), plus an Add button that uses the normal add flow. Requires a configured AI provider; recommendations refresh with the weekly pull list or on demand from the Discover page.
- 62cabf7: Story arcs now show which series aren't in your library. The "Add what's missing" button lists the ComicVine match for each, and confirming adds the series and marks only the arc's issues Wanted.
- bb9d8ba: Ask Comicarr can now act on the library, not just read it: asking it to add a series or to mark issues Wanted or Skipped produces a confirmation card in the chat, and nothing changes until you click Confirm.
- 2f670c5: Issue statuses can be changed from the web UI. On a series page, each issue's status badge opens a menu to set Wanted, Skipped, Ignored, or Archived, and row checkboxes plus a bulk Set status action update several issues at once. The issue detail page has the same menu. Refreshing a series no longer leaves missing issues stuck at Archived with no way back to Wanted.

### Patch Changes

- 9c51535: Keep partial Ask Comicarr actions visible and retry only unfinished issue updates or search handoffs. Include confirmed action details in follow-up chat context.
- 26bb305: GetComics searches find releases again. The site's search page stopped rendering results in the page itself, so every search returned zero; Comicarr now queries the site's WordPress API for the same results.
- 5b39122: Metatagging no longer fails with "Can't mix strings and bytes in path components" when ComicTagger prints a warning (common on fresh Docker installs), so tagged issues land in the library instead of the untagged original.
- d874e8d: GetComics packs whose issue range has spaces around the dash ("#1 - 14") now match and grab. Review releases no longer shows "Match failed" for them.

## 0.39.0

### Minor Changes

- 60c11ce: Settings → Search has a search delay in seconds. The default stays 60 seconds, and the shortest delay is 5 seconds. An existing one-minute delay still waits 60 seconds.

### Patch Changes

- b9f2a32: Library opens in the last list or grid view you chose, including when you open it from the sidebar. A Library address that already names the view still opens that view.

## 0.38.17

### Patch Changes

- daa3e21: In Review releases, Confirm grab now sends a candidate you explicitly override when that release is still available. A publication-format or series-title rejection no longer ends the grab with the candidate no longer being uniquely available.

## 0.38.16

### Patch Changes

- c6d3730: When the weekly pull-list source is down (Cloudflare 520-524), Releases says Walksoftly is unreachable upstream. The Weekly Pullist job honors a short Retry-After once, then waits for the normal interval until the source comes back.

## 0.38.15

### Patch Changes

- 88793e4: Packs that list more than one range, such as `1-3,5` or `1-3 5-7`, are recognised again. Only the first range was read, so the rest of the title was parsed as a number, the pack was discarded as unreadable, and its issues stayed Wanted even though a valid pack was available.
  
  Releases from Newznab and Torznab indexers are also identified correctly when the download link carries its id as the only query parameter. Those releases previously took their identity from the URL path, or lost the last character of the id, so genuinely different releases could look identical and be skipped as duplicates, and a snatch could be logged under an id that post-processing could not match back to the issue.

## 0.38.14

### Patch Changes

- 1a9ffa1: Interactive search no longer crashes when DDL(External) is enabled. That provider was still called as if a MegaNZ search client existed on the external-server module; the shipped placeholder did not, so the search raised AttributeError and the whole interactive run failed. The missing client is now present and returns no results instead of crashing, so other providers can finish the search. The Release Review sheet lists DDL(External) under provider failures with the reason, and the log says once per start that the client is not installed instead of on every search.
- 9cb7adb: Manga volumes are now tagged as volumes rather than as issues of a series-named volume. An imported volume either carried no metadata at all or was written as issue N of a volume named after the series, which is not what a manga volume is. The file *is* volume N and has no issue number. The volume is now read from the ledger and written as the volume, with the issue number cleared. It is found whichever way the series is catalogued: ComicVine records a licensed manga's English volumes as the series' issues, while MangaDex writes a chapter's containing volume, and a chapter now keeps its own number instead of being tagged as the volume that contains it. A MangaDex issue id is also no longer sent to ComicVine, which had nothing to return for it and left the file untagged.
  
  The folder scan matches manga files correctly too. It decided volume-versus-chapter from the series rather than from the file, so a chapter was looked up as an issue number and marked the wrong chapter downloaded. A volume release whose filename year disagreed with the catalogue year was rejected outright, on the story-arc path as well as the watchlist. That disagreement is routine for manga, where the release carries the original year and the catalogue the licensed printing. And a volume label written in full, "Series Vol.33", is now read as the volume instead of being kept as part of the series title, where it matched no series at all.
  
  Periodical tagging is untouched: a non-manga series, a missing ledger row, or a ledger with no volume numbers all produce the same tag as before. Tagging also no longer leaves a file less readable than it found it. The pre-tagging permissions are restored afterwards, and a permissions failure no longer aborts post-processing after the tag has already succeeded.
- 7e9af31: Trade paperbacks and album volumes such as Shepherdess Warriors Vol. 1 are no longer stored as a One-Shot with issue #1 when the metadata names a volume or collected edition. GetComics releases titled Vol. 1 now match that series instead of being found and then discarded.

## 0.38.13

### Patch Changes

- 8a5f82e: Add Series no longer marks other ComicVine series as already added just because they share a title. After you add one series, another ComicVine series with the same name — a collected edition, translation, or alternate publication — still shows Add.

## 0.38.12

### Patch Changes

- 9b71a9a: Correct manga volume releases are no longer thrown away by the store-date check or by a misread title. Digital manga is routinely posted before its street date and ComicVine store dates for volumes run weeks late, so a correct release was rejected for a date that says nothing about a volume, street dates disambiguate periodical issue numbers, which recycle across runs, and volume numbers do not. The date check is now skipped on a volume pass only; chapter passes and comics keep it. Separately, a trailing volume label is no longer read as part of the series title, so a release like "<series> v20" stops looking like a different series, this only applies when the label names the volume that was actually detected, so a series genuinely titled with a trailing number is left alone.

## 0.38.11

### Patch Changes

- eea81b5: Manga volume files now count towards Have instead of reporting "0 files matched". A volume file was placed into the series folder correctly and was perfectly readable, but nothing recorded it: the filename did not parse once release tags followed the volume number, and the scan then looked the file up by issue number, which a volume file does not have. Volumes are now matched on their volume number, so on MangaDex and MyAnimeList a v20 file no longer attaches itself to chapter 20, and a chapter-numbered file is no longer filed as issue 1 on the strength of a volume it never stated. A year disagreement between the provider and the release, which is routine for licensed manga, no longer rejects a file whose volume already matched.

## 0.38.10

### Patch Changes

- 7fefec5: Needs Attention no longer asks you to fix downloads that are already done. A row parked in manual review or failed handling was never re-examined, so it kept asking for a decision after the file had already landed in the library, and all three offered actions made things worse: re-running a move whose source is gone, re-downloading a file you own, or discarding a volume you own. Recovery now checks the library first and closes the row when the issue reads Downloaded and its file is really there, so the panel shows only the items that still need you.

## 0.38.9

### Patch Changes

- b4e34c4: Manga imports no longer leave an empty folder behind in the download directory. With file handling set to move, the volume was taken into the library but its now-empty release folder stayed in the completed directory, one per imported volume. That folder is now removed once the import has emptied it, on the same terms as comics: only under move, never for a Manual Run, and never when a file is still sitting in it.
- f8fc9b4: Manual post-processing now reports when another import is busy, while queued downloads retry and folder monitoring waits. Imports and restart recovery share execution ownership so overlapping requests cannot release each other's processing lock. Completion preserves download records belonging to other story arcs.

## 0.38.8

### Patch Changes

- bb0d8aa: Speed up large import queues by batching file reads on SQLite. Reduce startup JavaScript by loading table code and optional dialogs only when needed, and remove background chat-thread and closed activity-drawer requests.

## 0.38.7

### Patch Changes

- 7aec2cf: Startup recovery no longer treats a missing NZBGet download id as a downloader outage. Rows that never recorded an NZBID were re-probed on every restart and logged as if NZBGet were unreachable, even when the client was healthy. Recovery now recognises those rows as unprobeable: if the library already shows the download finished they close normally, and if it does not they stay unknown without blaming NZBGet. A real NZBGet connection failure still retries as a transient outage.

## 0.38.6

### Patch Changes

- e62a188: Fixed status colours that were missing or unreadable in several places.
  
  In **Settings → Acquisition Health**, badges and stat tiles in the "ready" and "warning" states were drawn with no colour at all — no green or amber border, tint, or text — so they were indistinguishable from a plain tile. Error-state tiles were unaffected. The confirmation banner and the "Verified build" indicator on the same tab had the same problem.
  
  In **manual import**, the "Saved" confirmation was drawn in near-white and was effectively invisible against a light background; it is now green. The **library scan** summary banner lost its green border and tint the same way.
  
  Light mode also renders de-emphasised text correctly again: the separators and small metadata labels on series detail, issue detail, search results, and the releases page were being drawn at full contrast instead of muted. Words that were sitting on that same low-contrast token (series-detail labels, empty-state copy, form labels) now use the readable muted colour.

## 0.38.5

### Patch Changes

- 2a66870: A manga download that cannot be placed no longer stops every other import. Manga post-processing holds the global post-processing lock, and each of its six early exits — series not in the database, missing folder, no files found, no manga destination configured, a series folder outside that destination, and a failed directory create — returned without giving it back. Nothing downstream could recover: the post-processing worker skips any item while the lock is held, and the Folder Monitor that exists to rescue stalled imports bails on the same lock. One misplaced series froze the pipeline for 85 minutes. The lock is now released from a single place that covers every exit, including one taken by an exception, and it is held until the pipeline journal has been written rather than being given up part-way through.
- 9486abf: A manga series tracked by volume now reads "Volumes" in the series table instead of "Chapters", with the volume shown on each row. The heading was taken from the content kind rather than from the rows themselves, so a volume ledger was labelled chapters and the type column on every row was blank — reporting the wrong one of the two things blended monitoring searches. A ledger holding both now reads "Volumes & chapters" and counts each. This covers a ComicVine manga such as One-Punch Man, which models its English volumes as the series' issues and so carries the volume as the issue number rather than as a volume number. Comic series are unchanged: a bare issue number on a comic is still an issue, and the table reads "Issues". The table also stops claiming rows are grouped by arc when every arc cell is empty.
- 23a6f9c: Manga series tracked by volume now actually grab the releases they find. A volume-numbered series would run every search, receive the correct results from the provider, and snatch none of them — five separate gates each discarded the release, so the series sat permanently Wanted with nothing to show for it. Volume searches now query the volume name the way the RSS path already did, match results against the real series name, and accept a release on its volume number rather than demanding an issue number the release never carries. Half volumes such as v01.5 keep their fraction instead of being searched and matched as v01.
- 2312cac: NZBGet downloads that land under a configured category subdirectory are now found and post-processed. NZBGet files a completed download under `<DestDir>/<category>/`, but Comicarr only looked in `<DestDir>/`, so the folder it resolved did not exist. Post-processing aborted before reaching a terminal stage and the stranded obligation held the post-processing lock, which stopped Folder Monitor from sweeping anything else.
- 3c10055: Post-processing no longer stalls on downloads that were already filed. A journal row left at `post_processing` after its file had actually moved was re-driven at every startup and could never finish, because the folder it wanted to import from was already empty. Those stuck obligations held post-processing state, so Folder Monitor lost its lock on every sweep and stopped importing anything at all. Recovery now checks the library for the file before re-driving: when the issue reads Downloaded and its location resolves to a real file under the series folder, the move demonstrably happened, so the row is closed instead of retried. Anything it cannot verify is re-driven exactly as before.
- f70995f: A download that finished and imported while Comicarr was down is no longer failed on the next start. Startup recovery cross-checks the library before deciding a release is gone, but it looked for a status the library never carries: post-processing writes 'Post-Processed' to the history table and 'Downloaded' onto the issue, so the check could not return true. It also only ever read the issues table, while an annual's completion is written to annuals and a story arc's to storyarcs. Annuals were hit hardest — their ComicVine ids sit above the range Comicarr reserves for one-off downloads, which suppresses the fallback check — so an annual that imported cleanly was re-probed and failed on every restart.

## 0.38.4

### Patch Changes

- dc8a8ca: Switching a series to manga now stores it under the manga destination so completed downloads can import. A series that was already manga but still pointed at the comics folder is repaired on the next import. Files already in the old comics folder are not moved.

## 0.38.3

### Patch Changes

- 48aab84: Failed downloads now reach failed-handling instead of parking in Needs Attention. A download NZBGet reported as failed sits in `InterDir`, outside the configured post-processing roots, so the command was rejected on its path before anything looked at the failed flag. The grab was never marked failed, the failed-download checker never tripped, and the same broken release was re-grabbed on every later search while the issue stayed stuck in Needs Attention with no way to clear it. Failed downloads are still path-sanitised, and successful ones are still confined to the configured roots.
  
  A previously failed release no longer rejects every alternative for the same issue. Every candidate the provider returned was checked against the *first* candidate's release id, so one failed release discarded the whole result set and the issue stayed Wanted with nothing to show for the search. Each candidate is now judged on its own, and the release that is actually snatched is the one recorded against the issue — so post-processing can match the download back to it.
- 4200f21: Metatagging a manga `.cbr` now updates the issue's stored file path to the new `.cbz`. ComicTagger cannot write into a RAR archive, so tagging converts the file and deletes the original; the library row used to keep pointing at the deleted `.cbr` even though Have and Status still looked correct. Re-tagging and anything else that opens the file through that path now finds the archive that is actually on disk.

## 0.38.2

### Patch Changes

- 42a1b8b: Fix post-processing failing for every numeric issue when zero-padding was enabled but no padding level was set. Completed downloads (reported against SABnzbd, but affecting all download routes) crashed with `postprocess_error:UnboundLocalError`, landed in needs-attention, and retrying the import failed the same way with only "No rows could be resolved" shown. An unset or unrecognized padding level now means no padding, so imports proceed. Post-processing failures also now log the full error and traceback instead of just the error's name, so the log tells you what actually went wrong.

## 0.38.1

### Patch Changes

- 3bea4e6: Fix DDL downloads that could stall in Queued and never resume. When a GetComics download failed and Comicarr retried the remaining links, or when a download failed for the last time, the item was left marked as still in progress inside the running process. Any later attempt to queue that same download was treated as a duplicate and silently dropped, so the item sat in Queued until Comicarr was restarted. Those paths now release the item when they finish, and the retry runs as expected.
- 98158f4: Manga chapter and volume searches no longer query GetComics or other DDL indexers. Comic searches still use the full provider list.
- 40bf019: Keep showing your pull list when the upstream release site is down. Comicarr now falls back to the pull-list data it already has stored for that week and polls your watchlist against it, instead of failing the whole update and leaving the week blank. A failed check for the previous week no longer aborts the current week's update either. When upstream says how soon to retry, the next pull-list check is moved up to match (never sooner than a minute, never honored beyond an hour) so fresh data arrives as soon as the site is back. If there is no stored data for the week at all, the update still reports a failure as before.

## 0.38.0

### Minor Changes

- c9c20b1: Telegram notifications can now post into a specific forum topic instead of a supergroup's General thread. In **Settings → Notifications**, append the topic ID to the chat ID in **User/Chat ID**, for example `-1007356238347:15`, and every notification Comicarr sends — text and cover images alike — lands in that topic. A plain chat ID or `@username` keeps working exactly as before, and a value whose suffix is not a topic number is still treated as an ordinary chat ID rather than being split.

### Patch Changes

- f2252e6: Import Inbox auto-matches now actually move files into your library. High-confidence matches previously got marked Imported without the move, rename, or series rescan ever running, leaving the files behind in the import directory. Auto-matched files now go through the same finalization as manual matches, files that stay in the inbox after a successful import (archive-in-place or copy modes) are no longer re-imported on every scan, and if finalization fails the files fall back to the manual review queue instead of being falsely marked Imported. Auto-imported records also keep their real match source and confidence instead of being relabeled as 100% manual matches.

## 0.37.1

### Patch Changes

- 305ca1f: Clarify the directory descriptions on the General settings tab. Destination Directory is now described as the root of your organized library where new series folders are created and downloads are filed, and Comic/Manga Directory as the existing folders scanned by library import, matching what each setting actually does.

## 0.37.0

### Minor Changes

- 47198d0: A new *Browse releases* button on the series page queries every enabled indexer that supports a bare title search exactly once with the bare series title and shows everything that comes back, so you can pick a release yourself instead of relying on the per-chapter searches. Unlike *Review missing*, which runs numbered per-issue queries, this pass sends no issue numbers, evaluates every returned title (not only pack-shaped ones), and skips alternate-name variants, so a word-AND indexer like Nyaa returns its full listing for the series — packs, oddly numbered releases, and all. Each indexer is queried once with no transport retries: an indexer that fails answers with a visible error in the review sheet instead of being retried or silently skipped, and providers that cannot take a single title query (DDL, experimental, public torrents) are listed as unsupported rather than dropped quietly. Results still carry the usual match verdicts, so accepted or overrideable releases can be grabbed straight from the sheet, and grabbing one revalidates it with the same bare-title query it was found by.

## 0.36.3

### Patch Changes

- d748e43: Interactive release search ("Review missing" and the per-issue search icon) now answers in a fraction of the time. It used to run through the same retry machinery as the automatic search — an RSS cache pass, up to three zero-padded issue-number query variants per provider, and a 30-second courtesy wait between provider queries — which multiplied across a series review into minutes of dead time and was the main reason review sessions hit the 10-minute timeout. The interactive flow now fires one live query per provider (plus the bare-title pass that pack discovery needs) with no waits in between; a provider that objects to the pace shows up as a provider failure on the sheet instead of stalling the whole session. The automatic "Search all missing" flow keeps its retries and rate-limit backoff unchanged.

## 0.36.2

### Patch Changes

- ad88bbe: Adding a comic found through Metron search now works. With *Use Metron for search* enabled, search results carried Metron's own series id, and adding one — from the search page or the library import scan — looked that id up on ComicVine as if it were a ComicVine volume, which failed with "list index out of range" (or silently added the wrong series). Metron results are now tagged as Metron's, and adding one resolves the series to its ComicVine volume through Metron's own record first; a series Metron can't map to ComicVine fails with a clear message instead of a crash. The search page now follows a Metron add all the way through: the button settles and you land on the new series instead of the spinner running forever. The annual-detection step of an add always asks ComicVine now (with Metron search on it asked Metron, whose results carry no description text, and the add died mid-way leaving a stuck "Loading" series), and one series that can't be added no longer aborts the weekly pull's future-series auto-add pass for everything behind it. Separately, importing a manga whose MangaDex entry has no chapters (for example one whose chapters were removed) no longer aborts with "'list' object has no attribute 'items'" after creating the series — the import completes and falls back to MyAnimeList's chapter count as designed.

## 0.36.1

### Patch Changes

- bc17f79: Review releases now says "Search timed out" when an interactive search session expires, instead of the generic "Search unavailable" panel with a raw server message (#766). The expired state explains that sessions last 10 minutes at most, offers a "Start a new search" button, and — for series-wide searches, where long runs actually hit the limit — suggests searching a single issue instead. Confirming a grab against an expired session now also gets a plain explanation rather than the raw error text. Under the hood the sheet also stops polling an expired session; previously it kept requesting the dead session every two seconds until the sheet was closed.

## 0.36.0

### Minor Changes

- 18abba3: Series with *Allow packs* enabled can now actually find pack releases on indexers like Nyaa. Searches used to send only issue-numbered queries ("Solo Leveling 001"), which never return pack-shaped titles, so the pack matcher had nothing to work with; an extra bare-title query pass now runs after the numbered ones. Pack detection also understands two more common release shapes: brace-delimited metadata ("Solo Leveling v01-14 {2021-2025} {Digital}"), and numberless complete-series packs ("Solo Leveling (2021-2026) (Digital)" or "{2021-2023}") on manga series, which are matched as covering every issue of the series that isn't already downloaded — except issues published after the pack's own year span, which the pack can't contain. A numberless title carries no issue range at all, so that shape is only trusted for manga, where it is the usual way a complete-series release is named; on a print comic a bracketed year span normally says when the series ran rather than what the release holds. The extra pack query only goes to Torznab (torrent) indexers, where pack releases actually live, and only pack-shaped results are evaluated, so large indexer listings don't slow the search down. A grabbed complete-series pack marks all of those issues as Snatched, so "Search all missing" and Review missing stop hunting for them individually.

## 0.35.0

### Minor Changes

- 749d01f: Settings → Logs has a new **New log** button. It starts a fresh `comicarr.log` so the viewer shows only what happens after you click — useful when reproducing an issue. The previous log is kept as a rotated archive under your existing retention settings, and a confirmation is asked first.

## 0.34.2

### Patch Changes

- 5cf461b: "Review missing" no longer downgrades a grabbable pack to "Not a match" when the same release was found for several missing issues. When one issue's search rejected a pack (for example because that issue is outside the pack's range) and another issue's search accepted it, the review sheet could keep whichever verdict arrived first — hiding a pack you could grab, or anchoring the grab on an issue the pack does not contain. The accepted verdict now always wins, and the grab anchors on an issue the pack actually covers.

## 0.34.1

### Patch Changes

- 835c307: Usenet downloads are no longer quarantined at completion with "immutable_payload_conflict:provider". The download pipeline recorded the provider two different ways for the same download — as "DrunkenSlug (newznab)" when the release was grabbed and as plain "DrunkenSlug" when the download finished — so the safety check that guards against a download changing identity mid-flight fired on every completed NZBGet download, sending it to Needs attention instead of importing it. Both spellings now resolve to the same provider, and existing pipeline records written under the old spelling are reconciled automatically on the next startup.
- 0bbc620: Downloads that were falsely marked as imported before v0.34.0's recovery fix are now healed automatically. That fix stopped startup recovery from reporting *import / succeeded* for downloads that were never actually moved into the library, but rows already corrupted by earlier versions stayed permanently stuck: the pipeline considered them finished, so no future startup would ever look at them again, while the files sat stranded in the download directory. On the next startup, recovery now re-examines finished pipeline records that the library itself contradicts — no stored file location, no Downloaded status, and no operator decision such as Ignored or Archived — and puts them back through the normal recovery path. When the completed download folder can still be resolved, the import runs for real; otherwise the item lands in Needs attention as "download finished but was never imported into the library", with the files still in the download directory ready for a manual import. Genuinely imported items, one-off downloads, and issues from removed series are left untouched.

## 0.34.0

### Minor Changes

- 48383ed: Searches can now match pack releases from any indexer, not just DDL. When a series has *Allow packs* enabled (which still requires torrent search to be on), a result like `Solo Leveling v01-14` or `Invincible #001-144` is recognized as a multi-volume or multi-issue pack instead of being thrown away for having no single issue number. Comicarr checks the pack against what the series is missing, and one grab marks every issue it covers as Snatched — so during "Search all missing", the queued searches for the rest of those issues stop instead of hunting for each one individually. A volume pack covers every chapter belonging to its volumes, and only ever matches volume-tracked series, so a `v01-14` release can never claim issues 1–14 of an issue-tracked comic.
- cf8638c: The series page now has **Review missing**, an Interactive release search for the series' eligible missing issues. Results include packs, show which missing issues each release would satisfy, and a single grab can cover more than one issue. Per-issue Interactive release search is unchanged.

### Patch Changes

- 882db3b: The web UI stays responsive while "Override and grab this release" is processing. The grab's revalidation and download-client handoff now run off the server's request loop, so other tabs and pages load normally instead of hanging until the grab finishes or fails. The same fix covers starting an Interactive release search, series "Search all missing", single-issue search, and AI story arc generation. Grabbing a release while another grab is still processing now answers immediately with "Another release grab is already being processed" instead of silently waiting its turn.
- 533a106: Refreshing a manga series rematches the folder with the series' bare-number setting, so a volume file like `Naruto 12.cbr` marks the chapters in volume 12 instead of being read as issue 12.
- 05d7e98: Manga series now actually refresh on the database-update schedule, search only the blended frontier (or the per-series volumes/chapters toggle), and interpret bare filenames like `Naruto 12.cbr` using the series setting on import, scan, and post-process.
- 7d67f3e: Startup recovery no longer reports *import / succeeded* for downloads that were never actually moved into the library. Previously, recovery could trust old download-history state as proof of completion and mark an item post-processed without running file placement, leaving the files stranded in the download directory while activity claimed a successful import. Recovery now also checks the library itself (the issue's stored location or Downloaded status) before closing an item out. When the download really did finish but was never imported, recovery re-runs the import if it can resolve the completed folder; otherwise the item lands in Needs attention as "download finished but was never imported into the library", with the files still in the download directory ready for a manual import.

## 0.33.0

### Minor Changes

- 315b4b6: Torznab indexers can now be added, edited, and removed in Settings → Search, next to the existing Newznab editor. You no longer have to hand-edit `extra_torznabs` in `config.ini` to manage torrent indexers.

### Patch Changes

- 8ab35db: Adding a manga now returns immediately and populates chapters in the background, the same way adding a comic does. Failures show up in Activity instead of hanging or silently dying in the request.
- 9176fe5: Manga filenames with a bare number (`Naruto 12.cbr`) can now be treated as a volume, a chapter, or auto — auto compares the folder's numbers to the series' known volume and chapter counts. Prefixed names like `One Piece v10.cbz` stay volumes.
- c14fbdc: Library and series-detail covers now load from Comicarr's local cache (or a same-origin fallback) instead of hotlinking MangaDex, so manga series no longer show the "You can read this at MANGADEX" placeholder.
- 6654ea1: Searching a manga series now targets the blended frontier by default — missing released volumes plus chapters beyond the last volume — with per-series volumes-only and chapters-only modes.
- 0d5c41e: Manga series now have a defined chapter and volume ledger: owning a volume covers the chapters it is known to contain (without counting them as individually owned), and the default missing set is released volumes plus chapters beyond the last released volume.
- 551140d: Manga series now refresh on a schedule: empty chapter ledgers are healed in place (no re-add), new MangaDex chapters are polled, and wanted chapters are searched. Prefix-stamped series stay visible even if ContentType was backfilled as comic.
- 9b236be: The series-detail header now shows a real last-refresh time (or "unsynced" when there isn't one) and renders the series description instead of leaving every title looking unsynced.

## 0.32.0

### Minor Changes

- 09984d7: Each issue on a series page (and the matching annual and story-arc rows) now has an Interactive Search action that opens the release picker for that issue, so you do not have to leave the page and find it again under Releases.
- c7fa5ad: The series page now has a "View on ComicVine", "View on MangaDex", or "View on MyAnimeList" link for the catalog that issued the series. MyAnimeList series also get a MangaDex link when that chapter source is known.
- 33c0d16: You can stop an in-flight search or an open download/post-processing item from Activity. The status bar's in-flight list now has a Stop action that moves that item to cancelled instead of leaving you to wait for it to finish or fail.

### Patch Changes

- 1efbdf4: The status bar's "N in flight" count now opens Activity on exactly those items — running searches and open download/post-processing rows — instead of a generic unfiltered Activity page.
- 334abb9: The Settings → Logs console now uses the available page width and wraps long lines, so debug output no longer requires sideways scrolling in a narrow centered column.
- e35ed19: Completed NZBGet downloads are imported from the files actually sitting in the job folder. Comicarr used to look for a file with the same name as the release inside that folder, miss the real `.cbr`/`.cbz`, and mark a successful download as failed.
- d4b4d73: Restart recovery of a finished SABnzbd or NZBGet download now keeps the completed folder the downloader already reported. Comicarr used to throw away that path and then fail post-processing with "nzb_folder is required", leaving a successful download stuck after a restart.
- acf1db1: Coded Settings dropdowns (for example NZB client) now show the option name on first load. They used to show the raw stored value until you opened the menu once.

## 0.31.0

### Minor Changes

- d41ab03: Needs attention now uses one actionable work queue everywhere. The Activity
  preview, Dashboard count, triage view, and resolution actions share the same
  membership and action rules, so self-recoverable failures no longer appear in
  one place while disappearing from another.

  Custom integrations should move to `GET /api/attention` and
  `POST /api/attention/resolve`. The existing Activity preview and Downloads
  resolution routes remain available for this release and will be removed in the
  next release. `GET /api/downloads/needs-attention` is already gone in this
  release with no deprecation window — scripts polling it should switch to
  `GET /api/attention` now.

## 0.30.1

### Patch Changes

- 1dd8dc7: The Newznab categories you set are now the categories Comicarr searches. Whatever you typed into **Settings → Search → Categories** was being folded into a legacy field that also carries the indexer's RSS user ID, and the searcher could not tell the two apart — so it fell back to its built-in comics category on every Usenet query, and the Settings page displayed the value you entered as though it were in use. Restricting or widening your categories had no effect, and no error said so.

  The RSS user ID now has its own field beside Categories, so each means one thing. Existing indexers are re-read on upgrade: if the box shows fewer categories than you remember typing, that is the part that was actually reaching your indexer, and you can now correct it. Newly added indexers default to `7030` (Books/Comics) instead of `5030`, which is a TV category and was never right for this application.

  Two related fixes to how providers are stored. An indexer whose _verify TLS_ or _enabled_ field was written as `True`/`False` rather than `1`/`0` — the shape produced when a legacy `torznab_*` block is absorbed, and present in some configs inherited from Mylar3 — was reported as enabled on the Acquisition tab while the searcher skipped it entirely, or took the search down with an error when it tried to read the TLS setting. Both fields are now normalised wherever configuration is read or written, so every part of Comicarr agrees on what a provider is set to. And an absorbed `torznab_*` entry now verifies TLS certificates by default rather than silently arriving with verification off.

  Finally, the log messages about inert `torznab_*` fields no longer point you at a Settings UI that cannot edit Torznab providers. They now name `extra_torznabs` under `[Torznab]` in `config.ini` and show the entry format.

## 0.30.0

### Minor Changes

- 97b1687: Add issue-scoped interactive release search with explainable candidates and deliberate, safely revalidated grabs.

### Patch Changes

- 1f1dd78: Let operators classify any series as comic or manga from its detail page, independent of metadata provider. Honor that stored classification during search, refresh, and post-processing.

## 0.29.1

### Patch Changes

- a5a7dc1: Hand-edited legacy `torznab_*` fields under `[Torznab]` in config.ini no longer sit silently inert. A complete legacy entry (name, host, API key, category) is folded into the real multi-provider `extra_torznabs` list on startup and the stale keys are removed; an incomplete one is called out in the log with a pointer to the Settings UI instead of being ignored. (#631)
- a5a7dc1: Pack and bundle releases can now actually be matched. Each series page has two new Search options — **Allow packs** accepts multi-issue/volume bundle releases (the norm for manga and manhwa torrents), and **Ignore book type** lets results through when the release's book type (TPB, GN, …) differs from the series. These per-series flags existed in the database but had no way to be set, so packs were rejected for every series. Pack matching also no longer requires the 32P tracker to be enabled — any torrent or Torznab provider qualifies once torrent search is on. (#632, #633)

## 0.29.0

### Minor Changes

- c5b7cd4: Read your logs without leaving Comicarr. Settings has a new **Logs** section: the tail of `comicarr.log` in a console you can filter by severity and copy straight into a bug report, with the log level dial sitting right above it. Raise the level, reproduce the problem, and read what happened — without a shell, a `docker exec`, or a restart.

  The dial is honest about who is in charge. If a `--log-level` flag or `COMICARR_LOG_LEVEL` is setting the level, the page says so, names the level actually running and the one the next restart will bring back, and explains that the value you save here applies immediately but will not survive that restart until the pin is removed. When nothing overrides it, the page stays quiet and the dial simply is what runs.

  The header shows where the log file lives and how much history is kept (`10 MB × 5 files`) so you can see the ceiling before turning verbosity up. You can pull the last 200, 1,000, or 5,000 lines. Provider secrets are still redacted before any line leaves the server, and only the current log file is read — rotated files stay where they are.

### Patch Changes

- 08e1f54: Docker containers now log normally. The image used to start Comicarr with `--quiet` hardcoded, so `docker logs` showed almost nothing and no setting could raise it — the level you chose in Settings was overruled on every start. That argument is gone: containers now run at the normal level, `docker logs` shows what the server is doing, and the level is yours to set. Change it in Settings, or set `COMICARR_LOG_LEVEL` to `0`, `1`, or `2` in your compose file when you want it fixed regardless of Settings. The container banner says which of the two is in effect at startup.

  Expect more output than before after upgrading — that is the fix, not a side effect. Turn it down in Settings if you want less.

- 173d9f9: Debug logging now includes useful folder-scan diagnostics without a second hidden switch. Comicarr removes the legacy `folder_scan_log_verbose` setting during the configuration upgrade; set the single Log level to `2 · Debug` when diagnosing scan matching. Candidate-heavy scans now summarize their work per input file instead of flooding the log with one line for every comparison.
- 90e19a0: The logging level you save in Settings now takes effect immediately, with no restart. Previously the new level was written to the config file and then ignored until the server came back up — which is exactly the wrong moment, since you usually turn verbosity up to catch a problem that is happening right now, and restarting throws away the state you were trying to capture. Turn the dial up, reproduce the problem, read the logs. Out-of-range numbers are clamped to `0`–`2` as they are everywhere else, and a value that is not a number is refused rather than saved and silently dropped at the next start.
- 25f839b: You can now set the logging verbosity without editing the config file. `--log-level 0|1|2` on the command line and the `COMICARR_LOG_LEVEL` environment variable both set it, and each is honoured only when you actually supply it — a startup argument wins over the environment variable, which wins over the level saved in Settings. An out-of-range number is clamped instead of refusing to start, an unreadable one is reported and skipped, and whichever source wins says on startup what it overrode. `--quiet` still works as before but now prints a deprecation notice pointing at `--log-level 0`.
- 955504e: Changing the logging level now does what you asked for. Raising verbosity no longer silences console output — under Docker it previously did exactly that, so there was no way to get more detail out of a container. Lowering it now takes effect immediately instead of leaving the previous, noisier level in place. Quiet mode means warnings and errors only rather than near-total silence, so a failure still reaches you with the dial turned down.
- 16fe65d: The log level can now be set by name as well as by number. `warning`, `info`, and `debug` work anywhere the number did — `--log-level debug` on the command line, `COMICARR_LOG_LEVEL=debug` in your compose file, or `LOG_LEVEL = debug` in `config.ini`. Numbers are unchanged, so nothing you already have needs editing, and capitalisation does not matter.

  The names describe what each level actually does: level `0` is `warning` because it emits warnings and errors. It was previously described as "quiet", which suggested silence and was never true — turning the dial down has always kept failures visible.

  Startup messages now name the level both ways, so it is obvious which setting produced it: `Log level 2 (debug) from startup argument overrides 1 (info) from the config file`.

  `--verbose` and `-v` are now deprecated aliases for `--log-level debug`, joining `--quiet` and `-q` (aliases for `--log-level warning`). All four keep working and will continue to — they print a note pointing at `--log-level`, which is the one flag that sets the level directly.

- 22098c1: Warnings and errors now reach your logs on Docker. Comicarr chose between two different logging implementations based on your system locale, and the one containers ended up on was missing pieces: certain warnings — "No COMIC*DIR configured", "Cannot find import directory", and others like them — raised an internal error instead of being written down, and unexpected failures were dropped entirely while the server tried to record them. Startup even announced it: *"errors WILL NOT be captured in the logs"\_. There is one logging implementation now, the same for every locale, so those messages appear in `comicarr.log`, in `docker logs`, and in the log list in the Web UI like everything else.

  Two things to expect after upgrading. Log lines from containers change shape slightly — `INFO :: comicarr.backup_files.539 : MainThread` in place of `INFO :: MainThread : maintenance.py:backup_files:539 :` — so an existing log file will show both styles either side of the upgrade. And with the dial turned all the way down, `docker logs` now shows warnings and errors rather than nothing at all, which is what level 0 was always meant to mean.

## 0.28.0

### Minor Changes

- 047e8a8: Settings → About can create a Support bundle for troubleshooting. Review the three files in the ZIP before attaching it to a public issue; share it privately with a maintainer if anything looks sensitive.

## 0.27.1

### Patch Changes

- ef8f7cc: Make blocked Usenet searches actionable with editable Newznab and SABnzbd settings, clearer route diagnostics, and credential-safe configuration updates.

## 0.27.0

### Minor Changes

- 86da2af: The dashboard now surfaces what needs your attention, not just whether the machinery is up. Below the health band it lists the same needs-attention groups the Activity Center already knows about — the series, the reason in plain language, and the actions that clear them — and when nothing is waiting it says so with a single quiet line: **Nothing needs you**.

  That sentence is only trustworthy next to the health band's last-successful-search line. Together they close the gap that let downloads stay broken for weeks while the dashboard looked fine: the health band catches a stalled pipeline, and this one catches the specific releases that already need a human decision. Actions taken here (retry, search again, import, stop wanting) are the same exits as on the full triage route, and the count updates as soon as they land — no manual refresh.

- 0d1105c: The dashboard now reads top to bottom in the order the questions actually matter: is the automation healthy, what needs you, what is happening, and only then what your library is. Health leads the page, needs-attention and in-flight sit together on the row beneath it, and recent activity and this week's releases follow. On a narrow window those two stack in the same order rather than reshuffling.

  **Library statistics are no longer the hero of the page.** The three large tiles at the top are gone, replaced by a single line of numbers below the timeline — series, issues held, and completion, now labelled **of known issues held** and marked _not a health metric_. Completion counts what is on disk against what Comicarr knows exists; it says nothing about whether downloading works, and it no longer sits next to the health band where it looked like it did.

  **Ask moves to the bottom of the page** and loses its suggestion chips. It is a way into chat, not an answer to any of the questions above it, and chips like "Anything stuck in the queue?" were making health claims that the health band now reports properly. The recent-chats card that sat beside "This week" goes with it; chat is reachable from the sidebar and the Ask bar.

- 38eda3c: The dashboard now says how much work is moving right now, across every download route — one line reading "12 in flight", and "12 in flight (3 recovered from a restart)" when some of that work has already survived a restart. The two figures are never added together: the recovered ones are part of the total, not extra.

  The **Queue** tile is gone. It counted direct downloads only, so an operator running SABnzbd saw "0 queued" while SABnzbd was actively downloading — a claim the dashboard could not back. The in-flight line answers the same question honestly for every route, and it reads the same source as the status indicator in the footer, so the two can never disagree. If that source cannot be read, the line says so instead of reporting a quiet system.

- 1445a9a: The dashboard's **Recent activity** panel now reads the same narrative stream as the Activity Center, so a failed grab or blocked download appears in the timeline instead of vanishing because it never reached the snatched table. That is the failure mode that let a broken downloader look like a quiet week: the old panel could only list things that had already been snatched.

  Each row uses the same sentence voice and deep-links as the Activity Center — failures read "Couldn't grab…", successes read "Grabbed…", and the subject links through to the issue or series. When nothing has happened, the empty state says **No activity in the last 30 days** and links into the full activity view, not the download-history table.

### Patch Changes

- 35415e3: The dashboard now opens with a health band that answers the only question worth opening it for: is anything broken right now? It reports whether a download route is usable, how many indexers are responding, and whether the workers are running — one quiet line when everything is fine, amber naming the specific component when it is not, and red with a link straight to the settings page that fixes it when nothing can get through.

  Alongside those it carries a **last successful search** line, which is the one that matters most. Every other signal reports the state of a component; this one reports whether searching has actually produced anything lately, and it goes amber once nothing has run for twice your search interval. That is the reading that catches the failure the rest of the page cannot: for weeks, downloads could be completely broken while every component reported itself fine and the dashboard looked like a quiet week. This line would have read "11 days ago".

  The band never guesses in your favour. If the health check itself cannot be reached, it says "Cannot determine health" rather than going quiet — an unanswered question is not good news. And the last-successful-search line is never hidden, at any age, including when nothing has ever run.

- ebef755: The dashboard no longer goes blank when one thing behind it breaks. Every panel — the library figures, the queue, recent activity, this week's releases, recent chats — now loads on its own. If one of them cannot be answered, that panel alone says "unavailable" and offers a retry next to it, and everything else on the page still works. Previously the whole page was built from a single request, so one failure took the page down entirely, and a failure that was quietly swallowed showed up as an empty panel — indistinguishable from a genuinely quiet week.

  That distinction is the point: an empty panel now means the answer really was nothing, and a broken one says so out loud. The panels also reserve their space while loading, so a slow one no longer shifts the page around as it arrives.

  The dashboard reads the same information in the same order as before, with one correction: the count above each panel now matches the rows beneath it. "Recent activity" could previously say ten events above a list of five.

## 0.26.4

### Patch Changes

- ff69928: Fixed usenet downloads never reaching SABnzbd. Instead of sending the NZB, Comicarr sent SAB a link pointing back at itself and expected SAB to come and fetch the file — from an address Comicarr had to guess (a network probe, a STUN lookup, or the `host_return` setting when both guessed wrong), at an endpoint that did not exist. Inside Docker the guessed address was the container's own short-lived IP, and the missing endpoint answered with a web page rather than an error, so nothing anywhere reported a problem: the snatch looked successful and the download simply never happened. Comicarr now uploads the .nzb to SABnzbd directly, the same way it already does for NZBGet, so the handoff finishes in one step and SAB's own reply confirms it. Your SAB category, priority, and certificate-verification settings are unchanged.

  Because no download client is ever handed a Comicarr address any more, the `host_return` setting has no purpose and is removed from `config.ini` automatically on first start after upgrading. Comicarr also no longer probes the network at startup to work out its own address.

- 455dafb: Fixed the "in flight" count reporting work that stopped happening long ago. When Comicarr restarted, it restored every unfinished search and refresh — correct for something a restart interrupted, but it also restored obligations that could never make progress, over and over, with nothing ever giving up on them. On a long-running install those accumulated into hundreds of entries the health count reported as active work, so the number told you nothing. Comicarr now gives up on an item that has come back from three restarts without ever finishing, records it as quarantined, and stops counting it. The bound is restarts rather than elapsed time, so an item that is simply queued behind a long backlog is never abandoned. Entries stranded before this shipped are cleared once on the first start after upgrading; nothing is lost, because whether an issue is wanted lives on the issue itself and anything still wanted is picked up by the next search.

  The status endpoint also reports `recovery_pending` alongside `in_flight`, so a surface can say "N in flight (K recovered from a restart)" instead of one number that hides the difference.

## 0.26.3

### Patch Changes

- b672dfc: Fixed a failed torrent download landing in manual review — and permanently blocking that issue from that provider — when the .torrent file simply could not be fetched. If the tracker was unreachable, timed out, or returned something unusable, Comicarr crashed inside the send step instead of reporting a clean failure. Because a crash there means "we do not know whether the download client got this", the attempt was filed for manual review, which is terminal: every later attempt on the same issue and provider was then refused before it even reached the client, so the 6-hourly search retried into the same wall forever while telling you nothing useful. A fetch that never reaches the download client is now reported as an ordinary failure and goes to Failed Download Handling, so the release can be retried normally. This affects all five torrent clients (rTorrent, Deluge, qBittorrent, Transmission, uTorrent).
- 6bfa938: Fixed Retry and Search again doing nothing for an issue that had landed in needs-attention. Once an attempt ended in manual review, that issue was permanently blocked from that provider: the retry re-wanted the issue and started a search, and the search then refused to hand anything to the download client — so the item quietly bounced back into needs-attention on the next cycle, forever, with nothing in the log to say why. Resolving a needs-attention item now genuinely releases it, so the next search can grab it again, however many times you need. An item you have _not_ resolved yet still blocks — it may be something your download client already has, and clearing it automatically would both hide it from you and download it twice — but the log now names the item and its reason instead of reporting an unexplained handoff failure.
- e652bfe: Fixed series refresh failing outright whenever it had issue or location changes to write. Refreshing a series looked up its database table under the wrong name, so the moment a refresh found something to update — a new issue, a changed status, a relocated series folder — the write raised `Unknown table for upsert` and the whole run was recorded as failed. Refreshes that happened to find nothing to change appeared to succeed, which is why this could go unnoticed while every real update was being dropped. The same defect affected annuals, the bulk series-location update after a config change, and the dynamic-name maintenance pass. All of them now write correctly, so a refresh actually persists what it finds.

## 0.26.2

### Patch Changes

- 99d0178: Fixed searches aborting and providers going dark for an hour whenever an indexer returned any error at all. A rate-limit response — Prowlarr's plain HTTP 429, the most common thing an indexer says when you search too often — was treated identically to the indexer being unreachable: Comicarr blocklisted the provider and abandoned the search. The check meant to distinguish the two cases had been written so that it always fired, so in practice every transient hiccup cost you the whole search cycle, and the next one 6 hours later. Comicarr now inspects the actual failure: if the provider answered at all, it is left enabled and only that one search is skipped, and only a genuine connection failure (refused, timed out, host or network unreachable) blocklists it. The same fix applies to the GetComics DDL provider. These failures also no longer dump a 130-entry table of system error codes into your logs on every occurrence.

## 0.26.1

### Patch Changes

- 0376408: Comicarr images are now published to Docker Hub as `comicarr/comicarr`, mirroring the existing GHCR images tag for tag from the same build. `docker pull comicarr/comicarr:latest` works, matching what the website has been advertising. Nothing changes for existing installs — `ghcr.io/frankieramirez/comicarr` remains the canonical reference and is still what the update instructions point at, since GHCR does not rate-limit anonymous pulls.
- 5dc0876: Fixed the `docker pull` command in the update-available popover, which pointed at an image tag that does not exist. Comicarr publishes bare-semver tags (`0.26.0`), but the popover copied a `v`-prefixed reference (`ghcr.io/frankieramirez/comicarr:v0.26.0`) that fails with a manifest-not-found error. The surrounding advice was also incomplete: pulling an image never moves a running container onto it, but the popover implied a plain pull was enough. Both paths are now spelled out — set the pinned tag in your compose file and `up -d`, or stop and remove the container and re-run it. The README says the same.

## 0.26.0

### Minor Changes

- 2999227: Needs attention now has a "select all" checkbox in the filter bar, so every visible issue can be selected at once instead of checking cards one by one. It follows the active filters — narrow to Failed or the last 7 days first and only those issues are grabbed — and it shows a dash when only some are picked.
- a85a8bc: The needs-attention band no longer asks you to babysit failures Comicarr can handle itself. After a restart, downloads that vanished from the client, bad DDL links, and similar dead ends are returned to the acquisition cycle automatically — blocklisted when the release is gone, re-wanted so the next sweep can find a different source — instead of stacking up as hundreds of red cards you can only "retry" by hand.

  What still needs you stays on the band: files that downloaded but never made it into the library, downloads waiting on a decision only you can make, and failures where you turned auto-handling off. Those still group by series and cause, still open the Needs attention page, and still clear only when you act.

  Under the hood every failure reason is classified once, in code. New reasons have to declare whether they belong on the band before they can merge, so the next bulk failure can't recreate the old pile.

## 0.25.0

### Minor Changes

- 9a629c7: The needs-attention band no longer buries the Activity timeline. Instead of one red row per failure — several hundred of them on a busy install, pushing the feed off the bottom of the page — the band now shows at most five cards in a single fixed-height row, and the timeline sits directly beneath it no matter how much has gone wrong.

  Failures are grouped by series and cause, so a restart that stranded 47 issues of one title reads as one card marked `×47` rather than 47 identical lines. Each card names the series, says what went wrong in plain language instead of `downloaded_invalid_artifact_command:PostProcessCommandError`, and is colour-coded by what it wants from you: red when Comicarr couldn't finish, amber when it's waiting on your decision. Newest trouble ranks first.

  A new **Needs attention** page at `/activity/attention` is where you actually work through them. It lists every group, filters by stage and age, searches by series or reason, and lets you select several at once. The `⚠ N need attention` count in the status bar now counts distinct problems rather than rows, and clicking it lands here. Activity keeps its three tabs — Timeline, Direct Downloads, Download History — unchanged.

  Group and bulk actions fan out over every issue behind a card in one click. Failures are per-issue: if one of sixteen can't be retried, the other fifteen still clear and you get told which one didn't, rather than losing the whole batch. Comicarr processes 25 issues per action and says how many it left for the next click.

  **Ignore is now Stop wanting**, everywhere. It always meant "mark this ignored in the library and stop searching for it" — not "dismiss this alert" — and the old name invited the wrong reading. Stopping two or more issues at once now asks you to confirm, naming the series, the count, and what happens.

## 0.24.1

### Patch Changes

- ea4f1b2: Open Activity surfaces now refresh the moment work happens instead of waiting out the 30s poll, and they catch up immediately after a dropped connection. Bursty work — a search run grabbing dozens of issues — costs one refresh, not one per issue.

  Toasts are quieter and more useful: Comicarr interrupts you once when something starts needing attention, then stays silent until the needs-attention count clears. Routine progress no longer toasts at all. The noisy "Search Complete", "Task Complete", and duplicate "Series Added" pop-ups are gone; the Activity timeline carries that history instead. A server restart now says so, and the status bar reports `unreachable` when the connection has been down long enough to matter rather than only after the next health check.

- 3e18796: Pagination controls on Library, Search, Wanted, and Activity now stay on the bottom edge of the window. The rows scroll inside the table while the page header, filters, and the pager stay in place, so moving to the next page no longer means scrolling to the end of the list first.

  Every table now shares one footer: it reads `21–40 of 143` so you can see where you are in the results rather than just how many there are, and single-page tables drop the pager instead of showing prev and next greyed out.

## 0.24.0

### Minor Changes

- 9301ee5: The Activity timeline now records real library work as it happens — grabs, downloads, imports, series adds and refreshes, metatagging, and search run summaries — instead of the old unused global message slots. Failed downloads and completed search runs show up as plain-language rows with distinct reasons.

## 0.23.0

### Minor Changes

- cc88c15: Activity now opens on a Timeline tab (with Direct Downloads and Download History beside it). A pinned needs-attention band shows actionable failures above a ledger-style feed of plain-language stories, and series/issue detail pages deep-link into a scoped Activity view.
- e6e12af: The bottom status bar now shows quiet activity counts (`M in flight`, optional `⚠ K need attention`, or `idle`) instead of the old DDL `queue: N active` line. Click the activity text to open Activity.
- 690acb9: After an upgrade, Comicarr shows a What's New modal once until you acknowledge it, and keeps a permanent What's new history under Settings → About.

## 0.22.0

### Minor Changes

- de44564: Comicarr now runs a daily **Ledger Retention** job that prunes old acquisition, pipeline journal, maintenance, and AI activity ledger rows under fixed age and count rules, so those tables stop growing without bound.
- 8c86384: Failed and manual-review downloads on the needs-attention work queue can be cleared with retry, search again, ignore, or import — without rewriting pipeline stage history.
- 60a8c70: When release announcements are enabled (`announce_releases = True` under `[Git]` in `config.ini`; default off), Comicarr sends **one** outbound message through every enabled notifier after a check finds the install behind — body is `{current} → {latest}` plus the GitHub release URL. The same remote version is not re-announced every check interval. Snatch/grab notifier flags are not reused.
- c58a06a: Settings → About now has an **Updates** group: turn automatic release checks on or off, choose whether to announce releases through enabled notifiers, see why update status looks quiet (including air-gapped or rate-limited installs), and run **Check now** even when automatic checks are off.
- 4bd5691: When an update is available, the sidebar version pill shows a quiet status dot. Opening it compares your install to the latest release, loads What’s new from the shared notes pipeline, and offers install-type **How to update** steps plus a Release link — without applying the update in-app.

## 0.21.0

### Minor Changes

- fca4d33: Update checks now compare the Changesets release version against GitHub `releases/latest` (semver `behind` / `current` / `unknown`) instead of counting commits. `GET /api/system/version` exposes `update_state`, `update_reason`, `release_version`, and a v-stripped `latest_version`; `commits_behind` is gone. Automatic release checks default **on** for new and existing installs (config version 16 rewrites a still-`False` `CHECK_GITHUB` to `True`). Comicarr contacts GitHub every 6 hours when checking is enabled — set `check_github = False` under `[Git]` in `config.ini` to opt out. The dead update toast path and `AUTO_UPDATE` self-apply are retired.
- 9522693: Wanted rows now show a live-sticky search annotation (searching…, no match · N tries, never searched) from the latest acquisition run item, without changing when an issue leaves Wanted.

### Patch Changes

- 0d586ab: Default `GIT_USER` now points at the Comicarr project owner so update checks hit the real repository instead of an unrelated third-party one.
- 32b9084: Failed downloads now terminalize `pipeline_journal` so needs-attention and in-flight counts stay honest when a download fails or auto-retry re-searches.

## 0.20.12

### Patch Changes

- e1601bf: Show one release version across the sidebar, Settings, and About instead of mixing the package badge with a git SHA or stale install metadata.
- b7c8c6d: Render unknown series issue dates as a placeholder instead of the `0000-00-00` storage sentinel.
- 5ec70d4: Wanted filtering now searches the full queue, not only the currently loaded page. Typing a filter term sends it to `/api/wanted` so match count, pagination total, and Next/Previous all describe the same filtered result set — matches that used to sit on page 2 are no longer invisible from page 1.

## 0.20.11

### Patch Changes

- ad7a747: Fix the AI chat thread list returning HTTP 500 on ordinary page loads after upgrading past pre-library-chat installs. Schema validation now requires the complete schema for the _stamped_ Alembic revision rather than the migration head, so `0002` databases missing `ai_chat_*` tables can reach `0003_library_chat` and the recent-chats endpoint can return an empty or populated list.
- 14b0403: Keep Library list series titles readable at phone widths by adapting the list row to a title-first three-column layout below the md breakpoint.
- d9970c1: Fix series issue title links so they open the issue detail page instead of redirecting to the Dashboard
- 88832e9: Fix Story Arcs search so Enter, the Search button, and the empty-state action submit the query and render provider results or clear empty/error states

## 0.20.10

### Patch Changes

- d1b93d0: Opening the Library with an out-of-range page in the URL (e.g. `?page=99`) still shows the last real page, but the URL is no longer rewritten to that page — it stays exactly as entered. The rewrite could not tell "rows have not loaded yet" from "genuinely past the end", which is what used to strip the page from cold deep links.

## 0.20.9

### Patch Changes

- 923ad54: Clearing an AI number field (timeout, requests per minute, daily token limit) no longer fails the whole settings save with "Failed to save configuration" — the field now falls back to its default (30 / 20 / 100000) like the other numeric settings.
- 12916e8: The Metron Password field in Settings → API now actually saves. `METRON_PASSWORD` was never registered as writable, so every save silently dropped it — the "Password saved" indicator could only ever reflect a value set outside the UI. The password is stored encrypted like the other secrets, and an empty field leaves a previously saved password unchanged.
- 2617227: Fix the Library table keeping a filtered-out series selected. Selecting a series and then filtering it out of view left it selected: the bulk bar still read "1 selected" and Delete, Pause, and Resume would still act on a series you could no longer see. The selection now follows the view — a series the filters remove is dropped from the selection, and comes back deselected when the filter is cleared. Selections still survive paging, since a series on another page is only out of sight, not filtered out.

## 0.20.8

### Patch Changes

- 6a4b634: Remove the unreachable `IssuesTable` component and the code that existed only to support it. The component was dropped from the series detail page during the frontend redesign and has had no caller since, along with its bulk-metatag hook, progress-bar cell and two supporting types. No user-visible behaviour changes.

## 0.20.7

### Patch Changes

- 3ca42aa: Re-raise SystemExit after config transaction rollback instead of swallowing it as a failed save
- f12c991: Fix the Library page dropping a deep-linked page number. Opening or reloading `/library?page=2` rendered the first page and stripped `page` from the URL, so bookmarks and shared links always landed on page one. Two independent causes had to be addressed: the page-clamp effect ran while the series list was still empty, and TanStack Table's automatic page reset fired after the first render that had rows, undoing the page the URL asked for. A page number that is genuinely out of range still settles onto the last page, and changing the row set still returns you to the first page.

## 0.20.6

### Patch Changes

- 979d94c: Upgrade `nuqs` to 2.9.2, which fixes an upstream bug where URL-backed state could permanently desync from the URL after React discarded a render (nuqs#1501). The library's React Router adapter on React 19 was affected, and the Library page's sorting, filtering and pagination are the state this repo keeps in the URL.

## 0.20.5

### Patch Changes

- 1876c6f: Fix Mylar3 config migration discarding every setting when the source config used NZBsu or DOGnzb

  `_BAD_DEFINITIONS` carried seven remapping entries for NZBsu and DOGnzb — providers Mylar3 shipped built in and Comicarr no longer defines. `migrate_mylar3_config` reads that table independently of `_CONFIG_DEFINITIONS`, so a `config.ini` with an `[NZBsu]` or `[DOGnzb]` section produced keys nothing could define. `process_kwargs` then raised `KeyError` inside `writeconfig`, and the caller swallowed it as "config migration failed (data migration succeeded)" — so all 400+ settings were dropped and the install came up on defaults, with one log line as the only trace.

  The seven entries are removed, and the migration now skips any undefined key with a warning instead of losing the whole batch to it.

## 0.20.4

### Patch Changes

- ecc6cd8: Honour the file operation setting when finalizing a manual import. Confirming an import always moved files into the series folder regardless of whether File Operations was set to copy, hardlink, or softlink — so operators using a link mode to keep their download folder intact lost the source file on every manual import. Finalization now copies, hardlinks, or symlinks to match the setting, and only consumes the source under `move`.
- 85d1830: Route manga post-processing through the shared file placement stage. Sixty-five lines of replace-what-is-there policy — recognising a chapter an earlier pass already placed, moving an existing chapter aside rather than deleting it, putting it back when placement fails — move out of the post-processor and into the one module that owns placement.
- 3462841: Route the remaining post-processor file placements through the shared placement stage, so every one of them reads the file operation setting at the moment it runs rather than from a value passed in earlier.
- 0ab31e2: Route story-arc directory placement through the shared placement stage and remove the two legacy file-operation helpers it was the last caller of. Every file Comicarr places now goes through one module that reads the file operation setting at the moment it runs, and an architecture test keeps it that way.

## 0.20.3

### Patch Changes

- 5eab8db: Surface the actual reason a search is blocked instead of a generic placeholder.

  When no acquisition route was handoff-ready, the search-missing preview and the
  Wanted force-search both read a `reason` key that `get_search_health()` never
  returns, so every blocked search reported `no_viable_acquisition_route` no matter
  the cause. Route readiness already computes a specific blocker per route
  (`path_not_ready`, `client_not_ready`, `disabled`, `providers_temporarily_blocked`,
  a maintenance hold); the blocked response now reports the one closest to ready,
  and the series search dialog explains it in plain language while keeping the raw
  code visible for support.

- f01a1f7: Add a single file placement stage that reads the file operation setting at call time. Callers pass intent — what the file is for, and what to do if the destination is occupied — instead of a resolved mode, so no caller can bind a stale setting and place a file the wrong way. Nothing routes through it yet.

## 0.20.2

### Patch Changes

- 1ff6148: Record API key regeneration as an audit log event with the user and originating IP. Rotation revokes every outstanding API credential, so integrations start failing immediately — previously nothing in the log explained why.

## 0.20.1

### Patch Changes

- 8c6a834: Route every "is this manga, and which provider owns it?" decision through a single `series_kind` module instead of 23 copied ID-prefix checks.

## 0.20.0

### Minor Changes

- ea4b9e9: Add a dedicated saved Library Chat workspace with image attachments.
- ea4b9e9: Redesign the chat workspace and move its entry point out of the sidebar navigation. Chat now opens from a pinned "Ask Comicarr" launcher above the account menu (or ⌘⇧K), the workspace gains a grouped and searchable thread rail, a thread header with the answering model, and a calmer transcript, and the dashboard gets an ask bar plus a recent-chats list in place of the command hint card.

### Patch Changes

- ea4b9e9: Report a pull-list outage in plain language instead of dumping raw response
  headers into the log. When the pull-list host is unhealthy, Cloudflare answers
  on its behalf; only one of those replies was recognised, so the rest were
  logged as an unreadable header dump. All of them now explain that the source is
  temporarily unreachable and that the data shown may be stale, including how
  long upstream asked us to wait when it says so.

## 0.19.14

### Patch Changes

- 1f58860: Fix torrents snatched through qBittorrent, Transmission or uTorrent never being
  monitored. They were sent to the client successfully and then left in Snatched
  forever: nothing polled them, post-processing never ran, and a restart could not
  pick them back up. All five torrent clients are now polled through one code
  path, and a client being unreachable is kept distinct from a torrent genuinely
  being gone, so an outage no longer looks like a lost download.

  The auto-snatch worker now also starts for uTorrent, Transmission and
  qBittorrent — and for a local-post-processing-only setup — so the releases those
  clients queue are actually consumed instead of piling up unread. Torrents paused
  for the local post-processing copy are resumed even when the copy fails, the
  on-snatch script keeps firing for the three newly monitored clients, and every
  qBittorrent and uTorrent WebUI call now has a timeout so one hung client can no
  longer stall monitoring for every download.

- b5ec0d4: Fix saving settings failing whenever the RSS check interval or database update
  interval was changed. Both fields were sent under names the configuration did
  not recognise, which rolled back the entire save — every other setting changed
  at the same time was discarded without a visible error.

  Interval changes now also reach the running scheduler, which they never did, so
  a new search or RSS cadence takes effect without a restart. The database update
  interval is a real setting now and survives a restart instead of resetting to 24
  hours.

  Setting an interval to zero and then correcting it no longer leaves that
  background job switched off. Jobs paused deliberately — from the jobs page, or
  by turning RSS off — still stay paused. A database update interval below an
  hour is raised to an hour, the way the search and RSS intervals already were,
  so a negative value can no longer schedule the updater to run without pause.

- 332bab6: Fix MyAnimeList cover art being blocked by the browser security policy. The
  list of hosts trusted to serve cover images and the Content-Security-Policy
  that permits the browser to load them are now derived from one source, so they
  cannot drift apart again.
- 95fba47: Fix MyAnimeList manga series being treated as comics in two places: downloads
  were post-processed down the ComicVine path instead of the manga path, and the
  scheduled chapter check skipped them entirely, so they never picked up new
  chapters. MangaDex-added series now also record their MangaDex id, which the
  "already in library" check on search results depends on.
- 159f47e: Fix bulk actions on the Wanted and Upcoming lists doing nothing. Selecting rows
  never registered, so the action bar reported no selection and Search or Skip ran
  against an empty set.

  Clearing the selection, changing page, or a row disappearing now also unchecks
  the rows, so a later bulk action cannot skip issues you already cleared or that
  are no longer on screen. A bulk Skip or Mark Wanted that fails partway through
  now reports how many issues were applied and keeps only the failures selected,
  instead of reporting a total failure and retrying the ones that succeeded.

- 98cb480: Fix manga post-processing deleting the downloaded file when the file operation
  is set to hardlink or softlink. Both modes are meant to leave the download in
  place; the manga path moved it regardless, so the original was destroyed. It now
  uses the same mode-aware file placement as the rest of post-processing.

  Manga chapters that are already in the library also import correctly again. A
  repack, a manual re-run, or a post-crash retry now replaces the existing file
  under every file operation mode, instead of failing on the hardlink and softlink
  modes and leaving the chapter unimported.

- 117321b: Fix the version and update-available information never changing after startup.
  The scheduled version check wrote to a copy of the state that the API does not
  read, so a new release was never reported once the process was running. The
  branch name, which nothing ever set, is now reported too. A version check that
  fails to reach GitHub now keeps the last known result instead of reporting
  "up to date".

## 0.19.13

### Patch Changes

- 544eb20: Fix MAL manga series: rescan no longer crashes on chapters without dates, Refresh routes `mal-` IDs through the MAL importer instead of ComicVine, and MAL cover images now display (CSP allowlist plus local cover caching).

## 0.19.12

### Patch Changes

- d692778: Prevent manual imports from overwriting files created during finalization.

## 0.19.11

### Patch Changes

- 7d1c77a: Fix Library pagination controls resetting to the first page.

## 0.19.10

### Patch Changes

- ecf8b0c: Fix Library filters (empty dropdowns, double chevrons, broken search) and unify view toggle, search, and filter chips into one action bar.

## 0.19.9

### Patch Changes

- ad8a35a: Restore legacy MyAnimeList manga covers by normalizing provider image URLs to the MAL CDN.

## 0.19.8

### Patch Changes

- b56f7dc: Restore manga covers and chapter rows when adding MAL series, and fix library inbox matching so scanned manga files can be processed.

## 0.19.7

### Patch Changes

- fd4af61: Show live library, API, and download queue status in the application top bar.

## 0.19.6

### Patch Changes

- ac143fa: Improve the application error recovery screen with clearer guidance and reload controls.

## 0.19.5

### Patch Changes

- 3d626f0: Revoke all active UI sessions durably on logout while preserving the current session when secure key rotation fails.
- 2f59687: Persist additional Newznab and Torznab credentials transactionally with encrypted API keys and truthful save failures, while scrubbing provider secrets from diagnostics and retained config backups.
- 64aea8c: Keep clients, database connections, and runtime context open for terminal process exit when a scheduler job or worker remains alive after its bounded shutdown drain.
- 61249df: Harden bundled downloader integrations and package vendor clients under Comicarr's supported namespace.
- 5bd9fdf: Fix modern backend correctness hazards and enforce a strict lint ratchet for active application code.
- 0433c04: Reject empty, multiple, partial, unknown, and structurally spoofed Alembic revision states before schema mutation, and verify legacy adoption across every supported database dialect.

## 0.19.4

### Patch Changes

- 2e0b8da: Fix library scan reconciliation so detected files are recorded on their issues, and sort matched scan results before unmatched folders.

## 0.19.3

### Patch Changes

- 743a908: Fix library scans so existing comic series are reconciled instead of reported as unmatched.

## 0.19.2

### Patch Changes

- 59fd790: Make library scan progress and import confirmation visible across the Dashboard and Import pages.
- d5d338f: Keep search route loading visible, harden health diagnostics, and allow a single Wanted issue to be searched without forcing the backlog.
- 0f19c09: Reconcile scanned comic folders with existing series and show the outcome in Import.

## 0.19.1

### Patch Changes

- 5816867: Prioritize operator-requested searches over restart recovery, ensure configured Torznab providers are searched, and expose safe provider-attempt diagnostics.

## 0.19.0

### Minor Changes

- b95001e: Restore reliable comic acquisition and recovery: durable search/refresh workers, reservation-before-submit handoffs, acquisition run ledgers, route health, evidence-driven repair, and server-side Search all missing. Add an operator recovery runbook; the current canary permit authorizes or cancels one exact handoff, while a future persisted-candidate executor is required before it can prove a full production canary.

## 0.18.9

### Patch Changes

- 7157998: Restore current operational dashboard data and add a safe, observable weekly release refresh.

## 0.18.8

### Patch Changes

- 476e5bd: Fix scheduled updates for manga libraries, rebuild Activity with searchable sortable paginated tables, show accurate live queue counts and relative activity times, and add a dashboard library-scan action.

## 0.18.7

### Patch Changes

- 860faea: Show the real app version in the sidebar, login screen, and onboarding welcome step instead of a hardcoded 0.15 / v0.15.1 badge.

## 0.18.6

### Patch Changes

- 0450b4a: Keep server-sent event streams responsive under burst traffic by replacing stale queued updates without emitting event-loop errors.
- 2de9e62: Deduplicate legacy database rows across migration batches and report target constraint conflicts as failed migrations.
- a9df84e: Fix AI library completion filters so percentage queries work on SQLite and preserve inclusive bounds, ordering, and limits.
- 8f8fd4e: Validate and persist reconstructable direct-download jobs, keep malformed jobs from stopping the worker, and hold the GetComics download lock through archive publication.
- cd53fb6: Keep provider downloads inside Comicarr's configured directories, publish completed files atomically, and reject remote ZIP archives that would expand beyond safe resource limits.
- d8a05f1: Validate series directories against configured library roots and preserve database records when directory removal fails.
- e1cbccf: Repair atomic upserts on legacy SQLite databases with an isolated safety snapshot and transactional unique indexes that preserve historical null or empty-key rows.
- ee651ca: Persist config changes through a shared transaction boundary, encrypt secrets before disk writes, preserve private file permissions, and report storage failures without committing runtime config state.
- 7298807: Stop logging 32P runtime credentials and scrub previously written credential lines from support carepackages.

## 0.18.5

### Patch Changes

- 027d784: Harden artwork cache paths and cover image fetches against path traversal and SSRF (allowlisted hosts, no redirects, size and content-type caps).
- 37ff1f7: Fix Discord and sibling webhook notifiers so successful deliveries are reported correctly and network errors return false instead of raising.

## 0.18.4

### Patch Changes

- 2ef88d3: Fix API key regeneration persistence, secret redaction handling, dependency floors, and E2E regression coverage.

## 0.18.3

### Patch Changes

- 2a6b0db: Fix manual import matching so selected files are finalized before pending import rows are marked imported.

## 0.18.2

### Patch Changes

- b29dad4: Fix manual import matching so selected manga imports are finalized and stale pending import records can be ignored or deleted from the review table.

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.18.1](https://github.com/frankieramirez/comicarr/compare/v0.18.0...v0.18.1) (2026-06-09)

### Bug Fixes

- address open GitHub issues [#149](https://github.com/frankieramirez/comicarr/issues/149), [#150](https://github.com/frankieramirez/comicarr/issues/150), [#158](https://github.com/frankieramirez/comicarr/issues/158), [#159](https://github.com/frankieramirez/comicarr/issues/159) ([#161](https://github.com/frankieramirez/comicarr/issues/161)) ([b4bbc97](https://github.com/frankieramirez/comicarr/commit/b4bbc978e5907466ccef17572fb3609baea402ff))

## [0.18.0](https://github.com/frankieramirez/comicarr/compare/v0.17.1...v0.18.0) (2026-05-17)

### Features

- Restart-durable download/post-process pipeline ([#156](https://github.com/frankieramirez/comicarr/issues/156)) ([49b569f](https://github.com/frankieramirez/comicarr/commit/49b569fe37970862c61408836bc43dce2c0456fd))

## [0.17.1](https://github.com/frankieramirez/comicarr/compare/v0.17.0...v0.17.1) (2026-04-20)

### Bug Fixes

- Render issue rows on series detail page ([#141](https://github.com/frankieramirez/comicarr/issues/141)) ([ba24726](https://github.com/frankieramirez/comicarr/commit/ba247265a9a4f7dad0a8767be56201b3646aabd0))

## [0.17.0](https://github.com/frankieramirez/comicarr/compare/v0.16.0...v0.17.0) (2026-04-19)

### Features

- Align library, releases, and wanted tables with redesign ([#139](https://github.com/frankieramirez/comicarr/issues/139)) ([4993293](https://github.com/frankieramirez/comicarr/commit/4993293c9956277704f17bdd2a4160eb6d4d94eb))

## [0.16.0](https://github.com/frankieramirez/comicarr/compare/v0.15.1...v0.16.0) (2026-04-19)

### Features

- Major frontend redesign ([#137](https://github.com/frankieramirez/comicarr/issues/137)) ([255438c](https://github.com/frankieramirez/comicarr/commit/255438c9794787cfbd260c167d4a4c3398b9181c))

## [0.15.1](https://github.com/frankieramirez/comicarr/compare/v0.15.0...v0.15.1) (2026-04-15)

### Bug Fixes

- Resolve library pagination not responding to clicks ([#135](https://github.com/frankieramirez/comicarr/issues/135)) ([db39a8b](https://github.com/frankieramirez/comicarr/commit/db39a8ba8cb30a0486fb9c7080540efd4b3a3fcd))

## [0.15.0](https://github.com/frankieramirez/comicarr/compare/v0.14.0...v0.15.0) (2026-04-14)

### Features

- Add list/grid view toggle to library page ([#133](https://github.com/frankieramirez/comicarr/issues/133)) ([7c76e2b](https://github.com/frankieramirez/comicarr/commit/7c76e2bc3cfbbd2747c336b97a351872657a3e99))

## [0.14.0](https://github.com/frankieramirez/comicarr/compare/v0.13.0...v0.14.0) (2026-04-14)

### Features

- Restructure information architecture for modern UX ([#131](https://github.com/frankieramirez/comicarr/issues/131)) ([896c788](https://github.com/frankieramirez/comicarr/commit/896c788107d4e48742e5253d9eb6398c233db79e))

## [0.13.0](https://github.com/frankieramirez/comicarr/compare/v0.12.2...v0.13.0) (2026-04-14)

### Features

- Persist Series page table state in URL via nuqs ([#129](https://github.com/frankieramirez/comicarr/issues/129)) ([80c1777](https://github.com/frankieramirez/comicarr/commit/80c17773bc8e593076fc0df6863f61b91de6cc07))

## [0.12.2](https://github.com/frankieramirez/comicarr/compare/v0.12.1...v0.12.2) (2026-04-07)

### Code Refactoring

- Redesign Import Management into Library Scan + Import Inbox ([#117](https://github.com/frankieramirez/comicarr/issues/117)) ([a2533ef](https://github.com/frankieramirez/comicarr/commit/a2533efb15e19cf8d744e06cdfbb27cd4cd99696))

## [0.12.1](https://github.com/frankieramirez/comicarr/compare/v0.12.0...v0.12.1) (2026-04-07)

### Bug Fixes

- Manga import chapter population, cover caching, and series bulk actions ([#115](https://github.com/frankieramirez/comicarr/issues/115)) ([39636de](https://github.com/frankieramirez/comicarr/commit/39636de83ded726118b3a65fc8527959624ce895))

## [0.12.0](https://github.com/frankieramirez/comicarr/compare/v0.11.1...v0.12.0) (2026-04-07)

### Features

- Add MyAnimeList as primary manga metadata provider ([#113](https://github.com/frankieramirez/comicarr/issues/113)) ([5a68333](https://github.com/frankieramirez/comicarr/commit/5a68333540a8d13a5339440f38aaba9819705882))

## [0.11.1](https://github.com/frankieramirez/comicarr/compare/v0.11.0...v0.11.1) (2026-04-07)

### Bug Fixes

- Make Import page scan cards symmetrical (Comic + Manga side-by-side) ([#111](https://github.com/frankieramirez/comicarr/issues/111)) ([4fedd0b](https://github.com/frankieramirez/comicarr/commit/4fedd0b2c3c720fe7038aec2cb3d5e3ff0e4b586))

## [0.11.0](https://github.com/frankieramirez/comicarr/compare/v0.10.4...v0.11.0) (2026-04-06)

### Features

- Elevate manga to first-class citizen with full parity ([#110](https://github.com/frankieramirez/comicarr/issues/110)) ([ec68bbb](https://github.com/frankieramirez/comicarr/commit/ec68bbb9e1678e2d87d13d6ba1df4293d65035f1))

### Bug Fixes

- Add error fallback for broken images in Recent Downloads ([#108](https://github.com/frankieramirez/comicarr/issues/108)) ([8c63f74](https://github.com/frankieramirez/comicarr/commit/8c63f747a118bb921c0e7d41dd0243af2716497b))

## [0.10.4](https://github.com/frankieramirez/comicarr/compare/v0.10.3...v0.10.4) (2026-04-06)

### Bug Fixes

- Resolve broken dashboard images and AI banner issues ([#106](https://github.com/frankieramirez/comicarr/issues/106)) ([8010da1](https://github.com/frankieramirez/comicarr/commit/8010da1524f9722fac65466d655cc3f19e128ee4))

## [0.10.3](https://github.com/frankieramirez/comicarr/compare/v0.10.2...v0.10.3) (2026-04-06)

### Bug Fixes

- Clean up 9 frontend ESLint warnings for zero-warning baseline ([#96](https://github.com/frankieramirez/comicarr/issues/96)) ([a547170](https://github.com/frankieramirez/comicarr/commit/a54717026c83e2f6689d790f122d6f157be99386))

## [0.10.2](https://github.com/frankieramirez/comicarr/compare/v0.10.1...v0.10.2) (2026-04-06)

### Bug Fixes

- Resolve startup errors in git detection and job scheduler ([#103](https://github.com/frankieramirez/comicarr/issues/103)) ([c5dcb6b](https://github.com/frankieramirez/comicarr/commit/c5dcb6b3e9d27eff5bd4808c4795ec4ce582fd8e))

## [0.10.1](https://github.com/frankieramirez/comicarr/compare/v0.10.0...v0.10.1) (2026-04-06)

### Bug Fixes

- Replace MySQL-only right/concat with SQLite-compatible substr ([#101](https://github.com/frankieramirez/comicarr/issues/101)) ([4cd03a5](https://github.com/frankieramirez/comicarr/commit/4cd03a5c55541aaa5ce841595c43ab96caacec04))

## [0.10.0](https://github.com/frankieramirez/comicarr/compare/v0.9.8...v0.10.0) (2026-04-06)

### Features

- BYOK AI Suite — LLM-Powered Intelligence Layer ([#99](https://github.com/frankieramirez/comicarr/issues/99)) ([1e8e501](https://github.com/frankieramirez/comicarr/commit/1e8e5018b9e0509ca87c7f73f11a4cf1f3852253))

## [0.9.8](https://github.com/frankieramirez/comicarr/compare/v0.9.7...v0.9.8) (2026-04-05)

### Bug Fixes

- Remove deprecated Vitest 4 poolOptions config ([#95](https://github.com/frankieramirez/comicarr/issues/95)) ([ed5b56d](https://github.com/frankieramirez/comicarr/commit/ed5b56dd73baa0ee36ab524e155663e81d59da65))

## [0.9.7](https://github.com/frankieramirez/comicarr/compare/v0.9.6...v0.9.7) (2026-03-25)

### Bug Fixes

- Resolve settings page showing empty pre-filled values ([#84](https://github.com/frankieramirez/comicarr/issues/84)) ([cabc4bc](https://github.com/frankieramirez/comicarr/commit/cabc4bc75b9a75dbb925b393732c6b20bf614f9b))

## [0.9.6](https://github.com/frankieramirez/comicarr/compare/v0.9.5...v0.9.6) (2026-03-25)

### Bug Fixes

- Constrain search result hover cards to prevent viewport overflow ([#81](https://github.com/frankieramirez/comicarr/issues/81)) ([b8e0362](https://github.com/frankieramirez/comicarr/commit/b8e036211671da2ddf763bf83e17f66fed11e45a))

## [0.9.5](https://github.com/frankieramirez/comicarr/compare/v0.9.4...v0.9.5) (2026-03-25)

### Bug Fixes

- Skip unexpanded git export-subst placeholders in version display ([#79](https://github.com/frankieramirez/comicarr/issues/79)) ([4322e01](https://github.com/frankieramirez/comicarr/commit/4322e0107823d1e8edf578d922a1b0b2d7267ee2))

## [0.9.4](https://github.com/frankieramirez/comicarr/compare/v0.9.3...v0.9.4) (2026-03-25)

### Bug Fixes

- Resolve asyncio.get_event_loop() errors in all system router endpoints ([#77](https://github.com/frankieramirez/comicarr/issues/77)) ([5965606](https://github.com/frankieramirez/comicarr/commit/596560658d09fdb6d97237a2edbe82eeded4f2d2))

## [0.9.3](https://github.com/frankieramirez/comicarr/compare/v0.9.2...v0.9.3) (2026-03-25)

### Bug Fixes

- Resolve UnboundLocalError in job_management and KeyError in DDL health check ([#75](https://github.com/frankieramirez/comicarr/issues/75)) ([a649d50](https://github.com/frankieramirez/comicarr/commit/a649d509452dae57c16f995a051a5bd82e92e97d))

## [0.9.2](https://github.com/frankieramirez/comicarr/compare/v0.9.1...v0.9.2) (2026-03-25)

### Bug Fixes

- Remove leftover CherryPy dependencies blocking Docker startup ([#73](https://github.com/frankieramirez/comicarr/issues/73)) ([c51526e](https://github.com/frankieramirez/comicarr/commit/c51526e30fabeaf9482e22b957e5586f92aff224))

## [0.9.1](https://github.com/frankieramirez/comicarr/compare/v0.9.0...v0.9.1) (2026-03-25)

### Bug Fixes

- Include version in settings page config response ([#69](https://github.com/frankieramirez/comicarr/issues/69)) ([f59c89b](https://github.com/frankieramirez/comicarr/commit/f59c89b3d2bce81df233e989708f9543ad5f79b4))

## [0.9.0](https://github.com/frankieramirez/comicarr/compare/v0.8.0...v0.9.0) (2026-03-25)

### Features

- FastAPI migration with vertical domain decomposition ([07f79ad](https://github.com/frankieramirez/comicarr/commit/07f79ad07158f19a9b9f1bf035dc327381ce04ad))

## [0.8.0](https://github.com/frankieramirez/comicarr/compare/v0.7.0...v0.8.0) (2026-03-24)

### Features

- Enrich search results with additional API metadata ([#65](https://github.com/frankieramirez/comicarr/issues/65)) ([e7fd739](https://github.com/frankieramirez/comicarr/commit/e7fd7395160aebc24a0abd098daf42fe43a574ff))

## [0.7.0](https://github.com/frankieramirez/comicarr/compare/v0.6.0...v0.7.0) (2026-03-24)

### Features

- Add content source toggles for comic-only or manga-only experience ([#63](https://github.com/frankieramirez/comicarr/issues/63)) ([d214139](https://github.com/frankieramirez/comicarr/commit/d2141394ea41689270aa8696a59a399a1f859320))

## [0.6.0](https://github.com/frankieramirez/comicarr/compare/v0.5.0...v0.6.0) (2026-03-24)

### Features

- Migrate all tables to DataTable component with OpenStatus data-table ([#62](https://github.com/frankieramirez/comicarr/issues/62)) ([f92ee50](https://github.com/frankieramirez/comicarr/commit/f92ee50f60e70f4f1591794d960462b5b26d8adb))

### Bug Fixes

- resolve weekly table KeyError and add version display to Settings ([#60](https://github.com/frankieramirez/comicarr/issues/60)) ([5662361](https://github.com/frankieramirez/comicarr/commit/5662361ac0f32aea98ed9c6660e7be1f92d0e9ca))

## [0.5.0](https://github.com/frankieramirez/comicarr/compare/v0.4.4...v0.5.0) (2026-03-24)

### Features

- Build complete Story Arcs frontend and fix backend gaps ([#58](https://github.com/frankieramirez/comicarr/issues/58)) ([6868e74](https://github.com/frankieramirez/comicarr/commit/6868e74b705019697df91c236c0e057850bae90c))

## [0.4.4](https://github.com/frankieramirez/comicarr/compare/v0.4.3...v0.4.4) (2026-03-24)

### Bug Fixes

- replace broken db.rawdb calls with direct raw_select_all/raw_select_one ([#56](https://github.com/frankieramirez/comicarr/issues/56)) ([d1a7429](https://github.com/frankieramirez/comicarr/commit/d1a7429b9c6d17e73091bf94014da37d7003a704))

## [0.4.3](https://github.com/frankieramirez/comicarr/compare/v0.4.2...v0.4.3) (2026-03-23)

### Bug Fixes

- dark mode issues in settings and remove placeholder UI ([#54](https://github.com/frankieramirez/comicarr/issues/54)) ([069f57e](https://github.com/frankieramirez/comicarr/commit/069f57e4955c28899d909a4957a3482f9612781e))

## [0.4.2](https://github.com/frankieramirez/comicarr/compare/v0.4.1...v0.4.2) (2026-03-23)

### Bug Fixes

- run uv lock in Docker build to handle version bumps ([27b610d](https://github.com/frankieramirez/comicarr/commit/27b610d2ca42316577ccc8ba1b2b67bfee44ad1b))

## [0.4.1](https://github.com/frankieramirez/comicarr/compare/v0.4.0...v0.4.1) (2026-03-23)

### Bug Fixes

- sync uv.lock and prevent stale lockfile on release ([#51](https://github.com/frankieramirez/comicarr/issues/51)) ([0efcc3e](https://github.com/frankieramirez/comicarr/commit/0efcc3e3c2d2bbb95c42ab24a47bfa8a6ec8457d))

## [0.4.0](https://github.com/frankieramirez/comicarr/compare/v0.3.0...v0.4.0) (2026-03-23)

### Features

- Automate releases with release-please ([#47](https://github.com/frankieramirez/comicarr/issues/47)) ([12adb79](https://github.com/frankieramirez/comicarr/commit/12adb79b4347b59f7bd583fb7b6fb11ff47ed005))

### Bug Fixes

- Metron search missing cover images + API hardening ([#48](https://github.com/frankieramirez/comicarr/issues/48)) ([639c9d3](https://github.com/frankieramirez/comicarr/commit/639c9d39a394fbbdebf4c7c3f0d1d6bb1195c4cd))

## [0.1.0] - 2026-03-21

### Added

- Modern React 19 frontend with Tailwind CSS 4, replacing the legacy jQuery/Bootstrap UI
- Real-time updates via Server-Sent Events (SSE)
- Dark and light theme support with system preference detection
- Smart search with parallel pagination and result caching
- Server-side search sorting with mode-aware controls
- Weekly pull list tracking up to 4 weeks ahead
- Story arc management with lazy loading
- Direct download support for Mega, MediaFire, and Pixeldrain
- Multi-stage Docker build with non-root user and dynamic PUID/PGID support
- GitHub Actions CI/CD: linting, testing (Python 3.10-3.12 matrix), and automated releases to GHCR
- Multi-architecture Docker images (amd64, arm64)
- Comprehensive test suite with unit, integration, and E2E tests

### Changed

- Rebranded from Mylar3 to Comicarr throughout the codebase
- Switched to `uv` for Python dependency management
- Upgraded to Python 3.12 runtime in Docker
- Upgraded to Node.js 22 for frontend builds
- Improved search performance with parallel provider queries
- Enhanced API key and credential handling — secrets are redacted in logs and CarePackage exports

### Fixed

- API key plaintext logging vulnerability
- SABnzbd integration regression
- ComicVine result display when MangaDex is disabled
- Various startup and configuration issues

### Attribution

Comicarr is built on the foundation of [Mylar3](https://github.com/mylar3/mylar3), created by the Mylar3 team. The original project provided the robust backend for comic management, downloading, and post-processing.
