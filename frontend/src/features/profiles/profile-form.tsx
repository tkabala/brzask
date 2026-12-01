import { zodResolver } from '@hookform/resolvers/zod'
import { useForm } from 'react-hook-form'
import { useTranslation } from 'react-i18next'
import { z } from 'zod'

import { ProblemMessage } from '@/components/problem-message'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'

import { slugOf } from './slug'

// As the server checks them: a slug is the profile's part of every path.
const SLUG = /^[a-z0-9][a-z0-9-]{0,31}$/
const schema = z.object({
  name: z.string().trim().min(1).max(100),
  slug: z.string().trim().regex(SLUG),
})
export type ProfileValues = z.infer<typeof schema>

interface Props {
  /** The profile being renamed; a new one when left out. */
  initial?: ProfileValues
  onSubmit: (values: ProfileValues) => Promise<unknown>
  onCancel?: () => void
  pending?: boolean
  error?: unknown
}

/** A profile's name and slug; for a new profile the slug follows the name until edited. */
export function ProfileForm({ initial, onSubmit, onCancel, pending = false, error = null }: Props) {
  const { t } = useTranslation()
  const id = initial ? `profile-${initial.slug}` : 'new-profile'
  const form = useForm<ProfileValues>({
    resolver: zodResolver(schema),
    defaultValues: initial ?? { name: '', slug: '' },
  })
  const name = form.register('name', {
    onChange: (event: { target: { value: string } }) => {
      if (initial === undefined && !form.getFieldState('slug').isDirty) {
        form.setValue('slug', slugOf(event.target.value))
      }
    },
  })
  return (
    <form
      className="grid gap-3"
      noValidate
      aria-label={initial ? t('profiles.rename', { name: initial.name }) : t('profiles.create')}
      onSubmit={(event) =>
        void form.handleSubmit(async (values) => {
          try {
            await onSubmit(values)
            if (initial === undefined) form.reset()
          } catch {
            // Shown through `error`; the reader may change the slug and retry.
          }
        })(event)
      }
    >
      <div className="grid gap-2">
        <Label htmlFor={`${id}-name`}>{t('profiles.name')}</Label>
        <Input
          id={`${id}-name`}
          aria-invalid={form.formState.errors.name ? true : undefined}
          {...name}
        />
      </div>
      <div className="grid gap-2">
        <Label htmlFor={`${id}-slug`}>{t('profiles.slug')}</Label>
        <Input
          id={`${id}-slug`}
          aria-invalid={form.formState.errors.slug ? true : undefined}
          aria-describedby={`${id}-slug-hint`}
          {...form.register('slug')}
        />
        <p id={`${id}-slug-hint`} className="text-sm text-muted-foreground">
          {form.formState.errors.slug ? t('profiles.slugInvalid') : t('profiles.slugHint')}
        </p>
      </div>
      {error ? <ProblemMessage error={error} /> : null}
      <div className="flex gap-2">
        <Button type="submit" disabled={pending}>
          {initial ? t('app.save') : t('profiles.createSubmit')}
        </Button>
        {onCancel ? (
          <Button type="button" variant="ghost" onClick={onCancel}>
            {t('app.cancel')}
          </Button>
        ) : null}
      </div>
    </form>
  )
}
