# Frontend

The web app in `frontend/`: React 19, TypeScript, Vite, TanStack Router and
Query, Tailwind with shadcn/ui, i18next.

## Running it

```console
$ just api     # the API on http://127.0.0.1:8000 (database started if needed)
$ just dev     # the app on http://localhost:5173
```

`just api` needs a way to log in: put `AUTH_PASSWORD_HASH` (from
`brzask hash-password`) and `AUTH_SESSION_SECRET` (e.g. `openssl rand -hex 32`)
in `.env` and log in as `owner`, or set `AUTH_MODE=none` on a machine nobody
else can reach.

The Vite dev server passes `/api`, `/open`, `/healthz` and `/readyz` on to the
API (`BRZASK_API` points it elsewhere), so the app and the API share one
origin, as they do in production. Over plain HTTP the session cookie is not
`Secure`, so logging in works on `localhost` without TLS.

## Screens

Every page of a profile's reading lives under `/p/<profile>/`
([ADR 0028](decisions/0028-the-profile-is-part-of-the-path.md)); the paths
below are relative to it. `/` opens the profile used last on this device when
the reader still has it, else their first one, and the paths from before
profiles (`/articles/<id>`, `/archive`, `/interests`, …) open the same page
there. Changes and status are shared by every profile and shown to admins
only. With more than one profile the header has a switcher, which opens the
same list in the other profile (a day, an article or a deep dive leads to its
list, since it belongs to the profile it was opened in).

| Path | Screen |
|---|---|
| `/p/<profile>/` | Today's digest: a card per article, "why here?" from the ranking explanation |
| `/articles/<id>` | An article's brief: gist, points, caveats, a video's chapters, and the original; under it "Ask" leads to its conversation and "Go deeper" asks for a deep dive |
| `/articles/<id>/chat` | Questions about the article answered from its stored material, with numbered sources; a search round on request; export buttons |
| `/deep-dives`, `/deep-dives/<id>` | Deep dives newest first, unread ones marked; a report with its numbered sources, export buttons, or its state while it is written |
| `/archive`, `/archive/<day>` | Days with a digest, and any day's digest |
| `/search?q=` | Search by meaning; the query stays in the address |
| `/sources?show=` | The profile's sources: pending decisions, every source with its fetch health and 30-day counts, adding one from any page of a site |
| `/sources?tab=catalogue&health=` | The feeds of the instance (for members: those some profile reads, and their own), read in how many profiles and what this one does with each; subscribing to one; admins also rename a feed or mark it dead or working for everyone |
| `/interests` | Topics, keywords and reader notes; turning one off |
| `/profiles` (not under a profile) | The reader's profiles: create one (its address follows the name until edited), rename it or change its address, delete it with a second click; the last one cannot be deleted |
| `/changes` | Changes an agent proposed: approve or reject each; the navigation counts them |
| `/status` | Counts, the last run of each pipeline, recent runs, pausing the digest |

A card's title leads to the article's brief in the app when it has one
(`has_brief`), and otherwise to its signed `open_url` in a new tab. The brief
page says what text the brief was written from, lists a video's chapters as
links that start it at that point, and keeps "Open original" at the bottom of
the screen. Showing a brief records one view (`POST
/profiles/{slug}/articles/{id}/brief-open`), which counts like an open; the card's opened mark
shows for either. Following an original or a chapter marks the article opened
at once in every cached digest, while the server records the open as the
browser passes through `/open`. A brief that is not written yet, or an article
that is gone, gets a short note and the original's link when the article is
still known.

The navigation counts finished deep dives not opened yet. While a deep dive
is queued or being written, its page, the list and the count refetch every
5 seconds; opening a finished one marks it read once. The export buttons
(shared by reports and conversations) fetch the Markdown ahead, so Copy and
Share run within the tap, as Safari requires; Download is a plain link to it.

The brief and the report both lead to the article's conversation, showing its
number of questions. A question appears at once with a "Writing…" row while
the request is answered (up to about 45 seconds); the field stays focused and
keeps a refused question's text. Source numbers under an answer expand to the
source's title and link: stored articles through `open_url`, web pages in a
new tab. The search control sits under the latest answer: a plain link while
the answer was enough, the main button with "The material does not answer
this." when it was not. While an answer is being written elsewhere or a search
round runs, the page refetches every 5 seconds; sending waits until it ends.

Each screen is a route that fetches and changes data (`src/routes/`) and a view
that only takes props (`src/features/<screen>/`).

## Demo API, stories and tests

`src/demo/handlers.ts` is the API on demo data (`src/demo/data.ts`), written by
hand with [MSW](https://mswjs.io/): the same paths, cursor pages and problem
details as the server, a session (user name and password `demo`), and changes that
last until the next story or test. Storybook and the tests share it.

The demo data is the instance `brzask seed-demo` writes to a database, as of
2026-10-21: a month of invented digests, sources in every state, interests and
runs. The backend works it out (`brzask.services.demo`) and `just demo-json`
exports it to `src/demo/instance.gen.json`, which `data.ts` shapes like the
API; a backend test fails while the export is stale. Stories, unit tests, the
end-to-end tests and screenshots therefore all show the same articles.

- **Storybook** (`pnpm storybook`; CI runs `pnpm build-storybook`): each view
  has stories with props, and *Pages* renders the whole app at every route
  against the demo API in the browser. A story replaces single endpoints with
  `parameters: withApi(http.get(...))`. The service worker is in
  `.storybook/public`, so the app never ships it.
- The demo API has briefs for three articles of today's digest: one from the
  full text, a video with chapters, and one from the feed's description only.
  The seeded database has none.
- **Tests** (`pnpm test`): `msw/node` answers every request the app makes; a
  request no handler answers fails the test. `fakeApi({...})` overrides
  endpoints for one test and records what was sent.

## The API client

`src/client` is generated from `openapi.json` by
[`@hey-api/openapi-ts`](https://heyapi.dev/): types, an SDK function per
operation (named like the route, e.g. `listSources`), zod schemas, and
TanStack Query options (`getTodayDigestOptions()`, `loginMutation()`, ...).

- `just openapi` regenerates `openapi.json` from the backend and then the
  client from it (`pnpm generate` does only the latter). CI fails while the
  committed client differs.
- The generator copies its fetch runtime into `src/client/client` and
  `src/client/core`; that code does not compile under the project's
  `exactOptionalPropertyTypes`, so `scripts/mark-client-runtime.mjs` leaves
  just those files out of type checking.
- `src/lib/api.ts` points the client at the server, adds `X-CSRF-Token` to
  requests that change something, and turns every error answer into an
  `ApiProblem` carrying the [problem](api.md#errors) and `Retry-After`.

## Logging in

The root layout asks `GET /api/v1/auth/session` first and shows the app only
when the API may be used. Otherwise it shows the login form (user name and password), or with
`AUTH_MODE=header` a note to sign in through the proxy. Pages fetch their
data in components, not in route loaders, because loaders would run before
the session is known. A 401 from any request asks for the session again, so
an expired session leads back to the login.

## Install and offline

The built app is installable: a web app manifest, icons and a service worker
(`vite-plugin-pwa`). Browsers offer to install it only over HTTPS or on
`localhost`. The service worker keeps the app's own files, so it opens without
a connection; it never answers `/api`, `/open`, `/feed`, the health checks or
an address with `?signin` (`src/lib/sw-routes.ts`), so an article link opened
offline fails as a page instead of opening the app, and a proxy in front of
brzask can [ask for its login again](reverse-proxy.md#the-installed-app-and-an-expired-proxy-login).
A new version installs quietly and takes over the next time the app opens.
Development (`just dev`) and Storybook run without it.

The app saves a few answers in the browser's `localStorage` (`brzask-cache`):
the session, without its CSRF token, the reader's profiles and today's digest
of each profile read. The profile used last is kept next to it
(`brzask-profile`) and goes with it. On the next start
they show at once and are fetched again right away. Offline, a banner says so,
today's digest shows when its copy was saved, and other pages say they need a
connection; the same copy shows, with its time, when the server cannot be
reached. The copy lasts seven days, starts afresh with every release, and is
removed on logout (offline too), on any 401, whenever the server answers that
nobody is logged in, and when the session names another user. Online, the
saved session is shown only once the server could not confirm it. Opening an article still needs the network.

The icons are drawn from `public/icon.svg`; after changing it, `pnpm icons`
writes the PNG and ICO files next to it (`pwa-assets.config.mjs`).

## Errors

`ProblemMessage` shows a problem's `title` and `detail` as the API wrote them,
or a note that the server cannot be reached, with a retry. The root route's
error boundary uses it for anything a page throws.

## Languages

English, and Polish as a translation (`src/i18n/en.ts`, `src/i18n/pl.ts`).
The language comes from an earlier choice, then the browser; the header
switches it. `pl.ts` must have every key of `en.ts`, which the type checker
enforces.

## Themes

Light and dark, following the operating system until the header's switch says
otherwise; the choice stays in `localStorage`. A small inline script in
`index.html` sets the theme before first paint, so a dark page never flashes
light, and `src/lib/theme.test.ts` runs it against the app's own logic. The
browser's bar over the page follows through the `theme-color` meta tag; the
manifest keeps the icon's background for the splash screen, since a manifest
cannot change with the theme. Stories have a theme switch in the toolbar.

## End-to-end tests

`just e2e` (`pnpm e2e` in `frontend/`) runs Playwright against the app as
people run it: `e2e/stack.sh` builds the image from the checkout and starts
`deploy/compose.yaml` as its own compose project (`brzask-e2e`, so a running
instance is never touched) with a test password, then fills it with
`brzask seed-demo`. The tests log in, use every screen and check each with
[axe](https://github.com/dequelabs/axe-core) for WCAG 2.1 A and AA violations,
in both themes.
They share one database and run one after another; the stack is removed
afterwards. CI runs them in the `e2e` job and keeps the report when they fail.

`brzask seed-demo` also works on its own, to try brzask without feeds: it
fills an empty database with the demo instance, dated to today.
