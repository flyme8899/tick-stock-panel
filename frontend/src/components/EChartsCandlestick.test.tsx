// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { EChartsCandlestick, type OHLC } from './EChartsCandlestick'

const chart = vi.hoisted(() => ({
  handlers: {} as Record<string, (event?: any) => void>,
  setOption: vi.fn(),
  on: vi.fn(),
  off: vi.fn(),
  dispatchAction: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
  getZr: () => ({ on: vi.fn(), off: vi.fn() }),
  getOption: () => ({ dataZoom: [{ start: 0, end: 100 }] }),
  containPixel: () => false,
  convertFromPixel: () => [0, 0],
}))

vi.mock('echarts', () => ({ init: () => chart }))

// 超过 COMPACT_THRESHOLD(60): 切标的后 dataZoom 一响就会走紧凑态转换, 进而重写 markPoint
const DAYS = Array.from({ length: 62 }, (_, i) =>
  new Date(Date.UTC(2024, 0, 1 + i)).toISOString().slice(0, 10))
const rows = (base: number): OHLC[] =>
  DAYS.map(date => ({ date, open: base, high: base + 1, low: base - 1, close: base, volume: 1 }))

let host: HTMLDivElement
let root: ReturnType<typeof createRoot>

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  chart.handlers = {}
  chart.setOption.mockClear()
  chart.on.mockImplementation((name: string, callback: (event?: any) => void) => {
    chart.handlers[name] = callback
  })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  vi.unstubAllGlobals()
})

/** 最后一次 setOption 里 K 线的 markPoint (买卖箭头来源) */
function lastMarkPoint(): string {
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const k = option?.series?.find((s: any) => s.name === 'K')
  return JSON.stringify(k?.markPoint ?? null)
}

/** 模拟竖虚线命中某根 K 线 (鼠标在数据区内移动时 echarts 派发的事件) */
async function hoverCandle(index: number) {
  await act(async () => { chart.handlers.updateAxisPointer?.({ axesInfo: [{ value: index }] }) })
}

it('筹码柱留在K线右侧，获利为红、套牢为绿，并画出均价和90%区间', async () => {
  const onHoverDate = vi.fn()
  await act(async () => root.render(
    <EChartsCandlestick
      data={rows(10)}
      symbol="300829.SZ"
      height={400}
      showInfoBar={false}
      visibleBars={60}
      onHoverDate={onHoverDate}
      chip={{
        width: 72,
        close: 10,
        avgCost: 10.2,
        cost90Low: 9.5,
        cost90High: 10.8,
        accuracy: 0.2,
        bins: [
          { price: 9.6, ratio: 0.4 },
          { price: 10.4, ratio: 0.6 },
        ],
      }}
    />,
  ))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  expect(option.grid[0].right).toBe(80)
  const series = option.series.find((item: any) => item.name === '筹码')
  expect(series.clip).toBe(false)
  // 默认只看末 60 根。index 0 落在窗外；序列必须盖住全部日期，滤完仍有点可画。
  const zoom = chart.dispatchAction.mock.calls.map(call => call[0]).find((action: any) => action?.type === 'dataZoom')
  expect(zoom.start).toBeGreaterThan(0)
  expect(zoom.end).toBe(100)
  // Y 是收盘价，不是日期下标。下标 0..N 会被并进价格轴，把蜡烛挤到上半区。
  expect(series.data).toEqual(DAYS.map(date => [date, 10]))
  const prices = series.data.map((item: [string, number]) => item[1])
  expect(Math.min(...prices)).toBeGreaterThan(0)
  expect(Math.max(...prices)).toBeLessThan(20)
  const coordSys = { x: 0, y: 20, width: 400, height: 200 }
  const api = { coord: (value: number[]) => [0, 220 - value[1] * 10] }
  expect(series.renderItem({ dataIndexInside: 3, coordSys }, api)).toBeUndefined()
  const drawn = series.renderItem({ dataIndexInside: 0, coordSys }, api)
  const fills = drawn.children.filter((child: any) => child.type === 'rect').map((child: any) => child.style.fill)
  expect(fills).toContain('#C74040')
  expect(fills).toContain('#2D9B65')
  expect(fills).toContain('rgba(245, 158, 11, 0.16)')
  expect(drawn.children.find((child: any) => child.type === 'line').style.stroke).toBe('#D97706')

  await hoverCandle(3)
  expect(onHoverDate).toHaveBeenCalledWith(DAYS[3])
})

it('切标的后响应 dataZoom 仍用当前标的的买卖标记, 不回退到上一只', async () => {
  const render = async (symbol: string, data: OHLC[], markerLabel: string, markerDate: string) => {
    await act(async () => root.render(
      <EChartsCandlestick
        data={data}
        markers={[{ date: markerDate, kind: 'buy', label: markerLabel }]}
        symbol={symbol}
        height={400}
        showInfoBar={false}
        visibleBars="all"
        activeIndicators={['vol']}
      />,
    ))
  }

  await render('600000', rows(10), 'A-BUY', DAYS[10])
  await render('000001', rows(100), 'B-SELL', DAYS[20])

  // 切换标的后图表实例被复用, dataZoom 监听仍是最初注册的那个; 首次 setOption 已是当前标的
  expect(lastMarkPoint()).toContain('B-SELL')

  await act(async () => { chart.handlers.dataZoom?.() })

  expect(lastMarkPoint()).toContain('B-SELL')
  expect(lastMarkPoint()).not.toContain('A-BUY')
})

it('切股后鼠标未离开图表, 竖虚线重新命中即恢复「至今/周期」', async () => {
  const render = async (symbol: string) => {
    await act(async () => root.render(
      <EChartsCandlestick data={rows(10)} symbol={symbol} height={400} visibleBars="all" />,
    ))
  }

  await render('600000')
  const surface = host.firstElementChild as HTMLElement
  await act(async () => { surface.dispatchEvent(new MouseEvent('mouseenter')) })
  await hoverCandle(30)
  expect(host.textContent).toContain('至今')

  // 切股: 上一只的悬停上下文作废, 清掉「至今/周期」
  await render('000001')
  expect(host.textContent).not.toContain('至今')

  // 鼠标没离开图表区 (只是切股), 竖虚线重新命中即恢复, 不靠 mouseenter
  await hoverCandle(20)
  expect(host.textContent).toContain('至今')
  expect(host.textContent).toContain('周期')

  // 移出图表区 → 重新收起
  await act(async () => { surface.dispatchEvent(new MouseEvent('mouseleave')) })
  expect(host.textContent).not.toContain('至今')
})

it('买卖点用三角、菱形和圆点，旧箭头标记保持不变', async () => {
  const hover = vi.fn()
  await act(async () => root.render(
    <EChartsCandlestick
      data={rows(10)}
      height={400}
      showInfoBar={false}
      visibleBars="all"
      activeIndicators={[]}
      onMarkerHover={hover}
      markers={[
        { date: DAYS[10], kind: 'buy', label: 'OLD' },
        { date: DAYS[11], kind: 'buy', style: 'triangle', markerId: 'b1', color: '#12B76A' },
        { date: DAYS[12], kind: 'buy', style: 'breakout', markerId: 'b2' },
        { date: DAYS[13], kind: 'sell', style: 'triangle', markerId: 's1' },
        { date: DAYS[14], kind: 'buy', style: 'circle', markerId: 'f1' },
      ]}
    />,
  ))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const points = option.series.find((series: any) => series.name === 'K').markPoint.data
  expect(points.find((point: any) => point.name === 'OLD').symbol).toBe('arrow')
  const buy = points.find((point: any) => point.markerId === 'b1')
  expect(buy.symbol).toBe('triangle')
  expect(buy.symbolRotate).toBe(0)
  expect(buy.itemStyle.color).toBe('#12B76A')
  expect(buy.coord[1]).toBe(rows(10)[11].low)
  const breakout = points.find((point: any) => point.markerId === 'b2')
  expect(breakout.symbol).toBe('diamond')
  const sell = points.find((point: any) => point.markerId === 's1')
  expect(sell.symbol).toBe('triangle')
  expect(sell.symbolRotate).toBe(180)
  expect(sell.itemStyle.color).toBe('#12B76A')
  expect(sell.coord[1]).toBe(rows(10)[13].high)
  const fill = points.find((point: any) => point.markerId === 'f1')
  expect(fill.symbol).toBe('circle')
  expect(fill.label.formatter).toBe('B')

  await act(async () => {
    chart.handlers.mouseover?.({
      componentType: 'markPoint',
      data: { markerId: 'b1' },
      event: { offsetX: 12, offsetY: 20 },
    })
  })
  expect(hover).toHaveBeenCalledWith('b1', { x: 12, y: 20 })
  await act(async () => {
    chart.handlers.mouseout?.({ componentType: 'markPoint', data: { markerId: 'b1' } })
  })
  expect(hover).toHaveBeenCalledWith(null)
})

it('形态标签是短字小字号半透明底，不画箭头', async () => {
  await act(async () => root.render(
    <EChartsCandlestick
      data={rows(10)}
      height={400}
      showInfoBar={false}
      visibleBars="all"
      activeIndicators={[]}
      markers={[
        { date: DAYS[10], kind: 'buy', label: '吞没', patternTag: true, above: false },
        { date: DAYS[16], kind: 'sell', label: '暮星', patternTag: true, above: true },
      ]}
    />,
  ))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const points = option.series.find((series: any) => series.name === 'K').markPoint.data
  const bull = points.find((point: any) => point.name === '吞没')
  const bear = points.find((point: any) => point.name === '暮星')
  expect(bull.symbol).toBe('circle')
  expect(bull.symbolSize).toBe(1)
  expect(bull.itemStyle.color).toBe('transparent')
  expect(bull.label.formatter).toBe('吞没')
  expect(bull.label.fontSize).toBeLessThanOrEqual(9)
  expect(bull.label.backgroundColor).toContain('rgba(199,64,64')
  expect(bull.label.position).toBe('bottom')
  expect(bull.coord[1]).toBe(rows(10)[10].low)
  expect(bear.label.color).toBe('#2D9B65')
  expect(bear.label.position).toBe('top')
  expect(bear.coord[1]).toBe(rows(10)[16].high)
  expect(option.yAxis[0].boundaryGap[0]).toBeGreaterThan(0.03)
})

// ================================================================
// 异常叠加线不撑开 Y 轴 (300502.SZ: 现价 337 却有一条「目标 5.00」)
// ================================================================
it('a far-away price line does not stretch the candlestick y-axis', async () => {
  const daily = (base: number): OHLC[] => DAYS.map(date => (
    { date, open: base, high: base + 4, low: base - 4, close: base, volume: 1 }
  ))
  await act(async () => root.render(
    <EChartsCandlestick
      data={daily(337)}
      symbol="300502.SZ"
      priceLines={[
        { value: 5.0, label: '目标 5.00', color: '#8B5CF6' },
        { value: 340.0, label: '支撑 340.00', color: '#3B82F6' },
      ]}
    />,
  ))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const axis = option.yAxis[0]
  // 轴的范围函数必须只用 340, 不被 5.00 拉低。
  // 回调收到的 min/max 是主图全部序列的范围：筹码下标会给出 0..N。
  const resolved = axis.min({ min: 0, max: 1500 })
  const resolvedMax = axis.max({ min: 0, max: 1500 })
  expect(resolved).toBeGreaterThan(300)
  expect(resolvedMax).toBeLessThan(400)
})

it('筹码打开时买卖点仍标在对应蜡烛上，带时刻的日期也能对齐', async () => {
  await act(async () => root.render(
    <EChartsCandlestick
      data={rows(337)}
      height={400}
      showInfoBar={false}
      visibleBars="all"
      activeIndicators={[]}
      priceLines={[{ value: 340, label: '支撑 340.00', color: '#3B82F6' }]}
      chip={{
        width: 72,
        close: 337,
        avgCost: 336,
        bins: [{ price: 330, ratio: 0.4 }, { price: 340, ratio: 0.6 }],
      }}
      markers={[
        { date: `${DAYS[11]}T15:00:00`, kind: 'buy', style: 'triangle', markerId: 'b1', color: '#F04438' },
        { date: DAYS[12], kind: 'sell', style: 'triangle', markerId: 's1', color: '#12B76A' },
      ]}
    />,
  ))
  const option = chart.setOption.mock.calls.at(-1)?.[0] as any
  const points = option.series.find((series: any) => series.name === 'K').markPoint.data
  const buy = points.find((point: any) => point.markerId === 'b1')
  const sell = points.find((point: any) => point.markerId === 's1')
  expect(buy.coord).toEqual([DAYS[11], rows(337)[11].low])
  expect(buy.symbol).toBe('triangle')
  expect(sell.coord).toEqual([DAYS[12], rows(337)[12].high])
  const chip = option.series.find((series: any) => series.name === '筹码')
  expect(chip.data[0][1]).toBe(337)
})

it('exposes the band constant used for the guard', async () => {
  const { KLINE_OVERLAY_BAND } = await import('./EChartsCandlestick')
  expect(KLINE_OVERLAY_BAND).toBe(0.2)
})

it('信息栏把含 HTML 的 date 转义，不产生真实 DOM 元素', async () => {
  const evil = '<img src=x onerror="window.__xss=1">'
  const base = rows(10).slice(0, 5)
  const data = [...base.slice(0, 4), { ...base[4], date: evil }]

  await act(async () => root.render(
    <EChartsCandlestick data={data} symbol="600000" height={400} visibleBars="all" />,
  ))

  // 初始信息栏 (initialHTML)
  expect(host.querySelector('img')).toBeNull()
  expect(host.innerHTML).toContain('&lt;img')

  // 悬停信息栏 (getInfoBarHTML → innerHTML)
  const surface = host.firstElementChild as HTMLElement
  await act(async () => { surface.dispatchEvent(new MouseEvent('mouseenter')) })
  await hoverCandle(4)
  expect(host.querySelector('img')).toBeNull()
  expect(host.innerHTML).toContain('&lt;img')
  expect((window as unknown as { __xss?: unknown }).__xss).toBeUndefined()
})

it('信息栏 date 缺失时按空串处理，不因 escapeHtml 抛错', async () => {
  const base = rows(10).slice(0, 2)
  const data = [base[0], { ...base[1], date: null as unknown as string }]

  await act(async () => root.render(
    <EChartsCandlestick data={data} symbol="600000" height={400} visibleBars="all" />,
  ))

  expect(host.textContent).toContain('10.00')
  expect(host.textContent).not.toContain('null')
})
