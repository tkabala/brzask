/**
 * The profile a page reads: the `$profile` part of its path. The last one used
 * on this device is remembered, so `/` opens it again.
 */
import { useParams } from '@tanstack/react-router'
import { useMemo } from 'react'

import { browserStorage } from '@/lib/offline-cache'

const LAST_PROFILE = 'brzask-profile'

/** The slug of the profile in the current path; outside one (the shared pages),
 * the last one used on this device, else `main`. */
export function useProfile(): string {
  const params: { profile?: string } = useParams({ strict: false })
  return params.profile ?? lastProfile() ?? 'main'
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
