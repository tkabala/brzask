import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

// A bookmark from before pages had a profile in their path.
export const Route = createFileRoute('/search')({
  validateSearch: (search: Record<string, unknown>): { q?: string } =>
    typeof search.q === 'string' ? { q: search.q } : {},
  component: Legacy,
})

function Legacy() {
  const search = Route.useSearch()
  return (
    <ToProfile
      go={(profile) => (
        <Navigate to="/p/$profile/search" params={{ profile }} search={search} replace />
      )}
    />
  )
}
