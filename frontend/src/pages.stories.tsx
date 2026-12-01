/** The whole app at each route, against the demo API (MSW). */
import type { Meta, StoryObj } from '@storybook/react-vite'
import { createMemoryHistory } from '@tanstack/react-router'
import { http } from 'msw'

import { App } from '@/app'
import { briefs, emptyDigest } from '@/demo/data'
import { logOutDemo, problem, withApi } from '@/demo/handlers'
import { createQueryClient } from '@/lib/query'

function Page({ path }: { path: string }) {
  return (
    <App
      queryClient={createQueryClient()}
      history={createMemoryHistory({ initialEntries: [path] })}
    />
  )
}

const meta = {
  title: 'Pages',
  component: Page,
  parameters: { app: true, layout: 'fullscreen' },
  args: { path: '/' },
} satisfies Meta<typeof Page>

export default meta
type Story = StoryObj<typeof meta>

export const Today: Story = {}

/** Before the morning run. */
export const TodayEmpty: Story = {
  parameters: withApi(
    http.get('*/api/v1/profiles/main/digests/today', () => Response.json(emptyDigest)),
  ),
}

/** The demo user name and password are both "demo". */
export const Login: Story = {
  beforeEach: () => {
    logOutDemo()
  },
}

export const Archive: Story = { args: { path: '/archive' } }
export const ArchivedDay: Story = { args: { path: '/archive/2026-10-21' } }
export const Brief: Story = { args: { path: `/articles/${String(briefs[0]?.article.id)}` } }
export const Conversation: Story = {
  args: { path: `/articles/${String(briefs[0]?.article.id)}/chat` },
}
/** No questions yet: three starters. */
export const ConversationEmpty: Story = {
  args: { path: `/articles/${String(briefs[1]?.article.id)}/chat` },
}
export const Search: Story = { args: { path: '/search?q=postgres release' } }
export const Sources: Story = { args: { path: '/sources' } }
export const Catalogue: Story = { args: { path: '/p/main/sources?tab=catalogue' } }
export const Profiles: Story = { args: { path: '/profiles' } }
export const Interests: Story = { args: { path: '/interests' } }
export const Status: Story = { args: { path: '/status' } }

/** What every page shows when the API fails. */
export const ServerError: Story = {
  parameters: withApi(
    http.get('*/api/v1/profiles/main/digests/today', () =>
      problem(503, 'Service Unavailable', 'The database is unreachable.'),
    ),
  ),
}
