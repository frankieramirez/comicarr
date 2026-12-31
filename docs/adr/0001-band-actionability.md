# ADR-0001: Needs-attention band actionability

**Status:** Accepted  
**Date:** 2026-08-04  
**Issues:** [#523](https://github.com/frankieramirez/comicarr/issues/523), [#541](https://github.com/frankieramirez/comicarr/issues/541)  
**Map:** [Wayfinder: Needs-attention band contract](https://github.com/frankieramirez/comicarr/issues/520)

## Context

The needs-attention band is a work queue: rows clear only by operator action
([activity-center.md](../architecture/activity-center.md)). That invariant
prevents silent age-based eviction of genuine trouble.

Admission, however, had no membership test. Every `failed` / `manual_review`
row with an unresolved status entered the band — including bulk
restart-replay artefacts (`download_gone`, …) where no operator action does
anything the system cannot do itself. Production showed hundreds of such rows
pushing the Activity timeline off the page.

A denylist of one token would leave the real defect intact: the next bulk
terminal reason would reproduce the leak.

## Decision

Band admission is governed by a **two-clause actionability test**:

1. **Admission.** Admit a row only when resolving it requires information,
   authority, or judgement the **operator** holds and the **system** does not.
2. **Exclusion.** A reason may be excluded only if the system **reconciles the
   item** — re-wanting it into the acquisition cycle, and blocklisting the
   release when the release (not just the attempt) is dead. Never leave the
   issue at `Status='Snatched'` with nothing watching.

Classification is exhaustive over the 22 known `fail_reason` **base tokens**
(substring before the first `:`), owned privately by
`comicarr.app.attention` beside operator phrases:

- 14 admitted (bytes stranded · external ambiguity · operator asked to be asked)
- 8 excluded, each with a recorded reconciliation obligation

Unknown tokens are **admitted (fail-open)** at runtime. Completeness is
enforced in CI (`scripts/check_fail_reason_registry.py` under `lint:guards`),
not by the predicate — fail-closed would strand the first unregistered writer.

The live predicate is one portable clause inside `comicarr.app.attention.read`.
It is not exposed as a second public helper that callers can omit.

No schema column, no migration: the band is computed live; changing admission
drops rows on deploy. A re-want/blocklist pass at every recovery boot
handles issues stranded before this ADR shipped. It returns an issue to Wanted
only from Snatched or Reserved, and only while no other grab of it is open in
the journal. If recovery cannot check that grab (for example in qBittorrent),
the issue stays Snatched while its journal row is open.

## Consequences

- The work-queue invariant **survives**: rows still clear only by action. What
  changes is *who is admitted* into the queue.
- Excluded trouble remains visible on the muted timeline and Download History;
  there is no second "quieter problems" tier.
- Writers of terminal trouble must call `comicarr.app.attention.record`; that
  operation performs any reconciliation obligation carried by an excluded
  reason. Recording and reconciliation are not separate caller responsibilities.
- New `fail_reason` writers fail `npm run lint` until classified by Attention's
  private reason registry.
- `activity-center.md` documents the widened predicate; this ADR is the
  decision record for rewriting admission underneath the invariant.
- [ADR-0003](./0003-attention-module-ownership.md) records the later decision
  to consolidate admission, reads, recording, and resolution in one module.

## Amendment (2026-12-30): a failed Usenet download is retried first

The owner decided that Comicarr fetches another release by itself when SABnzbd
or NZBGet gives up on a download, up to three releases of one issue. Until now
this reason was admitted because failed-download handling is off by default,
which was read as "the operator asked to be asked".

- `download_failed_next_release` is excluded. Its obligation is met by a re-want
  and an ordinary automatic search. The release is put aside for the issue, so
  no automatic search takes it again at any indexer.
- `download_failed_several_releases` is admitted. It is recorded for the third
  release. The count starts again when a person searches for the issue, and
  after 30 days.
- `download_failed_no_other_release` is admitted. A `next_release` row becomes
  this one when a day has passed and the issue is still Wanted with no other
  grab on its way: a person can pick a release that Comicarr passes over, or
  stop wanting the issue. It is asked once for a failure, and one issue has one
  such entry. The daily search goes on. The entry settles itself when the issue
  is grabbed again, imported or no longer Wanted.
- `download_failed_no_auto_handling` stays admitted, for every failure where
  another release is not the answer or a person has a say: a damaged file, a
  failed script, a release that a person picked, a pack, a paused series, an
  issue that only a story arc or a manga volume list knows, and every download
  after five failures in a row within a day.
- `RETRY_FAILED_DOWNLOADS` switches it off. `FAILED_DOWNLOAD_HANDLING` keeps
  what it did and takes precedence.

`comicarr/app/downloads/next_release.py` holds the rules.

## Rejected alternatives

| Alternative | Why rejected |
|---|---|
| `download_gone` denylist only | Leaves admission without a membership test |
| `needs_operator` journal column | Migrates and backfills what the base token already declares |
| Age-based eviction | Silently drops genuine `manual_review` trouble |
| Fail-closed unknown tokens | Strands `Snatched` issues with no reconciliation path |
| Conditional admit when artifact exists on disk | Per-row FS stats on every poll; band and status count can disagree |
| Operator-configurable classification | Exclusion carries code-only reconciliation obligations |
