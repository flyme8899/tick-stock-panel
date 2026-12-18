import type { AlertEvent } from '@/lib/api'

/** 告警删除标识: 优先 uid (同毫秒多条告警互不干扰), 老记录缺 uid/空串时回退 ts 字符串。 */
export function alertDeleteId(ev: Pick<AlertEvent, 'uid' | 'ts'>): string {
  return (ev.uid && ev.uid.trim()) || String(ev.ts)
}

/** 告警列表行 key: 优先 uid, 老记录回退 ts + symbol + rule_name。 */
export function alertRowKey(
  ev: Pick<AlertEvent, 'uid' | 'ts' | 'symbol' | 'rule_name'>,
): string {
  return ev.uid ?? `${ev.ts}-${ev.symbol ?? ''}-${ev.rule_name ?? ''}`
}

/** 当前行是否处于删除确认态 (按删除标识精确匹配, 不按 ts 整批串行)。 */
export function isAlertConfirming(
  confirmId: string | null,
  ev: Pick<AlertEvent, 'uid' | 'ts'>,
): boolean {
  return confirmId !== null && confirmId === alertDeleteId(ev)
}
