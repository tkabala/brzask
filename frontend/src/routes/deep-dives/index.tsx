import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

// A bookmark from before pages had a profile in their path.
export const Route = createFileRoute('/deep-dives/')({
  component: () => (
    <ToProfile
      go={(profile) => <Navigate to="/p/$profile/deep-dives" params={{ profile }} replace />}
    />
  ),
})
