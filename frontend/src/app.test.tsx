import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import type { DigestOut, SessionOut } from '@/client/types.gen'
import { initI18n } from '@/i18n'
import { chooseTheme, THEME_KEY } from '@/lib/theme'
import { emptyDigest, fakeApi, json, loggedIn, loggedOut, problem } from '@/test/fake-api'
import { renderApp } from '@/test/render'

beforeEach(() => {
  initI18n('en')
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('logging in', () => {
  it('shows the login, refuses a wrong password, then shows the empty digest', async () => {
    let session: SessionOut = loggedOut
    const sent: { username: string; password: string }[] = []
    const api = fakeApi({
      'GET /api/v1/auth/session': () => json(session),
      'POST /api/v1/auth/login': async (request) => {
        const body = (await request.json()) as { username: string; password: string }
        sent.push(body)
        if (body.password !== 'right') {
          return problem(401, 'Unauthorized', 'Wrong user name or password.')
        }
        session = loggedIn
        return json(loggedIn)
      },
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
    })
    const user = userEvent.setup()
    renderApp()

    await user.type(await screen.findByLabelText('User name'), 'owner')
    await user.type(screen.getByLabelText('Password'), 'wrong')
    await user.click(screen.getByRole('button', { name: 'Log in' }))
    expect(await screen.findByText('Wrong user name or password.')).toBeInTheDocument()
    expect(screen.getByLabelText('Password')).toHaveValue('')
    expect(screen.getByLabelText('User name')).toHaveValue('owner')

    await user.type(screen.getByLabelText('Password'), 'right')
    await user.click(screen.getByRole('button', { name: 'Log in' }))

    expect(await screen.findByRole('heading', { name: 'Today' })).toBeInTheDocument()
    expect(await screen.findByText('No digest yet today.')).toBeInTheDocument()
    expect(api.requests.some((r) => r.url.endsWith('/api/v1/profiles/main/digests/today'))).toBe(
      true,
    )
    expect(sent.at(-1)).toEqual({ username: 'owner', password: 'right' })
  })

  it('asks for the user name before sending anything', async () => {
    const api = fakeApi({ 'GET /api/v1/auth/session': () => json(loggedOut) })
    const user = userEvent.setup()
    renderApp()

    await user.type(await screen.findByLabelText('Password'), 'right')
    await user.click(screen.getByRole('button', { name: 'Log in' }))

    expect(await screen.findByText('Enter the user name.')).toBeInTheDocument()
    expect(screen.getByLabelText('Password')).toHaveValue('right')
    expect(api.requests.filter((r) => r.method === 'POST')).toHaveLength(0)
  })

  it('asks for the password before sending anything', async () => {
    const api = fakeApi({ 'GET /api/v1/auth/session': () => json(loggedOut) })
    const user = userEvent.setup()
    renderApp()

    await user.click(await screen.findByRole('button', { name: 'Log in' }))

    expect(await screen.findByText('Enter the password.')).toBeInTheDocument()
    expect(api.requests.filter((r) => r.method === 'POST')).toHaveLength(0)
  })

  it('tells how long a lockout lasts', async () => {
    fakeApi({
      'GET /api/v1/auth/session': () => json(loggedOut),
      'POST /api/v1/auth/login': () =>
        problem(429, 'Too Many Requests', 'Too many wrong passwords.', { 'Retry-After': '900' }),
    })
    const user = userEvent.setup()
    renderApp()

    await user.type(await screen.findByLabelText('User name'), 'owner')
    await user.type(screen.getByLabelText('Password'), 'x')
    await user.click(screen.getByRole('button', { name: 'Log in' }))

    expect(await screen.findByText(/Try again in 15 min/)).toBeInTheDocument()
  })

  it('points to the proxy when it authenticates', async () => {
    fakeApi({
      'GET /api/v1/auth/session': () => json({ ...loggedOut, mode: 'header' }),
    })
    renderApp()

    expect(
      await screen.findByRole('heading', { name: 'Sign in through your proxy' }),
    ).toBeInTheDocument()
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument()
  })

  it('says why a user the proxy names may not log in', async () => {
    const detail = "No brzask user 'carol'; an admin can fix it with `brzask users create carol`."
    fakeApi({
      'GET /api/v1/auth/session': () => json({ ...loggedOut, mode: 'header', detail }),
    })
    renderApp()

    expect(await screen.findByRole('heading', { name: 'No access yet' })).toBeInTheDocument()
    expect(screen.getByText(detail)).toBeInTheDocument()
  })
})

describe('logged in', () => {
  it('lists today’s articles through their open links', async () => {
    const digest: DigestOut = {
      date: '2026-10-21',
      articles: [
        {
          id: 7,
          link: 'https://news.example/a',
          open_url: '/open?id=7&sig=abc',
          title: 'Postgres 18 is out',
          original_title: 'Postgres 18 is out',
          summary: 'What changed.',
          why_it_matters: null,
          topic: 'Postgres',
          source: { id: 1, name: 'PG News' },
          state: 'shown',
          published_at: null,
          first_seen_at: '2026-10-21T06:00:00Z',
          digest_date: '2026-10-21',
          position: 1,
          shown_at: '2026-10-21T07:00:00Z',
          opened_at: null,
          has_brief: false,
          brief_opened_at: null,
        },
      ],
    }
    fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/profiles/main/digests/today': () => json(digest),
    })
    renderApp()

    const link = await screen.findByRole('link', { name: 'Postgres 18 is out' })
    expect(link).toHaveAttribute('href', '/open?id=7&sig=abc')
  })

  it('shows a problem from the API with a retry', async () => {
    let fail = true
    fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/profiles/main/digests/today': () =>
        fail
          ? problem(503, 'Service Unavailable', 'The database is unreachable.')
          : json(emptyDigest),
    })
    const user = userEvent.setup()
    renderApp()

    expect(
      await screen.findByText('The database is unreachable.', {}, { timeout: 5000 }),
    ).toBeInTheDocument()
    fail = false
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('No digest yet today.')).toBeInTheDocument()
  })

  it('goes back to the login when the session ends', async () => {
    let session: SessionOut = loggedIn
    fakeApi({
      'GET /api/v1/auth/session': () => json(session),
      'GET /api/v1/profiles/main/digests/today': () => {
        session = loggedOut
        return problem(401, 'Unauthorized', 'Log in first.')
      },
    })
    renderApp()

    expect(await screen.findByLabelText('Password')).toBeInTheDocument()
  })

  it('logs out with the CSRF token', async () => {
    let session: SessionOut = loggedIn
    const api = fakeApi({
      'GET /api/v1/auth/session': () => json(session),
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
      'POST /api/v1/auth/logout': () => {
        session = loggedOut
        return new Response(null, { status: 204 })
      },
    })
    const user = userEvent.setup()
    renderApp()

    await user.click(await screen.findByRole('button', { name: 'Log out' }))

    expect(await screen.findByLabelText('Password')).toBeInTheDocument()
    const logout = api.requests.find((r) => r.url.endsWith('/auth/logout'))
    expect(logout?.headers.get('X-CSRF-Token')).toBe('csrf-1')
    // Reads carry no token.
    const read = api.requests.find((r) => r.url.endsWith('/digests/today'))
    expect(read?.headers.get('X-CSRF-Token')).toBeNull()
  })

  it('asks only for the session once logged out', async () => {
    let session: SessionOut = loggedIn
    const api = fakeApi({
      'GET /api/v1/auth/session': () => json(session),
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
      'GET /api/v1/changes': () =>
        session.authenticated ? json([]) : problem(401, 'Unauthorized', 'Log in first.'),
      'GET /api/v1/profiles/main/deep-dives': () =>
        session.authenticated
          ? json({ items: [], next_cursor: null, unread: 0, active: 0 })
          : problem(401, 'Unauthorized', 'Log in first.'),
      'POST /api/v1/auth/logout': () => {
        session = loggedOut
        return new Response(null, { status: 204 })
      },
    })
    const user = userEvent.setup()
    renderApp()
    await screen.findByRole('heading', { name: 'Today' })
    await waitFor(() => {
      expect(api.sent('GET /api/v1/changes')).toHaveLength(1)
      expect(api.sent('GET /api/v1/profiles/main/deep-dives')).toHaveLength(1)
    })

    await user.click(screen.getByRole('button', { name: 'Log out' }))

    expect(await screen.findByLabelText('Password')).toBeInTheDocument()
    const after = api.requests.slice(
      api.requests.findIndex((r) => r.url.endsWith('/auth/logout')) + 1,
    )
    expect(after.map((r) => new URL(r.url).pathname)).toEqual(['/api/v1/auth/session'])
  })

  it('speaks Polish', async () => {
    fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
    })
    initI18n('pl')
    const user = userEvent.setup()
    renderApp()

    expect(await screen.findByRole('heading', { name: 'Dziś' })).toBeInTheDocument()
    await waitFor(() => {
      expect(document.documentElement.lang).toBe('pl')
    })
    await user.selectOptions(screen.getByLabelText('Język'), 'en')
    expect(await screen.findByRole('heading', { name: 'Today' })).toBeInTheDocument()
  })
})

describe('the theme', () => {
  afterEach(() => {
    chooseTheme('system')
    localStorage.clear()
    document.documentElement.classList.remove('dark')
  })

  it('starts on the system and changes from the header', async () => {
    fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
    })
    const user = userEvent.setup()
    renderApp()

    const select = await screen.findByRole('combobox', { name: 'Theme' })
    expect(select).toHaveValue('system')

    await user.selectOptions(select, 'Dark')

    expect(select).toHaveValue('dark')
    expect(document.documentElement).toHaveClass('dark')
    expect(localStorage.getItem(THEME_KEY)).toBe('dark')
  })

  it('shows a choice made elsewhere', async () => {
    fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
    })
    renderApp()
    const select = await screen.findByRole('combobox', { name: 'Theme' })

    act(() => {
      chooseTheme('light')
    })

    expect(select).toHaveValue('light')
  })
})

describe('profiles', () => {
  const me = (role: 'admin' | 'member', slugs: string[]) => ({
    user: 'bob',
    role,
    profiles: slugs.map((slug) => ({ slug, name: slug, language: null })),
  })

  it('opens today’s digest of the first profile at /', async () => {
    const api = fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/me': () => json(me('admin', ['work', 'fun'])),
      'GET /api/v1/profiles/work/digests/today': () => json(emptyDigest),
    })
    renderApp()

    await screen.findByText('No digest yet today.')
    expect(api.sent('GET /api/v1/profiles/work/digests/today')).toHaveLength(1)
    expect(api.sent('GET /api/v1/profiles/fun/digests/today')).toHaveLength(0)
  })

  it('an old article link opens it in the first profile', async () => {
    const api = fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/me': () => json(me('admin', ['work'])),
    })
    renderApp('/articles/271')

    await waitFor(() => {
      expect(api.sent('GET /api/v1/profiles/work/articles/271/brief')).toHaveLength(1)
    })
  })

  it('members see their sources but not the admin screens', async () => {
    fakeApi({
      'GET /api/v1/auth/session': () => json({ ...loggedIn, user: 'bob', role: 'member' }),
      'GET /api/v1/me': () => json(me('member', ['main'])),
      'GET /api/v1/profiles/main/digests/today': () => json(emptyDigest),
    })
    renderApp()

    await screen.findByRole('link', { name: 'Archive' })
    expect(screen.getByRole('link', { name: 'Sources' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Changes' })).toBeNull()
    expect(screen.queryByRole('link', { name: 'Status' })).toBeNull()
  })
})

describe('profiles remembered on this device', () => {
  afterEach(() => {
    localStorage.clear()
  })

  it('an old link opens the first profile even when another was used last', async () => {
    localStorage.setItem('brzask-profile', 'fun')
    const api = fakeApi({
      'GET /api/v1/auth/session': () => json(loggedIn),
      'GET /api/v1/me': () =>
        json({
          user: 'owner',
          role: 'admin',
          profiles: [
            { slug: 'main', name: 'Main', language: null },
            { slug: 'fun', name: 'Fun', language: null },
          ],
        }),
    })
    renderApp('/articles/271')

    await waitFor(() => {
      expect(api.sent('GET /api/v1/profiles/main/articles/271/brief')).toHaveLength(1)
    })
  })

  it('logging out forgets the profile used last', async () => {
    // The demo API: logged in until the logout.
    fakeApi({})
    const user = userEvent.setup()
    renderApp('/p/main/interests')
    await screen.findByRole('heading', { name: 'Interests' })
    expect(localStorage.getItem('brzask-profile')).toBe('main')

    await user.click(screen.getByRole('button', { name: 'Log out' }))

    expect(await screen.findByLabelText('Password')).toBeInTheDocument()
    expect(localStorage.getItem('brzask-profile')).toBeNull()
  })

  it('the navigation of a shared page keeps the profile used last', async () => {
    localStorage.setItem('brzask-profile', 'fun')
    fakeApi({ 'GET /api/v1/auth/session': () => json(loggedIn) })
    renderApp('/status')

    const today = await screen.findByRole('link', { name: 'Today' })
    expect(today).toHaveAttribute('href', '/p/fun')
  })
})
