# Release candidate evaluation

`comicarr.app.search.evaluation` owns the interpretation of a Release candidate:
normalization, identity inputs, match verdicts, duplicate suppression, pack
membership, and the tracked items a candidate satisfies. Automatic search,
GetComics, and Interactive release search all cross this module's interface.

Search provider queries, retries, series-wide ranking, candidate persistence,
and acquisition handoff retain their existing owners. Evaluation does no network
retrieval. Its private pack-membership adapter reads the library through the
existing database helpers; tests substitute SQLite. Configuration is read at the
same points as before, including inside the filename parser.

## Interface and state

Each search passes an `EvaluationSession` explicitly through `searchforissue`,
`search_init`, `search_the_matrix`, and `NZB_SEARCH`. GetComics receives the same
session. The session owns accepted-candidate history; no process-wide candidate
global participates in evaluation.

`evaluate(entries, is_info, prefer_pack=None)` returns an `EvaluationBatch`.
Its `evaluations` contain ordered structured verdicts; `selected` returns the
candidates selected by the existing search policy, or raises the original
collection error. A review session retains completed collections in
`evaluations`. `start_search()` resets duplicate history without discarding
already collected review results.

An Interactive search for one item gives every provider its own session, by
running the ordinary item search once per provider (`engine.only_provider`), and
asks different addresses at the same time. `interactive._collect` joins the
results in provider order, so the list is the one a single search would build, and
publishes them while others are still being asked. A published row keeps its id
and place and is never rewritten, so a grab can claim it at any time. Providers on
one address are asked by one worker, in provider order. The indexers of one
Prowlarr or Jackett have a path each, which counts as an address of its own
(`providers.provider_address`), and all searches together ask four of them at a
time. `interactive._address_turns` holds a lock per address for a whole pass, across
searches and grabs, so cooldowns and last-request times are read after the
previous pass wrote them. A pass waits 30 seconds at most and then goes ahead,
and a search that finds three others under way asks two addresses at a time, so a
provider that hangs holds up neither later searches nor a grab. A search that
expired or was started again asks no further provider.

A series search covers up to eight items and asks one provider at a time, item
after item, so that no provider gets those searches back to back: an indexer that
limits its request rate would refuse the later ones. It publishes after each
answer. A later item can add coverage to a release or improve its verdict, so the
unclaimed rows are written again each time. A row keeps its id, unless it is now
refused for another reason than the one an override was offered for. A grab claims
the row by its fingerprint. Two series searches take turns item by item. Closing
the review (`DELETE /api/search/interactive/{session_id}`) expires a session that
still runs, and the search asks no further provider.

The searched item and eligible items supplied to a series review let evaluation
compute `satisfies`. Series aggregation merges and ranks those results without
decoding pack dictionaries. Single-target pack membership and series-wide
eligible-item satisfaction remain distinct decisions inside the implementation.

`ReleaseCandidateEvaluation.as_dict()` is the public projection. Identity hints
remain server-side and are allowlisted and hashed by session persistence.
Only `evaluation_handoff.py` translates private accepted data into the legacy
dictionary used by acquisition. Revalidation still queries again, requires a
unique identity match and accepted handoff data, and permits only the explicitly
requested overrideable rejection to be bypassed, and only for the chosen release.
Pack years are the exception: for that release any requested bypass skips the check.
A pack without the wanted issue is still rejected unless that rejection is the one
bypassed.
Revalidation asks only the provider the candidate came from (`engine.only_provider`):
the provider name is part of the identity, so no other provider could match.

## Preserved behavior

| Collection | Duplicate history | Consumption and selection |
| --- | --- | --- |
| Batch, automatic or review | Reset; append each accepted candidate in order | Evaluate all entries; select accepted candidates |
| GetComics automatic | Retain prior batch history; do not append | Stop at first preferred match; otherwise use last fallback |
| GetComics review | Retain prior batch history; do not append | Materialize first, evaluate all; use first preferred match or first fallback |

A batch or automatic GetComics collection stops on an evaluator exception and
raises it when selection is requested. Failed batches do not publish partial
review results. GetComics review retains structured errors and continues, as
the previous collect-all path did.

An automatic search sets accepted torrents aside whose indexer says "0 seeders"
(`EvaluationSession.without_unshared`). It offers them for handoff when no
provider had anything else. The verdict is not affected, and a missing number
counts as unknown. While no Usenet retention is set, Usenet posts older than 3500
days come last in the same way, because not every server still has them. An
indexer may give the day it listed a post as its date. So the posts of an issue
that came out more than 3500 days ago all come last, the newer dates first. The
exception is a post whose own day is known (`usenetdate`, asked for with `extended=1`,
or the date Prowlarr gives) and less than 3500 days ago: it is taken at once. An indexer
that Prowlarr added here is known by the `prowlarrindexer` element of its results, not by
its address. The others
wait while the last five Usenet downloads failed (`next_release.only_usenet_failures`). Once
only Usenet indexers are left to ask and nothing better was found, the first such
post is taken at once: no other answer could come before it.

It does the same with a release whose title says that it is in another language
(`_release_title.other_language`), and offers it before a torrent without seeders.
Only a tag that holds nothing but languages counts, or a word in capitals after the
number of a scene name. The languages in `MANGADEX_LANGUAGES`, and those of the
series title, are not other languages. An issue that only has such a release costs
the requests of a search that finds nothing, once, because it is taken then. The
RSS job takes such releases as they come. It sends one release of an issue in a run,
in the order of the titles. A grab that failed, a pack, a direct download, and a
release in another language do not count as that one.

Pack membership currently registers queue-suppression claims during evaluation,
before handoff. The private adapter preserves that timing, but leaves the claims
of a pack that is already queued for download. Moving claims to
handoff, changing duplicate scope, freezing a configuration snapshot, or changing
matching rules would be separate behavior changes.

The eBook of a comic ("...HYBRID.COMIC.eBook-GRP", `_release_title.is_comic_ebook`)
waits like a torrent without seeders, because it is mostly a PDF. While
`IGNORE_SEARCH_WORDS` is the default list, its "ebook" refuses neither that nor words
like "Sourcebook": it is there for novels. In a list that somebody changed, it refuses
every title with these letters. A feed entry is still refused, so that the search can
first look for another copy.

A pack of single issues whose years belong to another run is rejected as
`rejected.year_mismatch` and registers no claims. A pack that also lacks the wanted
issue is rejected as `rejected.pack_issue_absent`, as before.

The grab of a series review evaluates a pack again for an issue whose search accepted
it, because the years can differ for the other items in `satisfies`. If the pack was
only accepted for an item it doesn't list, such as an annual, it uses the first one.

A search for one manga chapter reads titles that name their chapter ("Series Ch. 23",
"[Group] Series - c023", "Series v03 c023") with `manga_parser.chapter_release`, which
an import uses too; the filename parser reads all others. The queries "Series c023" and "Series chapter 023" are
judged against the series name, so Automatic search, RSS and Interactive search give the
same verdict. A volume in the title must be the chapter's own volume, and a title with
another number between the name and the chapter ("Series 2 c023") is another series.

The series type decides whether an issue or a book is accepted, and it comes from
`metadata/series_type.py` at every add and refresh. A series with one listed issue
and a volume number counts as a book. With a number above 1 that is not so in its
start year and up to March of the next: "Volume 8" also names a new run whose
second issue is not listed yet. There the text or the name of the first issue has to say that it is a book.

ComicVine lists many books as a series of their own, "Series: Name" with one issue,
while their releases are called "Series v02 - Name". For a TPB, HC or GN with
exactly one issue the volume number is left out of such a name before it is read.
`library/book_names.py` decides this for the search, the import of a known download
and the rescan. The words around the number must be the whole series name, and a
volume number on record must be the same. The year still has to fit.

A search for annual 1 or a one-shot also asks for the name alone. It accepts only
number 1 or a name without a number ("Annual 1998" and "Annual 98 (1998)" count as
that), and a stated v1 doesn't excuse the year of an older annual or one-shot.

Provider progress callbacks remain in `progress.py`; they carry only completion
and failure updates. They do not carry evaluations or determine review mode.

## Debug diagnostics

`evaluate()` ends by passing its finished `outcomes` and `selected` to
`diagnostics.log_evaluation`, which writes one `[EVALUATION]` summary and one
verdict line per candidate at Debug. It runs after selection and reads only
those sequences, so iterator consumption, duplicate history, pack claims and
selection are the same at every log level. Search call sites write the matching
`[SEARCH-QUERY]` line from the entries list they already parsed. The line shapes
are specified on #1017; `diagnostics.safe_provider_name` is the one provider-name
sanitizer for both these lines and the candidate projection.

## Verification

`test_release_evaluation.py` retains the rejection and matching regression
matrix. `test_release_evaluation_integration.py` exercises the interface with
the real parser and SQLite, including pack claims and satisfaction, independent
session state, GetComics iteration, narrow overrides, and provider collection
without handoff. Existing interactive session, grab, and search-pass tests cover
the surrounding workflows. Source-string matcher wiring tests were retired in
favor of observable manga-volume acceptance tests.
