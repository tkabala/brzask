import { Link } from '@tanstack/react-router'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import type { ProfileOut } from '@/client/types.gen'
import { ProblemMessage } from '@/components/problem-message'
import { Button } from '@/components/ui/button'

import { ProfileForm, type ProfileValues } from './profile-form'

interface Props {
  profiles: ProfileOut[]
  onCreate: (values: ProfileValues) => Promise<unknown>
  creating?: boolean
  createError?: unknown
  onRename: (profile: ProfileOut, values: ProfileValues) => Promise<unknown>
  /** A form opens: the error of an earlier rename no longer applies. */
  onEdit?: () => void
  renameError?: unknown
  onDelete: (profile: ProfileOut) => void
  deleteError?: unknown
  /** The slug being renamed or deleted. */
  busySlug?: string | null
}

export function ProfilesView({
  profiles,
  onCreate,
  creating = false,
  createError = null,
  onRename,
  onEdit,
  renameError = null,
  onDelete,
  deleteError = null,
  busySlug = null,
}: Props) {
  const { t } = useTranslation()
  const [editing, setEditing] = useState<string | null>(null)
  // Deleting takes a second click: it removes the profile's whole history.
  const [confirming, setConfirming] = useState<string | null>(null)

  return (
    <div className="grid gap-10">
      <div className="grid gap-2">
        <h1 className="text-2xl font-semibold tracking-tight">{t('profiles.title')}</h1>
        <p className="text-muted-foreground">{t('profiles.hint')}</p>
      </div>
      <section aria-labelledby="profiles-list">
        <h2 id="profiles-list" className="sr-only">
          {t('profiles.title')}
        </h2>
        {deleteError ? <ProblemMessage error={deleteError} /> : null}
        <ul className="divide-y">
          {profiles.map((profile) => (
            <li key={profile.slug} className="grid gap-3 py-3">
              {editing === profile.slug ? (
                <ProfileForm
                  initial={{ name: profile.name, slug: profile.slug }}
                  pending={busySlug === profile.slug}
                  error={renameError}
                  onCancel={() => {
                    setEditing(null)
                  }}
                  onSubmit={async (values) => {
                    await onRename(profile, values)
                    setEditing(null)
                  }}
                />
              ) : (
                <div className="flex flex-wrap items-baseline gap-x-3 gap-y-2">
                  <Link
                    to="/p/$profile"
                    params={{ profile: profile.slug }}
                    className="font-medium hover:underline"
                  >
                    {profile.name}
                  </Link>
                  <span className="text-sm text-muted-foreground">/p/{profile.slug}</span>
                  <div className="ml-auto flex gap-2">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => {
                        setConfirming(null)
                        setEditing(profile.slug)
                        onEdit?.()
                      }}
                    >
                      {t('app.edit')}
                    </Button>
                    {profiles.length > 1 ? (
                      <Button
                        variant={confirming === profile.slug ? 'destructive' : 'ghost'}
                        size="sm"
                        disabled={busySlug === profile.slug}
                        onClick={() => {
                          if (confirming === profile.slug) onDelete(profile)
                          else setConfirming(profile.slug)
                        }}
                      >
                        {confirming === profile.slug
                          ? t('profiles.deleteConfirm', { name: profile.name })
                          : t('profiles.delete')}
                      </Button>
                    ) : null}
                  </div>
                  {confirming === profile.slug ? (
                    <p role="alert" className="w-full text-sm text-muted-foreground">
                      {t('profiles.deleteWarning')}
                    </p>
                  ) : null}
                </div>
              )}
            </li>
          ))}
        </ul>
      </section>
      <section aria-labelledby="new-profile-title" className="grid gap-3">
        <h2 id="new-profile-title" className="text-lg font-semibold">
          {t('profiles.create')}
        </h2>
        <p className="text-sm text-muted-foreground">{t('profiles.createHint')}</p>
        <ProfileForm pending={creating} error={createError} onSubmit={onCreate} />
      </section>
    </div>
  )
}
