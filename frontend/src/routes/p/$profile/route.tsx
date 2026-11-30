import { createFileRoute, Outlet } from '@tanstack/react-router'
import { useEffect } from 'react'

import { rememberProfile } from '@/lib/profile'

// Every page of a profile; `/` opens the one used last on this device.
export const Route = createFileRoute('/p/$profile')({
  component: ProfileLayout,
})

function ProfileLayout() {
  const { profile } = Route.useParams()
  useEffect(() => {
    rememberProfile(profile)
  }, [profile])
  return <Outlet />
}
