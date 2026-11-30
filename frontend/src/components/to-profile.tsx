import { useQuery } from '@tanstack/react-query'
import type { ReactNode } from 'react'

import { getMeOptions } from '@/client/@tanstack/react-query.gen'
import { Pending } from '@/components/pending'
import { ProblemMessage } from '@/components/problem-message'
import { startProfile } from '@/lib/profile'

/**
 * Renders `go` with the profile to open. For `/` (`last`): the last one used on
 * this device if the reader still has it, else their first. For links from
 * before pages had a profile in their path: the first, where everything from
 * then lives.
 */
export function ToProfile({
  go,
  last = false,
}: {
  go: (profile: string) => ReactNode
  last?: boolean
}) {
  const me = useQuery(getMeOptions())
  if (me.isPending) return <Pending query={me} />
  if (me.isError) return <ProblemMessage error={me.error} onRetry={() => void me.refetch()} />
  const slugs = me.data.profiles.map((p) => p.slug)
  const profile = last ? startProfile(slugs) : slugs[0]
  if (profile === undefined) return <ProblemMessage error={new Error('no profile')} />
  return go(profile)
}
