import { createFileRoute, Navigate } from '@tanstack/react-router'
import { z } from 'zod'

import { ToProfile } from '@/components/to-profile'
import { FILTERS } from '@/features/sources/filters'

// A bookmark from before the sources belonged to a profile.
export const Route = createFileRoute('/sources')({
  validateSearch: z.object({ show: z.enum(FILTERS).optional() }),
  component: function LegacySources() {
    const search = Route.useSearch()
    return (
      <ToProfile
        go={(profile) => (
          <Navigate to="/p/$profile/sources" params={{ profile }} search={search} replace />
        )}
      />
    )
  },
})
