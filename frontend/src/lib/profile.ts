/**
 * The profile a page reads: the `$profile` part of its path. The last one used
 * on this device is remembered, so `/` opens it again.
 */
import { useParams } from '@tanstack/react-router'
import { useMemo, useSyncExternalStore } from 'react'

import { browserStorage, LAST_PROFILE_KEY as LAST_PROFILE } from '@/lib/offline-cache'

/** The slug of the profile in the current path; outside one (the shared pages),
 * the last one used on this device, else `main`. */
export function useProfile(): string {
  const params: { profile?: string } = useParams({ strict: false })
  // Followed, so a shared page's links move when the profile used last is renamed or deleted.
  const last = useSyncExternalStore(onRemembered, lastProfile, lastProfile)
  return params.profile ?? last ?? 'main'
}

const listeners = new Set<() => void>()

function onRemembered(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

/** The generated client's path parameter for the current profile. */
export function useSlug(): { slug: string } {
  const slug = useProfile()
  // The same object while the profile stays, so effects can depend on it.
  return useMemo(() => ({ slug }), [slug])
}

export function rememberProfile(slug: string): void {
  try {
    browserStorage()?.setItem(LAST_PROFILE, slug)
  } catch {
    // Storage full or blocked: `/` then opens the first profile.
  }
  for (const listener of listeners) listener()
}

export function lastProfile(): string | null {
  try {
    return browserStorage()?.getItem(LAST_PROFILE) ?? null
  } catch {
    return null
  }
}

/** Where `/` goes: the last profile used here if the reader still has it, else the first. */
export function startProfile(slugs: readonly string[]): string | undefined {
  const last = lastProfile()
  return last !== null && slugs.includes(last) ? last : slugs[0]
}

/** The pages of a profile, in the order of the header. */
export const PROFILE_PAGES = [
  '/p/$profile',
  '/p/$profile/archive',
  '/p/$profile/search',
  '/p/$profile/interests',
  '/p/$profile/deep-dives',
  '/p/$profile/sources',
] as const
export type ProfilePage = (typeof PROFILE_PAGES)[number]

/**
 * The page to open in another profile from the route `routeId`: the same list,
 * or the list a single item belongs to (a day of the archive, a deep dive),
 * since that item is not in the other profile. Articles belong to today's.
 */
export function pageInOtherProfile(routeId: string): ProfilePage {
  const list = PROFILE_PAGES.slice(1).find(
    (path) => routeId === path || routeId.startsWith(`${path}/`),
  )
  return list ?? '/p/$profile'
}
