import { hashKey, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import {
  getSessionStateQueryKey,
  listChangesOptions,
  listDivesOptions,
  logoutMutation,
} from '@/client/@tanstack/react-query.gen'
import type { SessionOut } from '@/client/types.gen'
import { ProfileSwitcher } from '@/components/profile-switcher'
import { Button } from '@/components/ui/button'
import { LANGUAGES } from '@/i18n'
import { setCsrfToken } from '@/lib/api'
import { forgetSaved } from '@/lib/offline-cache'
import { ACTIVE_REFETCH_MS } from '@/features/deep-dive/lib'
import { chooseTheme, type Theme, THEMES, useTheme } from '@/lib/theme'
import { useSlug } from '@/lib/profile'

// Pages of the profile in the path.
const PROFILE_NAV = [
  ['/p/$profile', 'today'],
  ['/p/$profile/archive', 'archive'],
  ['/p/$profile/search', 'search'],
  ['/p/$profile/interests', 'interests'],
  ['/p/$profile/deep-dives', 'deepDives'],
  ['/p/$profile/sources', 'sources'],
] as const

// Shared by every profile; only admins change them.
const ADMIN_NAV = [
  ['/changes', 'changes'],
  ['/status', 'status'],
] as const

// The reader's own: create, rename and delete profiles.
const USER_NAV = [['/profiles', 'profiles']] as const

export function AppHeader({ session }: { session: SessionOut }) {
  const slug = useSlug()
  const { t, i18n } = useTranslation()
  const queryClient = useQueryClient()
  const theme = useTheme()
  const admin = session.role === 'admin'
  // From the logout on, the header reads nothing: whatever it asked would end in 401.
  const [leaving, setLeaving] = useState(false)
  // Only a count: when it cannot be read (offline, an error) the link shows none.
  const changes = useQuery({ ...listChangesOptions(), enabled: admin && !leaving })
  const waiting = changes.data?.length ?? 0
  // Asked after the changes count: a logout drops both, and neither is asked again.
  const dives = useQuery({
    ...listDivesOptions({ path: slug }),
    // Every 5 s while one is being written.
    refetchInterval: (query) => ((query.state.data?.active ?? 0) > 0 ? ACTIVE_REFETCH_MS : false),
    enabled: !leaving && (!admin || changes.isSuccess),
  }).data
  const unread = dives?.unread ?? 0
  const logout = useMutation({
    ...logoutMutation(),
    // Offline the request fails at once instead of waiting: the saved copy
    // must go now, not whenever the connection returns.
    networkMode: 'always',
    onMutate: async () => {
      setLeaving(true)
      forgetSaved(queryClient)
      // A read still under way could reach the server after the logout and come back 401.
      await queryClient.cancelQueries()
    },
    // Still logged in (the server could not be told): the header reads again.
    onError: () => {
      setLeaving(false)
    },
    onSettled: () => {
      setCsrfToken(null)
      forgetSaved(queryClient)
      // Back to nothing known. Only the session is asked again (the gate then shows
      // the login); refetching the rest would send reads that end in 401.
      const session = getSessionStateQueryKey()
      queryClient.removeQueries({ predicate: (query) => query.queryHash !== hashKey(session) })
      void queryClient.resetQueries({ queryKey: session, exact: true })
    },
  })

  return (
    <header className="border-b">
      <div className="mx-auto flex max-w-2xl flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3">
        <span className="font-semibold tracking-tight">{t('app.name')}</span>
        <nav className="flex flex-wrap gap-3 text-sm">
          {[...PROFILE_NAV, ...USER_NAV, ...(admin ? ADMIN_NAV : [])].map(([to, key]) => (
            <Link
              key={to}
              to={to}
              params={{ profile: slug.slug }}
              activeOptions={{ exact: to === '/p/$profile' }}
              className="text-muted-foreground [&.active]:text-foreground"
            >
              {t(`app.nav.${key}`)}
              {key === 'changes' && waiting > 0 ? (
                <span
                  className="ml-1 rounded-full bg-primary px-1.5 text-xs text-primary-foreground"
                  aria-label={t('changes.waiting', { count: waiting })}
                >
                  {waiting}
                </span>
              ) : null}
              {key === 'deepDives' && unread > 0 ? (
                <span
                  className="ml-1 rounded-full bg-primary px-1.5 text-xs text-primary-foreground"
                  aria-label={t('deepDive.unreadCount', { count: unread })}
                >
                  {unread}
                </span>
              ) : null}
            </Link>
          ))}
        </nav>
        <div className="ml-auto flex items-center gap-2">
          <ProfileSwitcher enabled={!leaving} />
          <label className="sr-only" htmlFor="language">
            {t('app.language')}
          </label>
          <select
            id="language"
            className="rounded-md border bg-background px-2 py-1 text-sm"
            value={i18n.resolvedLanguage ?? 'en'}
            onChange={(event) => void i18n.changeLanguage(event.target.value)}
          >
            {Object.entries(LANGUAGES).map(([code, name]) => (
              <option key={code} value={code}>
                {name}
              </option>
            ))}
          </select>
          <label className="sr-only" htmlFor="theme">
            {t('app.theme.label')}
          </label>
          <select
            id="theme"
            className="rounded-md border bg-background px-2 py-1 text-sm"
            value={theme}
            onChange={(event) => {
              chooseTheme(event.target.value as Theme)
            }}
          >
            {THEMES.map((value) => (
              <option key={value} value={value}>
                {t(`app.theme.${value}`)}
              </option>
            ))}
          </select>
          {session.mode === 'password' ? (
            <Button
              variant="ghost"
              size="sm"
              disabled={logout.isPending}
              onClick={() => {
                logout.mutate({})
              }}
            >
              {t('app.logout')}
            </Button>
          ) : null}
        </div>
      </div>
    </header>
  )
}
