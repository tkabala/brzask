/**
 * Demo data for stories and tests: the same invented instance `brzask
 * seed-demo` writes to a database, as of DAY. The instance comes from
 * instance.gen.json (`just demo-json`); this file shapes it like the API.
 */
import type {
  ArticleOut,
  BriefBasis,
  BriefOut,
  ChangeOut,
  DigestDayOut,
  DigestOut,
  InterestOut,
  ProfileOut,
  RankingOut,
  RunKind,
  RunOut,
  SearchResults,
  SourceOut,
  SourceStatus,
  StatusOut,
  ConversationOut,
  DeepDiveOut,
} from '@/client/types.gen'

import instance from './instance.gen.json'

export const DAY = instance.day

function must<T>(item: T | undefined, what: string): T {
  if (item === undefined) throw new Error(`the demo instance has no ${what}`)
  return item
}

const sourceNames = new Map(instance.sources.map((s) => [s.id, s.name]))

/** What the briefs of today's digest were written from, by place in the digest. */
const BRIEFED = new Map<number, BriefBasis>([
  [1, 'full_text'],
  [4, 'description'],
  [7, 'transcript'],
])

function briefBasis(a: (typeof instance.articles)[number]): BriefBasis | undefined {
  return a.digest_date === DAY ? BRIEFED.get(a.position) : undefined
}

/** Every stored article, oldest first. */
export const allArticles: ArticleOut[] = instance.articles.map((a) => ({
  id: a.id,
  link: a.link,
  open_url: `/open?id=${String(a.id)}&sig=demo`,
  title: a.title,
  original_title: a.title,
  summary: a.summary,
  why_it_matters: a.why_it_matters,
  topic: a.topic,
  source: { id: a.source_id, name: sourceNames.get(a.source_id) ?? '' },
  state: a.position === null ? 'seen' : 'shown',
  published_at: a.published_at,
  first_seen_at: a.first_seen_at,
  digest_date: a.digest_date,
  position: a.position,
  shown_at: a.shown_at,
  opened_at: a.opened_at,
  has_brief: briefBasis(a) !== undefined,
  brief_opened_at: null,
}))

/** The digest of `day`, empty when there was none. */
export function digestOf(day: string): DigestOut {
  return {
    date: day,
    articles: allArticles
      .filter((a) => a.digest_date === day)
      .sort((a, b) => (a.position ?? 0) - (b.position ?? 0)),
  }
}

export const digest = digestOf(DAY)
export const articles = digest.articles
export const emptyDigest: DigestOut = { date: DAY, articles: [] }

export const days: DigestDayOut[] = [
  ...new Set(allArticles.flatMap((a) => (a.digest_date ? [a.digest_date] : []))),
]
  .sort()
  .reverse()
  .map((date) => {
    const shown = digestOf(date).articles
    return { date, articles: shown.length, opened: shown.filter((a) => a.opened_at).length }
  })

export const runs: RunOut[] = instance.runs.map((r) => ({
  id: r.id,
  kind: r.kind as RunKind,
  status: r.status as RunOut['status'],
  dry_run: false,
  started_at: r.started_at,
  finished_at: r.finished_at,
  stats: r.stats,
  timings: {},
  error: r.error,
}))

function latestRun(kind: RunKind): RunOut | null {
  return runs.find((r) => r.kind === kind) ?? null
}

/** How the article at `position` of today's digest got there. */
export function rankingOf(article: ArticleOut): RankingOut {
  const run = runs.find((r) => r.kind === 'digest' && r.started_at === article.shown_at)
  const stats = (run?.stats ?? {}) as {
    pool?: { candidates: number }
    ranking?: { method: string; ranked: number; top: number }
    deduplication?: { same_day_method: string; survivors: number }
  }
  return {
    article_id: article.id,
    position: article.position,
    topic: article.topic,
    why_it_matters: article.why_it_matters,
    rank: instance.articles.find((a) => a.id === article.id)?.rank ?? null,
    pool: stats.pool?.candidates ?? null,
    ranked: stats.ranking?.ranked ?? null,
    top: stats.ranking?.top ?? null,
    ranking_method: stats.ranking?.method ?? null,
    deduplicated_to: stats.deduplication?.survivors ?? null,
    deduplication_method: stats.deduplication?.same_day_method ?? null,
    run_id: run?.id ?? null,
  }
}

/** What each brief says, by its basis: a written article, a video with
 * chapters, and an article known only by its feed's description. */
type BriefText = Omit<BriefOut, 'article' | 'basis' | 'chapters' | 'conversation_questions'> & {
  chapters: { start: number; title: string }[]
}

const BRIEF_TEXT: Partial<Record<BriefBasis, BriefText>> = {
  full_text: {
    gist: 'The next major release removes the oldest wire protocol; clients older than five years must upgrade first.',
    points: [
      'The old protocol has been deprecated since version 3 and carries 2% of connections on the hosted service.',
      'Version 7 refuses it at the handshake with an error naming the minimum client version.',
      'A compatibility proxy stays available for one more year for clients that cannot be upgraded.',
    ],
    caveats: ['The 2% figure is from the hosted service only; self-hosted fleets may differ.'],
    chapters: [],
  },
  description: {
    gist: 'The design notes of the borrow checker, with the alternatives considered and why each was rejected.',
    points: ['Covers the original proposal and the rejected alternatives.'],
    caveats: ['Written from the feed’s description only; the notes themselves were not available.'],
    chapters: [],
  },
  transcript: {
    gist: 'Cobble can now show every change an action would make before it makes any of them.',
    points: [
      'A dry run lists files, commands and requests, and stops before the first one runs.',
      'Plans that touch more than ten files ask for a dry run by default.',
      'The demo shows a migration caught deleting a table it meant to rename.',
    ],
    caveats: ['The speaker works on Cobble.'],
    chapters: [
      { start: 0, title: 'Why actions need a preview' },
      { start: 95, title: 'Running a dry run' },
      { start: 754, title: 'The migration that went wrong' },
      { start: 3725, title: 'Questions' },
    ],
  },
}

function briefOf(article: ArticleOut): BriefOut | null {
  const basis = briefBasis(
    must(
      instance.articles.find((a) => a.id === article.id),
      'article',
    ),
  )
  if (basis === undefined) return null
  const text = must(BRIEF_TEXT[basis], `brief from ${basis}`)
  return {
    article,
    basis,
    ...text,
    conversation_questions: 0,
    chapters: text.chapters.map((chapter) => ({
      ...chapter,
      open_url: `/open?id=${String(article.id)}&t=${String(chapter.start)}&sig=demo`,
    })),
  }
}

/** The briefs of today's digest. */
export const briefs: BriefOut[] = articles.flatMap((article) => {
  const brief = briefOf(article)
  return brief ? [brief] : []
})

export const ranking = rankingOf(must(articles[1], 'second article today'))

const EMBEDDING_MODEL = 'google/gemini-embedding-001'

export const searchResults: SearchResults = {
  model: EMBEDDING_MODEL,
  items: articles.slice(0, 2).map((article, n) => ({ article, similarity: 0.82 - n * 0.2 })),
}

const allSources: SourceOut[] = instance.sources.map((s) => {
  const published = instance.articles.filter((a) => a.source_id === s.id)
  return {
    id: s.id,
    name: s.name,
    url: s.url,
    site_url: s.site_url,
    kind: 'feed',
    status: s.status as SourceStatus,
    origin: s.origin as SourceOut['origin'],
    origin_detail: s.origin_detail,
    note: s.note,
    created_at: s.created_at,
    health: s.health,
    activity: {
      articles: published.length,
      ranked: published.length, // every stored demo article made the top of a ranking
      shown: published.filter((a) => a.position !== null).length,
      opened: published.filter((a) => a.opened_at !== null).length,
    },
  }
})

export const sources = allSources.filter((s) => s.status !== 'pending')
export const pendingSources = allSources.filter((s) => s.status === 'pending')

/** A healthy source to copy, e.g. for one added in a story. */
export const healthySource: SourceOut = must(sources[0], 'active source')

/** Feeds of the catalogue that the demo profile does not read: another reader's. */
export const otherReadersFeeds: SourceOut[] = [
  { name: 'Oszczędzanie po polsku', url: 'https://oszczedzanie.example/feed.xml' },
  { name: 'Gadget Corner', url: 'https://gadgets.example/rss' },
].map((feed, index) => ({
  ...healthySource,
  ...feed,
  id: 9000 + index,
  site_url: null,
  note: null,
}))

export const profiles: ProfileOut[] = [{ slug: 'main', name: 'Main', language: null }]

export const interests: InterestOut[] = instance.interests.map((i) => ({
  ...i,
  created_at: '2026-08-20T10:00:00Z',
  updated_at: '2026-10-01T10:00:00Z',
}))

const shown = allArticles.filter((a) => a.position !== null)

export const status: StatusOut = {
  articles: {
    total: allArticles.length,
    shown: shown.length,
    opened: shown.filter((a) => a.opened_at).length,
    briefs_opened: 0,
  },
  sources: Object.fromEntries(
    (['active', 'pending', 'rejected', 'muted', 'dead'] as const).map((state) => [
      state,
      allSources.filter((s) => s.status === state).length,
    ]),
  ),
  last_digest: DAY,
  paused_until: null,
  last_runs: {
    digest: latestRun('digest'),
    review: latestRun('review'),
    visited: latestRun('visited'),
    discovery: latestRun('discovery'),
  },
  embedding_model: EMBEDDING_MODEL,
  embeddings: { [EMBEDDING_MODEL]: allArticles.length },
}

const proposedAt = '2026-11-12T07:40:00Z'
const proposedBy = 'agent:claude'
const mutedSource = must(sources[1], 'second source')
const renamedSource = must(sources[2], 'third source')
const editedInterest = must(interests[0], 'first interest')

/** Changes an agent proposed with a propose token, waiting for approval. */
export const proposals: ChangeOut[] = [
  {
    id: 101,
    created_at: proposedAt,
    actor: proposedBy,
    action: 'source.mute',
    entity_type: 'source',
    entity_id: String(mutedSource.id),
    entity: mutedSource.name,
    before: { status: 'active', note: mutedSource.note },
    after: { status: 'muted' },
    reason: 'Opened 0 of its last 40 articles.',
    status: 'proposed',
    decided_at: null,
  },
  {
    id: 102,
    created_at: proposedAt,
    actor: proposedBy,
    action: 'source.rename',
    entity_type: 'source',
    entity_id: String(renamedSource.id),
    entity: renamedSource.name,
    before: { name: renamedSource.name },
    after: { name: `${renamedSource.name} (releases)` },
    reason: null,
    status: 'proposed',
    decided_at: null,
  },
  {
    id: 103,
    created_at: proposedAt,
    actor: proposedBy,
    action: 'interest.update',
    entity_type: 'interest',
    entity_id: String(editedInterest.id),
    entity: editedInterest.topic,
    before: { notes: editedInterest.notes },
    after: { notes: `${editedInterest.notes}; skip: conference recaps` },
    reason: 'Three conference recaps were shown this week and none was opened.',
    status: 'proposed',
    decided_at: null,
  },
]

/** Deep dives: a finished report on the first briefed article, and one being written. */
export const deepDives: DeepDiveOut[] = (() => {
  const first = must(briefs[0], 'a brief').article
  const second = must(briefs[1] ?? briefs[0], 'a brief').article
  const ref = (article: ArticleOut) => ({ id: article.id, title: article.title })
  return [
    {
      id: 2,
      article: ref(second),
      focus: 'for a small homelab',
      status: 'running',
      created_at: `${DAY}T08:10:00Z`,
      finished_at: null,
      read_at: null,
      article_link: second.link,
      report: null,
      sources: [],
      thin: false,
      searched_web: false,
      conversation_questions: 0,
      error: null,
    },
    {
      id: 1,
      article: ref(first),
      focus: '',
      status: 'done',
      created_at: `${DAY}T07:40:00Z`,
      finished_at: `${DAY}T07:43:00Z`,
      read_at: null,
      article_link: first.link,
      report: {
        background: [
          {
            text: 'The project has shipped a release every quarter since 2023; this one finishes the storage rework announced in spring.',
            sources: [1, 3],
          },
          {
            text: 'Earlier releases in your archive covered the first half of that work.',
            sources: [2],
          },
        ],
        practice: [
          {
            text: 'Check that a node is ready before upgrading it.',
            command:
              'upgrade-check --full --verbose --include-storage-pools --report /tmp/check.txt',
            sources: [3],
          },
          {
            text: 'Read the known issues before upgrading a cluster.',
            command: null,
            sources: [3],
          },
        ],
        further: [
          { source: 3, why: 'The official upgrade guide, with every step.' },
          { source: 2, why: 'What changed in the previous release.' },
        ],
      },
      sources: [
        { n: 1, url: first.link, title: first.title, origin: 'article', open_url: null },
        {
          n: 2,
          url: 'https://news.example/earlier',
          title: 'The previous release',
          origin: 'archive',
          open_url: `/open?id=${String(first.id)}`,
        },
        {
          n: 3,
          url: 'https://docs.example/upgrade',
          title: 'Upgrade guide',
          origin: 'web',
          open_url: null,
        },
      ],
      thin: false,
      searched_web: true,
      conversation_questions: 0,
      error: null,
    },
  ]
})()

/** A conversation about the first briefed article: two questions, the second
 * answered again after a search round. Its sources follow the deep dive's. */
export const conversations: ConversationOut[] = (() => {
  const article = must(briefs[0], 'a brief').article
  const at = (time: string) => `${DAY}T${time}Z`
  return [
    {
      article: { id: article.id, title: article.title },
      messages: [
        {
          id: 1,
          role: 'user',
          text: 'What does this mean for me?',
          answer: null,
          status: 'done',
          searched: false,
          note: null,
          error: null,
          created_at: at('08:20:00'),
        },
        {
          id: 2,
          role: 'assistant',
          text: null,
          answer: {
            paragraphs: [
              {
                text: 'If your clients are less than five years old, nothing changes: they already speak the newer protocol.',
                sources: [1],
              },
              {
                text: 'Older ones stop connecting at the handshake; the compatibility proxy keeps them working for one more year.',
                sources: [1, 3],
              },
            ],
            enough: true,
            suggestions: [
              'How do I find out which clients are older?',
              'What does the proxy cost?',
            ],
          },
          status: 'done',
          searched: false,
          note: null,
          error: null,
          created_at: at('08:20:01'),
        },
        {
          id: 3,
          role: 'user',
          text: 'Has anyone measured the slowdown of the proxy?',
          answer: null,
          status: 'done',
          searched: false,
          note: null,
          error: null,
          created_at: at('08:22:00'),
        },
        {
          id: 4,
          role: 'assistant',
          text: null,
          answer: {
            paragraphs: [
              {
                text: 'A benchmark by the maintainers adds about 2 ms per request through the proxy on the same host.',
                sources: [4],
              },
              {
                text: 'Your archive has no measurement of its own; the earlier release notes only mention that it exists.',
                sources: [2],
              },
            ],
            enough: true,
            suggestions: ['Can the proxy run next to each client?'],
          },
          status: 'done',
          searched: true,
          note: null,
          error: null,
          created_at: at('08:22:01'),
        },
      ],
      sources: [
        {
          n: 1,
          url: article.link,
          title: article.title,
          origin: 'article',
          open_url: article.open_url,
        },
        {
          n: 2,
          url: 'https://news.example/earlier',
          title: 'The previous release',
          origin: 'archive',
          open_url: `/open?id=${String(article.id)}`,
        },
        {
          n: 3,
          url: 'https://docs.example/upgrade',
          title: 'Upgrade guide',
          origin: 'report',
          open_url: null,
        },
        {
          n: 4,
          url: 'https://bench.example/proxy',
          title: 'Proxy overhead benchmark',
          origin: 'web',
          open_url: null,
        },
      ],
      can_ask: true,
      reason: null,
      web_search: true,
    },
  ]
})()
