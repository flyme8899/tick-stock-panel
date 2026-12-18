import { expect, it } from 'vitest'
import { alertDeleteId, alertRowKey, isAlertConfirming } from './alertIdentity'

// 同毫秒 ts 的多条告警 (monitor.evaluate 同轮 emit): uid 互不相同,
// 确认态必须按 uid 匹配, 不能按 ts 让同批其他行一起进入确认态。
const sameTsBatch = [
  { ts: 1700000000000, uid: '1700000000000-1', symbol: '600000.SH', rule_name: '规则A' },
  { ts: 1700000000000, uid: '1700000000000-2', symbol: '600000.SH', rule_name: '规则B' },
  { ts: 1700000000000, uid: '1700000000000-3', symbol: '600001.SH', rule_name: '规则C' },
]

it('同 ts 不同 uid 的告警拥有独立删除标识与行 key', () => {
  const deleteIds = sameTsBatch.map(alertDeleteId)
  expect(new Set(deleteIds).size).toBe(sameTsBatch.length)
  expect(new Set(sameTsBatch.map(alertRowKey)).size).toBe(sameTsBatch.length)
})

it('点击一条进入确认态时不会让同 ts 其他行也进入确认态', () => {
  const confirmId = alertDeleteId(sameTsBatch[1])
  expect(isAlertConfirming(confirmId, sameTsBatch[1])).toBe(true)
  expect(isAlertConfirming(confirmId, sameTsBatch[0])).toBe(false)
  expect(isAlertConfirming(confirmId, sameTsBatch[2])).toBe(false)
  expect(isAlertConfirming(null, sameTsBatch[1])).toBe(false)
})

it('缺少 uid 的历史记录自动回退到 ts 字符串', () => {
  const legacy = { ts: 1700000000000, symbol: '600000.SH', rule_name: '规则A' }
  expect(alertDeleteId(legacy)).toBe('1700000000000')
  expect(alertRowKey(legacy)).toBe('1700000000000-600000.SH-规则A')
  expect(isAlertConfirming('1700000000000', legacy)).toBe(true)
  expect(isAlertConfirming('1700000000000-1', legacy)).toBe(false)
})

it('空串或纯空白 uid 安全回退到 ts 字符串', () => {
  const blank = { ts: 1700000000000, uid: '', symbol: '600000.SH', rule_name: '规则A' }
  expect(alertDeleteId(blank)).toBe('1700000000000')
  expect(isAlertConfirming('1700000000000', blank)).toBe(true)
  expect(alertDeleteId({ ...blank, uid: '   ' })).toBe('1700000000000')
})
