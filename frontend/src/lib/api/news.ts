// Batch 3A: 按域拆分自 src/lib/api.ts（保持对外导出与行为不变）

import { COMPUTE_REQUEST_TIMEOUT_MS, HOT_EVENTS_TIMEOUT_MS, request } from './core'

export interface NewsCandidate {
  kind: 'stock' | 'sector' | 'etf'
  key: string
  name: string
  score: number
  story_count: number
  effective_mentions: number
  sources: string[]
  growth: number
  baseline_effective: number
  fund_flow?: {
    main_net_5d?: number | null
    sector_net_inflow_rank?: number | null
    sector_net_inflow?: number | null
    sector_name?: string | null
  } | null
}

export interface NewsHotStock {
  key: string
  name: string
  mentions: number
  direction?: '利好' | '利空' | string
}

/** 资讯没点名个股时，按申万行业推导出的候选个股。和点名个股分开，不进打分和推送。 */
export interface NewsHotSectorStock {
  key: string
  name: string
  source: 'sector'
  /** 推导所用的申万行业或主题名 */
  sector: string
  /** industry3 申万三级 / industry1 申万一级 / theme 主题词 */
  sector_kind: 'industry3' | 'industry1' | 'theme' | string
  /** 0~1。行业关键词 0.9，一级行业 0.7，主题词 0.4 */
  confidence: number
}

export interface NewsHotSectorMapping {
  name: string
  kind: 'industry3' | 'industry1' | 'theme' | string
  confidence: number
  /** 命中理由，如「行业关键词:光伏」 */
  why: string
}

export interface NewsHotConfirmation {
  label: string
  session?: string | null
  live?: boolean
  score?: number
  abnormal?: boolean
  strength: '强' | '中' | '弱' | '无' | string
  persistence: '持续' | '短暂' | '无' | string
  phase?: 'auction' | 'intraday' | 'session' | string
  lagged?: boolean
  /** 收盘后或隔夜消息还没有盘面。为真时不扣分，开盘后再验证。 */
  pending?: boolean
  /**
   * 可验证性状态（单一来源）。与 `score`/`strength` 并存，后者值域未变。
   *   unverifiable 无标可验 —— 事件没有 A 股标的，盘面无从验证（不是「盘面不认」）
   *   unconfirmed  验证未兑现 —— 有观测但没兑现（真负样本）
   *   pending      待开盘验证
   *   scored       已计分
   * 用它分流，不要再用 `score === 0` 猜：0 分里既有「无标」也有「未兑现」，是异质簇。
   */
  state?: 'unverifiable' | 'unconfirmed' | 'pending' | 'scored' | string
  horizon?: '主线' | '一日游' | '' | string
  detail?: {
    excess_pct?: number | null
    breadth?: number | null
    limit_count?: number
    vol_ratio?: number | null
    main_net?: number | null
    sector_net_inflow?: number | null
    windows?: number
    windows_hit?: number
    pre_return?: number | null
    auction_open_pct?: number | null
    auction_vol_ratio?: number | null
    high_open_breadth?: number | null
    window_5?: number | null
    window_15?: number | null
    window_30?: number | null
    share?: number | null
  }
}

export interface NewsHotMapping {
  name: string
  kind: string
  direction: '利好' | '利空' | string
}

export interface NewsHotEvent {
  key: string
  name: string
  category?: string
  direction?: '利好' | '利空' | string
  relevance?: number
  concepts: string[]
  mapping?: NewsHotMapping[]
  headline: string
  headlines?: string[]
  subtitle?: string
  /** 要点来源。model 是模型所写，fallback 是从正文抽出的句子。没有要点时不返回。 */
  subtitle_source?: 'model' | 'fallback'
  mentions: number
  red_count?: number
  source_count: number
  first_seen: string
  heat: number
  importance?: string
  score?: number
  breakdown?: {
    importance: number
    confirmation?: number
    mapping: number
    freshness: number
    heat: number
  }
  confirmation?: NewsHotConfirmation
  stocks: NewsHotStock[]
  etfs?: NewsHotStock[]
  /** 板块推导的候选个股。只在 stocks 为空时返回。 */
  sector_stocks?: NewsHotSectorStock[]
  sector_mapping?: NewsHotSectorMapping
  /** direct 资讯点名，sector 板块推导，空串表示都没有。旧快照可能不带。 */
  stock_source?: 'direct' | 'sector' | ''
  /** A 股相关度：高 资讯点名个股；中 有概念、ETF 或行业映射；无 都没有。只用于展示分组。 */
  a_share_relevance?: '高' | '中' | '无'
  /** main 主列表；reference 海外/宏观参考。 */
  display_group?: 'main' | 'reference'
  /** 妙想权威稿摘要。没有补全时不返回。 */
  summary?: string
  /** 妙想权威来源。没有补全时不返回。 */
  sources?: NewsMxSource[]
}

export interface NewsMxSource {
  title: string
  source: string
  url: string
  authority: string
  date: string
}

export interface NewsMxHotStatus {
  enabled: boolean
  locked: boolean
  configured: boolean
  budget: number
  used: number
  summary: string
}

export interface NewsHotResponse {
  kind: string
  window_hours: number
  baseline_days: number
  candidates: NewsCandidate[]
  events?: NewsHotEvent[]
  /** A 股相关度为「无」的事件，页面单独放在「海外/宏观参考」。 */
  reference_events?: NewsHotEvent[]
  reference_group?: string | null
  hint?: string | null
  fallback?: boolean
  as_of?: string | null
  trading_day?: string | null
  updated_at?: string | null
  computed_at?: string | null
  status?: 'ready' | 'computing' | 'stale' | string | null
}

export interface NewsMessage {
  source: string
  source_label: string
  published_at: string
  author: string
  title: string
  excerpt: string
  url: string
  level: string
  red?: boolean
}

export interface NewsSourceHealth {
  id: string
  label: string
  enabled: boolean
  configured: boolean
  locked: boolean
  auth_state: string
  last_ok_at: string | null
  last_error: string
  items_ingested: number
  /** 最近一轮写入研报表的篇数。只有跑过的来源才有。 */
  last_inserted?: number | null
}

export interface NewsHealth {
  sources: NewsSourceHealth[]
  as_of: string
}

export interface NewsPushType {
  id: 'hot' | 'abnormal' | 't_trade' | 'hot_verified' | 'abnormal_verified'
  label: string
  enabled: boolean
  saved: boolean
  locked: boolean
  summary: string
}

export interface NewsPushStatus {
  configured: boolean
  master_enabled: boolean
  master_saved: boolean
  master_locked: boolean
  types: NewsPushType[]
}

/** 盘后复盘板的一行主题。`strength` 是笔记作者手写的强弱，原样展示，不是买卖信号。 */
export interface NewsThemeRow {
  theme: string
  strength: string
  day: string
  published_at: string
  source: string
  title: string
  url: string
  /** 强势板块段落里 ① 要点的摘录。散文没有要点时为空。 */
  summary: string
  /** table 表格 / prose 笔记 / mixed 同一主题两边都有。 */
  source_kind: 'table' | 'prose' | 'mixed' | string
}

export interface NewsThemeBoard {
  days: number
  /** 所选时间窗内的复盘候选篇数（标题含复盘笔记、正文含强势板块或 Markdown 表）。 */
  posts: number
  /** 含 Markdown 主题表的帖子数。散文帖子不计入。 */
  posts_with_table: number
  /** 抽出至少一条主题的帖子数（表格或散文）。 */
  posts_parsed: number
  rows: NewsThemeRow[]
  note: string
  error?: string
}

export interface PickerSourceItem {
  id: string
  name: string
  description: string
  mentions?: number
  source_count?: number
  red_count?: number
  updated_at?: string | null
  first_seen?: string | null
  concepts?: string[]
  headline?: string | null
  subtitle?: string
  category?: string
  direction?: string
  importance?: string
  confirmation?: {
    strength?: string
    persistence?: string
    label?: string
    live?: boolean
    phase?: string
    lagged?: boolean
    pending?: boolean
    horizon?: string
  } | null
  mapped_stocks?: string[]
  /** 真实可选股数(与实跑同一把尺: 已截断、已过滤基金)。0 表示选不出任何个股；
   *  null/缺失 表示**未知**(维表未同步)——这时仍可勾选, 只是范围按资讯提及个股算。 */
  selectable_count?: number | null
  /** 该事件的概念总数。 */
  concept_total?: number
  /** 映射广度：usable=有区分度 / broad=命中过宽板块 / none=选不出股 / null=未知。 */
  mapping_breadth?: 'usable' | 'broad' | 'none' | string | null
  /** 选不出股时的原因(区分维表未同步/事件无映射/代码对不上)。 */
  selectable_note?: string | null
  /** selectable_count 是否被 30 只上限截断(截断时 N 是「至少」不是「约」)。 */
  selectable_capped?: boolean
  validation_status?: 'reverse' | 'retired' | 'unverified' | 'reference_only'
  validation_note?: string
}

export interface PickerSourceGroup {
  id: 'fundamental' | 'hot_events' | 'technical' | 'factor' | 'dsa' | string
  label: string
  items: PickerSourceItem[]
  live?: boolean
  updated_at?: string | null
  as_of?: string | null
  trading_day?: string | null
  fallback?: boolean
  hint?: string | null
  status?: 'ready' | 'computing' | 'stale' | string | null
  computed_at?: string | null
  beta?: boolean
  available?: boolean
  error?: string | null
  empty_hint?: string
  empty_href?: string
  params?: Array<{
    id: string
    label: string
    default?: string | number
    min?: number
    max?: number
    options?: Array<{ id: string; label: string }>
  }>
}

export interface PickerSourcesResponse {
  groups: PickerSourceGroup[]
  industries: string[]
}

export interface PickerRunRequest {
  sources: Array<{ type: string; id: string; params?: { window?: '24h' | '3d'; min_sources?: number } }>
  combine: 'and' | 'or'
  filters: {
    industries?: string[]
    market_cap_min?: number
    market_cap_max?: number
    pe_min?: number
    pe_max?: number
    exclude_st?: boolean
    exclude_financial?: boolean
    max_per_industry?: number
  }
}

export interface PickerRow {
  symbol: string
  name: string
  industry: string
  score: number | null
  strategies: Array<{
    id: string
    name: string
    validation_status?: 'reverse' | 'retired' | 'unverified' | 'reference_only'
    validation_note?: string
  }>
  event: string
  roe: number | null
  profit_yoy: number | null
  pe: number | null
  market_cap: number | null
  change: 'new' | 'kept'
}

export interface PickerRunResponse {
  rows: PickerRow[]
  summary: {
    total: number
    combine: 'and' | 'or'
    combine_label: string
    as_of: string | null
    previous_as_of: string | null
    added: number
    removed: number
    first_snapshot: boolean
    profit_yoy_label: string
    hot_updated_at: string | null
    hot_hint?: string | null
    warnings: string[]
  }
}

export const newsApi = {

  newsHot: (kind: 'all' | 'stock' | 'sector' | 'etf' | 'event' = 'all') =>
    request<NewsHotResponse>(
      `/api/news/hot?kind=${kind}&limit=20`,
      { timeoutMs: HOT_EVENTS_TIMEOUT_MS },
    ),

  newsMessages: (kind: 'stock' | 'sector' | 'etf', key: string) =>
    request<{ kind: string; key: string; items: NewsMessage[] }>(
      `/api/news/messages?kind=${kind}&key=${encodeURIComponent(key)}`,
    ),

  newsEventMessages: (key: string) =>
    request<{ kind: 'event'; key: string; event: NewsHotEvent | null; stocks: NewsHotStock[]; etfs: NewsHotStock[]; items: NewsMessage[] }>(
      `/api/news/messages?kind=event&key=${encodeURIComponent(key)}`,
    ),

  newsHealth: () => request<NewsHealth>('/api/news/health'),

  /** 盘后复盘板：星球复盘笔记里的主题，只读。不接入信号。 */
  newsThemeBoard: (days = 7, limit = 400) =>
    request<NewsThemeBoard>(`/api/news/theme-board?days=${days}&limit=${limit}`),

  newsSetSources: (sources: Record<string, { enabled: boolean }>) =>
    request<NewsHealth & { applied: Record<string, boolean> }>('/api/news/sources', {
      method: 'PUT',
      body: JSON.stringify({ sources }),
    }),

  newsMxHot: () => request<NewsMxHotStatus>('/api/news/mx-hot'),

  newsSetMxHot: (enabled: boolean) =>
    request<NewsMxHotStatus>('/api/news/mx-hot', {
      method: 'PUT',
      body: JSON.stringify({ enabled }),
    }),

  newsPush: () => request<NewsPushStatus>('/api/news/push'),

  newsSetPush: (body: { enabled?: boolean; types?: Record<string, boolean> }) =>
    request<NewsPushStatus>('/api/news/push', {
      method: 'PUT',
      body: JSON.stringify(body),
    }),

  newsPushTest: () =>
    request<{ ok: boolean }>('/api/news/push/test', {
      method: 'POST',
      body: JSON.stringify({ confirm: true }),
    }),
}


export const pickerApi = {

  pickerSources: () => request<PickerSourcesResponse>('/api/picker/sources', {
    timeoutMs: HOT_EVENTS_TIMEOUT_MS,
  }),
  pickerRun: (body: PickerRunRequest) =>
    request<PickerRunResponse>('/api/picker/run', {
      method: 'POST',
      timeoutMs: COMPUTE_REQUEST_TIMEOUT_MS,
      body: JSON.stringify(body),
    }),
  pickerDsaSync: (symbols: string[]) =>
    request<{ ok: boolean; synced: number; failed: string[]; message: string }>('/api/picker/dsa-sync', {
      method: 'POST',
      body: JSON.stringify({ symbols }),
    }),
}
