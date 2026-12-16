// Batch 3A: 按域拆分自 src/lib/api.ts（保持对外导出与行为不变）

import { request, requestRaw } from './core'

// ===== 大盘复盘 =====
export interface AiReviewReport {
  id: string
  as_of: string
  focus?: string
  content: string
  summary?: string
  emotion_score?: number | null
  emotion_label?: string
  created_at: string
}

// ===== 龙虎榜 (fuyao 专有, 复盘页) =====
export interface DragonTigerStockItem {
  thscode: string
  ticker?: string | null
  name?: string | null
  change?: number | null      // 当日涨跌幅 (小数制)
  net_value?: number | null   // 龙虎榜净买入 (元)
  net_rate?: number | null    // 净买占比 (小数制)
  buy_value?: number | null   // 买入额 (元)
  sell_value?: number | null  // 卖出额 (元)
  hot_rank?: number | null    // 同花顺人气排名 (小=靠前)
  range_days?: number | null  // 1=当日榜 3=3日榜
  hot_money_net_value?: number | null
  hot_money_item_net_value?: number | null  // 游资榜 rows 专用: 该席位在该股的净买入
  org_net_value?: number | null
  org_net_rate?: number | null
  org_buy_num?: number | null
  org_sell_num?: number | null
  concept_list?: { name?: string }[] | null
}

export interface DragonTigerHotMoney {
  name?: string | null
  buying?: number | null                    // 席位合计净买入 (元)
  rows?: DragonTigerStockItem[] | null      // 关联股票 (字段同 stock item)
}

export interface DragonTigerPayload {
  state: 'ok' | 'fallback_prev' | 'source_unavailable' | 'no_data'
  requested_date?: string | null
  trade_date?: string | null
  message?: string
  all?: { trade_date?: string | null; stock_count?: number | null; count?: number | null; stock_items?: DragonTigerStockItem[] }
  org?: { trade_date?: string | null; stock_count?: number | null; count?: number | null; stock_items?: DragonTigerStockItem[] }
  hot_money?: { trade_date?: string | null; count?: number | null; hot_money_items?: DragonTigerHotMoney[] }
}

// ===== 盘前风向标 (fuyao 专有, 复盘页) =====
export interface AuctionBenchmarkItem {
  thscode: string
  ticker?: string | null
  name?: string | null
  auction_pct?: number | null   // 竞价涨跌幅 (百分数原值, 如 9.97 = +9.97%)
  tags?: string[]               // 同花顺概念标签
  day0_oc?: number | null       // 当日开盘买→收盘卖 (小数制, 服务端由本地日K enrich)
  day0_pct?: number | null      // 当日全天涨跌幅 (小数制)
  d1_pct?: number | null        // 次日收盘→收盘 (小数制; 最新交易日无次日为 null)
}

export interface AuctionBenchmarkPayload {
  state: 'ok' | 'fallback_prev' | 'source_unavailable' | 'no_data'
  requested_date?: string | null
  trade_date?: string | null
  count?: number
  message?: string
  items?: AuctionBenchmarkItem[]
}

// ===== 全市场竞价扫描 (交易日 09:25 落盘) =====
export interface AuctionScanItem {
  symbol: string
  ticker?: string | null
  name?: string | null
  gap?: number | null            // 高开幅度, 小数制 (0.05 = 5%)
  vol_ratio?: number | null
  auction_volume?: number | null // 竞价量, 手
  auction_amount?: number | null // 竞价额, 元
}

export interface AuctionScanPayload {
  state: 'ok' | 'no_data'
  trade_date?: string | null
  scanned_at?: string | null
  server_ts?: number | null
  scanned_count?: number | null
  volume_basis?: string | null
  min_gap?: number | null
  min_vol_ratio?: number | null
  dates?: string[]
  items?: AuctionScanItem[]
  message?: string
}

// ===== XTick 历史竞价补充（不进入主行情） =====
export interface XtickSupplementStatus {
  source: 'xtick'
  dataset: 'bidhistory'
  role: 'supplement'
  live: false
  enabled: boolean
  credential_configured: boolean
  allow_all: boolean
  affects_scoring: false
  affects_risk: false
  affects_triggers: false
  primary_source_unchanged: true
  auth_note?: string
  quota_note?: string
}

export interface XtickBidHistoryRow {
  type?: number | null
  code?: string | null
  symbol?: string | null
  seq?: number | null
  time_ms?: number | null
  time_bj?: string | null
  time_calendar_date?: string | null
  time_matches_trade_date?: boolean
  time_is_midnight?: boolean
  price?: number | null
  prev_close?: number | null
  jjzf_percent?: number | null
  jjl?: number | null
  jje?: number | null
  nol?: number | null
  noe?: number | null
  trend?: number | null
  trend_label?: string | null
  amount_identity?: { jj?: string; unmatched?: string }
}

export interface XtickBidHistoryPayload {
  source: 'xtick'
  dataset: 'bidhistory'
  role: 'supplement'
  live: false
  affects_scoring: false
  affects_risk: false
  affects_triggers: false
  primary_source_unchanged: true
  state: 'ok' | 'missing' | 'disabled' | 'missing_credential' | 'not_ready' | 'invalid_request' | 'rate_limited' | 'error'
  code?: string
  trade_date?: string
  seq_requested?: string | null
  seq_doc?: {
    conflict?: boolean
    adopted_label?: string | null
    range_text?: string
    description_head?: string
    description_tail?: string
  }
  freshness?: string
  as_of?: string
  fetched_at?: string | null
  cache?: string
  rows?: XtickBidHistoryRow[]
  row_count?: number
  message?: string
  warnings?: string[]
  unit_note?: string
  error?: { kind?: string; message?: string; http_status?: number } | null
}

export const reviewApi = {

  // ===== 大盘复盘 =====
  reviewReportsList: () =>
    request<{ reports: AiReviewReport[] }>('/api/market-recap/reports'),

  /** 龙虎榜三榜 (fuyao 专有; 历史日按服务端缓存, 当日未发布自动回退上一期) */
  dragonTiger: (date?: string) =>
    request<DragonTigerPayload>(
      `/api/market-recap/dragon-tiger${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  /** 盘前风向标 (fuyao 专有; 同花顺竞价筛选名单, 含当日/次日真实收益) */
  auctionBenchmark: (date?: string) =>
    request<AuctionBenchmarkPayload>(
      `/api/market-recap/auction-benchmark${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  /** 全市场竞价扫描 (只读已落盘 JSON; 当日没有文件时 state=no_data) */
  auctionScan: (date?: string) =>
    request<AuctionScanPayload>(
      `/api/auction-scan${date ? `?date=${encodeURIComponent(date)}` : ''}`,
    ),

  /** XTick 补充源开关。不访问上游。 */
  xtickSupplementStatus: () =>
    request<XtickSupplementStatus>('/api/xtick-supplement/status', { quiet: true }),

  /** 手动查询一个交易日的 XTick 历史竞价终态。失败不弹全局 toast。 */
  xtickBidHistory: (q: { code: string; tradeDate: string; seq?: string }) => {
    const params = new URLSearchParams({ code: q.code, trade_date: q.tradeDate })
    if (q.seq === '0' || q.seq === '1') params.set('seq', q.seq)
    return request<XtickBidHistoryPayload>(
      `/api/xtick-supplement/bidhistory?${params.toString()}`,
      { quiet: true },
    )
  },

  reviewReportSave: (r: {
    as_of: string; focus?: string; content: string
    summary?: string; emotion_score?: number | null; emotion_label?: string
    push?: boolean
  }) =>
    request<{ ok: boolean; report: AiReviewReport }>('/api/market-recap/reports', {
      method: 'POST', body: JSON.stringify(r),
    }),

  reviewReportDelete: (reportId: string) =>
    request<{ ok: boolean }>(`/api/market-recap/reports/${encodeURIComponent(reportId)}`, { method: 'DELETE' }),

  /**
   * AI 大盘复盘 — 流式调用(NDJSON,与个股/财务分析同协议)。
   * meta 里带 as_of / emotion_score / emotion_label / summary,供前端先渲染信号灯。
   */
  async *reviewStream(asOf?: string, focus?: string): AsyncGenerator<{
    type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
    as_of?: string
    emotion_score?: number
    emotion_label?: string
    summary?: string
    content?: string
    message?: string
  }> {
    // 流式 AI 响应：不设整体超时（与拆分前一致），错误统一由请求层 toast + ApiError 处理
    const res = await requestRaw('/api/market-recap/analyze', {
      method: 'POST',
      timeoutMs: null,
      body: JSON.stringify({ as_of: asOf ?? null, focus: focus ?? '' }),
    })
    if (!res.body) throw new Error('响应无 body')

    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buf = ''
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true })
      const lines = buf.split('\n')
      buf = lines.pop() ?? ''
      for (const line of lines) {
        const s = line.trim()
        if (!s) continue
        try { yield JSON.parse(s) } catch { /* ignore */ }
      }
    }
    if (buf.trim()) {
      try { yield JSON.parse(buf.trim()) } catch { /* ignore */ }
    }
  },

  /** AI 概念轮动分析 — 流式 NDJSON。 */
  async *rotationAnalyzeStream(days: number, focus?: string, kind?: 'concept' | 'industry', level?: number): AsyncGenerator<{
    type: 'meta' | 'delta' | 'error' | 'done' | 'ping'
    days?: number
    summary?: string
    content?: string
    message?: string
  }> {
    // 流式 AI 响应：不设整体超时（与拆分前一致），错误统一由请求层 toast + ApiError 处理
    const res = await requestRaw('/api/rps/rotation-analyze', {
      method: 'POST',
      timeoutMs: null,
      body: JSON.stringify({ days, focus: focus ?? '', kind: kind ?? 'concept', level: level ?? null }),
    })
    if (!res.body) throw new Error('响应无 body')

    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buf = ''
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true })
      const lines = buf.split('\n')
      buf = lines.pop() ?? ''
      for (const line of lines) {
        const s = line.trim()
        if (!s) continue
        try { yield JSON.parse(s) } catch { /* ignore */ }
      }
    }
    if (buf.trim()) {
      try { yield JSON.parse(buf.trim()) } catch { /* ignore */ }
    }
  },
}
