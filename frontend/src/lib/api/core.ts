// 后端 API 客户端 — 全项目统一入口
//
// Dev: Vite 按启动脚本解析出的 BACKEND_HOST/BACKEND_PORT 代理 /api
// Prod:同源(FastAPI 托管前端 dist)

import { toast } from '@/components/Toast'

const BASE = ''

export type RequestOptions = RequestInit & {
  /** 为 true 时不弹错误 toast（由调用方自行汇总提示，如多图串行队列） */
  quiet?: boolean
  /** 请求超时毫秒数; null 关闭。默认 30s — 后端依赖 polars, 偶发挂起时无超时
   *  会占满浏览器同源连接池, 拖垮整页所有请求 (表现为全部排队"已停止")。 */
  timeoutMs?: number | null
}

export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/**
 * 把浏览器 fetch 抛出的裸网络错误文案翻译成可操作的提示。
 * 各浏览器文案不同: Chrome "Failed to fetch" / Safari "network error" / "Load failed"。
 * 典型根因: 后端等 AI 首包期间流式连接被代理/网关按空闲超时切断, 或 AI 服务繁忙。
 */
export function friendlyStreamError(message: string | undefined | null): string {
  if (!message) return ''
  if (/failed to fetch|network error|load failed|networkerror/i.test(message)) {
    return '网络连接中断: 通常是 AI 服务繁忙, 或代理/网关超时切断了长连接, 请重试'
  }
  return message
}

const DEFAULT_REQUEST_TIMEOUT_MS = 30_000
/** 热门事件请求的兜底超时。正常路径读快照，冷启动或过期重算时仍可能偏慢。 */
export const HOT_EVENTS_TIMEOUT_MS = 90_000
/** 同步计算型接口 (回测/筛选等) 的放宽超时: 合法耗时可能远超轮询类接口。 */
export const COMPUTE_REQUEST_TIMEOUT_MS = 300_000
/** 因子回测在子进程里算，全市场批量可能超过通用 5 分钟。
 *  后端同时只跑一个，这里留出「等上一个结束 + 自己跑完」的余量，避免浏览器先 abort。 */
export const FACTOR_BACKTEST_TIMEOUT_MS = 30 * 60 * 1000
/** 扩展数据拉取类长请求: 跟随后端配置的单次超时 (timeoutSeconds, 默认 30s) + 10s 解析/写盘缓冲。
 *  浏览器端 fetch 默认 30s abort 会先于后端超时触发, 大响应接口 (如全量集合竞价
 *  /day, 后端超时 120s) 必须把这层同步放宽。 */
export const extPullTimeoutMs = (timeoutSeconds?: number) => (timeoutSeconds ?? 30) * 1000 + 10_000

/**
 * 合并 Content-Type 默认值与调用方 headers（兼容 plain object / Headers / tuple 数组）。
 * 只有带非 FormData body 的请求才默认加 application/json；无 body 的 GET 不再携带 Content-Type。
 */
function mergeRequestHeaders(
  init: HeadersInit | undefined,
  isFormData: boolean,
  hasBody: boolean,
): Record<string, string> {
  const headers: Record<string, string> = {}
  if (hasBody && !isFormData) headers['Content-Type'] = 'application/json'
  if (!init) return headers
  const entries: [string, string][] = init instanceof Headers
    ? Array.from(init.entries())
    : Array.isArray(init)
      ? init.map(([key, value]) => [String(key), String(value)])
      : Object.entries(init)
  for (const [key, value] of entries) {
    for (const existing of Object.keys(headers)) {
      if (existing.toLowerCase() === key.toLowerCase()) delete headers[existing]
    }
    headers[key] = value
  }
  return headers
}

/**
 * 所有前端 HTTP 请求的统一底座：超时、JSON 头、错误解析、401 静默、错误 toast。
 * 返回原始 Response，供 JSON / 流式 / 二进制调用方按需消费 body。
 */
async function performRequest(path: string, init?: RequestOptions): Promise<Response> {
  const { quiet, timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, ...fetchInit } = init ?? {}
  const isFormData = fetchInit.body instanceof FormData
  const hasBody = fetchInit.body !== undefined && fetchInit.body !== null
  const headers = mergeRequestHeaders(fetchInit.headers, isFormData, hasBody)
  // 自带 signal 的调用方 (上传/串行队列) 由其自行控制中止; 其余走默认超时。
  const ctl = timeoutMs == null || fetchInit.signal ? undefined : new AbortController()
  const timeoutSeconds = Math.round((timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS) / 1000)
  let timer: number | undefined
  if (ctl && timeoutMs != null) timer = window.setTimeout(() => ctl.abort(), timeoutMs)
  let res: Response
  try {
    res = await fetch(`${BASE}${path}`, {
      ...fetchInit,
      headers,
      ...(ctl ? { signal: ctl.signal } : {}),
    })
  } catch (err) {
    if (ctl && err instanceof DOMException && err.name === 'AbortError') {
      const msg = `请求超时（${timeoutSeconds}s）· ${path.split('?')[0]}`
      if (!quiet) toast(msg, 'error')
      throw new ApiError(msg, 0)
    }
    throw err
  } finally {
    if (timer !== undefined) window.clearTimeout(timer)
  }
  if (!res.ok) {
    let detail = ''
    try {
      const j = JSON.parse(await res.text())
      const raw = j.detail ?? j.message ?? ''
      if (Array.isArray(raw)) {
        // FastAPI 422 校验错误: [{type, loc, msg, input}, ...] → 取 msg 拼接
        detail = raw.map((e: any) => e?.msg || String(e)).join('; ')
      } else if (typeof raw === 'string') {
        detail = raw
      } else if (raw && typeof raw === 'object') {
        detail = JSON.stringify(raw)
      }
    } catch { /* ignore */ }
    const msg = detail || `${res.status} ${res.statusText}`
    // 401 (未登录/会话过期) 不弹 toast — 由全局认证拦截器统一跳登录页, 避免刷屏
    if (res.status !== 401 && !quiet) toast(msg, 'error')
    throw new ApiError(msg, res.status)
  }
  return res
}

/** 统一 JSON 请求入口：解析 JSON 响应体。 */
export async function request<T>(path: string, init?: RequestOptions): Promise<T> {
  const res = await performRequest(path, init)
  return res.json() as Promise<T>
}

/**
 * 非 JSON 响应的统一请求入口（NDJSON/SSE 流、blob 等）：
 * 复用同一套超时、401 静默与错误解析，但不消费 body。
 */
export async function requestRaw(path: string, init?: RequestOptions): Promise<Response> {
  return performRequest(path, init)
}
