import { pageInOtherProfile } from './profile'

describe('pageInOtherProfile', () => {
  it.each([
    ['/p/$profile/', '/p/$profile'],
    ['/p/$profile/articles/$id', '/p/$profile'],
    ['/p/$profile/articles/$id_/chat', '/p/$profile'],
    ['/p/$profile/archive/', '/p/$profile/archive'],
    ['/p/$profile/archive/$day', '/p/$profile/archive'],
    ['/p/$profile/deep-dives/$id', '/p/$profile/deep-dives'],
    ['/p/$profile/sources', '/p/$profile/sources'],
    ['/p/$profile/search', '/p/$profile/search'],
    ['/profiles', '/p/$profile'],
    ['/status', '/p/$profile'],
  ])('%s → %s', (routeId, page) => {
    expect(pageInOtherProfile(routeId)).toBe(page)
  })
})
