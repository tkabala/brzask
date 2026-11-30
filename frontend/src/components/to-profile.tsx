import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'

import { getMeOptions } from '@/client/@tanstack/react-query.gen'
import { Pending } from '@/components/pending'
import { ProblemMessage } from '@/components/problem-message'
import { startProfile } from '@/lib/profile'

/**
 * Renders `go` with the profile to open: the last one used on this device if
 * the reader still has it, else their first. For `/` and for links from before
 * pages had a profile in their path.
 */
export function ToProfile({ go }: { go: (profile: string) => ReactNode }) {
  const me = useQuery(getMeOptions())
  if (me.isPending) return <Pending query={me} />
  if (me.isError) return <ProblemMessage error={me.error} onRetry={() => void me.refetch()} />
  const profile = startProfile(me.data.profiles.map((p) => p.slug))
  if (profile === undefined) return <ProblemMessage error={new Error('no profile')} />
  return go(profile)
}
