/**
 * A saved copy of the session, the reader's profiles and today's digest of
 * each profile read, so the installed app shows today's 7 without a
 * connection. Nothing else is kept: other pages go stale quickly, and the
 * copy is removed on logout and whenever the server no longer knows the reader.
 */
import type { Query, QueryClient, QueryKey } from '@tanstack/react-query'
import type {
  PersistedClient,
  Persister,
  PersistQueryClientOptions,
} from '@tanstack/react-query-persist-client'

export const CACHE_KEY = 'brzask-cache'
// The profile `/` opens (src/lib/profile.ts); forgotten with the saved copy, so
// the next reader on a shared device does not learn the previous one's.
export const LAST_PROFILE_KEY = 'brzask-profile'
// A week covers a trip offline; the copy is today's digest of the day it was saved.
export const MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000

const SESSION = 'getSessionState'
const TODAY = 'getTodayDigest'
// Which profile `/` opens.
const ME = 'getMe'
const SAVED = new Set([SESSION, ME, TODAY])

/** The generated query keys start with `{ _id: operation id, baseUrl, … }`. */
export function operationId(key: QueryKey): unknown {
  const first: unknown = key[0]
  return typeof first === 'object' && first !== null ? (first as { _id?: unknown })._id : undefined
}

function isToday(query: Query): boolean {
  return operationId(query.queryKey) === TODAY
}

export function shouldSave(query: Query): boolean {
  return SAVED.has(operationId(query.queryKey) as string) && query.state.status === 'success'
}

/** The browser's storage, or none where it is blocked (some private modes throw). */
export function browserStorage(): Storage | undefined {
  try {
    return window.localStorage
  } catch {
    return undefined
  }
}

/** The session minus its CSRF token, which only the live session may hand out. */
function withoutCsrf(client: PersistedClient): PersistedClient {
  const queries = client.clientState.queries.map((query) => {
    if (operationId(query.queryKey) !== SESSION || query.state.data === undefined) return query
    const session = query.state.data as Record<string, unknown>
    return { ...query, state: { ...query.state, data: { ...session, csrf_token: null } } }
  })
  return { ...client, clientState: { ...client.clientState, queries } }
}

/** What a write would change. Not the timestamps or the fetch status, which
 * move on every event of the query cache; the copy's age is that of its data. */
function savedContent(client: PersistedClient): string {
  return JSON.stringify(
    client.clientState.queries.map((query) => [
      query.queryHash,
      query.state.dataUpdatedAt,
      query.state.data,
    ]),
  )
}

/**
 * Writes at once on every change, unthrottled: a delayed write could put a
 * digest back after a logout removed it. It skips writes that change nothing.
 */
export function createPersister(storage: Storage | undefined = browserStorage()): Persister {
  let written: string | null = null
  return {
    persistClient: (client) => {
      if (storage === undefined) return
      const saved = withoutCsrf(client)
      const content = savedContent(saved)
      if (content === written) return
      try {
        storage.setItem(CACHE_KEY, JSON.stringify(saved))
        written = content
      } catch {
        // Storage full or blocked: the app works, only without the offline copy.
      }
    },
    restoreClient: () => {
      try {
        const text = storage?.getItem(CACHE_KEY)
        if (!text) return undefined
        const client = JSON.parse(text) as PersistedClient
        // Unchanged data stays unwritten after a reload too, so its age keeps counting.
        written = savedContent(client)
        return client
      } catch {
        return undefined
      }
    },
    removeClient: () => {
      written = null
      try {
        storage?.removeItem(CACHE_KEY)
      } catch {
        // Nothing saved where nothing can be stored.
      }
    },
  }
}

export function persistOptions(
  persister: Persister,
): Omit<PersistQueryClientOptions, 'queryClient'> {
  return {
    persister,
    maxAge: MAX_AGE_MS,
    // A new release may change what the API answers; its copy starts afresh.
    buster: __APP_VERSION__,
    // Not even paused mutations, which the default keeps with what the reader typed.
    dehydrateOptions: { shouldDehydrateQuery: shouldSave, shouldDehydrateMutation: () => false },
  }
}

/** Removes the saved copy, the remembered profile and today's digest from memory,
 * so none of them outlives the session. */
export function forgetSaved(
  queryClient: QueryClient,
  storage: Storage | undefined = browserStorage(),
): void {
  queryClient.removeQueries({ predicate: isToday })
  try {
    storage?.removeItem(CACHE_KEY)
    storage?.removeItem(LAST_PROFILE_KEY)
  } catch {
    // Nothing saved where nothing can be stored.
  }
}

function readerOf(data: unknown): string | null | undefined {
  const session = data as { authenticated?: boolean; user?: string | null } | undefined
  return session?.authenticated ? (session.user ?? null) : undefined
}

/**
 * Forgets the saved copy the moment the session names another reader (a
 * proxy in front of brzask now sends someone else), before anything of the
 * previous reader is shown to them. Returns the function that stops it.
 */
export function watchReader(
  queryClient: QueryClient,
  storage: Storage | undefined = browserStorage(),
): () => void {
  const cache = queryClient.getQueryCache()
  const [session] = cache.findAll({ predicate: (query) => operationId(query.queryKey) === SESSION })
  let reader = readerOf(session?.state.data)
  return cache.subscribe((event) => {
    if (event.type !== 'updated') return
    const query = event.query as Query
    if (operationId(query.queryKey) !== SESSION) return
    const now = readerOf(query.state.data)
    if (now === undefined) return
    if (reader !== undefined && now !== reader) forgetSaved(queryClient, storage)
    reader = now
  })
}
