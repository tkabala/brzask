import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { json, problem } from '@/test/fake-api'
import { nth } from '@/test/nth'
import { renderApp } from '@/test/render'
import { loggedInApi } from '@/test/setup-screens'

import { slugOf } from './slug'

const two = {
  user: 'owner',
  role: 'admin',
  profiles: [
    { slug: 'main', name: 'Main', language: null },
    { slug: 'fun', name: 'Fun', language: null },
  ],
}

afterEach(() => {
  localStorage.clear()
})

describe('slugOf', () => {
  it.each([
    ['Fun & games', 'fun-games'],
    ['Żółw łódź', 'zolw-lodz'],
    ['  --Tech--  ', 'tech'],
    ['x'.repeat(40), 'x'.repeat(32)],
    ['!!!', ''],
  ])('%s → %s', (name, slug) => {
    expect(slugOf(name)).toBe(slug)
  })
})

describe('profiles page', () => {
  it('creates a profile, its address following the name', async () => {
    const api = loggedInApi({})
    const user = userEvent.setup()
    renderApp('/profiles')

    const form = await screen.findByRole('form', { name: 'New profile' })
    await user.type(within(form).getByLabelText('Name'), 'Fun & games')
    expect(within(form).getByLabelText('Address')).toHaveValue('fun-games')
    await user.click(within(form).getByRole('button', { name: 'Create' }))

    const list = nth(screen.getAllByRole('list'), 0)
    expect(await within(list).findByRole('link', { name: 'Fun & games' })).toHaveAttribute(
      'href',
      '/p/fun-games',
    )
    const [sent] = api.sent('POST /api/v1/profiles')
    expect(await sent?.json()).toEqual({ name: 'Fun & games', slug: 'fun-games' })
  })

  it('refuses an address the server would refuse, before asking it', async () => {
    const api = loggedInApi({})
    const user = userEvent.setup()
    renderApp('/profiles')

    const form = await screen.findByRole('form', { name: 'New profile' })
    await user.type(within(form).getByLabelText('Name'), 'Fun')
    await user.clear(within(form).getByLabelText('Address'))
    await user.type(within(form).getByLabelText('Address'), 'Fun Stuff')
    await user.click(within(form).getByRole('button', { name: 'Create' }))

    expect(await within(form).findByText(/up to 32 lowercase letters/)).toBeInTheDocument()
    expect(api.sent('POST /api/v1/profiles')).toHaveLength(0)
  })

  it('renames the profile used last, and remembers its new address', async () => {
    localStorage.setItem('brzask-profile', 'fun')
    let profiles = two
    const api = loggedInApi({
      'GET /api/v1/me': () => json(profiles),
      'PATCH /api/v1/profiles/fun': async (request) => {
        const body = (await request.json()) as { slug: string; name: string }
        profiles = { ...two, profiles: [two.profiles[0], { ...body, language: null }] as never }
        return json({ ...body, language: null })
      },
    })
    const user = userEvent.setup()
    renderApp('/profiles')

    const edits = await screen.findAllByRole('button', { name: 'Edit' })
    await user.click(nth(edits, 1))
    const form = screen.getByRole('form', { name: 'Rename Fun' })
    await user.clear(within(form).getByLabelText('Name'))
    await user.type(within(form).getByLabelText('Name'), 'Play')
    await user.clear(within(form).getByLabelText('Address'))
    await user.type(within(form).getByLabelText('Address'), 'play')
    await user.click(within(form).getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('link', { name: 'Play' })).toHaveAttribute('href', '/p/play')
    expect(api.sent('PATCH /api/v1/profiles/fun')).toHaveLength(1)
    expect(localStorage.getItem('brzask-profile')).toBe('play')
  })

  it('forgets a failed rename when another profile is edited', async () => {
    loggedInApi({
      'GET /api/v1/me': () => json(two),
      'PATCH /api/v1/profiles/:slug': () =>
        problem(409, 'Conflict', "owner already has a profile 'main'"),
    })
    const user = userEvent.setup()
    renderApp('/profiles')

    await user.click(nth(await screen.findAllByRole('button', { name: 'Edit' }), 1))
    const form = screen.getByRole('form', { name: 'Rename Fun' })
    await user.clear(within(form).getByLabelText('Address'))
    await user.type(within(form).getByLabelText('Address'), 'main')
    await user.click(within(form).getByRole('button', { name: 'Save' }))
    expect(await within(form).findByText(/already has a profile/)).toBeInTheDocument()
    await user.click(within(form).getByRole('button', { name: 'Cancel' }))

    await user.click(nth(screen.getAllByRole('button', { name: 'Edit' }), 0))
    const other = screen.getByRole('form', { name: 'Rename Main' })
    expect(within(other).queryByText(/already has a profile/)).toBeNull()
  })

  it('deletes a profile on a second click, and never the last one', async () => {
    let profiles = two
    const api = loggedInApi({
      'GET /api/v1/me': () => json(profiles),
      'DELETE /api/v1/profiles/fun': () => {
        profiles = { ...two, profiles: [two.profiles[0]] as never }
        return new Response(null, { status: 204 })
      },
    })
    const user = userEvent.setup()
    renderApp('/profiles')

    const deletes = await screen.findAllByRole('button', { name: 'Delete' })
    await user.click(nth(deletes, 1))
    expect(screen.getByRole('alert')).toHaveTextContent(/digests, opens, interests/)
    expect(api.sent('DELETE /api/v1/profiles/fun')).toHaveLength(0)
    await user.click(screen.getByRole('button', { name: 'Delete Fun for good' }))

    await waitFor(() => {
      expect(screen.queryByRole('link', { name: 'Fun' })).toBeNull()
    })
    expect(api.sent('DELETE /api/v1/profiles/fun')).toHaveLength(1)
    // Main is the last one left.
    expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
  })

  it('deleting the profile used last moves the navigation to one that is left', async () => {
    localStorage.setItem('brzask-profile', 'fun')
    let profiles = two
    loggedInApi({
      'GET /api/v1/me': () => json(profiles),
      'DELETE /api/v1/profiles/fun': () => {
        profiles = { ...two, profiles: [two.profiles[0]] as never }
        return new Response(null, { status: 204 })
      },
    })
    const user = userEvent.setup()
    renderApp('/profiles')
    expect(await screen.findByRole('link', { name: 'Today' })).toHaveAttribute('href', '/p/fun')

    await user.click(nth(await screen.findAllByRole('button', { name: 'Delete' }), 1))
    await user.click(screen.getByRole('button', { name: 'Delete Fun for good' }))

    await waitFor(() => {
      expect(screen.getByRole('link', { name: 'Today' })).toHaveAttribute('href', '/p/main')
    })
    expect(localStorage.getItem('brzask-profile')).toBe('main')
  })
})

describe('profile switcher', () => {
  it('is not shown with a single profile', async () => {
    loggedInApi({})
    renderApp('/p/main/interests')

    await screen.findByRole('heading', { name: 'Interests' })
    expect(screen.queryByRole('combobox', { name: 'Profile' })).toBeNull()
  })

  it('opens the same list in the other profile', async () => {
    const api = loggedInApi({ 'GET /api/v1/me': () => json(two) })
    const user = userEvent.setup()
    renderApp('/p/main/deep-dives')

    const switcher = await screen.findByRole('combobox', { name: 'Profile' })
    expect(switcher).toHaveValue('main')
    await user.selectOptions(switcher, 'fun')

    await waitFor(() => {
      expect(api.sent('GET /api/v1/profiles/fun/deep-dives')).not.toHaveLength(0)
    })
    expect(screen.getByRole('combobox', { name: 'Profile' })).toHaveValue('fun')
  })
})
