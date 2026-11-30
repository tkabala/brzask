import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

// A bookmark from before pages had a profile in their path.
export const Route = createFileRoute('/archive/$day')({
  component: Legacy,
})

function Legacy() {
  const { day } = Route.useParams()
  return (
    <ToProfile
      go={(profile) => <Navigate to="/p/$profile/archive/$day" params={{ profile, day }} replace />}
    />
  )
}
