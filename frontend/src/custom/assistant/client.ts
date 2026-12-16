/**
 * AI 助手自包含 HTTP 客户端 — NDJSON 流式解析 + 状态/快捷指令查询。
 *
 * 普通 JSON 请求复用 `lib/api.ts` 的统一 `request()`；NDJSON 对话流走
 * `requestRaw()`（同一套超时/401/错误解析，但保留流式 body 读取）。
 * 客户端统一传 quiet: true：助手 UI 自带会话内错误态，避免与全局 toast 双报。
 * 协议与后端 `app/custom/assistant/__init__.py` 的注释一一对应; 未知事件类型
 * (如 ping)静默忽略。
 */

import { request, requestRaw } from '@/lib/api'

export interface AssistantStatus {
  configured: boolean
  provider: string
  model: string
  supports_tools: boolean
}

export interface QuickSuggest {
  id: string
  label: string
  prompt: string
  /** 分组标题 — 空会话页按组分区展示 */
  group?: string
}

/** 工具附带的可绘图数据 — 来自工具真实返回, 非模型生成(结果可核对)。 */
export type AssistantChart =
  | {
      kind: 'daily_kline'
      symbol: string
      name?: string
      /** [date, open, high, low, close, volume] 按日期升序, 后端封顶 120 根 */
      points: [string, number, number, number, number, number][]
    }
  | {
      kind: 'intraday'
      symbol: string
      name?: string
      /** 昨收基准价(反推值), 用于画基准虚线与涨跌着色 */
      prev_close?: number
      /** [HH:MM, price, volume] 按时间升序, 后端封顶 240 点 */
      points: [string, number, number][]
    }

export type AssistantEvent =
  | { type: 'notice'; message: string }
  | { type: 'tool_call'; call_id: string; name: string; args: Record<string, unknown> }
  | { type: 'tool_result'; call_id: string; name: string; ok: boolean; summary: string; elapsed_ms: number; charts?: AssistantChart[] }
  | { type: 'action_confirm'; call_id: string; name: string; label: string; risk: string; expires_in: number }
  | { type: 'rounds_confirm'; call_id: string; reached: number; expires_in: number }
  | { type: 'delta'; content: string }
  | { type: 'error'; kind: string; message: string; hint?: string }
  | { type: 'done' }
  | { type: 'ping' }

export interface ChatHistoryMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface AssistantContext {
  page?: string
  symbol?: string
}

export function fetchAssistantStatus(): Promise<AssistantStatus> {
  return request<AssistantStatus>('/api/custom/assistant/status', { quiet: true })
}

export function fetchAssistantSuggests(): Promise<QuickSuggest[]> {
  return request<{ suggests: QuickSuggest[] }>('/api/custom/assistant/suggests', { quiet: true })
    .then(body => body.suggests)
}

/** 动作工具确认卡回调: approve=false 拒绝执行(后端超时同样视为拒绝)。 */
export async function decideAssistantAction(callId: string, approve: boolean): Promise<void> {
  await request<unknown>(`/api/custom/assistant/actions/${callId}/decision`, {
    quiet: true,
    method: 'POST',
    body: JSON.stringify({ approve }),
  })
}

/** 对话主入口: POST NDJSON, 逐行 yield 事件; signal 支持中断。 */
export async function* assistantChatStream(
  body: { messages: ChatHistoryMessage[]; context?: AssistantContext },
  signal?: AbortSignal,
): AsyncGenerator<AssistantEvent> {
  const res = await requestRaw('/api/custom/assistant/chat', {
    quiet: true,
    method: 'POST',
    body: JSON.stringify(body),
    signal,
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
      const event = parseEventLine(line)
      if (event) yield event
    }
  }
  const tail = parseEventLine(buf)
  if (tail) yield tail
}

function parseEventLine(line: string): AssistantEvent | null {
  const text = line.trim()
  if (!text) return null
  try {
    return JSON.parse(text) as AssistantEvent
  } catch {
    return null
  }
}
