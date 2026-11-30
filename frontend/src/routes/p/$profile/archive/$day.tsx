import { useQuery } from '@tanstack/react-query'
import { createFileRoute, Link } from '@tanstack/react-router'
import { useTranslation } from 'react-i18next'

import { getDigestOptions } from '@/client/@tanstack/react-query.gen'
import { DigestPage } from '@/features/digest/digest-page'
import { formatDay } from '@/lib/format'
import { useProfile, useSlug } from '@/lib/profile'

export const Route = createFileRoute('/p/$profile/archive/$day')({
  component: DayPage,
})

function DayPage() {
  const profile = useProfile()
  const slug = useSlug()
  const { day } = Route.useParams()
  const { t, i18n } = useTranslation()
  const digest = useQuery(getDigestOptions({ path: { ...slug, day } }))
  return (
    <>
      <Link
        to="/p/$profile/archive"
        params={{ profile }}
        className="text-sm text-muted-foreground hover:underline"
      >
        ← {t('archive.back')}
      </Link>
      <div className="mt-2">
        <DigestPage
          digest={digest}
          title={t('archive.day', { day: formatDay(day, i18n.resolvedLanguage ?? 'en') })}
          empty={<p>{t('archive.dayEmpty')}</p>}
        />
      </div>
    </>
  )
}
