// @vitest-environment jsdom
/**
 * walkforwardTask 取消请求契约：停止任务必须经统一请求层静默 POST cancel，
 * 带上最后一次事件回吐的 job_key（或本地缓存），失败也不能把异常抛给 UI。
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const requestMock = vi.hoisted(() => vi.fn())
vi.mock('./api', () => ({ request: requestMock }))

const storage = vi.hoisted(() => {
  const data = new Map<string, string>()
  return {
    data,
    api: {
      getItem: vi.fn((k: string) => data.get(k) ?? null),
      setItem: vi.fn((k: string, v: string) => { data.set(k, String(v)) }),
      removeItem: vi.fn((k: string) => { data.delete(k) }),
      clear: vi.fn(() => { data.clear() }),
    },
  }
})

import { stopWalkForward } from './walkforwardTask'

beforeEach(() => {
  storage.data.clear()
  requestMock.mockReset()
  vi.stubGlobal('localStorage', storage.api)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

it('stopWalkForward 带 job_key 静默调用 walkforward cancel', () => {
  storage.api.setItem('walkforward_job_key', 'wf-job-1')
  requestMock.mockResolvedValue({})

  stopWalkForward()

  expect(requestMock).toHaveBeenCalledTimes(1)
  expect(requestMock).toHaveBeenCalledWith('/api/backtest/walkforward/cancel', {
    method: 'POST',
    quiet: true,
    body: JSON.stringify({ job_key: 'wf-job-1' }),
  })
  expect(storage.api.getItem('walkforward_job_key')).toBeNull()
  expect(storage.api.getItem('walkforward_reconnect')).toBeNull()
})

it('取消请求失败被静默吞掉，不产生未处理异常', async () => {
  storage.api.setItem('walkforward_job_key', 'wf-job-fail')
  requestMock.mockRejectedValue(new Error('network down'))

  expect(() => stopWalkForward()).not.toThrow()
  await Promise.resolve()

  expect(requestMock).toHaveBeenCalledTimes(1)
  expect(storage.api.getItem('walkforward_job_key')).toBeNull()
})
