// @vitest-environment jsdom
/**
 * 模拟盘页冒烟测试：
 * - 无对比账户时空态渲染
 * - 有账户时展示对比表；刷新触发回源；批量创建弹窗提交调用 api.paperArenaCreate
 * - 展开账户行展示账户操作面板，切换订单/成交台账 tab
 */
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Paper } from './Paper'

const mocks = vi.hoisted(() => {
  const asyncFn = () => vi.fn(async (..._args: any[]): Promise<any> => ({}))
  return {
    api: {
      quoteStatus: asyncFn(),
      paperCompare: asyncFn(),
      paperAccounts: asyncFn(),
      paperCreateAccount: asyncFn(),
      paperOverview: asyncFn(),
      paperOrders: asyncFn(),
      paperTrades: asyncFn(),
      paperNav: asyncFn(),
      paperStats: asyncFn(),
      paperAutoRules: asyncFn(),
      paperAutoRuleCreate: asyncFn(),
      paperAutoRuleSetEnabled: asyncFn(),
      paperAutoRuleDelete: asyncFn(),
      paperSettings: asyncFn(),
      paperOrderCreate: asyncFn(),
      paperOrderCancel: asyncFn(),
      paperFreeze: asyncFn(),
      paperArenaCreate: asyncFn(),
      instrumentSearch: asyncFn(),
      instrumentNames: asyncFn(),
      backtestCandidates: asyncFn(),
      screenerStrategies: asyncFn(),
      monitorRulesList: asyncFn(),
    },
  }
})

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<any>('@/lib/api')
  return { ...actual, api: { ...actual.api, ...mocks.api } }
})

vi.mock('@/lib/useSharedQueries', () => ({
  useQuoteStatus: () => ({ data: { is_trading_hours: false, running: false } }),
  useCapabilities: () => ({ data: undefined }),
  usePreferences: () => ({ data: undefined }),
  useIntradayFundFlow: () => ({ data: null }),
  useSettings: () => ({ data: undefined }),
  useCapabilityMatrix: () => ({ data: undefined }),
  useQuoteInterval: () => ({ data: undefined }),
  useVersion: () => ({ data: undefined }),
  useDataStatus: () => ({ data: undefined, isSuccess: false }),
}))

vi.mock('@/extensions/ExtensionSlot', () => ({
  ExtensionSlot: () => null,
}))

// jsdom 无 canvas 实现：图表库只需要提供最小实例接口（不实际绘制）。
vi.mock('echarts', () => ({
  init: () => ({
    setOption: vi.fn(),
    resize: vi.fn(),
    dispose: vi.fn(),
  }),
}))

function compareRow(account: string, name: string, pnlPct: number) {
  return {
    account,
    name,
    status: 'active' as const,
    initial_cash: 1_000_000,
    fees: { commission_pct: 0.00025, stamp_tax_pct: 0.0005, slippage_bps: 5 },
    total: 1_000_000 * (1 + pnlPct / 100),
    cash: 500_000,
    market_value: 500_000,
    total_pnl: 10_000,
    pnl_pct: pnlPct,
    rounds: 2,
    win_rate: 50,
    profit_loss_ratio: 1.5,
    avg_holding_days: 3,
    realized_pnl: 10_000,
    max_drawdown: 2.5,
    nav: [
      { date: '2026-01-02', nav: 1 },
      { date: '2026-01-03', nav: 1 + pnlPct / 100 },
    ],
    holdings_count: 0,
    last_nav_date: '2026-01-03',
    day_change_pct: 0.5,
  }
}

function resetApiMocks() {
  Object.values(mocks.api).forEach(fn => fn.mockReset())
  mocks.api.quoteStatus.mockResolvedValue({ is_trading_hours: false, running: false })
  mocks.api.paperCompare.mockResolvedValue({ accounts: [] })
  mocks.api.paperAccounts.mockResolvedValue({ accounts: [] })
  mocks.api.paperCreateAccount.mockResolvedValue({ account: { id: 'acc_new' } })
  mocks.api.paperOverview.mockResolvedValue({
    initialized: true,
    status: 'active',
    queue_limit_orders: false,
    total: 1_010_000,
    cash: 500_000,
    market_value: 510_000,
    total_pnl: 10_000,
    initial_cash: 1_000_000,
    fees: { commission_pct: 0.00025, stamp_tax_pct: 0.0005, slippage_bps: 5 },
    holdings: [],
  })
  mocks.api.paperOrders.mockResolvedValue({ orders: [] })
  mocks.api.paperTrades.mockResolvedValue({ fills: [] })
  mocks.api.paperNav.mockResolvedValue({ nav: [] })
  mocks.api.paperStats.mockResolvedValue({
    rounds: 0, win_rate: 0, profit_loss_ratio: null, avg_holding_days: 0, max_drawdown: null, realized_pnl: 0,
  })
  mocks.api.paperAutoRules.mockResolvedValue({ rules: [] })
  mocks.api.paperAutoRuleCreate.mockResolvedValue({ rule: { id: 'r1' } })
  mocks.api.paperAutoRuleSetEnabled.mockResolvedValue({ rule: { id: 'r1' } })
  mocks.api.paperAutoRuleDelete.mockResolvedValue({ ok: true })
  mocks.api.paperSettings.mockResolvedValue({ ok: true })
  mocks.api.paperOrderCreate.mockResolvedValue({ order: { id: 'o1', status: 'pending', side: 'buy', symbol: '600519', qty: 100, order_type: 'market' } })
  mocks.api.paperOrderCancel.mockResolvedValue({ ok: true })
  mocks.api.paperFreeze.mockResolvedValue({ account: { status: 'frozen' } })
  mocks.api.paperArenaCreate.mockResolvedValue({ created: [{ account: 'arena_1' }] })
  mocks.api.instrumentSearch.mockResolvedValue({ results: [] })
  mocks.api.instrumentNames.mockResolvedValue({ names: {} })
  mocks.api.backtestCandidates.mockResolvedValue({ items: [] })
  mocks.api.screenerStrategies.mockResolvedValue({ presets: [], load_errors: [] })
  mocks.api.monitorRulesList.mockResolvedValue({ rules: [] })
}

let container: HTMLDivElement
let root: Root
let client: QueryClient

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
        <MemoryRouter initialEntries={['/paper']}>
          <Paper />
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

function findButton(text: string): HTMLButtonElement | undefined {
  return [...container.querySelectorAll('button')].find(b => b.textContent?.includes(text)) as HTMLButtonElement | undefined
}

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  resetApiMocks()
})

afterEach(() => {
  act(() => root?.unmount())
  container?.remove()
  client?.clear()
})

describe('Paper 冒烟', () => {
  it('无对比账户时空态渲染，不抛错', async () => {
    mount()
    await flush()

    expect(container.textContent).toContain('模拟盘')
    expect(container.textContent).toContain('还没有对比账户')
    expect(container.textContent).toContain('批量创建账户')
    expect(mocks.api.paperCompare).toHaveBeenCalled()
  })

  it('有数据展示对比表；刷新回源；批量创建提交调用 api.paperArenaCreate', async () => {
    mocks.api.paperCompare.mockResolvedValue({
      accounts: [
        compareRow('acc_a', '账户A', 1.5),
        compareRow('acc_b', '账户B', 2.5),
      ],
    })
    mocks.api.screenerStrategies.mockResolvedValue({
      presets: [{ id: 's1', name: '策略一', source: 'builtin', timeframes: ['1d'] }],
      load_errors: [],
    })
    mount()
    await flush()

    expect(container.textContent).toContain('账户A')
    expect(container.textContent).toContain('账户B')
    expect(container.textContent).toContain('收益对比')

    const refresh = findButton('刷新')
    expect(refresh).toBeTruthy()
    const callsBeforeRefresh = mocks.api.paperCompare.mock.calls.length
    await act(async () => { refresh!.click() })
    await flush()
    expect(mocks.api.paperCompare.mock.calls.length).toBeGreaterThan(callsBeforeRefresh)

    const openCreate = findButton('批量创建账户')
    expect(openCreate).toBeTruthy()
    await act(async () => { openCreate!.click() })
    await flush()
    expect(container.textContent).toContain('批量创建对比账户')

    const addAll = findButton('全部策略一键加入')
    expect(addAll).toBeTruthy()
    expect(addAll!.disabled).toBe(false)
    await act(async () => { addAll!.click() })
    await flush()

    const submit = findButton('创建 1 个账户')
    expect(submit).toBeTruthy()
    expect(submit!.disabled).toBe(false)
    await act(async () => { submit!.click() })
    await flush()

    expect(mocks.api.paperArenaCreate).toHaveBeenCalledTimes(1)
    expect(mocks.api.paperArenaCreate).toHaveBeenCalledWith({
      initial_cash: 1_000_000,
      name_prefix: undefined,
      commission_pct: 0.00025,
      stamp_tax_pct: 0.001,
      slippage_bps: 5,
      sources: [{
        name: '策略一',
        match_kind: 'strategy',
        match_id: 's1',
        side: 'buy',
        size_mode: 'pct_equity',
        size_value: 10,
        order_type: 'next_open',
        cooldown_days: 5,
      }],
    })
  })

  it('展开账户行展示操作面板，并可切换到成交台账 tab', async () => {
    mocks.api.paperCompare.mockResolvedValue({ accounts: [compareRow('acc_a', '账户A', 1.5)] })
    mount()
    await flush()

    const row = [...container.querySelectorAll('tbody tr')].find(tr => tr.textContent?.includes('账户A'))
    expect(row).toBeTruthy()
    await act(async () => { (row as HTMLElement).click() })
    await flush()

    expect(container.textContent).toContain('当前持仓')
    expect(container.textContent).toContain('暂无持仓')
    expect(container.textContent).toContain('下单')
    expect(container.textContent).toContain('暂无订单')

    const tradesTab = findButton('成交台账')
    expect(tradesTab).toBeTruthy()
    await act(async () => { tradesTab!.click() })
    await flush()
    expect(container.textContent).toContain('暂无成交')
    expect(findButton('导出 CSV')).toBeTruthy()
  })
})
