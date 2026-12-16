// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { request } from './core'

function jsonResponse(body: unknown = { ok: true }) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })
}

function lastInit(fetchMock: ReturnType<typeof vi.fn>): RequestInit {
  const calls = fetchMock.mock.calls
  return calls[calls.length - 1][1] as RequestInit
}

describe('lib/api/core 请求头', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('无 body 的 GET 不附带 Content-Type', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse())
    vi.stubGlobal('fetch', fetchMock)

    await request('/api/demo')

    const init = lastInit(fetchMock)
    expect(init.headers).toEqual({})
    expect(JSON.stringify(init.headers)).not.toContain('Content-Type')
  })

  it('有非 FormData body 时仍默认 application/json', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse())
    vi.stubGlobal('fetch', fetchMock)

    await request('/api/demo', { method: 'POST', body: JSON.stringify({ a: 1 }) })

    const init = lastInit(fetchMock)
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('application/json')
  })

  it('FormData body 不强制 application/json', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse())
    vi.stubGlobal('fetch', fetchMock)
    const form = new FormData()
    form.append('file', 'x')

    await request('/api/upload', { method: 'POST', body: form })

    const init = lastInit(fetchMock)
    expect(init.body).toBe(form)
    expect((init.headers as Record<string, string>)['Content-Type']).toBeUndefined()
  })

  it('调用方显式 headers 覆盖默认值并保留（GET 也可自带 Content-Type）', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse())
    vi.stubGlobal('fetch', fetchMock)

    await request('/api/demo', {
      method: 'POST',
      body: '{}',
      headers: { 'content-type': 'text/plain', 'X-Test': '1' },
    })

    expect(lastInit(fetchMock).headers).toEqual({ 'content-type': 'text/plain', 'X-Test': '1' })
  })
})
