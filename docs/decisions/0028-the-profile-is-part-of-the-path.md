---
status: accepted
date: 2026-11-30
---

# The profile is part of the path

## Context and problem statement

A user has one or more profiles, each with its own digests, opens, interests,
deep dives and conversations. Every request that reads or changes one of
these acts in exactly one profile. How does a request say which?

## Decision drivers

- Two browser tabs on two profiles of the same user must not mix: an open in
  one must never land in the other.
- Links leave the app: open links travel in feeds and mail, bookmarks and the
  installed app reopen pages later. They must keep the profile they were made
  in.
- Nobody may learn which profiles, articles or deep dives another user has.
- Single-user installs keep working with no action, old links included.

## Considered options

- The profile in the path: `/api/v1/profiles/{slug}/…` and `/p/{slug}/…` in the
  web app
- A "current profile" kept in the login session (or a cookie), changed by a
  switcher
- A header (`X-Profile`) on every API request

## Decision outcome

Chosen option: "The profile in the path", because it is the only one where a
URL alone says what it shows, so tabs, bookmarks, feeds and shared links each
keep their profile.

- Profile routes answer **404** for a profile the caller does not own, admins
  included, and for any article, deep dive, conversation message or interest
  outside the profile: a 403 would confirm that the thing exists.
- A token is bound to one profile and reaches only that one; a feed token's
  profile picks the feed's digest.
- Open links carry the profile (`/open?p=…&id=…`), and their signature covers
  it. Links signed before profiles existed keep working and record in the
  default profile (the first admin's first one).
- The sources, the pipelines and their history are shared by every profile:
  they stay at the top level, for admins.

### Evidence

A test walks every operation under `/api/v1/profiles/{slug}` from the OpenAPI
document as another user (by slug, and in their own profile with the first
user's IDs) and with a token bound to another profile, and expects 404 from
each. The walk found one route, recording a brief view, that answered 204 for
an article outside the profile; it answers 404 now. New routes are walked
automatically.

### Consequences

- Good, because a URL is self-contained: the profile survives reloads,
  bookmarks, feeds and a second tab.
- Good, because a route cannot forget to filter: the dependency that reads the
  slug also refuses what is not the caller's.
- Bad, because every reading route of the API moved: scripts calling
  `/api/v1/digests` must move to `/api/v1/profiles/main/digests`.
- Bad, because renaming a profile breaks bookmarks that carry the old slug.

## Pros and cons of the options

### A current profile in the session

- Good, because URLs stay as they were.
- Bad, because two tabs share it: switching in one silently changes what the
  other reads and where its opens are recorded.
- Bad, because links from feeds and mail carry no session.

### A header on every request

- Good, because paths stay as they were.
- Bad, because browsers do not send it with links, bookmarks or the installed
  app, so the web app would still need the profile in its own URLs.
