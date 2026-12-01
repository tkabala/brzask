import type { Meta, StoryObj } from '@storybook/react-vite'
import { fn } from 'storybook/test'

import { ApiProblem } from '@/lib/api'

import { ProfilesView } from './profiles-view'

const meta = {
  title: 'Screens/Profiles',
  component: ProfilesView,
  args: {
    profiles: [
      { slug: 'main', name: 'Main', language: null },
      { slug: 'fun', name: 'Fun', language: null },
    ],
    onCreate: fn(async () => Promise.resolve()),
    onRename: fn(async () => Promise.resolve()),
    onDelete: fn(),
  },
} satisfies Meta<typeof ProfilesView>

export default meta
type Story = StoryObj<typeof meta>

export const TwoProfiles: Story = {}
/** The last profile cannot be deleted. */
export const OnlyOne: Story = {
  args: { profiles: [{ slug: 'main', name: 'Main', language: null }] },
}
export const AddressTaken: Story = {
  args: {
    createError: new ApiProblem(409, {
      title: 'Conflict',
      status: 409,
      detail: "owner already has a profile 'fun'",
    }),
  },
}
