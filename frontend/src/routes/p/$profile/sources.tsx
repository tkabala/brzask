import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { createFileRoute } from '@tanstack/react-router'
import { useState } from 'react'
import { z } from 'zod'

import {
  addSourceMutation,
  changeCatalogueSourceMutation,
  changeSourceMutation,
  getMeOptions,
  importSourcesMutation,
  listProfileCatalogueInfiniteOptions,
  listSourcesInfiniteOptions,
  listSourcesOptions,
  subscribeMutation,
} from '@/client/@tanstack/react-query.gen'
import { exportSources } from '@/client/sdk.gen'
import type { SourceStatus } from '@/client/types.gen'
import { ProblemMessage } from '@/components/problem-message'
import { AddSourceForm } from '@/features/sources/add-source-form'
import { CatalogueView } from '@/features/sources/catalogue-view'
import { FILTERS, HEALTH_FILTERS, SOURCE_TABS } from '@/features/sources/filters'
import { OpmlForm } from '@/features/sources/opml-form'
import { SourcesTabs } from '@/features/sources/sources-tabs'
import { SourcesView } from '@/features/sources/sources-view'
import { nextCursor } from '@/lib/pages'
import { useSlug } from '@/lib/profile'

export const Route = createFileRoute('/p/$profile/sources')({
  validateSearch: z.object({
    show: z.enum(FILTERS).optional(),
    tab: z.enum(SOURCE_TABS).optional(),
    health: z.enum(HEALTH_FILTERS).optional(),
  }),
  component: SourcesPage,
})

function SourcesPage() {
  const { tab = 'subscriptions' } = Route.useSearch()
  return tab === 'catalogue' ? <CataloguePage /> : <SubscriptionsPage />
}

function CataloguePage() {
  const slug = useSlug()
  const { health = 'all' } = Route.useSearch()
  const navigate = Route.useNavigate()
  const queryClient = useQueryClient()
  const admin = useQuery(getMeOptions()).data?.role === 'admin'
  const [busyId, setBusyId] = useState<number | null>(null)
  const feeds = useInfiniteQuery({
    ...listProfileCatalogueInfiniteOptions({
      path: slug,
      query: health === 'all' ? {} : { status: [health] },
    }),
    initialPageParam: { path: slug },
    getNextPageParam: nextCursor,
  })
  const refresh = () =>
    Promise.all(
      ['listProfileCatalogue', 'listSources', 'listCatalogue'].map((_id) =>
        queryClient.invalidateQueries({ queryKey: [{ _id }] }),
      ),
    )
  const settle = {
    onMutate: ({ path }: { path: { source_id: number } }) => {
      setBusyId(path.source_id)
    },
    onSettled: async (
      _data: unknown,
      _error: unknown,
      { path }: { path: { source_id: number } },
    ) => {
      await refresh()
      // Another feed may have become busy meanwhile; it stays so.
      setBusyId((busy) => (busy === path.source_id ? null : busy))
    },
  }
  // Only the latest failure shows: one of the other kind is cleared when it starts.
  const subscribe = useMutation({
    ...subscribeMutation(),
    ...settle,
    onMutate: (variables) => {
      change.reset()
      settle.onMutate(variables)
    },
  })
  const change = useMutation({
    ...changeCatalogueSourceMutation(),
    ...settle,
    onMutate: (variables) => {
      subscribe.reset()
      settle.onMutate(variables)
    },
  })

  if (feeds.isError) {
    return <ProblemMessage error={feeds.error} onRetry={() => void feeds.refetch()} />
  }
  return (
    <CatalogueView
      tabs={<SourcesTabs profile={slug.slug} tab="catalogue" />}
      feeds={feeds.data?.pages.flatMap((page) => page.items) ?? []}
      filter={health}
      onFilter={(filter) =>
        void navigate({
          search: { tab: 'catalogue', ...(filter === 'all' ? {} : { health: filter }) },
        })
      }
      hasMore={feeds.hasNextPage}
      onMore={() => void feeds.fetchNextPage()}
      busyId={busyId}
      error={subscribe.error ?? change.error}
      onSubscribe={(feed) => {
        subscribe.mutate({ path: { ...slug, source_id: feed.id } })
      }}
      {...(admin
        ? {
            onRename: (feed: { id: number }, name: string) =>
              change.mutateAsync({ path: { source_id: feed.id }, body: { name } }),
            onHealth: (feed: { id: number }, status: 'active' | 'dead') => {
              change.mutate({ path: { source_id: feed.id }, body: { status } })
            },
          }
        : {})}
    />
  )
}

function SubscriptionsPage() {
  const slug = useSlug()
  const { show = 'all' } = Route.useSearch()
  const navigate = Route.useNavigate()
  const queryClient = useQueryClient()
  const [busyId, setBusyId] = useState<number | null>(null)

  // Pending sources have their own list above, so "all" leaves them out.
  const status: SourceStatus[] = show === 'all' ? FILTERS.filter((f) => f !== 'all') : [show]
  const pending = useQuery(
    listSourcesOptions({ path: slug, query: { status: ['pending'], limit: 200 } }),
  )
  const sources = useInfiniteQuery({
    ...listSourcesInfiniteOptions({ path: slug, query: { status } }),
    // The first page: no cursor, the profile's path.
    initialPageParam: { path: slug },
    getNextPageParam: nextCursor,
  })
  // Every list of sources, paged or not, filtered or not, and the catalogue's view of them.
  const refresh = () =>
    Promise.all(
      ['listSources', 'listProfileCatalogue'].map((_id) =>
        queryClient.invalidateQueries({ queryKey: [{ _id }] }),
      ),
    )
  const change = useMutation({
    ...changeSourceMutation(),
    onSettled: async () => {
      await refresh()
      setBusyId(null)
    },
  })
  const add = useMutation({ ...addSourceMutation(), onSuccess: refresh })
  const importOpml = useMutation({ ...importSourcesMutation(), onSuccess: refresh })
  const exportOpml = useMutation({
    mutationFn: async () => {
      // Through the API client, so the session and the demo's fake server apply.
      const { data } = await exportSources({ path: slug, parseAs: 'blob', throwOnError: true })
      download(data as Blob, 'brzask-sources.opml')
    },
  })

  if (pending.isError || sources.isError) {
    const error = pending.error ?? sources.error
    return (
      <ProblemMessage
        error={error}
        onRetry={() => {
          void pending.refetch()
          void sources.refetch()
        }}
      />
    )
  }
  return (
    <>
      {change.isError || exportOpml.isError ? (
        <div className="mb-4">
          <ProblemMessage error={change.error ?? exportOpml.error} />
        </div>
      ) : null}
      <SourcesView
        tabs={<SourcesTabs profile={slug.slug} tab="subscriptions" />}
        pending={pending.data?.items ?? []}
        sources={sources.data?.pages.flatMap((page) => page.items) ?? []}
        filter={show}
        onFilter={(filter) => void navigate({ search: { show: filter } })}
        hasMore={sources.hasNextPage}
        onMore={() => void sources.fetchNextPage()}
        busyId={busyId}
        onDecide={(source, decision) => {
          setBusyId(source.id)
          change.mutate({ path: { ...slug, source_id: source.id }, body: { status: decision } })
        }}
        addForm={
          <AddSourceForm
            pending={add.isPending}
            error={add.error}
            addedName={add.data?.name ?? null}
            onAdd={(values) =>
              add.mutateAsync({
                path: slug,
                body: { url: values.url, ...(values.name ? { name: values.name } : {}) },
              })
            }
          />
        }
        opmlForm={
          <OpmlForm
            importing={importOpml.isPending}
            exporting={exportOpml.isPending}
            error={importOpml.error}
            report={importOpml.data ?? null}
            onImport={(values) => importOpml.mutateAsync({ path: slug, body: values })}
            // A failure is shown above, from the mutation's own error.
            onExport={() => exportOpml.mutateAsync().catch(() => undefined)}
          />
        }
      />
    </>
  )
}

function download(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = name
  link.click()
  URL.revokeObjectURL(url)
}
