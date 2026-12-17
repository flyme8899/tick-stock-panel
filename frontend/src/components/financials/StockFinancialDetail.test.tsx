// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { StockFinancialDetail } from './StockFinancialDetail'

const harness = vi.hoisted(() => ({
  metrics: [] as Record<string, unknown>[],
}))

vi.mock('@/lib/useFinancials', () => {
  const empty = () => ({ data: { data: [] }, isLoading: false })
  return {
    useFinancialMetrics: () => ({ data: { data: harness.metrics }, isLoading: false }),
    useFinancialIncome: empty,
    useFinancialBalanceSheet: empty,
    useFinancialCashFlow: empty,
    useFinancialShares: empty,
  }
})

// 图表依赖 echarts/canvas, 这里只验证核心指标密表的格式化
vi.mock('./FinancialMetricsCharts', () => ({
  FinancialMetricsCharts: () => null,
}))

const OCF_LABEL = '经营现金/营收'

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
})

function renderMetrics(row: Record<string, unknown>) {
  harness.metrics = [{ period_end: '2026-09-30', announce_date: '2026-10-30', ...row }]
  act(() => root.render(<StockFinancialDetail symbol="600519.SH" name="测试股票" />))
}

function rowOf(label: string): HTMLElement {
  const labelEl = Array.from(host.querySelectorAll('span')).find(el => el.textContent === label)
  if (!labelEl?.parentElement) throw new Error(`找不到指标行: ${label}`)
  return labelEl.parentElement
}

function valueOf(label: string): string {
  return rowOf(label).querySelectorAll('span')[1]?.textContent ?? ''
}

describe('StockFinancialDetail 核心指标单位', () => {
  it('operating_cash_to_revenue 按倍率转百分比: 1.0037 → 100.37% (不再显示 1.00%)', () => {
    renderMetrics({ operating_cash_to_revenue: 1.0037 })
    expect(valueOf(OCF_LABEL)).toBe('100.37%')
    expect(rowOf(OCF_LABEL).textContent).not.toContain('1.00%')
  })

  it('operating_cash_to_revenue 倍率边界: 0.8 / 负数 / 0', () => {
    for (const [input, expected] of [
      [0.8, '80.00%'],
      [-0.05, '-5.00%'],
      [0, '0.00%'],
    ] as const) {
      renderMetrics({ operating_cash_to_revenue: input })
      expect(valueOf(OCF_LABEL), `operating_cash_to_revenue=${input}`).toBe(expected)
    }
  })

  it('operating_cash_to_revenue 缺失 / 非有限值显示占位符 —', () => {
    for (const input of [null, undefined, Number.NaN, Number.POSITIVE_INFINITY]) {
      renderMetrics({ operating_cash_to_revenue: input })
      expect(valueOf(OCF_LABEL), `operating_cash_to_revenue=${String(input)}`).toBe('—')
    }
  })

  it('operating_cash_to_revenue 行文案含倍率说明与口径警示, 不把净现比当定义', () => {
    renderMetrics({ operating_cash_to_revenue: 1.0037 })
    const row = rowOf(OCF_LABEL)
    expect(row.title).toContain('倍率')
    expect(row.title).toContain('0.8 表示 80%')
    expect(row.title).toContain('中位约 1.00')
    expect(row.title).toContain('请勿直接当作净现比使用')
    expect(row.title).not.toContain('不是销售收现率')
  })

  it('百分点字段保持原样, 不乘 100', () => {
    renderMetrics({
      roe: 12.34,
      roe_diluted: 11.1,
      roa: 6.5,
      gross_margin: 45.6,
      net_margin: 12.3,
      debt_to_asset_ratio: 55.5,
      revenue_yoy: -5.2,
      net_income_yoy: 0,
    })
    expect(valueOf('净资产收益率 ROE')).toBe('12.34%')
    expect(valueOf('稀释 ROE')).toBe('11.10%')
    expect(valueOf('总资产收益率 ROA')).toBe('6.50%')
    expect(valueOf('销售毛利率')).toBe('45.60%')
    expect(valueOf('销售净利率')).toBe('12.30%')
    expect(valueOf('资产负债率')).toBe('55.50%')
    expect(valueOf('营业收入同比增长')).toBe('-5.20%')
    expect(valueOf('净利润同比增长')).toBe('0.00%')
  })

  it('百分点字段缺失 / 非有限值也显示占位符 —', () => {
    renderMetrics({ roe: null, gross_margin: Number.NaN, net_margin: undefined })
    expect(valueOf('净资产收益率 ROE')).toBe('—')
    expect(valueOf('销售毛利率')).toBe('—')
    expect(valueOf('销售净利率')).toBe('—')
  })

  it('每股指标与普通数值列不受百分比格式化影响', () => {
    renderMetrics({
      eps_basic: 2.5,
      eps_diluted: 2.4,
      bps: 10.25,
      ocfps: 1.2,
      inventory_turnover: 3.456,
    })
    expect(valueOf('基本每股收益 EPS')).toBe('2.50')
    expect(valueOf('稀释每股收益 EPS')).toBe('2.40')
    expect(valueOf('每股净资产 BPS')).toBe('10.25')
    expect(valueOf('每股经营现金流')).toBe('1.20')
    expect(valueOf('存货周转率')).toBe('3.46')
  })
})
