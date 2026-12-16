// @vitest-environment jsdom
/**
 * 回测页冒烟测试：
 * - 无策略时空态可渲染（不伪造成有数据，也不抛错）
 * - 有策略时展示列表 → 选中策略 → 点击「运行回测」触发 startBacktest 且参数正确
 */
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { storage } from '@/lib/storage'
import { StrategyBacktest } from './StrategyBacktest'

const state = vi.hoisted(() => ({
  presets: [] as any[],
  startBacktestCalls: [] as any[],
  strategyGetCalls: [] as string[],
  screenerCalls: 0,
}))

function preset(id: string, source: string, name = id) {
  return {
    id,
    name,
    description: '',
    tags: [],
    source,
    execution_backend: 'matrix_native',
    asset_types: ['stock'],
    timeframes: ['1d'],
    version: '1',
    basic_filter: {},
    params: [],
    params_defaults: {},
    scoring: {},
    scoring_directions: {},
    entry_signals: [],
    exit_signals: [],
    minute_exit_trigger_supported_signals: [],
    stop_loss: null,
    take_profit: null,
    trailing_stop: null,
    trailing_take_profit_activate: null,
    trailing_take_profit_drawdown: null,
    max_hold_days: null,
  }
}

vi.mock('@/lib/backtestTask', () => ({
  startBacktest: (params: any) => { state.startBacktestCalls.push(params) },
  stopBacktest: () => {},
  tryReconnect: () => false,
  useBacktestTask: () => null,
}))

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<any>('@/lib/api')
  return {
    ...actual,
    api: {
      ...actual.api,
      screenerStrategies: async () => {
        state.screenerCalls += 1
        return { presets: state.presets, load_errors: [] }
      },
      strategyGet: async (id: string) => {
        state.strategyGetCalls.push(id)
        return state.presets.find(p => p.id === id) ?? state.presets[0]
      },
      dataStatus: async () => ({
        stock: { earliest_date: '2020-01-02', latest_date: '2025-06-30' },
        etf: { earliest_date: '2020-01-02', latest_date: '2025-06-30' },
        enriched: { earliest_date: '2020-01-02', latest_date: '2025-06-30' },
        etf_enriched: { earliest_date: '2020-01-02', latest_date: '2025-06-30' },
      }),
      dataHealth: async () => ({}),
      capabilities: async () => ({ label: 'test', capabilities: {} }),
      strategyAiStatus: async () => ({ configured: true, has_key: true, has_model: true }),
      factorColumns: async () => ({ columns: [] }),
      factorLibrary: async () => ({ factors: [] }),
      watchlistList: async () => ({ symbols: [] }),
      instrumentSearch: async () => ({ results: [] }),
      customSignalsList: async () => ({ signals: [] }),
    },
  }
})

vi.mock('@/components/screener/StrategyBuilderDialog', () => ({
  StrategyBuilderDialog: () => null,
}))

let container: HTMLDivElement
let root: Root
let client: QueryClient

function mount() {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false, gcTime: Infinity } },
  })
  act(() => {
    root.render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/backtest']}>
          <StrategyBacktest />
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

function buttonByText(text: string): HTMLButtonElement | undefined {
  return [...container.querySelectorAll('button')].find(b => b.textContent?.includes(text)) as HTMLButtonElement | undefined
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  state.presets = []
  state.startBacktestCalls.length = 0
  state.strategyGetCalls.length = 0
  state.screenerCalls = 0
  storage.strategyBacktestLast.remove()
  storage.strategyBacktestQuickRanges.remove()
})

afterEach(() => {
  act(() => root?.unmount())
  container?.remove()
  client?.clear()
})

describe('StrategyBacktest 冒烟', () => {
  it('无策略时渲染空态提示，运行按钮禁用且不抛错', async () => {
    mount()
    await flush()

    expect(container.textContent).toContain('当前分组暂无策略')
    const run = buttonByText('运行回测')
    expect(run).toBeTruthy()
    expect(run!.disabled).toBe(true)
    expect(state.screenerCalls).toBeGreaterThanOrEqual(1)
  })

  it('有策略时展示列表，选中后运行回测并断言 startBacktest 参数', async () => {
    state.presets = [preset('ma_golden_cross', 'builtin', '均线金叉')]
    mount()
    await flush()

    expect(container.textContent).toContain('均线金叉')
    const chip = container.querySelector('[data-strategy-id="ma_golden_cross"]') as HTMLButtonElement | null
    expect(chip).toBeTruthy()
    await act(async () => { chip!.click() })
    await flush()

    expect(state.strategyGetCalls).toContain('ma_golden_cross')
    const run = buttonByText('运行回测')
    expect(run).toBeTruthy()
    expect(run!.disabled).toBe(false)
    await act(async () => { run!.click() })
    await flush()

    expect(state.startBacktestCalls).toHaveLength(1)
    expect(state.startBacktestCalls[0]).toMatchObject({
      strategy_id: 'ma_golden_cross',
      asset_type: 'stock',
      overlay_children: null,
    })
  })
})
