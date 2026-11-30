import { createFileRoute, Navigate } from '@tanstack/react-router'

import { ToProfile } from '@/components/to-profile'

export const Route = createFileRoute('/')({
  component: () => (
    <ToProfile last go={(profile) => <Navigate to="/p/$profile" params={{ profile }} replace />} />
  ),
})
