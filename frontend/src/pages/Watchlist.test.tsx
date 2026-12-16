// @vitest-environment jsdom
/**
 * 自选股页冒烟测试：
 * - 无自选时空态渲染，不抛错
 * - 有自选/分组/行情时展示列表；切分组过滤行；二次确认移除调用 api.watchlistRemove
 */
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { storage } from '@/lib/storage'
import { Watchlist } from './Watchlist'

const state = vi.hoisted(() => ({
  symbols: [] as any[],
  groups: [] as any[],
  rows: [] as any[],
  listCalls: 0,
  removeCalls: [] as string[],
}))

const mockApi = vi.hoisted(() => ({
  watchlistList: vi.fn(),
  watchlistGroups: vi.fn(),
  watchlistEnriched: vi.fn(),
  klineDailyBatch: vi.fn(),
  instrumentSearch: vi.fn(),
  watchlistAdd: vi.fn(),
  watchlistRemove: vi.fn(),
  watchlistMoveToTop: vi.fn(),
  watchlistClear: vi.fn(),
  watchlistGroupCreate: vi.fn(),
  watchlistGroupRename: vi.fn(),
  watchlistGroupReorder: vi.fn(),
  watchlistGroupDelete: vi.fn(),
  watchlistGroupClear: vi.fn(),
  watchlistGroupAddMember: vi.fn(),
  watchlistGroupRemoveMember: vi.fn(),
}))

vi.mock('@/lib/useSharedQueries', () => ({
  useCapabilities: () => ({ data: { capabilities: {} }, isLoading: false, isError: false }),
  usePreferences: () => ({ data: { minute_intraday_refresh: false, minute_intraday_refresh_interval: 6 } }),
  useQuoteStatus: () => ({ data: { running: false, is_trading_hours: false, mode: 'none', watchlist_symbol_count: 0 } }),
  useIntradayFundFlow: () => ({ data: null }),
  useSettings: () => ({ data: undefined }),
  useCapabilityMatrix: () => ({ data: undefined }),
  useQuoteInterval: () => ({ data: undefined }),
  useVersion: () => ({ data: undefined }),
  useDataStatus: () => ({ data: undefined, isSuccess: false }),
}))

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<any>('@/lib/api')
  return { ...actual, api: { ...actual.api, ...mockApi } }
})

// 扩展插槽要求应用启动时先冻结注册表；页面冒烟测试不加载扩展运行时，直接空渲染。
vi.mock('@/extensions/ExtensionSlot', () => ({
  ExtensionSlot: () => null,
}))

let container: HTMLDivElement
let root: Root
let client: QueryClient

function resetApiMocks() {
  mockApi.watchlistList.mockImplementation(async () => {
    state.listCalls += 1
    return { symbols: state.symbols }
  })
  mockApi.watchlistGroups.mockImplementation(async () => ({ groups: state.groups }))
  mockApi.watchlistEnriched.mockImplementation(async () => ({
    rows: state.rows,
    as_of: '2026-01-05',
    dates: ['2026-01-05'],
  }))
  mockApi.klineDailyBatch.mockResolvedValue({ data: {} })
  mockApi.instrumentSearch.mockResolvedValue({ results: [] })
  mockApi.watchlistAdd.mockResolvedValue({ symbols: state.symbols })
  mockApi.watchlistRemove.mockImplementation(async (sym: string) => {
    state.removeCalls.push(sym)
    state.symbols = state.symbols.filter(e => e.symbol !== sym)
    return { symbols: state.symbols }
  })
  mockApi.watchlistMoveToTop.mockResolvedValue({ symbols: state.symbols })
  mockApi.watchlistClear.mockResolvedValue({ symbols: [] })
  mockApi.watchlistGroupCreate.mockResolvedValue({ groups: state.groups, group: { id: 'new', name: '新分组' } })
  mockApi.watchlistGroupRename.mockResolvedValue({ groups: state.groups })
  mockApi.watchlistGroupReorder.mockResolvedValue({ groups: state.groups })
  mockApi.watchlistGroupDelete.mockResolvedValue({ groups: state.groups, symbols: state.symbols })
  mockApi.watchlistGroupClear.mockResolvedValue({ symbols: state.symbols })
  mockApi.watchlistGroupAddMember.mockResolvedValue({ symbols: state.symbols })
  mockApi.watchlistGroupRemoveMember.mockResolvedValue({ symbols: state.symbols })
}

function mount() {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false, gcTime: Infinity, staleTime: 0 } },
  })
  act(() => {
    root.render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/watchlist']}>
          <Watchlist />
        </MemoryRouter>
      </QueryClientProvider>,
    )
  })
}

async function flush(times = 8) {
  for (let i = 0; i < times; i += 1) {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  }
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  state.symbols = []
  state.groups = []
  state.rows = []
  state.listCalls = 0
  state.removeCalls = []
  storage.watchlistView.remove()
  storage.watchlistCandle.remove()
  storage.watchlistIntraday.remove()
  storage.watchlistBoardFilter.remove()
  storage.watchlistExcludeST.remove()
  storage.watchlistGroupStats.remove()
  storage.watchlistColumns.remove()
  Object.values(mockApi).forEach(fn => fn.mockReset())
  resetApiMocks()
})

afterEach(() => {
  act(() => root?.unmount())
  container?.remove()
  client?.clear()
})

describe('Watchlist 冒烟', () => {
  it('无自选时空态渲染，不抛错', async () => {
    mount()
    await flush()

    expect(container.textContent).toContain('自选股')
    expect(container.textContent).toContain('自选股为空')
    expect(state.listCalls).toBeGreaterThanOrEqual(1)
  })

  it('有数据时展示分组与行情；切分组过滤；确认后移除调用 api.watchlistRemove', async () => {
    state.groups = [{ id: 'g1', name: '核心', color: 'blue', order: 0, created_at: '' }]
    state.symbols = [
      { symbol: '600519', added_at: '2026-01-01', note: '', group_ids: ['g1'] },
      { symbol: '000001', added_at: '2026-01-02', note: '', group_ids: [] },
    ]
    state.rows = [
      {
        symbol: '600519', name: '贵州茅台', rt_name: '贵州茅台', asset_type: 'stock',
        close: 1700, rt_price: 1710, change_pct: 1.2, rt_pct: 1.5,
        prev_close: 1690, turnover_rate: 0.5, vol_ratio_5d: 1.1, rsi14: 55,
        momentum_60d: 0.05, limit_ups: 0, amount: 1e9,
      },
      {
        symbol: '000001', name: '平安银行', rt_name: '平安银行', asset_type: 'stock',
        close: 11.2, rt_price: 11.3, change_pct: -0.5, rt_pct: -0.3,
        prev_close: 11.3, turnover_rate: 0.8, vol_ratio_5d: 0.9, rsi14: 45,
        momentum_60d: -0.02, limit_ups: 0, amount: 2e8,
      },
    ]
    mount()
    await flush()

    expect(container.textContent).toContain('600519')
    expect(container.textContent).toContain('贵州茅台')
    expect(container.textContent).toContain('000001')
    expect(container.textContent).toContain('平安银行')
    expect(container.textContent).toContain('核心')

    const groupTab = [...container.querySelectorAll<HTMLButtonElement>('[role="tab"]')]
      .find(el => el.textContent?.includes('核心'))
    expect(groupTab).toBeTruthy()
    await act(async () => { groupTab!.click() })
    await flush()

    expect(container.textContent).toContain('600519')
    expect(container.textContent).not.toContain('000001')

    const removeBtn = container.querySelector<HTMLButtonElement>('button[aria-label="移除"]')
    expect(removeBtn).toBeTruthy()
    await act(async () => { removeBtn!.click() })
    await flush()

    const confirmBtn = [...container.querySelectorAll('button')].find(b => b.textContent?.trim() === '确认')
    expect(confirmBtn).toBeTruthy()
    await act(async () => { (confirmBtn as HTMLButtonElement).click() })
    await flush()

    expect(state.removeCalls).toEqual(['600519'])
  })
})
