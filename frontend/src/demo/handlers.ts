/**
 * The API on demo data, for Storybook (in the browser) and tests (in Node).
 *
 * Hand-written to answer like the server: the same paths, cursor pages and
 * problem details. Changes (approving a source, pausing) live in memory until
 * `resetDemo()`, which every story and test starts with.
 */
import { http, HttpResponse, type RequestHandler } from 'msw'

import type {
  ConversationMessageOut,
  ConversationOut,
  DeepDiveOut,
  DeepDiveRef,
  ArticleOut,
  CatalogueChange,
  InterestChange,
  InterestOut,
  NewInterest,
  NewPause,
  NewProfile,
  NewSource,
  OpmlImport,
  OpmlReport,
  Problem,
  ProfileCatalogueSourceOut,
  ProfileChange,
  ProfileOut,
  SessionOut,
  SourceChange,
  SourceOut,
} from '@/client/types.gen'

import * as demo from './data'

/** The user and password the demo login accepts. */
export const DEMO_USER = 'demo'
export const DEMO_PASSWORD = 'demo'

const API = '*/api/v1'
// What one profile reads; the demo has one, `main`.
const P = `${API}/profiles/:slug`

export const loggedInSession: SessionOut = {
  mode: 'password',
  authenticated: true,
  user: DEMO_USER,
  role: 'admin',
  csrf_token: 'demo-csrf',
  expires_at: '2026-11-20T09:00:00Z',
}

export const loggedOutSession: SessionOut = {
  mode: 'password',
  authenticated: false,
  user: null,
  csrf_token: null,
}

function fresh() {
  return structuredClone({
    session: loggedInSession,
    articles: demo.allArticles,
    briefs: demo.briefs,
    digest: demo.digest,
    days: demo.days,
    sources: [...demo.pendingSources, ...demo.sources],
    // Read by another reader's profile only, so the catalogue offers them.
    otherFeeds: demo.otherReadersFeeds,
    profiles: demo.profiles,
    interests: demo.interests,
    runs: demo.runs,
    status: demo.status,
    changes: demo.proposals,
    deepDives: demo.deepDives,
    conversations: demo.conversations,
  })
}

let db = fresh()

/** Back to the demo data as written, logged in. */
export function resetDemo(): void {
  db = fresh()
}

/** Start logged out (e.g. a login story); the demo password logs in. */
export function logOutDemo(): void {
  db.session = structuredClone(loggedOutSession)
}

export function problem(status: number, title: string, detail?: string, headers = {}) {
  const body: Problem = { type: 'about:blank', title, status, ...(detail ? { detail } : {}) }
  return HttpResponse.json(body, {
    status,
    headers: { 'Content-Type': 'application/problem+json', ...headers },
  })
}

/** One cursor page of `items`; the cursor is the next index, as the client never reads it. */
function page(items: readonly unknown[], url: URL) {
  const limit = Number(url.searchParams.get('limit') ?? 50)
  const start = Number(url.searchParams.get('cursor') ?? 0)
  const next = start + limit
  return HttpResponse.json({
    items: items.slice(start, next),
    next_cursor: next < items.length ? String(next) : null,
  })
}

/** A feed as the catalogue lists it for the demo profile. */
function catalogueFeed(
  source: SourceOut,
  subscription: ProfileCatalogueSourceOut['subscription'],
  subscribers: number,
): ProfileCatalogueSourceOut {
  return {
    id: source.id,
    name: source.name,
    url: source.url,
    site_url: source.site_url,
    kind: source.kind,
    status: source.status === 'dead' ? 'dead' : 'active',
    note: source.status === 'dead' ? source.note : null,
    subscribers: source.status === 'pending' ? 0 : subscribers,
    fetched_at: source.health.fetched_at,
    fetch_error: source.health.fetch_error,
    created_at: source.created_at,
    subscription,
  }
}

function allArticles(): ArticleOut[] {
  return db.articles
}

const authenticated = () => db.session.authenticated

export const handlers = [
  // --- Auth -----------------------------------------------------------------
  http.get(`${API}/auth/session`, () => HttpResponse.json(db.session)),
  http.get(`${API}/me`, () =>
    HttpResponse.json({
      user: db.session.user ?? 'demo',
      role: db.session.role ?? 'admin',
      profiles: db.profiles,
    }),
  ),
  http.post(`${API}/auth/login`, async ({ request }) => {
    const { username, password } = (await request.json()) as {
      username: string
      password: string
    }
    if (username.trim().toLowerCase() !== DEMO_USER || password !== DEMO_PASSWORD) {
      return problem(401, 'Unauthorized', 'Wrong user name or password.')
    }
    db.session = structuredClone(loggedInSession)
    return HttpResponse.json(db.session)
  }),
  http.post(`${API}/auth/logout`, () => {
    db.session = structuredClone(loggedOutSession)
    return new HttpResponse(null, { status: 204 })
  }),

  // Everything below needs a session, as on the server.
  http.all(`${API}/*`, ({ request }) =>
    authenticated() || new URL(request.url).pathname.endsWith('/openapi.json')
      ? undefined
      : problem(401, 'Unauthorized', 'Log in first.'),
  ),

  // --- Digests and articles ---------------------------------------------------
  http.get(`${P}/digests/today`, () => HttpResponse.json(db.digest)),
  http.get(`${P}/digests`, ({ request }) => page(db.days, new URL(request.url))),
  http.get(`${P}/digests/:day`, ({ params }) =>
    HttpResponse.json(
      params.day === db.digest.date ? db.digest : demo.digestOf(String(params.day)),
    ),
  ),
  http.get(`${P}/articles/:id/ranking`, ({ params }) => {
    const article = allArticles().find((a) => String(a.id) === params.id)
    if (!article) return problem(404, 'Not Found', `no article ${String(params.id)}`)
    return HttpResponse.json(demo.rankingOf(article))
  }),
  http.get(`${P}/deep-dives`, () => {
    const refs = db.deepDives.map(diveRef)
    return HttpResponse.json({
      items: refs,
      next_cursor: null,
      unread: refs.filter((d) => d.status === 'done' && d.read_at === null).length,
      active: refs.filter((d) => d.status === 'queued' || d.status === 'running').length,
    })
  }),
  http.get(`${P}/deep-dives/:id/markdown`, ({ params }) => {
    const dive = db.deepDives.find((d) => String(d.id) === params.id)
    if (!dive) return problem(404, 'Not Found', `no deep dive ${String(params.id)}`)
    return new HttpResponse(`# ${dive.article.title}\n`, {
      headers: { 'Content-Type': 'text/markdown; charset=utf-8' },
    })
  }),
  http.get(`${P}/deep-dives/:id`, ({ params }) => {
    const dive = db.deepDives.find((d) => String(d.id) === params.id)
    if (!dive) return problem(404, 'Not Found', `no deep dive ${String(params.id)}`)
    return HttpResponse.json({ ...dive, conversation_questions: questionsAbout(dive.article.id) })
  }),
  http.post(`${P}/deep-dives/:id/read`, ({ params }) => {
    const dive = db.deepDives.find((d) => String(d.id) === params.id)
    if (!dive) return problem(404, 'Not Found', `no deep dive ${String(params.id)}`)
    dive.read_at ??= new Date().toISOString()
    return new HttpResponse(null, { status: 204 })
  }),
  http.post(`${P}/deep-dives/:id/retry`, ({ params }) => {
    const dive = db.deepDives.find((d) => String(d.id) === params.id)
    if (!dive) return problem(404, 'Not Found', `no deep dive ${String(params.id)}`)
    if (dive.status !== 'failed')
      return problem(409, 'Conflict', 'only a failed deep dive can be tried again')
    return HttpResponse.json(diveRef(queueDive(dive.article, dive.focus, dive.article_link)), {
      status: 202,
    })
  }),
  http.get(`${P}/articles/:id/deep-dives`, ({ params }) => {
    const briefed = db.briefs.some((b) => String(b.article.id) === params.id)
    return HttpResponse.json({
      items: db.deepDives.filter((d) => String(d.article.id) === params.id).map(diveRef),
      can_start: briefed,
      reason: briefed ? null : 'this article has no stored text to go deeper from',
    })
  }),
  http.post(`${P}/articles/:id/deep-dives`, async ({ params, request }) => {
    const brief = db.briefs.find((b) => String(b.article.id) === params.id)
    if (!brief) return problem(409, 'Conflict', 'this article has no stored text to go deeper from')
    const { focus = '' } = (await request.json()) as { focus?: string }
    const article = { id: brief.article.id, title: brief.article.title }
    return HttpResponse.json(diveRef(queueDive(article, focus.trim(), brief.article.link)), {
      status: 202,
    })
  }),
  http.get(`${P}/articles/:id/brief`, ({ params }) => {
    const brief = db.briefs.find((b) => String(b.article.id) === params.id)
    const article = allArticles().find((a) => String(a.id) === params.id)
    if (!brief || !article)
      return problem(404, 'Not Found', `no brief of article ${String(params.id)}`)
    return HttpResponse.json({
      ...brief,
      article,
      conversation_questions: questionsAbout(article.id),
    })
  }),
  http.post(`${P}/articles/:id/brief-open`, ({ params }) => {
    if (!db.briefs.some((b) => String(b.article.id) === params.id)) {
      return problem(404, 'Not Found', `no brief of article ${String(params.id)}`)
    }
    const first = !allArticles().some((a) => String(a.id) === params.id && a.brief_opened_at)
    const now = new Date().toISOString()
    for (const article of [...db.articles, ...db.digest.articles]) {
      if (String(article.id) === params.id) article.brief_opened_at ??= now
    }
    if (first) db.status.articles.briefs_opened += 1
    return new HttpResponse(null, { status: 204 })
  }),
  http.get(`${P}/articles/:id`, ({ params }) => {
    const article = allArticles().find((a) => String(a.id) === params.id)
    return article
      ? HttpResponse.json(article)
      : problem(404, 'Not Found', `no article ${String(params.id)}`)
  }),
  http.get(`${P}/search`, ({ request }) => {
    const q = (new URL(request.url).searchParams.get('q') ?? '').trim().toLowerCase()
    if (!q) return problem(400, 'Bad Request', 'the search query must not be empty')
    // A stand-in for meaning: articles sharing a word with the query come first.
    const words = q.split(/\s+/)
    const items = allArticles()
      .map((article) => {
        const text = `${article.title} ${article.summary ?? ''}`.toLowerCase()
        const shared = words.filter((word) => text.includes(word)).length
        return { article, similarity: 0.45 + 0.4 * (shared / words.length) }
      })
      .sort((a, b) => b.similarity - a.similarity)
    return HttpResponse.json({ model: demo.searchResults.model, items })
  }),

  // --- Sources ----------------------------------------------------------------
  http.get(`${P}/sources`, ({ request }) => {
    const url = new URL(request.url)
    const statuses = url.searchParams.getAll('status')
    const items = db.sources
      .filter((s) => statuses.length === 0 || statuses.includes(s.status))
      .sort((a, b) => a.name.localeCompare(b.name))
    return page(items, url)
  }),
  http.post(`${P}/sources`, async ({ request }) => {
    const body = (await request.json()) as NewSource
    if (!body.url.includes('.')) {
      return problem(404, 'Not Found', `no RSS or Atom feed found for ${body.url}`)
    }
    const url = body.url.startsWith('http') ? body.url : `https://${body.url}`
    if (db.sources.some((s) => s.url === url)) {
      return problem(409, 'Conflict', `${url} is already a source`)
    }
    const added: SourceOut = {
      ...structuredClone(demo.healthySource),
      id: Math.max(...db.sources.map((s) => s.id)) + 1,
      name: body.name ?? new URL(url).hostname,
      url,
      site_url: url,
      health: { ...demo.healthySource.health, fetched_at: null },
      activity: { articles: 0, ranked: 0, shown: 0, opened: 0 },
    }
    db.sources.push(added)
    return HttpResponse.json(added, { status: 201 })
  }),
  // Before `sources/:id`, which would take `opml` for an ID.
  http.get(`${P}/sources/opml`, () => {
    const opml = document.implementation.createDocument(null, 'opml')
    opml.documentElement.setAttribute('version', '2.0')
    const body = opml.documentElement.appendChild(opml.createElement('body'))
    for (const source of db.sources.filter((s) => s.status === 'active')) {
      const outline = body.appendChild(opml.createElement('outline'))
      outline.setAttribute('type', 'rss')
      outline.setAttribute('text', source.name)
      outline.setAttribute('xmlUrl', source.url)
    }
    return new HttpResponse(new XMLSerializer().serializeToString(opml), {
      headers: { 'Content-Type': 'text/x-opml' },
    })
  }),
  http.post(`${P}/sources/opml`, async ({ request }) => {
    const body = (await request.json()) as OpmlImport
    const parsed = new DOMParser().parseFromString(body.opml, 'application/xml')
    if (parsed.documentElement.nodeName !== 'opml') {
      return problem(400, 'Bad Request', 'not an OPML file')
    }
    const report: OpmlReport = { added: [], known: [], failed: [], unchecked: [] }
    for (const outline of parsed.querySelectorAll('outline[xmlUrl]')) {
      const url = outline.getAttribute('xmlUrl') ?? ''
      const known = db.sources.find((s) => s.url === url)
      if (known) {
        report.known.push({ url, name: known.name, status: known.status })
        continue
      }
      if (!/^https?:\/\/[^/]+\./.test(url)) {
        report.failed.push({ url, reason: 'no RSS or Atom feed found' })
        continue
      }
      const added: SourceOut = {
        ...structuredClone(demo.healthySource),
        id: Math.max(...db.sources.map((s) => s.id)) + 1,
        name:
          outline.getAttribute('title') ?? outline.getAttribute('text') ?? new URL(url).hostname,
        url,
        site_url: null,
        status: body.active ? 'active' : 'pending',
        origin: 'opml',
        note: body.active ? null : 'In an imported OPML file.',
        health: { ...demo.healthySource.health, fetched_at: null },
        activity: { articles: 0, ranked: 0, shown: 0, opened: 0 },
      }
      db.sources.push(added)
      report.added.push({ id: added.id, name: added.name, url, status: added.status })
    }
    return HttpResponse.json(report)
  }),
  http.get(`${P}/sources/:id`, ({ params }) => {
    const source = db.sources.find((s) => String(s.id) === params.id)
    return source
      ? HttpResponse.json(source)
      : problem(404, 'Not Found', `no source ${String(params.id)}`)
  }),
  http.patch(`${P}/sources/:id`, async ({ params, request }) => {
    const source = db.sources.find((s) => String(s.id) === params.id)
    if (!source) return problem(404, 'Not Found', `no source ${String(params.id)}`)
    const change = (await request.json()) as SourceChange
    if (change.name) source.name = change.name.trim()
    if (change.status) source.status = change.status
    return HttpResponse.json(source)
  }),

  // --- Catalogue --------------------------------------------------------------
  http.get(`${P}/catalogue`, ({ request }) => {
    const url = new URL(request.url)
    const health = url.searchParams.getAll('status')
    const feeds: ProfileCatalogueSourceOut[] = [
      ...db.sources.map((s) => catalogueFeed(s, s.status === 'dead' ? 'active' : s.status, 1)),
      ...db.otherFeeds.map((s) => catalogueFeed(s, null, 1)),
    ]
      .filter((f) => health.length === 0 || health.includes(f.status))
      .sort((a, b) => a.name.localeCompare(b.name))
    return page(feeds, url)
  }),
  http.post(`${P}/catalogue/:id`, ({ params }) => {
    if (db.sources.some((s) => String(s.id) === params.id)) {
      return problem(409, 'Conflict', 'already one of your sources')
    }
    const feed = db.otherFeeds.find((s) => String(s.id) === params.id)
    if (!feed) return problem(404, 'Not Found', `no source ${String(params.id)}`)
    db.otherFeeds = db.otherFeeds.filter((s) => s !== feed)
    db.sources.push(feed)
    return HttpResponse.json(feed, { status: 201 })
  }),
  http.patch(`${API}/sources/:id`, async ({ params, request }) => {
    const feed = [...db.sources, ...db.otherFeeds].find((s) => String(s.id) === params.id)
    if (!feed) return problem(404, 'Not Found', `no source ${String(params.id)}`)
    const change = (await request.json()) as CatalogueChange
    if (change.name) feed.name = change.name.trim()
    if (change.status === 'dead') feed.status = 'dead'
    if (change.status === 'active' && feed.status === 'dead') feed.status = 'active'
    const subscribed = db.sources.includes(feed)
    return HttpResponse.json(catalogueFeed(feed, subscribed ? 'active' : null, 1))
  }),

  // --- Profiles ---------------------------------------------------------------
  http.post(`${API}/profiles`, async ({ request }) => {
    const body = (await request.json()) as NewProfile
    if (db.profiles.some((p) => p.slug === body.slug)) {
      return problem(409, 'Conflict', `${DEMO_USER} already has a profile '${body.slug}'`)
    }
    const added: ProfileOut = { slug: body.slug, name: body.name.trim(), language: null }
    db.profiles.push(added)
    return HttpResponse.json(added, { status: 201 })
  }),
  http.patch(`${API}/profiles/:slug`, async ({ params, request }) => {
    const profile = db.profiles.find((p) => p.slug === params.slug)
    if (!profile) return problem(404, 'Not Found', `no profile '${String(params.slug)}'`)
    const change = (await request.json()) as ProfileChange
    if (change.slug && change.slug !== profile.slug) {
      if (db.profiles.some((p) => p.slug === change.slug)) {
        return problem(409, 'Conflict', `${DEMO_USER} already has a profile '${change.slug}'`)
      }
      profile.slug = change.slug
    }
    if (change.name) profile.name = change.name.trim()
    return HttpResponse.json(profile)
  }),
  http.delete(`${API}/profiles/:slug`, ({ params }) => {
    if (!db.profiles.some((p) => p.slug === params.slug)) {
      return problem(404, 'Not Found', `no profile '${String(params.slug)}'`)
    }
    if (db.profiles.length === 1) {
      return problem(409, 'Conflict', 'the last profile cannot be deleted')
    }
    db.profiles = db.profiles.filter((p) => p.slug !== params.slug)
    return new HttpResponse(null, { status: 204 })
  }),

  // --- Interests --------------------------------------------------------------
  http.get(`${P}/interests`, () => HttpResponse.json(db.interests)),
  http.post(`${P}/interests`, async ({ request }) => {
    const body = (await request.json()) as NewInterest
    const topic = body.topic.trim()
    if (db.interests.some((i) => i.topic.toLowerCase() === topic.toLowerCase())) {
      return problem(409, 'Conflict', `interest '${topic}' already exists`)
    }
    const now = new Date().toISOString()
    const added: InterestOut = {
      id: Math.max(0, ...db.interests.map((i) => i.id)) + 1,
      topic,
      keywords: body.keywords ?? [],
      notes: body.notes ?? '',
      active: true,
      created_at: now,
      updated_at: now,
    }
    db.interests.push(added)
    return HttpResponse.json(added, { status: 201 })
  }),
  http.get(`${P}/interests/:id`, ({ params }) => {
    const interest = db.interests.find((i) => String(i.id) === params.id)
    return interest
      ? HttpResponse.json(interest)
      : problem(404, 'Not Found', `no interest '${String(params.id)}'`)
  }),
  http.patch(`${P}/interests/:id`, async ({ params, request }) => {
    const interest = db.interests.find((i) => String(i.id) === params.id)
    if (!interest) return problem(404, 'Not Found', `no interest '${String(params.id)}'`)
    const change = (await request.json()) as InterestChange
    Object.assign(
      interest,
      Object.fromEntries(Object.entries(change).filter(([, value]) => value !== null)),
      { updated_at: new Date().toISOString() },
    )
    return HttpResponse.json(interest)
  }),

  // --- Proposed changes -----------------------------------------------------------
  http.get(`${API}/changes`, () =>
    HttpResponse.json(db.changes.filter((c) => c.status === 'proposed')),
  ),
  ...(['approve', 'reject'] as const).map((decision) =>
    http.post(`${API}/changes/:id/${decision}`, ({ params }) => {
      const change = db.changes.find((c) => String(c.id) === params.id)
      if (!change) return problem(404, 'Not Found', `no change ${String(params.id)}`)
      if (change.status !== 'proposed') {
        return problem(409, 'Conflict', `change ${String(change.id)} is ${change.status}`)
      }
      change.status = decision === 'approve' ? 'applied' : 'rejected'
      change.decided_at = new Date().toISOString()
      return HttpResponse.json(change)
    }),
  ),

  // --- Runs, status, pause ------------------------------------------------------
  http.get(`${API}/runs`, ({ request }) => page(db.runs, new URL(request.url))),
  http.get(`${API}/runs/:id`, ({ params }) => {
    const run = db.runs.find((r) => r.id === params.id)
    return run ? HttpResponse.json(run) : problem(404, 'Not Found', `no run ${String(params.id)}`)
  }),
  http.get(`${API}/status`, () => HttpResponse.json(db.status)),
  http.get(`${API}/pause`, () => HttpResponse.json({ until: db.status.paused_until })),
  http.put(`${API}/pause`, async ({ request }) => {
    const { until } = (await request.json()) as NewPause
    if (Date.parse(until) <= Date.now()) {
      return problem(400, 'Bad Request', `${until} is not in the future`)
    }
    db.status.paused_until = until
    return HttpResponse.json({ until })
  }),
  http.delete(`${API}/pause`, () => {
    db.status.paused_until = null
    return new HttpResponse(null, { status: 204 })
  }),
  // --- Conversations ------------------------------------------------------------
  http.get(`${P}/articles/:id/conversation/markdown`, ({ params }) => {
    const conversation = conversationOf(Number(params.id))
    if (!conversation || conversation.messages.length === 0)
      return problem(404, 'Not Found', `no conversation about article ${String(params.id)}`)
    return new HttpResponse(`# ${conversation.article.title}\n`, {
      headers: { 'Content-Type': 'text/markdown; charset=utf-8' },
    })
  }),
  http.get(`${P}/articles/:id/conversation`, ({ params }) => {
    const id = Number(params.id)
    const conversation = conversationOf(id) ?? emptyConversation(id)
    if (!conversation) return problem(404, 'Not Found', `no article ${String(params.id)}`)
    // A search round in the demo ends by the next look.
    for (const message of conversation.messages) {
      if (message.status === 'searching') {
        message.status = 'done'
        message.searched = true
        message.note = 'The search found nothing new.'
      }
    }
    return HttpResponse.json(conversation)
  }),
  http.post(`${P}/articles/:id/conversation/messages`, async ({ params, request }) => {
    const id = Number(params.id)
    const conversation = conversationOf(id) ?? emptyConversation(id)
    if (!conversation) return problem(404, 'Not Found', `no article ${String(params.id)}`)
    if (!conversation.can_ask) return problem(409, 'Conflict', conversation.reason ?? undefined)
    if (conversation.messages.some(inProgress))
      return problem(409, 'Conflict', 'an answer is still being written')
    const { text } = (await request.json()) as { text: string }
    if (!conversationOf(id)) db.conversations.push(conversation)
    const question = message(conversation, { role: 'user', text: text.trim() })
    const answer = message(conversation, {
      role: 'assistant',
      answer: {
        paragraphs: [
          { text: 'The article answers this only in part: see its second section.', sources: [1] },
        ],
        enough: false,
        suggestions: [],
      },
    })
    return HttpResponse.json({ question, answer })
  }),
  http.post(`${P}/conversation-messages/:id/retry`, ({ params }) => {
    const found = latestAnswer(Number(params.id))
    if (found?.status !== 'failed')
      return problem(409, 'Conflict', 'only the latest failed answer can be tried again')
    Object.assign(found, {
      status: 'done',
      error: null,
      answer: {
        paragraphs: [{ text: 'Answered on the second try.', sources: [1] }],
        enough: true,
        suggestions: [],
      },
    })
    return HttpResponse.json(found)
  }),
  http.post(`${P}/conversation-messages/:id/search`, ({ params }) => {
    const found = latestAnswer(Number(params.id))
    if (!found || (found.status !== 'done' && found.status !== 'failed'))
      return problem(409, 'Conflict', 'only the latest finished answer can be searched for')
    found.status = 'searching'
    return HttpResponse.json(found, { status: 202 })
  }),
]

/**
 * Storybook parameters for the demo API with `overrides` answering first.
 * (Handler groups are tried in the order they are declared, the global one first.)
 */
export function withApi(...overrides: RequestHandler[]) {
  return { msw: { handlers: { api: [...overrides, ...handlers] } } }
}

function diveRef(dive: DeepDiveOut): DeepDiveRef {
  const { id, article, focus, status, created_at, finished_at, read_at } = dive
  return { id, article, focus, status, created_at, finished_at, read_at }
}

function queueDive(article: DeepDiveRef['article'], focus: string, link: string): DeepDiveOut {
  const dive: DeepDiveOut = {
    id: Math.max(0, ...db.deepDives.map((d) => d.id)) + 1,
    article,
    focus,
    status: 'queued',
    created_at: new Date().toISOString(),
    finished_at: null,
    read_at: null,
    article_link: link,
    report: null,
    sources: [],
    thin: false,
    searched_web: false,
    conversation_questions: 0,
    error: null,
  }
  db.deepDives.unshift(dive)
  return dive
}

const inProgress = (m: ConversationMessageOut) =>
  m.status === 'answering' || m.status === 'searching'

function conversationOf(articleId: number): ConversationOut | undefined {
  return db.conversations.find((c) => c.article.id === articleId)
}

/** What an article without questions answers: nothing yet, asking allowed with a brief. */
function emptyConversation(articleId: number): ConversationOut | undefined {
  const article = allArticles().find((a) => a.id === articleId)
  if (!article) return undefined
  const briefed = db.briefs.some((b) => b.article.id === articleId)
  return {
    article: { id: article.id, title: article.title },
    messages: [],
    sources: [
      {
        n: 1,
        url: article.link,
        title: article.title,
        origin: 'article',
        open_url: article.open_url,
      },
    ],
    can_ask: briefed,
    reason: briefed ? null : 'this article has no stored text to answer from',
    web_search: true,
  }
}

function questionsAbout(articleId: number): number {
  return conversationOf(articleId)?.messages.filter((m) => m.role === 'user').length ?? 0
}

/** The message `id` when it is the latest answer of its conversation. */
function latestAnswer(id: number): ConversationMessageOut | undefined {
  for (const conversation of db.conversations) {
    const last = conversation.messages.at(-1)
    if (last?.id === id && last.role === 'assistant') return last
  }
  return undefined
}

function message(
  conversation: ConversationOut,
  fields: Pick<ConversationMessageOut, 'role'> & Partial<ConversationMessageOut>,
): ConversationMessageOut {
  const all = db.conversations.flatMap((c) => c.messages)
  const added: ConversationMessageOut = {
    id: Math.max(0, ...all.map((m) => m.id)) + 1,
    text: null,
    answer: null,
    status: 'done',
    searched: false,
    note: null,
    error: null,
    created_at: new Date().toISOString(),
    ...fields,
  }
  conversation.messages.push(added)
  return added
}
