// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, expect, it, vi } from 'vitest'
import { EChartsMultiDayIntraday } from './EChartsMultiDayIntraday'

const chart = vi.hoisted(() => ({
  handlers: {} as Record<string, (event?: any) => void>,
  on: vi.fn(), off: vi.fn(), setOption: vi.fn(), clear: vi.fn(), resize: vi.fn(), dispose: vi.fn(),
  getZr: () => ({ on: vi.fn(), off: vi.fn() }),
}))
vi.mock('echarts', () => ({ init: () => chart }))
vi.mock('@/lib/theme', () => ({ useChartTheme: () => ({}) }))

let cleanup = async () => {}
afterEach(async () => { await cleanup() })

it('formats multi-day turnover amount in 亿 with 1e8 scale', async () => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  chart.on.mockImplementation((name, callback) => { chart.handlers[name] = callback })
  const host = document.createElement('div')
  const root = createRoot(host)
  cleanup = async () => { await act(async () => root.unmount()) }
  await act(async () => root.render(
    <EChartsMultiDayIntraday
      sessions={[{
        date: '2026-09-09',
        prev_close: 100,
        rows: [{
          datetime: '2026-09-09 09:30:00',
          open: 100, high: 101, low: 99, close: 100,
          volume: 1_500_000, amount: 150_000_000,
        }],
      }]}
    />,
  ))
  expect(host.textContent).toContain('1.50亿')
  expect(host.textContent).not.toContain('15000万')
})
