import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

// A bookmark from before pages had a profile in their path.
export const Route = createFileRoute('/interests')({
  component: () => (
    <ToProfile
      go={(profile) => <Navigate to="/p/$profile/interests" params={{ profile }} replace />}
    />
  ),
})
