// Batch 3A: 按域拆分自 src/lib/api.ts（保持对外导出与行为不变）

import type { TradeTBlock } from '@/lib/trade-marks'

// ===== Capabilities =====
export interface CapabilityLimits {
  rpm: number | null
  batch: number | null
  subscribe: number | null
}

export interface CapabilitiesResponse {
  label: string
  capabilities: Record<string, CapabilityLimits>
}

// ===== Kline =====
export interface MinuteKlineRow {
  datetime: string
  /** 分钟开盘价; 部分数据源(stock-sdk 历史日)无真实分钟 open, 为 null */
  open: number | null
  high: number
  low: number
  close: number
  volume: number
  amount: number | null
}

export interface MinuteKlineSession {
  date: string
  prev_close: number | null
  rows: MinuteKlineRow[]
  /** 与日K买卖点同一套做T字段。没有时前端不画。 */
  t_trade?: TradeTBlock
}

export interface PriceLimitInfo {
  rate: number
  limit_up: number | null
  limit_down: number | null
  /** 注册制新股上市初期无涨跌幅窗口内为 true: 不画涨跌停带, y 轴按实际数据自适应 */
  no_limit?: boolean
  source: 'rule' | 'instrument'
}

export interface KlineRow {
  symbol?: string
  date: string
  open: number
  high: number
  low: number
  close: number
  volume?: number
  change_pct?: number
  ma5?: number | null
  ma20?: number | null
  ma60?: number | null
  macd_dif?: number | null
  macd_dea?: number | null
  macd_hist?: number | null
  rsi_14?: number | null
  vol_ratio_5d?: number | null
  [key: string]: any
}

export interface CandleMarker {
  date: string
  side: 'bull' | 'bear' | 'neutral'
  name: string
  patterns: string[]
}

export interface KlineDailyResponse {
  symbol: string
  name?: string
  stock_info?: { name?: string; total_shares?: number; float_shares?: number; ext?: Record<string, unknown> }
  rows: KlineRow[]
  source?: string
  candle_markers?: CandleMarker[]
}

export interface ChipBin {
  price: number
  ratio: number
  profit?: boolean
}

export interface ChipZone {
  low: number
  high: number
  share: number
}

export interface ChipDistribution {
  symbol: string
  date: string
  source: string
  estimate: boolean
  computable: boolean
  close: number | null
  benefit_ratio: number | null
  avg_cost: number | null
  avg_cost_bias: number | null
  cost_90_low: number | null
  cost_90_high: number | null
  concentration_90: number | null
  cost_70_low: number | null
  cost_70_high: number | null
  concentration_70: number | null
  accuracy: number | null
  bins: ChipBin[]
  trapped_zones: ChipZone[]
}

export interface CandlePatternInfo {
  id: string
  name: string
  talib: string
  bias: 'bull' | 'bear' | 'both' | 'neutral'
  sides: Array<'bull' | 'bear'>
  builtin: boolean
  available: boolean
  column: string
}

export interface CandlePatternCatalog {
  engine: string
  patterns: CandlePatternInfo[]
}

export interface CandlePatternMatch {
  symbols: string[]
  as_of: string | null
  engine: string
  count: number
  pattern: string
  side: string
  within?: number
}

export interface KlineDailyLatestResponse {
  symbol: string
  row: KlineRow | null
  source: 'live' | 'none'
}
