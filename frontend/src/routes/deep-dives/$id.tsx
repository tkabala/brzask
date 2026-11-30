import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

// A bookmark from before pages had a profile in their path.
export const Route = createFileRoute('/deep-dives/$id')({
  component: Legacy,
})

function Legacy() {
  const { id } = Route.useParams()
  return (
    <ToProfile
      go={(profile) => (
        <Navigate to="/p/$profile/deep-dives/$id" params={{ profile, id }} replace />
      )}
    />
  )
}
