// Batch 3A: 按域拆分自 src/lib/api.ts（保持对外导出与行为不变）

import { request } from './core'

export interface FundFlowIntradayItem {
  code: string
  name?: string | null
  /**
   * 单位元。`source=akshare_em_rank` 时是东财今日主力净流入；
   * `source=akshare_ths` 时是同花顺即时净额（流入减流出）。
   * 缺失的代码不会出现在 items 里。
   */
  main_net: number | null
  /** 东财超大单净流入，元。同花顺备用快照为空。 */
  super_net?: number | null
  /** 东财大单净流入，元。同花顺备用快照为空。 */
  large_net?: number | null
  /** 东财中单净流入，元。同花顺备用快照为空。 */
  medium_net?: number | null
  /** 东财小单净流入，元。同花顺备用快照为空。 */
  small_net?: number | null
  /** `akshare_em_rank` 或 `akshare_ths`。 */
  source?: string | null
}

export interface FundFlowIntraday {
  trade_date: string | null
  captured_at: string | null
  /** 这一份快照的来源。和 items 里的 source 相同。没有快照时为空。 */
  source: string | null
  items: FundFlowIntradayItem[]
}

export interface FundFlowAmountRow {
  trade_date?: string | null
  name?: string | null
  symbol?: string | null
  code?: string | null
  net_inflow?: number | null
  rank?: number | null
  main_net?: number | null
  large_net?: number | null
  super_net?: number | null
  ff_main_net_5d?: number | null
  market?: string | null
  margin_balance?: number | null
  short_balance?: number | null
  net_flow?: number | null
  shares?: number | null
  prev_shares?: number | null
  share_change?: number | null
  /** 相对前 1 / 5 / 20 份落盘的份额差，已折算到当前份额口径。不足时为 null。 */
  change_1d?: number | null
  change_5d?: number | null
  change_20d?: number | null
  broad?: string | null
  /** 交易所短简称。看板名称用扩位全称，短简称缺了就空着。 */
  short_name?: string | null
  /** 份额差 × 当日收盘价，单位亿元。复权跳变或中间缺交易日时为空。 */
  net_inflow_1d?: number | null
  /** 最近 5 个相邻交易日净流入合计，单位亿元。窗口里有空日则为空。 */
  net_inflow_5d?: number | null
  /** 最近 20 个相邻交易日净流入合计，单位亿元。窗口里有空日则为空。 */
  net_inflow_20d?: number | null
  /** ETF领航者当日净流入，单位亿元。对不上稿件时为空。 */
  flow_net?: number | null
  /** ETF领航者 5 日净流入，单位亿元。 */
  flow_net_5d?: number | null
  /** ETF领航者 20 日净流入，单位亿元。 */
  flow_net_20d?: number | null
  /** 推算的 1 日净流入与领航者相差超过 20%。 */
  flow_diverged?: boolean
}

export interface FundFlowStockBlock {
  trade_date: string | null
  snapshot?: string | null
  captured_at?: string | null
  /** 收盘后采用的当天盘中快照是「收盘前」定格，不是实时。 */
  stale_after_close?: boolean
  source?: string | null
  partial?: boolean
  note?: string | null
  items: FundFlowAmountRow[]
  inflow?: FundFlowAmountRow[]
  outflow?: FundFlowAmountRow[]
}

export interface FundFlowSectorBlock {
  trade_date: string | null
  snapshot: string | null
  items: FundFlowAmountRow[]
  inflow?: FundFlowAmountRow[]
  outflow?: FundFlowAmountRow[]
}

export interface FundFlowMarginDay {
  trade_date: string
  margin_balance: number | null
  short_balance?: number | null
  coverage?: string
  label?: string
  sse_margin_balance?: number | null
  szse_margin_balance?: number | null
}

export interface FundFlowBoard {
  industry: FundFlowSectorBlock
  concept: FundFlowSectorBlock
  stocks_today: FundFlowStockBlock
  stocks_5d: FundFlowStockBlock
  margin: { items: FundFlowAmountRow[]; days?: FundFlowMarginDay[] }
  southbound: { items: FundFlowAmountRow[] }
  etf_shares: {
    trade_date: string | null
    prev_trade_date: string | null
    /** 变化窗口（落盘份数）。当前为 1 / 5 / 20。 */
    windows?: number[]
    /** 每个窗口的基准交易日，键是窗口天数的字符串。 */
    baselines?: Record<string, string | null>
    items: FundFlowAmountRow[]
  }
}

export const fundFlowApi = {

  fundFlowBoard: () => request<FundFlowBoard>('/api/fund-flow/board'),
  fundFlowIntraday: (symbols: string[]) => {
    const q = new URLSearchParams()
    if (symbols.length > 0) q.set('symbols', symbols.join(','))
    const qs = q.toString()
    return request<FundFlowIntraday>(`/api/fund-flow/intraday${qs ? `?${qs}` : ''}`)
  },
}
