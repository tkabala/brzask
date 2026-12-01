---
status: accepted
date: 2026-11-30
---

# One catalogue and one fetch, personal verdicts per profile

## Context and problem statement

Several profiles on one instance often read the same feeds. A feed's health
(does it answer, is it dead) is a fact about the feed; whether a reader wants
it (active, pending, rejected, muted) is that reader's choice. The digest
fetches feeds with conditional requests and keeps the entries only in memory
for the run. How do the profiles share feeds, and how often is each fetched?

## Decision drivers

- A second fetch of a feed in the same run mostly answers "not modified" with
  no entries: the validators from the first fetch are already stored.
- A feed one reader never opens may be another reader's favourite.
- Fetching the same feed once per profile costs time for nothing.
- One profile's failure must not cost another its digest.

## Considered options

- One catalogue of feeds with a subscription per profile; one run fetches once
  and builds every profile's digest in turn
- Feeds per profile (each profile its own copy of a source)
- One run per profile, each fetching its own feeds

## Decision outcome

Chosen option: "One catalogue with subscriptions, one fetch per run", because
it is the only one that gives every profile the day's entries while fetching
each feed once.

- `sources` is the catalogue: name, URL, kind and fetch health (`active` or
  `dead`), the same for every profile. `subscriptions` holds a profile's status
  of a feed, where it came from and why.
- The digest fetches every working feed some profile subscribes to, once, then
  for each profile builds the pool from its own subscriptions, ranks against
  its interests, deduplicates against its own shown articles, and selects and
  briefs in its own language. Articles and their stored texts and vectors are
  shared.
- The source review marks dead feeds once, in the catalogue; it mutes for low
  engagement per profile, from that profile's opens, with the probation
  counted from when the profile subscribed.
- A profile takes part in a run only when it has something to work with: the
  digest needs at least one active interest and one active subscription to a
  working feed, visited and discovery at least one active interest, and the
  review at least one such subscription. A new profile gets no digest until
  it has both.
- Enabling a subscription forgets the feed's past fetch failures. An admin
  enabling or subscribing to a dead feed fetches it again for everyone; a
  member's subscription to it waits until an admin marks it working. Members
  see in the catalogue the feeds some profile reads and their own, without
  fetch errors or notes.
- A run for one profile (`--profile`) leaves the validators of feeds that
  other profiles read as they were, so their next run still gets the entries.
- Change log entries about a subscription keep `entity_type = "source"` and
  carry the profile; entries about the catalogue carry none.

### Consequences

- Good, because each feed is fetched once per run however many profiles read
  it, and a page picked by two profiles is stored once, with one brief per
  language.
- Good, because one profile's error is recorded in its own stats and the
  others still get their digest; the run fails only when all of them fail.
- Bad, because ranking, extraction and embedding of the top candidates are
  paid per profile, even when two profiles rank the same articles.
- Bad, because a run takes longer with every profile; each profile's stage
  times are in its stats.
