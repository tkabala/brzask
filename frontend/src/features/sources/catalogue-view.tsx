import { type ReactNode, useState } from 'react'
import { useTranslation } from 'react-i18next'

import type { ProfileCatalogueSourceOut } from '@/client/types.gen'
import { ProblemMessage } from '@/components/problem-message'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { cn } from '@/lib/utils'

import { HEALTH_FILTERS, type HealthFilter } from './filters'

type Feed = ProfileCatalogueSourceOut

interface Props {
  feeds: Feed[]
  filter: HealthFilter
  onFilter: (filter: HealthFilter) => void
  hasMore: boolean
  onMore?: () => void
  onSubscribe?: (feed: Feed) => void
  /** Admins only: rename a feed, or mark it dead or working for every profile. */
  onRename?: (feed: Feed, name: string) => Promise<unknown>
  onHealth?: (feed: Feed, status: 'active' | 'dead') => void
  busyId?: number | null
  error?: unknown
  tabs?: ReactNode
}

/** Every feed of the instance, whoever added it, and what this profile does with each. */
export function CatalogueView({
  feeds,
  filter,
  onFilter,
  hasMore,
  onMore,
  onSubscribe,
  onRename,
  onHealth,
  busyId = null,
  error = null,
  tabs,
}: Props) {
  const { t } = useTranslation()
  return (
    <div className="grid gap-10">
      <h1 className="text-2xl font-semibold tracking-tight">{t('sources.title')}</h1>
      {tabs}
      <section aria-labelledby="catalogue-title">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 id="catalogue-title" className="text-lg font-semibold">
            {t('catalogue.title')}
          </h2>
          <label className="flex items-center gap-2 text-sm">
            {t('sources.filter')}
            <select
              className="rounded-md border bg-background px-2 py-1"
              value={filter}
              onChange={(event) => {
                onFilter(event.target.value as HealthFilter)
              }}
            >
              {HEALTH_FILTERS.map((value) => (
                <option key={value} value={value}>
                  {value === 'all' ? t('sources.filterAll') : t(`catalogue.health.${value}`)}
                </option>
              ))}
            </select>
          </label>
        </div>
        <p className="text-sm text-muted-foreground">{t('catalogue.hint')}</p>
        {error ? (
          <div className="mt-2">
            <ProblemMessage error={error} />
          </div>
        ) : null}
        {feeds.length === 0 ? (
          <p className="mt-2 text-muted-foreground">{t('sources.empty')}</p>
        ) : (
          <ul className="mt-2 divide-y">
            {feeds.map((feed) => (
              <li key={feed.id}>
                <CatalogueItem
                  feed={feed}
                  busy={busyId === feed.id}
                  {...(onSubscribe ? { onSubscribe } : {})}
                  {...(onRename ? { onRename } : {})}
                  {...(onHealth ? { onHealth } : {})}
                />
              </li>
            ))}
          </ul>
        )}
        {hasMore && onMore ? (
          <Button variant="outline" className="mt-4" onClick={onMore}>
            {t('app.loadMore')}
          </Button>
        ) : null}
      </section>
    </div>
  )
}

function CatalogueItem({
  feed,
  busy,
  onSubscribe,
  onRename,
  onHealth,
}: {
  feed: Feed
  busy: boolean
  onSubscribe?: (feed: Feed) => void
  onRename?: (feed: Feed, name: string) => Promise<unknown>
  onHealth?: (feed: Feed, status: 'active' | 'dead') => void
}) {
  const { t } = useTranslation()
  const [renaming, setRenaming] = useState(false)
  const [name, setName] = useState(feed.name)
  const dead = feed.status === 'dead'

  return (
    <article className="grid gap-1 py-3">
      {renaming && onRename ? (
        <form
          className="flex flex-wrap gap-2"
          aria-label={t('catalogue.rename', { name: feed.name })}
          onSubmit={(event) => {
            event.preventDefault()
            if (name.trim() === '') return
            onRename(feed, name.trim()).then(
              () => {
                setRenaming(false)
              },
              () => undefined, // shown above, from the mutation's error
            )
          }}
        >
          <Input
            aria-label={t('catalogue.name')}
            className="w-auto grow"
            value={name}
            onChange={(event) => {
              setName(event.target.value)
            }}
          />
          <Button type="submit" size="sm" disabled={busy}>
            {t('app.save')}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => {
              setName(feed.name)
              setRenaming(false)
            }}
          >
            {t('app.cancel')}
          </Button>
        </form>
      ) : (
        <div className="flex flex-wrap items-baseline gap-2">
          <h3 className="font-medium">{feed.name}</h3>
          {dead ? (
            <span className="rounded-full border px-2 text-xs text-muted-foreground">
              {t('sources.status.dead')}
            </span>
          ) : null}
          {feed.subscription !== null ? (
            <span
              className={cn(
                'rounded-full border px-2 text-xs',
                feed.subscription === 'active' ? 'text-foreground' : 'text-muted-foreground',
              )}
            >
              {t(`catalogue.yours.${feed.subscription}`)}
            </span>
          ) : null}
          {feed.kind === 'release' ? (
            <span className="text-xs text-muted-foreground">{t('sources.releases')}</span>
          ) : null}
        </div>
      )}
      <a
        href={feed.site_url ?? feed.url}
        target="_blank"
        rel="noopener noreferrer"
        className="truncate text-sm text-muted-foreground hover:underline"
      >
        {feed.url}
      </a>
      {dead && feed.note ? <p className="text-sm">{feed.note}</p> : null}
      <p className="text-sm text-muted-foreground">
        {t('catalogue.subscribers', { count: feed.subscribers })}
      </p>
      <div className="mt-1 flex flex-wrap gap-2">
        {feed.subscription === null && onSubscribe ? (
          <Button
            size="sm"
            disabled={busy}
            onClick={() => {
              onSubscribe(feed)
            }}
          >
            {t('catalogue.subscribe')}
          </Button>
        ) : null}
        {onRename && !renaming ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={busy}
            onClick={() => {
              // The name as listed now: it may have changed since this entry first showed.
              setName(feed.name)
              setRenaming(true)
            }}
          >
            {t('catalogue.renameButton')}
          </Button>
        ) : null}
        {onHealth ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={busy}
            onClick={() => {
              onHealth(feed, dead ? 'active' : 'dead')
            }}
          >
            {dead ? t('catalogue.markAlive') : t('catalogue.markDead')}
          </Button>
        ) : null}
      </div>
    </article>
  )
}
