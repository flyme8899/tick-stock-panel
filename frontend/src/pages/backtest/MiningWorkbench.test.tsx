// @vitest-environment jsdom
/**
 * 挖掘工作台遥测区回归：后端 MiningTelemetry 从未提供 cache_hits / fold_reuses
 * (历史遗留死字段)，页面不得再渲染永远显示 — 的「缓存命中」「Fold 复用」占位卡。
 */
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MiningWorkbench } from './MiningWorkbench'

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })

const taskState = vi.hoisted(() => ({ current: null as any }))

vi.mock('@/lib/miningTask', () => ({
  useMiningTask: () => taskState.current,
  attachMiningRun: vi.fn(),
  tryReconnectMining: vi.fn(),
  startMining: vi.fn(),
  cancelMining: vi.fn(),
}))

vi.mock('@/lib/useSharedQueries', () => ({
  usePreferences: () => ({ data: { realtime_quotes_enabled: false } }),
}))

vi.mock('@/lib/useSharedMutations', () => ({
  useToggleRealtimeQuotes: () => ({ isPending: false, mutateAsync: vi.fn() }),
}))

vi.mock('@/lib/useDialogBackdrop', () => ({
  useDialogBackdrop: () => ({}),
}))

vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

vi.mock('@/lib/api', () => ({
  api: {
    factorColumns: vi.fn(async () => ({ columns: [] })),
    strategyList: vi.fn(async () => ({ strategies: [] })),
    miningRuns: vi.fn(async () => ({ items: [] })),
    miningAvailability: vi.fn(async () => ({
      eligible: true,
      trading_bars: 300,
      required_bars: 219,
      outer_folds: 1,
      required_outer_folds: 1,
      deficit_bars: 0,
      suggested_start: null,
      suggested_backfill_value: null,
      suggested_backfill_unit: null,
    })),
    regimeLatest: vi.fn(async () => ({ row: {} })),
    miningConfig: vi.fn(async () => null),
    miningPromote: vi.fn(),
    miningPublish: vi.fn(),
    updateMiningConfig: vi.fn(),
  },
}))

vi.mock('./charts/FactorCorrelationHeatmap', () => ({
  FactorCorrelationHeatmap: () => null,
}))
vi.mock('./charts/MiningOosChart', () => ({ MiningOosChart: () => null }))
vi.mock('./charts/RegimeComparisonChart', () => ({
  RegimeComparisonChart: () => null,
}))

const fixtureResult = {
  run_id: 'run-1',
  methodology_version: 'factor_v2',
  algorithm_version: 'v1',
  data_as_of: '2026-12-18',
  request_summary: null,
  summary: {
    factor_count: 1,
    selected_factor_count: 1,
    candidate_count: 0,
    valid_fold_count: 1,
    skipped_fold_count: 0,
    confidence: 'low',
    budget_exhausted: false,
    elapsed_ms: 1234,
    peak_rss_bytes: 1024 * 1024,
  },
  factors: [],
  correlation: { labels: [], matrix: [], pair_counts: [], threshold: 0.75 },
  regimes: [],
  candidates: [],
  folds: [],
  telemetry: {
    elapsed_ms: 1234,
    peak_rss_bytes: 2 * 1024 * 1024,
    panel_scans: 1,
    matrix_bytes: 4096,
    serialized_result_bytes: 2048,
    phase_ms: { search: 100 },
  },
}

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  taskState.current = {
    runId: 'run-1',
    isPending: false,
    cancelling: false,
    reconnecting: false,
    run: { run_id: 'run-1', status: 'succeeded', request: {} },
    progress: null,
    result: fixtureResult,
    previousResult: null,
    error: null,
  }
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(() => {
  act(() => root.unmount())
  container.remove()
})

async function mountAndFlush() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  })
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/factors']}>
          <MiningWorkbench />
        </MemoryRouter>
      </QueryClientProvider>,
    )
  })
  for (let i = 0; i < 8; i += 1) {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  }
}

describe('MiningWorkbench telemetry', () => {
  it('renders only backend-backed telemetry cards and no dead cache/fold placeholders', async () => {
    await mountAndFlush()
    const text = container.textContent ?? ''
    expect(text).toContain('性能与复用')
    for (const label of ['总耗时', '峰值 RSS', '面板扫描', '矩阵字节', 'IPC 结果']) {
      expect(text).toContain(label)
    }
    // 后端不存在这两个计数器，旧前端死字段不再渲染成永久 — 的占位卡
    expect(text).not.toContain('缓存命中')
    expect(text).not.toContain('Fold 复用')
  })
})
