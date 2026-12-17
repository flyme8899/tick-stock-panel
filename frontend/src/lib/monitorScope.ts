/** 分时信号允许的作用域: 指定标的 / 自选分组 / 持仓标的 (all/sector 仍拒绝)。 */
export function scopeSupportsIntradaySignals(scope: string | null | undefined): boolean {
  const raw = (scope ?? '').trim()
  return raw === 'symbols' || raw === 'watchlist_group' || raw === 'holdings'
}
