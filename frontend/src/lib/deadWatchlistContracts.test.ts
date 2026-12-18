import { describe, expect, it } from 'vitest'
import { api } from '@/lib/api'
import { QK, SSE_INVALIDATE_PREFIXES } from '@/lib/queryKeys'

describe('removed dead watchlist contracts', () => {
  it('does not expose GET /api/watchlist/quotes helper', () => {
    expect('watchlistQuotes' in api).toBe(false)
  })

  it('does not keep the dead watchlist-quotes query key or SSE prefix', () => {
    expect('watchlistQuotes' in QK).toBe(false)
    expect(SSE_INVALIDATE_PREFIXES).not.toContain('watchlist-quotes')
  })
})
