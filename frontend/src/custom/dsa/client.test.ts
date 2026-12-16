// @vitest-environment jsdom
/**
 * DSA 客户端迁移到统一请求层（lib/api.ts）的行为契约。
 *
 * 覆盖:
 * - 普通 JSON 请求拿到 30s 超时、统一的错误解析（客户端默认静默，不弹全局 toast）；
 * - 401 静默（只抛 DsaError(status=401)，不弹 toast，交给全局认证拦截）；
 * - 长耗时上游前缀（analysis/agent/screening/backtest/intelligence）放宽超时；
 * - 分享图二进制路径使用统一超时 helper，不按 JSON 解析。
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

import { toast } from '@/components/Toast'
import {
  DsaError,
  dsaUpstream,
  fetchDsaStatus,
  fetchShareImage,
} from './client'

function pendingUntilAbort() {
  return vi.fn((_input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
    const signal = init?.signal
    if (!signal) return // 没有 signal 就会永远挂起 —— 用来证明旧实现缺超时
    signal.addEventListener('abort', () => {
      reject(new DOMException('The operation was aborted.', 'AbortError'))
    })
  }))
}

function watch<T>(promise: Promise<T>) {
  const state: { value: 'pending' | { ok: T } | { err: unknown } } = { value: 'pending' }
  promise.then(
    (ok) => { state.value = { ok } },
    (err) => { state.value = { err } },
  )
  return state
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.mocked(toast).mockClear()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('普通 JSON 请求默认 30s 超时，并抛出带路径的 DsaError', async () => {
  const fetchMock = pendingUntilAbort()
  vi.stubGlobal('fetch', fetchMock)

  const state = watch(fetchDsaStatus())
  await vi.advanceTimersByTimeAsync(29_999)
  await Promise.resolve()
  expect(state.value).toBe('pending')

  const init = fetchMock.mock.calls[0]?.[1] as RequestInit | undefined
  expect(init?.signal).toBeInstanceOf(AbortSignal)

  await vi.advanceTimersByTimeAsync(2)
  await Promise.resolve()
  expect(state.value).not.toBe('pending')
  const err = (state.value as { err: unknown }).err
  expect(err).toBeInstanceOf(DsaError)
  expect((err as DsaError).status).toBe(0)
  expect((err as DsaError).message).toBe('请求超时（30s）· /api/dsa/status')
  // 客户端默认 quiet: true，超时错误交给组件内联错误态展示，不叠加全局 toast
  expect(toast).not.toHaveBeenCalled()
})

it('成功响应经统一请求层解析并带默认超时 signal', async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(
    JSON.stringify({ enabled: true, base_url: 'http://127.0.0.1:8000', reachable: true, detail: '已连接' }),
    { status: 200, headers: { 'content-type': 'application/json' } },
  ))
  vi.stubGlobal('fetch', fetchMock)

  await expect(fetchDsaStatus()).resolves.toMatchObject({ reachable: true, detail: '已连接' })
  const init = fetchMock.mock.calls[0][1] as RequestInit
  expect(init.signal).toBeInstanceOf(AbortSignal)
})

it('401 保持 DsaError 状态且静默（不弹 toast，交给全局认证拦截）', async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(
    JSON.stringify({ detail: '未登录' }),
    { status: 401, headers: { 'content-type': 'application/json' } },
  ))
  vi.stubGlobal('fetch', fetchMock)

  await expect(fetchDsaStatus()).rejects.toMatchObject({ name: 'DsaError', message: '未登录', status: 401 })
  expect(toast).not.toHaveBeenCalled()
  const init = fetchMock.mock.calls[0][1] as RequestInit
  expect(init.signal).toBeInstanceOf(AbortSignal)
})

it('非 401 错误默认静默映射为 DsaError（不弹全局 toast，交给内联 UI）', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(
    JSON.stringify({ detail: '决策服务未连接' }),
    { status: 503, headers: { 'content-type': 'application/json' } },
  )))

  await expect(fetchDsaStatus()).rejects.toMatchObject({ name: 'DsaError', message: '决策服务未连接', status: 503 })
  expect(toast).not.toHaveBeenCalled()
})

it('dsaUpstream 允许调用方显式 quiet:false 覆盖默认静默', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(
    JSON.stringify({ detail: '上游失败' }),
    { status: 500, headers: { 'content-type': 'application/json' } },
  )))

  await expect(dsaUpstream('health', { quiet: false })).rejects.toMatchObject({
    name: 'DsaError',
    message: '上游失败',
    status: 500,
  })
  expect(toast).toHaveBeenCalledWith('上游失败', 'error')
})

it('dsaUpstream 对长耗时前缀放宽到 130s（30s 不中断），普通前缀仍 30s', async () => {
  const fetchMock = pendingUntilAbort()
  vi.stubGlobal('fetch', fetchMock)

  const state = watch(dsaUpstream('analysis/analyze', { method: 'POST', body: '{}' }))
  await vi.advanceTimersByTimeAsync(30_001)
  await Promise.resolve()
  expect(state.value).toBe('pending')
  expect(fetchMock.mock.calls[0][0]).toBe('/api/dsa/upstream/analysis/analyze')

  await vi.advanceTimersByTimeAsync(99_999)
  await Promise.resolve()
  expect(state.value).not.toBe('pending')
  const err = (state.value as { err: unknown }).err
  expect(err).toBeInstanceOf(DsaError)
  expect((err as DsaError).message).toBe('请求超时（130s）· /api/dsa/upstream/analysis/analyze')
})

it('fetchShareImage 走统一超时并读取 image/* blob（不经 JSON 解析）', async () => {
  const createObjectURL = vi.fn(() => 'blob:share-image')
  vi.stubGlobal('URL', { createObjectURL })
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response('fake-png-bytes', {
    status: 200,
    headers: { 'content-type': 'image/png' },
  }))
  vi.stubGlobal('fetch', fetchMock)

  await expect(fetchShareImage('rec/1')).resolves.toBe('blob:share-image')
  expect(fetchMock.mock.calls[0][0]).toBe('/api/dsa/upstream/history/rec%2F1/share-image')
  const init = fetchMock.mock.calls[0][1] as RequestInit
  expect(init.signal).toBeInstanceOf(AbortSignal)
  expect(createObjectURL).toHaveBeenCalledTimes(1)
})

it('fetchShareImage 的分享图预算放宽到 100s（后端代理 90s + 缓冲）', async () => {
  vi.stubGlobal('URL', { createObjectURL: vi.fn(() => 'blob:share') })
  const fetchMock = pendingUntilAbort()
  vi.stubGlobal('fetch', fetchMock)

  const state = watch(fetchShareImage('1'))
  await vi.advanceTimersByTimeAsync(30_001)
  await Promise.resolve()
  expect(state.value).toBe('pending')

  await vi.advanceTimersByTimeAsync(70_000)
  await Promise.resolve()
  expect(state.value).not.toBe('pending')
  const err = (state.value as { err: unknown }).err
  expect(err).toBeInstanceOf(DsaError)
  expect((err as DsaError).message).toContain('请求超时（100s）')
  expect(toast).not.toHaveBeenCalled()
})
