# HTTP API

`brzask api` serves the JSON API, the probes and the metrics on one port
(`API_HOST`, `API_PORT` or `--host`, `--port`; 127.0.0.1:8000 by default).
With `API_WEB_DIR` set to the built web app (`frontend/dist`) it serves the
app on the same port; the Docker image does this from `/app/web` and
listens on 0.0.0.0.

| Path | What it is |
|---|---|
| `/api/v1/…` | The JSON API |
| `/api/v1/openapi.json` | Its OpenAPI 3.1 document |
| `/api/v1/docs` | Interactive documentation |
| `/open?id=` | Redirects to an article and records that it was opened |
| `/feed?token=` | The digest of the last seven days as Atom, for feed readers ([Feed](feed.md)) |
| `/mcp` | Tools for AI agents over MCP, with an API token ([Agents](agents.md)) |
| `/healthz` | Liveness: the process answers |
| `/readyz` | Readiness: the database answers and is fully migrated |
| `/metrics` | Prometheus metrics |
| `/…` | The web app, when `API_WEB_DIR` is set: its files, and `index.html` for every other path outside `/api` |

With `BASE_URL` set to an address with a path (`https://home.example/brzask/`),
every path above is under it (`/brzask/api/v1/…`) and also answers without it;
see [Reverse proxy](reverse-proxy.md#under-a-path).

## Logging in

`AUTH_MODE` decides who may use the API:

- **`password`** (the default): each user logs in with a user name and a
  password. See [Users](#users).
- **`header`**: a reverse proxy that authenticates (Authelia, Authentik,
  oauth2-proxy, ...) puts the user name in `AUTH_HEADER` (`Remote-User` by
  default); it must name an existing user. See
  [Behind an authenticating proxy](#behind-an-authenticating-proxy).
- **`none`**: no login at all. Every request acts as the first admin: anyone
  who reaches the port can read and change everything, and the server says so
  in a warning at every start. Use it only on a machine nobody else can reach.

With a password, `POST /api/v1/auth/login` with
`{"username": "...", "password": "..."}` sets the
`brzask_session` cookie: a random session token, `HttpOnly`, `Secure`,
`SameSite=Lax`, valid for 30 days. The server stores only its SHA-256.

Requests that change something (`POST`, `PUT`, `PATCH`, `DELETE`) send the CSRF
token in `X-CSRF-Token`; without it they answer 403. The login answer carries
the token, and `GET /api/v1/auth/session` returns it again after a reload. The token is an HMAC of
the session under `AUTH_SESSION_SECRET`, so a page on another site can neither
read nor compute it. `GET /api/v1/auth/session` tells the page whether it is
logged in (and returns the token again), and `POST /api/v1/auth/logout` ends
the session for good, wherever its cookie was copied.

A wrong user name and a wrong password get the same answer. After 5 wrong
passwords from one address or for one user name within 15 minutes, or 20 from
anywhere, login answers 429 with `Retry-After` and does not check passwords
until the oldest failure is 15 minutes old. The count lives in memory and
restarts with the server.

The cookie is `Secure` (sent over HTTPS only) when the login request came
over HTTPS: directly, or through a proxy in `TRUSTED_PROXIES` that sends
`X-Forwarded-Proto: https`. Over plain HTTP they are not, as browsers drop
`Secure` cookies that arrive over HTTP, even from `localhost`.
`AUTH_COOKIE_SECURE=true` marks it `Secure` always, `false` never. Behind a
TLS proxy, list it in `TRUSTED_PROXIES` (or set `true`), so the cookie is never
sent over plain HTTP.

### Users

Users are managed from the command line (`docker compose exec api brzask users …`):

```console
$ brzask users list
$ brzask users create alice --admin     # asks for her password
$ brzask users passwd alice
$ brzask users rename owner tomek
$ brzask users disable alice           # ends her sessions; her tokens stop working
```

A new install has one admin, `owner`. At its first start, while no user has a
password, `owner` gets the one whose hash is in `AUTH_PASSWORD_HASH` (written
by `brzask setup`); after that the setting is ignored, and passwords change
with `brzask users passwd`. Every user reads and changes their own
[profiles](#profiles); admins also manage the shared sources and the
pipelines, which answer members 403. There is always
at least one enabled admin: the last one cannot be disabled or made a member.
Changes are recorded as `user:<name>`.

### Profiles

A profile is a reading context: its own interests, digests, opens, deep dives,
conversations and feed. Every user starts with `main` and may add more, from
the web app's API or the command line:

```console
$ brzask profiles list [--user alice]
$ brzask profiles create fun --name "Just for fun" [--user alice]
$ brzask profiles rename fun --slug play --name Play
$ brzask profiles delete play          # with its digests, opens, interests and tokens
```

A slug is 1 to 32 lower-case letters, digits or hyphens, unique per user. A
user's last profile cannot be deleted. The pipelines read and write the
*default profile*: the first profile of the first admin.

### API tokens

Scripts and agents use a token instead of a login:

```console
$ brzask tokens create backup-script --scope read [--user alice] [--profile fun]
brz_...
$ curl -H "Authorization: Bearer brz_..." https://brzask.example/api/v1/status
```

- **`read`** (the default) may only read (`GET`, `HEAD`) and record a view
  of a brief (`POST …/articles/{id}/brief-open`, the only route marked
  `x-brzask-records-reading` in the API document, see
  [ADR 0030](decisions/0030-a-read-token-may-record-what-its-holder-read.md));
  anything else answers 403. **`write`** may also change things. **`propose`** is for
  [agents](agents.md#approving-changes): over MCP its changes wait for
  approval, and the API takes it as a read token. **`feed`** opens only
  [the feed](feed.md), carried in its URL; the API answers it 401.
- A token reaches one profile of its user: `--profile`, or the user's first.
  Under another profile's path it answers 404.
- The token is printed once. Only its SHA-256 is stored, with its first 12
  characters, which `brzask tokens list` shows next to its scope, when it was
  created, last used (to the hour) and revoked.
- `brzask tokens revoke <name>` stops it at once.
- A token needs no CSRF token, since no browser sends it on its own. It works
  in both `password` and `header` modes, also from outside the proxy.
- A request with a brzask token (`Bearer brz_...`) is judged by it alone: a
  wrong token answers 401 even when a session cookie or a proxy's user comes
  along. Any other `Authorization` header, such as the credentials an
  authenticating proxy passes on, is ignored.
- The change log records what a token changed as `token:<name>` (through
  [MCP](agents.md): `agent:<name>`), a user
  behind a proxy as `user:<name>`, and a password session as `user`.

### Behind an authenticating proxy

With `AUTH_MODE=header`, brzask believes the header only when the connection
itself comes from one of `TRUSTED_PROXIES` (addresses or networks, comma
separated, e.g. `172.18.0.0/16` for a Docker network). The address is that of
the connection, not of `X-Forwarded-For`, which any client can send. From
anywhere else the header is ignored and the API answers 401. The header must
name an existing, enabled user (ignoring case); another name gets 403 with the
`brzask users` command that adds it.

- The proxy must set the header itself and drop any copy a client sends;
  otherwise anyone who can reach the proxy can claim to be anyone.
- Keep brzask unreachable except through the proxy, or `TRUSTED_PROXIES` as
  narrow as the proxy's address.
- Changing requests still send `X-CSRF-Token`, since the proxy's own login
  cookie travels with every request; `GET /api/v1/auth/session` returns the
  token and the user name. Logging out happens at the proxy.

Behind trusted proxies the login throttle and the logs use the client's
address from `X-Forwarded-For`: the last entry that is not one of the proxies.

Without a login: `/healthz`, `/readyz`, `/metrics`, the OpenAPI document and the
interactive documentation, `/open` links carrying their signature (below), and
`/feed` with a feed token in its URL.

## Endpoints

The interactive documentation lists every field. What a profile reads and
changes lives under `/api/v1/profiles/{slug}`; in short:

| Endpoint | What it does |
|---|---|
| `GET /digests/today` | Today's digest, in the time zone set by `TZ`; empty until the digest has run |
| `GET /digests/{date}` | A day's digest (`YYYY-MM-DD`); empty when that day had none |
| `GET /digests` | Days with a digest, newest first, with article and open counts |
| `GET /articles/{id}` | One article |
| `GET /articles/{id}/brief` | Its brief: gist, points, caveats, chapters of a video (each with a link that opens the video at that moment) and what text it was written from; 404 when it has none |
| `POST /articles/{id}/brief-open` | Records the first view of the brief; 404, recording nothing, when it has none |
| `GET /articles/{id}/ranking` | Why it was ranked where it was: its place in the ranking, the pool it came from, the methods used and the selection's reason |
| `GET`, `POST /articles/{id}/deep-dives` | Its deep dives, and whether a new one can start (and why not); `POST {"focus": "…"}` asks for one, written in the background (202) |
| `GET /deep-dives` | Deep dives newest first, paginated, with how many are unread and how many are being written |
| `GET /deep-dives/{id}` | One deep dive: its report, numbered sources, and its state or error |
| `POST /deep-dives/{id}/read`, `POST /deep-dives/{id}/retry` | Record the first reading; try a failed one again as a new deep dive |
| `GET /deep-dives/{id}/markdown` | A finished deep dive as a Markdown file |
| `GET /articles/{id}/conversation` | The questions asked about an article and their answers, the numbered sources they cite, and whether a question can be asked now (and why not) |
| `POST /articles/{id}/conversation/messages` | Ask a question (`{"text": "…"}`, up to 1,000 characters); answered within the request, a failed answer can be retried |
| `POST /conversation-messages/{id}/retry`, `POST /conversation-messages/{id}/search` | Answer the latest failed answer again; run one search round (archive, and the web when configured) in the background and answer again (202) |
| `GET /articles/{id}/conversation/markdown` | The answered questions as a Markdown file |
| `GET /search?q=` | Articles closest in meaning to `q` |
| `GET`, `POST /interests`, `GET`, `PATCH /interests/{id}` | Interests, their keywords and reader notes |
| `GET /sources` | The profile's sources by name, with fetch health and what each published in the last 30 days; `?status=pending` lists the ones waiting for a decision |
| `POST /sources` | Add a source from its feed or any page of the site; a feed another profile reads is subscribed to as it is (a dead one is fetched again only when an admin adds it) |
| `GET`, `PATCH /sources/{id}` | Read a source, or change its status or note (an admin enabling a dead feed fetches it again for everyone; a member's stays dead until an admin marks it working); only an admin renames |
| `GET /sources/opml` | The profile's sources as an OPML file, active ones unless `?status=` says otherwise |
| `POST /sources/opml` | Import the feeds of an OPML file (`{"opml": "...", "active": false}`): each is checked, new ones become pending (or active), known ones are left alone; checking stops after 45 seconds and the rest come back as `unchecked` |
| `GET /catalogue` | The shared catalogue by name, with how many profiles read each feed and what this profile does with it (`subscription`, null when it does not read it). Admins see every feed; members see the feeds some profile reads and their own in any status, without fetch errors or notes |
| `POST /catalogue/{id}` | Subscribe to a feed of the catalogue, as if added by its URL (a dead feed comes back only for an admin); 404 for a feed the caller cannot see, 409 when the profile has it already |

The caller's own profiles, and what every profile shares (admins only), are
directly under `/api/v1`:

| Endpoint | What it does |
|---|---|
| `GET /me` | The caller's user name, role and profiles (a token sees its own profile only) |
| `POST /profiles`, `PATCH`, `DELETE /profiles/{slug}` | Create, rename and delete a profile; deleting the last one answers 409 |
| `GET /sources`, `PATCH /sources/{id}` | The catalogue of feeds every profile shares, with how many profiles read each; rename a feed, or mark it `dead` or `active` again |
| `GET /changes`, `POST /changes/{id}/approve`, `POST /changes/{id}/reject` | Changes waiting for approval, and the decision on each |
| `GET /runs`, `GET /runs/{id}` | Pipeline runs with their stats and timings |
| `GET /status` | Counts, the pause and the last run of each pipeline |
| `GET`, `PUT`, `DELETE /pause` | Read, set or end a pause of the digest |

A few choices worth knowing:

- **Another user's profile answers 404**, never 403, admins included
  ([ADR 0028](decisions/0028-the-profile-is-part-of-the-path.md)). So does an
  article, deep dive, conversation message or interest that is not in the
  profile of the path: an article is visible in a profile once it entered that
  profile's pool.

- **Sources and interests are never deleted.** `PATCH` a source to `muted`
  (stop reading it) or `rejected` (decline a proposed one, which keeps it from
  being proposed again), and an interest to `active: false`. Both keep their
  history, and every change goes to the change log.
- **A pending source is decided with `PATCH`**: `active` approves it,
  `rejected` declines it. `dead` and `pending` are set only by the pipelines.
- **Search embeds the query as a query**, with the active embedding model, so
  it finds articles in any language. It returns the nearest `limit` (at most
  50) and is not paginated. It is the only read that calls an outside API;
  when that API fails, it answers 502.
- **The ranking explanation** uses what the digest run recorded. Runs from
  before a statistic was recorded give `null` for it. Scores per dimension
  from composite ranking are not stored, so they are not part of it.
- **A deep dive is refused with 409** when the article has no stored text
  (only digest articles do), when a spending limit is reached, or while one
  with the same focus is being written. Deep dives are written one at a time;
  one that was waiting or being written when the API stopped is marked failed
  (`interrupted`) and can be tried again. Its report cites sources by number
  only, and every link it shows is one of its sources.
- Small collections (interests) are plain arrays; everything that grows is
  paginated.

## The contract

The OpenAPI document is the contract. A copy is committed as `openapi.json`
at the repository root, and the frontend client is generated from it. After
changing a route or a DTO, run `just openapi`; a test fails while the copy
differs from the app. Operation IDs are the route names (`list_sources`,
`get_today_digest`, …), which become the client's function names. Another
test sends requests generated by
[Schemathesis](https://schemathesis.readthedocs.io/) from the document and
checks that every answer matches it: status codes, content types and bodies.

## Errors

Every error is an [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem,
with the media type `application/problem+json`:

```json
{
  "type": "about:blank",
  "title": "Unprocessable Content",
  "status": 422,
  "detail": "The request has invalid fields.",
  "instance": "/api/v1/runs",
  "errors": [
    {"location": ["query", "limit"], "message": "Input should be less than or equal to 200", "type": "less_than_equal"}
  ]
}
```

`title` is the status phrase and `detail`, when present, says what went wrong
in a way that can be shown as it is. `errors` appears only on validation
errors (422), one entry per invalid field. A failing outside API (embeddings)
answers 502. Unexpected errors answer 500 without details; the cause is in the
log. A 405 lists in `Allow` every method the path supports.

Text fields reject the NUL character, which Postgres cannot store; the schema
says so with a pattern.

## Pagination

Lists are paginated with cursors:

```json
{"items": [...], "next_cursor": "WyIyMDI2LTEwLTIwVDA2OjI0OjI1..."}
```

Pass `next_cursor` back as `cursor` for the following page; it is `null` on
the last one. `limit` sets the page size (1–200, 50 by default). A cursor is
opaque: it encodes the sort key of the last item, so a page never repeats or
skips items when new ones arrive meanwhile. A cursor the API did not hand out
answers 400; start again without one.

## Opening articles

Opening an article is a preference signal, so every link to an article
goes through `/open?p=<profile>&id=<article>&sig=<signature>`; each article
in the API carries it as `open_url`. The open is recorded in profile `p`. The
signature is an HMAC of the profile, the article ID (and `t` for a chapter
link, below) under `AUTH_SESSION_SECRET`: the link works from feed readers and
mail, which send no cookie, while an unsigned link needs a session of the
profile's user. Links from before profiles carry no `p`; they keep working
and record in the default profile. It answers `302 Found` with the article's address in `Location`
and records the first open. Following it again, from the digest, a feed reader
or a bookmark, changes nothing, so the link can be shared and reused.

- It lives outside `/api/v1`, since its URLs end up in feed readers and mail
  and must keep working when the API changes.
- `Cache-Control: no-store` keeps browsers from caching the redirect, which
  would skip recording an open.
- `HEAD` answers the same redirect without recording it, so link checkers and
  previews that only look do not count as reading.
- Only `http` and `https` links are followed; any other link answers 400.
- A chapter of a brief links to `/open?p=<profile>&id=<article>&t=<second>&sig=<signature>`,
  which opens a YouTube video at that second (`t` from 0 to 86400). The
  signature covers `t`: a link's signature opens neither another second nor
  the plain link, and the plain link's signature takes no `t`.

Entering an article's brief is a preference signal next to opening it: the
web app sends `POST /api/v1/profiles/{slug}/articles/{id}/brief-open`, which keeps the first
view as `brief_opened_at`. Articles carry `has_brief` to tell whether there
is a brief to show.

## Probes and metrics

`/healthz` touches nothing but the process, so a slow database never gets a
healthy process restarted. `/readyz` answers 503 while the database is
unreachable or not migrated to the latest revision, for example while
`migrate` is still running.

`/metrics` is always on and needs no collector. It serves what OpenTelemetry
measures, such as `http_server_request_duration_seconds` by route and status
(probes and scrapes are left out). With `OTEL_EXPORTER_OTLP_ENDPOINT` set,
requests are also traced, together with the SQL queries and outgoing calls
they make. [Observability](observability.md) lists every metric and sets up
Grafana to look at them.
