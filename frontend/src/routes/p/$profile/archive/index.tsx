import { useInfiniteQuery } from '@tanstack/react-query'
import { createFileRoute } from '@tanstack/react-router'

import { listDigestsInfiniteOptions } from '@/client/@tanstack/react-query.gen'
import { ProblemMessage } from '@/components/problem-message'
import { ArchiveView } from '@/features/archive/archive-view'
import { nextCursor } from '@/lib/pages'
import { Pending } from '@/components/pending'
import { useSlug } from '@/lib/profile'

export const Route = createFileRoute('/p/$profile/archive/')({
  component: ArchivePage,
})

function ArchivePage() {
  const slug = useSlug()
  const days = useInfiniteQuery({
    ...listDigestsInfiniteOptions({ path: slug }),
    // The first page: no cursor, the profile's path.
    initialPageParam: { path: slug },
    getNextPageParam: nextCursor,
  })
  if (days.isPending) return <Pending query={days} />
  if (days.isError) return <ProblemMessage error={days.error} onRetry={() => void days.refetch()} />
  return (
    <ArchiveView
      days={days.data.pages.flatMap((page) => page.items)}
      hasMore={days.hasNextPage}
      loadingMore={days.isFetchingNextPage}
      onMore={() => void days.fetchNextPage()}
    />
  )
}
