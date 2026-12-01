import { useQuery } from '@tanstack/react-query'
import { useMatches, useNavigate } from '@tanstack/react-router'
import { useTranslation } from 'react-i18next'

import { getMeOptions } from '@/client/@tanstack/react-query.gen'
import { pageInOtherProfile, useProfile } from '@/lib/profile'

/** Moves to the same page of another profile; shown only to a reader with several. */
export function ProfileSwitcher({ enabled = true }: { enabled?: boolean }) {
  const { t } = useTranslation()
  const current = useProfile()
  const navigate = useNavigate()
  const routeId = useMatches({ select: (matches) => matches.at(-1)?.routeId ?? '' })
  const profiles = useQuery({ ...getMeOptions(), enabled }).data?.profiles ?? []
  if (profiles.length < 2) return null
  return (
    <>
      <label className="sr-only" htmlFor="profile">
        {t('profiles.switch')}
      </label>
      <select
        id="profile"
        className="rounded-md border bg-background px-2 py-1 text-sm"
        value={current}
        onChange={(event) => {
          void navigate({
            to: pageInOtherProfile(routeId),
            params: { profile: event.target.value },
          })
        }}
      >
        {profiles.map((profile) => (
          <option key={profile.slug} value={profile.slug}>
            {profile.name}
          </option>
        ))}
      </select>
    </>
  )
}
