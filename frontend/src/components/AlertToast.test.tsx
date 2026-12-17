// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { AlertEvent } from '@/lib/api'
import { AlertToastContainer, pushAlertToasts } from './AlertToast'
import { MonitorWidget } from './dashboard/widgets'

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api')>('@/lib/api')
  return {
    ...actual,
    api: {
      ...actual.api,
      alertsList: vi.fn(async () => ({ alerts: sampleAlerts, total: sampleAlerts.length })),
      customSignalsList: vi.fn(async () => ({ signals: [] })),
      preferences: vi.fn(async () => ({})),
    },
  }
})

const sampleAlerts: AlertEvent[] = [
  {
    ts: 1,
    source: 'volume_delta',
    type: '轮询放量',
    symbol: '600000.SH',
    name: '浦发银行',
    message: '放量 · 单轮增量 9,500 手 >= 9,000 手 (间隔 3s)',
    signals: ['unknown_signal_key'],
    severity: 'warn',
  },
  {
    ts: 2,
    source: 'abnormal',
    type: 'abnormal_up',
    symbol: '600000.SH',
    name: '浦发银行',
    message: '浦发银行 3d偏离值 +1.60%',
    signals: [],
    severity: 'warn',
  },
]

// 仪表盘小组件样本: 两条告警 + 可回测信号 + 日期规则 + 老事件(无二分字段)。
const widgetAlerts: AlertEvent[] = [
  { ...sampleAlerts[0], bar_state: 'intraday_forming', evidence_class: 'alert_only' },
  { ...sampleAlerts[1], bar_state: 'intraday_forming', evidence_class: 'alert_only' },
  {
    ts: 3,
    source: 'strategy',
    type: 'buy_signal',
    symbol: '600000.SH',
    name: '浦发银行',
    message: '策略「均线」买入信号 浦发银行',
    signals: [],
    severity: 'info',
    bar_state: 'intraday_forming',
    evidence_class: 'backtestable_signal',
  },
  {
    ts: 4,
    source: 'date',
    type: 'date_reminder',
    symbol: '',
    name: null,
    message: '日期提醒 · 今日到期',
    signals: [],
    severity: 'info',
    bar_state: 'n/a',
    evidence_class: 'alert_only',
  },
  {
    ts: 5,
    source: 'price',
    type: 'price',
    symbol: '600001.SH',
    name: '老事件',
    message: '收盘价>=10.0 · 现价 12.0',
    signals: [],
    severity: 'info',
  },
]

let root: Root | undefined

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
})

afterEach(async () => {
  await act(async () => root?.unmount())
  root = undefined
  document.body.innerHTML = ''
})

function mount(node: ReactNode, seedAlerts: boolean | AlertEvent[] = false) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  })
  if (seedAlerts) {
    const seeded = Array.isArray(seedAlerts) ? seedAlerts : sampleAlerts
    client.setQueryData(['alerts', ''], { alerts: seeded, total: seeded.length })
    client.setQueryData(['custom-signals'], { signals: [] })
  }
  const host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  act(() => {
    root?.render(
      <QueryClientProvider client={client}>
        <MemoryRouter>{node}</MemoryRouter>
      </QueryClientProvider>,
    )
  })
  return host
}

it('toast shows Chinese signal tags and rewrites interval text', async () => {
  const host = mount(<AlertToastContainer />)
  await act(async () => {
    pushAlertToasts(sampleAlerts)
  })
  const text = host.textContent ?? ''
  expect(text).toContain('放量')
  expect(text).toContain('异动')
  expect(text).toContain('间隔 3秒')
  expect(text).toContain('3日偏离')
  expect(text).not.toContain('volume_delta')
  expect(text).not.toContain('abnormal')
  expect(text).not.toContain('间隔 3s')
  const closers = host.querySelectorAll('button[aria-label="关闭通知"]')
  await act(async () => {
    closers.forEach(button => (button as HTMLButtonElement).click())
  })
})

it('toast shows evidence-class and bar-state badges in Chinese without raw keys', async () => {
  const evidenceAlerts: AlertEvent[] = [
    {
      ts: 3,
      source: 'strategy',
      type: 'buy_signal',
      symbol: '600000.SH',
      name: '浦发银行',
      message: '策略「均线」买入信号 浦发银行',
      signals: [],
      severity: 'info',
      bar_state: 'intraday_forming',
      evidence_class: 'backtestable_signal',
    },
    {
      ts: 4,
      source: 'price',
      type: 'price',
      symbol: '600000.SH',
      name: '浦发银行',
      message: '收盘价>=10.0 · 现价 12.0 · +5.0%',
      signals: [],
      severity: 'info',
      bar_state: 'intraday_forming',
      evidence_class: 'alert_only',
    },
    {
      ts: 5,
      source: 'date',
      type: 'date_reminder',
      symbol: '',
      name: null,
      message: '日期提醒 · 今日到期',
      signals: [],
      severity: 'info',
      bar_state: 'n/a',
      evidence_class: 'alert_only',
    },
  ]
  const host = mount(<AlertToastContainer />)
  await act(async () => {
    pushAlertToasts(evidenceAlerts)
  })
  const text = host.textContent ?? ''
  expect(text).toContain('可回测信号')
  expect(text).toContain('盘中告警')
  expect(text).toContain('规则提醒')
  // 两条 intraday_forming 渲染徽章, date 的 n/a 不渲染
  expect(text.match(/盘中形成中/g)?.length).toBe(2)
  for (const raw of ['alert_only', 'backtestable_signal', 'intraday_forming', 'bar_closed', 'eod_confirmed']) {
    expect(text).not.toContain(raw)
  }
  const backtestBadge = Array.from(host.querySelectorAll('span')).find(
    el => el.textContent === '可回测信号',
  )
  expect(backtestBadge?.getAttribute('title')).toContain('不代表已验证正期望')
  const closers = host.querySelectorAll('button[aria-label="关闭通知"]')
  await act(async () => {
    closers.forEach(button => (button as HTMLButtonElement).click())
  })
})

it('monitor widget rows reuse evidence badges and never show raw keys', async () => {
  const host = mount(<MonitorWidget onStockClick={() => {}} />, widgetAlerts)
  const text = host.textContent ?? ''
  expect(text).toContain('放量')
  expect(text).toContain('异动')
  expect(text).toContain('间隔 3秒')
  expect(text).toContain('3日偏离')
  expect(text).toContain('其他')
  expect(text).not.toContain('volume_delta')
  expect(text).not.toContain('abnormal')
  expect(text).not.toContain('unknown_signal_key')
  expect(text).not.toContain('间隔 3s')
  // 与监控页/Toast 同款中文徽章: 两条盘中告警 + 一条可回测信号 + 一条日期规则提醒。
  expect(text).toContain('盘中告警')
  expect(text).toContain('可回测信号')
  expect(text).toContain('规则提醒')
  expect(text.match(/盘中告警/g)?.length).toBe(2)
  expect(text.match(/盘中形成中/g)?.length).toBe(3)
  expect(text.match(/可回测信号/g)?.length).toBe(1)
  // 老事件缺字段 / bar_state=n/a 不渲染, 且不泄漏原始英文键。
  for (const raw of ['alert_only', 'backtestable_signal', 'intraday_forming', 'n/a']) {
    expect(text).not.toContain(raw)
  }
  const backtestBadge = Array.from(host.querySelectorAll('span')).find(
    el => el.textContent === '可回测信号',
  )
  expect(backtestBadge?.getAttribute('title')).toContain('不代表已验证正期望')
})
