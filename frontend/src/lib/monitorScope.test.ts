import { expect, it } from 'vitest'
import {
  buildCustomSignalOptions,
  customSignalFieldKey,
  isIntradaySignalField,
} from './signals'
import { monitorScopeLabel, monitorTagLabel } from './monitorLabels'
import { nextScopeForAssetSwitch, scopeSupportsIntradaySignals } from './monitorScope'

it('maps intraday custom signals to csgi_ and daily signals to csg_', () => {
  expect(customSignalFieldKey({ id: 'fast_cross', timeframe: 'intraday' })).toBe('csgi_fast_cross')
  expect(customSignalFieldKey({ id: 'day_break', timeframe: 'daily' })).toBe('csg_day_break')
  expect(customSignalFieldKey({ id: 'legacy' })).toBe('csg_legacy')
  expect(customSignalFieldKey({ id: 'null_tf', timeframe: null })).toBe('csg_null_tf')
})

it('builds picker options with csgi_ key for intraday custom signals', () => {
  const options = buildCustomSignalOptions([
    { id: 'fast_cross', name: '快速上穿', kind: 'entry', enabled: true, timeframe: 'intraday' },
    { id: 'day_break', name: '日线突破', kind: 'entry', enabled: true },
    { id: 'disabled_one', name: '停用信号', kind: 'entry', enabled: false, timeframe: 'intraday' },
  ], 'entry', false)
  expect(options).toEqual([
    { key: 'csgi_fast_cross', label: '快速上穿', timeframe: 'intraday' },
    { key: 'csg_day_break', label: '日线突破', timeframe: 'daily' },
  ])
})

it('recognises builtin and custom intraday signal fields', () => {
  expect(isIntradaySignalField('signal_intraday_avg_cross_up')).toBe(true)
  expect(isIntradaySignalField('csgi_fast_cross')).toBe(true)
  expect(isIntradaySignalField('csg_day_break')).toBe(false)
  expect(isIntradaySignalField('signal_macd_golden')).toBe(false)
  expect(isIntradaySignalField(null)).toBe(false)
})

it('maps holdings scope to Chinese and allows intraday scopes', () => {
  expect(monitorScopeLabel('holdings')).toBe('持仓标的')
  expect(monitorScopeLabel('watchlist_group')).toBe('自选分组')
  expect(monitorTagLabel('holdings')).toBe('持仓标的')
  expect(monitorScopeLabel('unknown_scope')).toBe('其他')
  expect(monitorScopeLabel('')).toBe('其他')
  for (const scope of ['symbols', 'watchlist_group', 'holdings']) {
    expect(scopeSupportsIntradaySignals(scope)).toBe(true)
  }
  for (const scope of ['all', 'sector', '', null]) {
    expect(scopeSupportsIntradaySignals(scope)).toBe(false)
  }
})

it('resets hidden scope selections when switching asset type', () => {
  expect(nextScopeForAssetSwitch('index', 'holdings')).toBe('symbols')
  expect(nextScopeForAssetSwitch('index', 'watchlist_group')).toBe('symbols')
  expect(nextScopeForAssetSwitch('index', 'all')).toBe('symbols')
  expect(nextScopeForAssetSwitch('index', 'sector')).toBe('symbols')
  expect(nextScopeForAssetSwitch('etf', 'watchlist_group')).toBe('symbols')
  expect(nextScopeForAssetSwitch('etf', 'holdings')).toBe('holdings')
  expect(nextScopeForAssetSwitch('stock', 'holdings')).toBe('holdings')
  expect(nextScopeForAssetSwitch('stock', 'symbols')).toBe('symbols')
})
