---
status: accepted
date: 2026-12-17
---

# A read token may record what its holder read

## Context and problem statement

Opening an article is the only preference signal
([0011](0011-opens-are-the-only-preference-signal.md)), and entering its brief
counts with opening the original
([0025](0025-entering-the-brief-counts-with-opening-the-original.md)). A
client that shows the digest and its briefs, such as a terminal app, reads
with a `read` token. It can record an open of the original, since the
article's signed `open_url` is a `GET`, but not a view of the brief:
`POST …/brief-open` answers 403 to any token that may only read. A `write`
token would record it, but would also let the client mute sources, edit
interests and pause the digest. May a read token record that its holder read
something?

## Decision drivers

- Reading in another client must feed the signal, or the ranking learns only
  from the web app.
- A client that only reads must not need the power to change what brzask
  fetches, ranks or shows.
- What a read token may do must stay plain to see and hard to widen by
  accident.

## Considered options

- The route declares it: a marker on the route, read by the token check and
  shown in the OpenAPI document.
- A list of paths in the token check.
- A signed `brief_open_url` in the brief, recorded without any token.

## Decision outcome

Chosen option: the route declares it, because the rule stays next to the
route it covers and clients can see it in the API document.

A token with read scope (`read`, and `propose`, which the API takes as a read
token) may call a route that only records that its holder read something.
Such a route never changes what brzask fetches, ranks or shows beyond that
record, keeps the first view only, and stays within the token's profile. The
route carries `x-brzask-records-reading: true` in its OpenAPI operation; the
token check lets a non-safe method through for a read-scoped token only on
such a route. Sessions still need the CSRF token.

Today `POST /api/v1/profiles/{slug}/articles/{id}/brief-open` is the only
such route. Bringing another one under this rule, for example marking a deep
dive read, is a decision of its own; a test fails while any other route is
marked.

### Consequences

- Good, because a client that reads briefs feeds the signal with a token
  that can change nothing else.
- Good, because the marker is in the API document, so a client can tell
  which writes a read token may make.
- Bad, because a leaked read token can now mark briefs as viewed, nudging the
  ranking of its one profile. Only the first view counts, and
  `brzask tokens revoke` stops it at once.
- Bad, because "a read token may only read" now has one exception, which
  docs and error messages must keep describing.

## Pros and cons of the options

### The route declares it

- Good, because the exception is visible where the route is defined and in
  the API document.
- Bad, because the token check depends on the matched route, a little more
  machinery than a method check.

### A list of paths in the token check

- Good, because it is the smallest change.
- Bad, because the token check must know about individual routes, and a
  renamed path silently stops matching.

### A signed `brief_open_url`

- Good, because it works like `open_url`, with no token at all.
- Bad, because anyone holding the URL could record views, more than the rule
  needs, and it adds a field to every brief.

## More information

Builds on [0011](0011-opens-are-the-only-preference-signal.md) and
[0025](0025-entering-the-brief-counts-with-opening-the-original.md). The
token scopes are described in [the API](../api.md#api-tokens).
