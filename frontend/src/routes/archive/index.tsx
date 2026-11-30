import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

// A bookmark from before pages had a profile in their path.
export const Route = createFileRoute('/archive/')({
  component: () => (
    <ToProfile
      go={(profile) => <Navigate to="/p/$profile/archive" params={{ profile }} replace />}
    />
  ),
})
