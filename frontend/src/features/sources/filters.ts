import type { SourceStatus } from '@/client/types.gen'

/** The statuses the source list can be narrowed to; pending ones have their own list. */
export const FILTERS = ['all', 'active', 'muted', 'rejected', 'dead'] as const satisfies readonly (
  SourceStatus | 'all'
)[]
export type Filter = (typeof FILTERS)[number]

/** The catalogue by feed health. */
export const HEALTH_FILTERS = ['all', 'active', 'dead'] as const
export type HealthFilter = (typeof HEALTH_FILTERS)[number]

/** This profile's sources, or every feed of the instance. */
export const SOURCE_TABS = ['subscriptions', 'catalogue'] as const
export type SourceTab = (typeof SOURCE_TABS)[number]
