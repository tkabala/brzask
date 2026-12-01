import { Link } from '@tanstack/react-router'
import { useTranslation } from 'react-i18next'

import { SOURCE_TABS, type SourceTab } from './filters'

/** This profile's sources, or every feed of the instance. */
export function SourcesTabs({ profile, tab }: { profile: string; tab: SourceTab }) {
  const { t } = useTranslation()
  return (
    <nav aria-label={t('sources.title')} className="flex gap-4 border-b text-sm">
      {SOURCE_TABS.map((value) => (
        <Link
          key={value}
          to="/p/$profile/sources"
          params={{ profile }}
          search={value === 'catalogue' ? { tab: value } : {}}
          aria-current={value === tab ? 'page' : undefined}
          className="-mb-px border-b-2 border-transparent pb-2 text-muted-foreground aria-[current=page]:border-foreground aria-[current=page]:text-foreground"
        >
          {t(`sources.tabs.${value}`)}
        </Link>
      ))}
    </nav>
  )
}
