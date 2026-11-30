import { useQuery } from '@tanstack/react-query'

import { getArticleRankingOptions } from '@/client/@tanstack/react-query.gen'
import { ProblemMessage } from '@/components/problem-message'

import { RankingBreakdown } from './ranking-breakdown'
import { Pending } from '@/components/pending'
import { useSlug } from '@/lib/profile'

/** Fetches the breakdown when the reader asks "why here?". */
export function RankingPanel({ articleId }: { articleId: number }) {
  const slug = useSlug()
  const ranking = useQuery(getArticleRankingOptions({ path: { ...slug, article_id: articleId } }))
  if (ranking.isPending) return <Pending query={ranking} />
  if (ranking.isError) return <ProblemMessage error={ranking.error} />
  return <RankingBreakdown ranking={ranking.data} />
}
