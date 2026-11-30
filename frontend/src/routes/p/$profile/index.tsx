import { useQuery } from '@tanstack/react-query'
import { createFileRoute } from '@tanstack/react-router'
import { useTranslation } from 'react-i18next'

import { getTodayDigestOptions } from '@/client/@tanstack/react-query.gen'
import { DigestPage } from '@/features/digest/digest-page'
import { useSlug } from '@/lib/profile'

export const Route = createFileRoute('/p/$profile/')({
  component: TodayPage,
})

function TodayPage() {
  const slug = useSlug()
  const { t } = useTranslation()
  // Fetched here, not in a route loader: loaders run before the session gate
  // knows whether the reader is logged in.
  const digest = useQuery(getTodayDigestOptions({ path: slug }))
  return (
    <DigestPage
      digest={digest}
      title={t('today.title')}
      empty={
        <>
          <p>{t('today.empty')}</p>
          <p className="mt-1 text-sm">{t('today.emptyHint')}</p>
        </>
      }
    />
  )
}
