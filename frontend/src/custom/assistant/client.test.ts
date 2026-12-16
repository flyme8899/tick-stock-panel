// @vitest-environment jsdom
/**
 * AI 助手客户端迁移到统一请求层（lib/api.ts）的行为契约。
 *
 * 覆盖:
 * - 普通 JSON 查询/动作确认拿到 30s 超时、统一错误解析与 toast；
 * - 401 静默（ApiError.status=401，不弹 toast）；
 * - NDJSON 流式对话不被 JSON request() 吃掉，保留跨块行拼接与尾行解析；
 * - 流式错误走统一错误处理，且调用方 AbortSignal 原样传递。
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))

import { toast } from '@/components/Toast'
import { ApiError } from '@/lib/api'
import {
  assistantChatStream,
  decideAssistantAction,
  fetchAssistantStatus,
  fetchAssistantSuggests,
} from './client'

function pendingUntilAbort() {
  return vi.fn((_input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
    const signal = init?.signal
    if (!signal) return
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

function ndjsonResponse(chunks: string[]): Response {
  const encoder = new TextEncoder()
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })
  return new Response(body, { status: 200, headers: { 'content-type': 'application/x-ndjson' } })
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.mocked(toast).mockClear()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('状态查询默认 30s 超时并抛出 ApiError', async () => {
  const fetchMock = pendingUntilAbort()
  vi.stubGlobal('fetch', fetchMock)

  const state = watch(fetchAssistantStatus())
  await vi.advanceTimersByTimeAsync(29_999)
  await Promise.resolve()
  expect(state.value).toBe('pending')

  const init = fetchMock.mock.calls[0]?.[1] as RequestInit | undefined
  expect(init?.signal).toBeInstanceOf(AbortSignal)

  await vi.advanceTimersByTimeAsync(2)
  await Promise.resolve()
  expect(state.value).not.toBe('pending')
  const err = (state.value as { err: unknown }).err
  expect(err).toBeInstanceOf(ApiError)
  expect((err as ApiError).status).toBe(0)
  expect((err as ApiError).message).toBe('请求超时（30s）· /api/custom/assistant/status')
  expect(toast).toHaveBeenCalledWith('请求超时（30s）· /api/custom/assistant/status', 'error')
})

it('401 抛出 ApiError(status=401) 且不弹 toast', async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(
    JSON.stringify({ detail: '未登录' }),
    { status: 401, headers: { 'content-type': 'application/json' } },
  ))
  vi.stubGlobal('fetch', fetchMock)

  await expect(fetchAssistantStatus()).rejects.toMatchObject({ name: 'ApiError', message: '未登录', status: 401 })
  expect(toast).not.toHaveBeenCalled()
  const init = fetchMock.mock.calls[0][1] as RequestInit
  expect(init.signal).toBeInstanceOf(AbortSignal)
})

it('快捷指令查询成功并解析 suggests 字段', async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(
    JSON.stringify({ suggests: [{ id: 's1', label: '复盘', prompt: '帮我复盘' }] }),
    { status: 200, headers: { 'content-type': 'application/json' } },
  ))
  vi.stubGlobal('fetch', fetchMock)

  await expect(fetchAssistantSuggests()).resolves.toEqual([
    { id: 's1', label: '复盘', prompt: '帮我复盘' },
  ])
  const init = fetchMock.mock.calls[0][1] as RequestInit
  expect(init.signal).toBeInstanceOf(AbortSignal)
})

it('动作确认 POST JSON 走统一请求并消费 JSON 响应', async () => {
  const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(
    JSON.stringify({ ok: true }),
    { status: 200, headers: { 'content-type': 'application/json' } },
  ))
  vi.stubGlobal('fetch', fetchMock)

  await expect(decideAssistantAction('call-1', true)).resolves.toBeUndefined()
  expect(fetchMock.mock.calls[0][0]).toBe('/api/custom/assistant/actions/call-1/decision')
  const init = fetchMock.mock.calls[0][1] as RequestInit
  expect(init.method).toBe('POST')
  expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json')
  expect(init.body).toBe('{"approve":true}')
  expect(init.signal).toBeInstanceOf(AbortSignal)
})

it('动作确认失败时弹出后端 detail 并抛出 ApiError', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(
    JSON.stringify({ detail: '确认请求不存在或已过期' }),
    { status: 404, headers: { 'content-type': 'application/json' } },
  )))

  await expect(decideAssistantAction('gone', false)).rejects.toMatchObject({
    name: 'ApiError',
    message: '确认请求不存在或已过期',
    status: 404,
  })
  expect(toast).toHaveBeenCalledWith('确认请求不存在或已过期', 'error')
})

it('assistantChatStream 保留 NDJSON 跨块流式解析，且通过统一请求层', async () => {
  const fetchMock = vi.fn(async () => ndjsonResponse([
    '{"type":"delta","content":"你',
    '好"}\n{"type":"ping"}\n{"type":"done"}',
  ]))
  vi.stubGlobal('fetch', fetchMock)

  const events: unknown[] = []
  for await (const event of assistantChatStream({ messages: [{ role: 'user', content: 'hi' }] })) {
    events.push(event)
  }
  expect(events).toEqual([
    { type: 'delta', content: '你好' },
    { type: 'ping' },
    { type: 'done' },
  ])

  const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
  expect(url).toBe('/api/custom/assistant/chat')
  expect(init.method).toBe('POST')
  expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json')
  expect(init.signal).toBeInstanceOf(AbortSignal)
})

it('assistantChatStream 原样传递调用方 AbortSignal', async () => {
  const controller = new AbortController()
  let seenSignal: AbortSignal | null | undefined
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    seenSignal = init?.signal
    return ndjsonResponse(['{"type":"done"}\n'])
  })
  vi.stubGlobal('fetch', fetchMock)

  const events: unknown[] = []
  for await (const event of assistantChatStream(
    { messages: [{ role: 'user', content: 'hi' }] },
    controller.signal,
  )) {
    events.push(event)
  }
  expect(events).toEqual([{ type: 'done' }])
  expect(seenSignal).toBe(controller.signal)
})

it('assistantChatStream 非 2xx 走统一错误解析与提示，不进入流解析', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(
    JSON.stringify({ detail: '模型未配置' }),
    { status: 500, headers: { 'content-type': 'application/json' } },
  )))

  let caught: unknown
  try {
    for await (const _event of assistantChatStream({ messages: [{ role: 'user', content: 'x' }] })) {
      // 不应产出事件
    }
  } catch (error) {
    caught = error
  }
  expect(caught).toBeInstanceOf(ApiError)
  expect(caught).toMatchObject({ message: '模型未配置', status: 500 })
  expect(toast).toHaveBeenCalledWith('模型未配置', 'error')
})
