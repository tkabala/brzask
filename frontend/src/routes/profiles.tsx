import { type QueryClient, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { createFileRoute } from '@tanstack/react-router'
import { useState } from 'react'

import {
  createProfileMutation,
  changeProfileMutation,
  deleteProfileMutation,
  getMeOptions,
  getMeQueryKey,
} from '@/client/@tanstack/react-query.gen'
import { Pending } from '@/components/pending'
import { ProblemMessage } from '@/components/problem-message'
import { ProfilesView } from '@/features/profiles/profiles-view'
import { lastProfile, rememberProfile } from '@/lib/profile'

export const Route = createFileRoute('/profiles')({
  component: ProfilesPage,
})

/** Drops what was read under `slug`: after a rename or a delete those paths answer 404. */
function forgetProfile(queryClient: QueryClient, slug: string): void {
  queryClient.removeQueries({
    predicate: (query) => {
      const first: unknown = query.queryKey[0]
      const path =
        typeof first === 'object' && first !== null ? (first as { path?: unknown }).path : undefined
      return typeof path === 'object' && path !== null && (path as { slug?: unknown }).slug === slug
    },
  })
}

function ProfilesPage() {
  const queryClient = useQueryClient()
  const me = useQuery(getMeOptions())
  const [busySlug, setBusySlug] = useState<string | null>(null)
  const refresh = () => queryClient.invalidateQueries({ queryKey: getMeQueryKey() })
  const create = useMutation({ ...createProfileMutation(), onSuccess: refresh })
  const rename = useMutation({
    ...changeProfileMutation(),
    onSuccess: async (renamed, { path }) => {
      if (renamed.slug !== path.slug) {
        if (lastProfile() === path.slug) rememberProfile(renamed.slug)
        forgetProfile(queryClient, path.slug)
      }
      await refresh()
    },
    onSettled: () => {
      setBusySlug(null)
    },
  })
  const remove = useMutation({
    ...deleteProfileMutation(),
    onSuccess: async (_data, { path }) => {
      // `/` and the shared pages would otherwise still lead to the deleted one.
      if (lastProfile() === path.slug) {
        const next = me.data?.profiles.find((profile) => profile.slug !== path.slug)
        if (next) rememberProfile(next.slug)
      }
      forgetProfile(queryClient, path.slug)
      await refresh()
    },
    onSettled: () => {
      setBusySlug(null)
    },
  })

  if (me.isPending) return <Pending query={me} />
  if (me.isError) return <ProblemMessage error={me.error} onRetry={() => void me.refetch()} />
  return (
    <ProfilesView
      profiles={me.data.profiles}
      busySlug={busySlug}
      onCreate={(values) => create.mutateAsync({ body: values })}
      creating={create.isPending}
      createError={create.error}
      onRename={(profile, values) => {
        setBusySlug(profile.slug)
        return rename.mutateAsync({ path: { slug: profile.slug }, body: values })
      }}
      onEdit={() => {
        rename.reset()
      }}
      renameError={rename.error}
      onDelete={(profile) => {
        setBusySlug(profile.slug)
        remove.mutate({ path: { slug: profile.slug } })
      }}
      deleteError={remove.error}
    />
  )
}
