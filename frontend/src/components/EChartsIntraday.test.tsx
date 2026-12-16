// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { EChartsIntraday } from './EChartsIntraday'

const chart = vi.hoisted(() => ({
  handlers: {} as Record<string, (event?: any) => void>,
  on: vi.fn(), off: vi.fn(), setOption: vi.fn(), clear: vi.fn(), resize: vi.fn(), dispose: vi.fn(),
  getZr: () => ({ on: vi.fn(), off: vi.fn() }),
}))
vi.mock('echarts', () => ({ init: () => chart }))
vi.mock('@/lib/theme', () => ({ useChartTheme: () => ({}) }))
const rows = [
  { datetime: '2026-09-09 09:30:00', open: 119.77, high: 119.77, low: 119, close: 119.1, volume: 100, amount: 1191000 },
  { datetime: '2026-09-09 11:20:00', open: 118.25, high: 118.28, low: 118.24, close: 118.25, volume: 55, amount: 650375 },
]
const daily = { date: '2026-09-09', open: 119.77, high: 119.77, low: 118.16, close: 118.25 }
let cleanup = async () => {}
afterEach(async () => { await cleanup(); vi.unstubAllGlobals() })

it('shows daily OHLC by default, labels hovered minute, restores on exit and date switch', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  chart.on.mockImplementation((name, callback) => { chart.handlers[name] = callback })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  const render = async (date = daily.date) => {
    await act(async () => root.render(<EChartsIntraday data={rows.map(row => ({ ...row, datetime: row.datetime.replace(daily.date, date) }))}
      date={date} dailySummary={{ ...daily, date }} />))
  }
  await render()
  expect(host.textContent).toContain('日K')
  expect(host.textContent).toContain('118.16')
  await act(async () => chart.handlers.updateAxisPointer({ axesInfo: [{ axisDim: 'x', value: 110 }] }))
  expect(host.textContent).toContain('11:20')
  expect(host.textContent).toContain('118.28')
  await act(async () => chart.handlers.globalout())
  expect(host.textContent).toContain('118.16')
  expect(host.textContent).not.toContain('11:20')
  await act(async () => chart.handlers.updateAxisPointer({ axesInfo: [{ axisDim: 'x', value: 110 }] }))
  await render('2026-09-10')
  expect(host.textContent).toContain('118.16')
  expect(host.textContent).not.toContain('11:20')
})

it('aggregates available minutes without inventing a missing opening price', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(<EChartsIntraday data={rows.map(row => ({ ...row, open: null }))} date={daily.date} />))
  expect(host.textContent).toContain('分时汇总')
  expect(host.textContent).toContain('119.77')
  expect(host.textContent).toContain('—')
  expect(host.textContent).toContain('155')
})

// ================================================================
// y 轴范围: 无涨跌幅新股不被钳制到 ±10% 涨跌停带内 (C沈鼓场景)
// ================================================================
const wideRows = (day: string) => [
  { datetime: `${day} 09:30:00`, open: 15, high: 15, low: 15, close: 15, volume: 100, amount: 150000 },
  { datetime: `${day} 11:20:00`, open: 57.7, high: 57.8, low: 57.7, close: 57.77, volume: 55, amount: 318000 },
]

function lastYAxis(): any {
  const call = chart.setOption.mock.calls.at(-1)
  return call?.[0]?.yAxis?.[0]
}

it('no_limit day: adaptive y-axis covers data far beyond the ±10% band', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsIntraday
      data={wideRows('2026-09-18')}
      date="2026-09-18"
      prevClose={20.8}
      priceLimit={{ rate: 0.1, limit_up: null, limit_down: null, no_limit: true, source: 'rule' }}
    />,
  ))
  const axis = lastYAxis()
  // 旧钳制行为会把 y 轴夹到 18.72~22.88, 曲线全部出界; 现在必须覆盖 15~57.77
  expect(axis.min).toBeLessThanOrEqual(15)
  expect(axis.max).toBeGreaterThanOrEqual(57.77)
})

it('regular stock: adaptive y-axis still clamps to the limit band', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsIntraday
      data={[
        { datetime: '2026-09-18 09:30:00', open: 20, high: 20, low: 20, close: 20, volume: 100, amount: 200000 },
        { datetime: '2026-09-18 15:00:00', open: 22, high: 22, low: 22, close: 22, volume: 55, amount: 121000 },
      ]}
      date="2026-09-18"
      prevClose={20}
      priceLimit={{ rate: 0.1, limit_up: 22, limit_down: 18, no_limit: false, source: 'rule' }}
    />,
  ))
  const axis = lastYAxis()
  expect(axis.min).toBeCloseTo(18, 6)
  expect(axis.max).toBeCloseTo(22, 6)
})

it('draws buy and sell marks on the matching minute and skips unknown times', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsIntraday
      data={rows}
      date={daily.date}
      prevClose={120}
      tradeMarks={[
        {
          date: daily.date, time: '09:30', side: 'buy', style: 'triangle', color: '#F04438',
          tip: '策略信号 · 买入 119.10', price: 119.1, source: 'strategy',
        },
        {
          date: daily.date, time: '11:20', side: 'sell', style: 'dot', color: '#12B76A',
          tip: '做T提醒 · 高于分时均价 118.25', price: 118.25, source: 't', label: 'T',
        },
        {
          date: daily.date, time: '08:00', side: 'buy', style: 'circle', color: '#F04438',
          tip: '模拟成交 · 买入 119.00', price: 119, source: 'paper', label: 'B',
        },
      ]}
    />,
  ))
  const option = chart.setOption.mock.calls.at(-1)?.[0]
  const points = option.series[0].markPoint.data
  expect(points.map((item: { symbol: string; coord: [string, number]; itemStyle: { color: string }; tip: string }) => (
    [item.symbol, item.coord[0], item.itemStyle.color, item.tip]
  ))).toEqual([
    ['triangle', '09:30', '#F04438', '策略信号 · 买入 119.10'],
    ['circle', '11:20', '#12B76A', '做T提醒 · 高于分时均价 118.25'],
  ])
  await act(async () => root.render(<EChartsIntraday data={rows} date={daily.date} tradeMarks={[]} />))
  const cleared = chart.setOption.mock.calls.at(-1)?.[0]
  expect(cleared.series[0].markPoint).toBeUndefined()
})

it('listing day without prevClose anchors y-axis with scale, not zero', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsIntraday data={wideRows('2026-09-17')} date="2026-09-17" />,
  ))
  const axis = lastYAxis()
  expect(axis.min).toBeUndefined()
  expect(axis.max).toBeUndefined()
  expect(axis.scale).toBe(true)
})

// ================================================================
// 叠加线异常价位: 离现价太远的目标/压力线不能撑开 Y 轴 (300502.SZ 场景)
//   现价 337, 却有一条「目标 5.00」紫线 —— 旧行为把轴撑成 -11~685, 走势看不清
// ================================================================
const normalRows = (day: string) => [
  { datetime: `${day} 09:30:00`, open: 336, high: 338, low: 335, close: 337, volume: 100, amount: 3370000 },
  { datetime: `${day} 11:20:00`, open: 338, high: 340, low: 337.5, close: 339, volume: 55, amount: 1864500 },
  { datetime: `${day} 15:00:00`, open: 339, high: 341, low: 338, close: 340, volume: 60, amount: 2040000 },
]

it('a far-away overlay line does not stretch the intraday y-axis', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsIntraday
      data={normalRows('2026-10-13')}
      date="2026-10-13"
      prevClose={336}
      priceLines={[
        { value: 5.0, label: '目标 5.00', color: '#8B5CF6' },       // 坏数据
        { value: 375.64, label: '压力 375.64', color: '#F97316' },  // ±20% 内, 保留
        { value: 340.0, label: '支撑 340.00', color: '#3B82F6' },   // 保留
      ]}
    />,
  ))
  const axis = lastYAxis()
  // y 轴必须贴合当天价格, 不被 5.00 拉到 0 附近。
  // 旧行为: maxDiff = |5.00 - 336| ≈ 331 → 轴被撑成约 -11~685。
  // 现在只有 ±20% 内的 375.64 参与放宽, 轴落在当天价与 375.64 之间。
  expect(axis.min).toBeGreaterThan(290)
  expect(axis.max).toBeGreaterThanOrEqual(341)
  expect(axis.max).toBeLessThanOrEqual(400)
  // 关键不变量: 轴宽 ≈ 2×41.6 (来自 375.64), 而不是被 5.00 撑到 2×331
  expect(axis.max - axis.min).toBeLessThan(110)

  // 超范围的那条线连 markLine 都不该画
  const option = chart.setOption.mock.calls.at(-1)?.[0]
  const markLines = option.series[0].markLine.data
  const yValues = markLines.map((item: { yAxis: number }) => item.yAxis)
  expect(yValues).not.toContain(5.0)
  expect(yValues).toContain(340.0)
})

it('marks the same behaviour via the exported band helper', async () => {
  const { withinOverlayBand, OVERLAY_BAND } = await import('./EChartsIntraday')
  expect(OVERLAY_BAND).toBe(0.2)
  expect(withinOverlayBand(5.0, 336)).toBe(false)
  expect(withinOverlayBand(375.64, 336)).toBe(true)
  expect(withinOverlayBand(340.0, 336)).toBe(true)
  expect(withinOverlayBand(5.0, null)).toBe(false)
})

it('formats intraday turnover amount in 亿 with 1e8 scale', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsIntraday
      data={[{
        datetime: '2026-09-09 09:30:00',
        open: 100, high: 101, low: 99, close: 100,
        volume: 1_500_000, amount: 150_000_000,
      }]}
      date="2026-09-09"
    />,
  ))
  expect(host.textContent).toContain('1.50亿')
  expect(host.textContent).not.toContain('15000万')
})
