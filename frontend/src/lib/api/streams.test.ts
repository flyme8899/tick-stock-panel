import { beforeEach, describe, expect, it, vi } from 'vitest'

const core = vi.hoisted(() => ({
  request: vi.fn(),
  requestRaw: vi.fn(),
}))

vi.mock('./core', () => core)

import { financialsApi } from './financials'
import { stockAnalysisApi } from './stockAnalysis'
import { reviewApi } from './review'
import { strategyEngineApi } from './strategy'

function streamOf(chunks: string[]) {
  const encoder = new TextEncoder()
  let index = 0
  return {
    body: {
      getReader: () => ({
        read: async () => index < chunks.length
          ? { done: false, value: encoder.encode(chunks[index++]) }
          : { done: true, value: undefined },
      }),
    },
  }
}

async function collect<T>(gen: AsyncIterable<T>): Promise<T[]> {
  const out: T[] = []
  for await (const item of gen) out.push(item)
  return out
}

const chunks = [
  '{"type":"meta","symbol":"600519"}\n{"type":"del',
  'ta","content":"hi"}\nnot-json\n{"type":"done"}\n',
]
const expectedEvents = [
  { type: 'meta', symbol: '600519' },
  { type: 'delta', content: 'hi' },
  { type: 'done' },
]

const cases: Array<{ name: string; run: () => AsyncIterable<any>; path: string; body: any }> = [
  {
    name: 'financialAnalyzeStream',
    run: () => financialsApi.financialAnalyzeStream('600519', '财务'),
    path: '/api/financials/analyze',
    body: { symbol: '600519', focus: '财务' },
  },
  {
    name: 'stockAnalyzeStream',
    run: () => stockAnalysisApi.stockAnalyzeStream('600519', '个股'),
    path: '/api/stock-analysis/analyze',
    body: { symbol: '600519', focus: '个股' },
  },
  {
    name: 'reviewStream',
    run: () => reviewApi.reviewStream('2026-01-05', '大盘'),
    path: '/api/market-recap/analyze',
    body: { as_of: '2026-01-05', focus: '大盘' },
  },
  {
    name: 'rotationAnalyzeStream',
    run: () => reviewApi.rotationAnalyzeStream(5, '轮动', 'concept', 2),
    path: '/api/rps/rotation-analyze',
    body: { days: 5, focus: '轮动', kind: 'concept', level: 2 },
  },
  {
    name: 'strategyBuildStream',
    run: () => strategyEngineApi.strategyBuildStream(1, { name: 'x' }),
    path: '/api/strategies/build/stream',
    body: { step: 1, name: 'x' },
  },
]

beforeEach(() => {
  core.request.mockReset()
  core.requestRaw.mockReset()
})

describe('按域拆分后的 NDJSON 流式方法', () => {
  it.each(cases)('$name 走 requestRaw、timeoutMs:null，并按行解析跨 chunk 事件', async ({ run, path, body }) => {
    core.requestRaw.mockResolvedValueOnce(streamOf(chunks))

    const events = await collect(run())

    expect(core.requestRaw).toHaveBeenCalledTimes(1)
    expect(core.requestRaw).toHaveBeenCalledWith(path, {
      method: 'POST',
      timeoutMs: null,
      body: JSON.stringify(body),
    })
    expect(core.request).not.toHaveBeenCalled()
    expect(events).toEqual(expectedEvents)
  })

  it('流式请求失败时向上抛出，不伪装成空流', async () => {
    core.requestRaw.mockRejectedValueOnce(new Error('boom'))

    await expect(collect(financialsApi.financialAnalyzeStream('600519'))).rejects.toThrow('boom')
  })
})
