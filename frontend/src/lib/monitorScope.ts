/** 分时信号允许的作用域: 指定标的 / 自选分组 / 持仓标的 (all/sector 仍拒绝)。 */
export function scopeSupportsIntradaySignals(scope: string | null | undefined): boolean {
  const raw = (scope ?? '').trim()
  return raw === 'symbols' || raw === 'watchlist_group' || raw === 'holdings'
}

/** 切换资产类型后收敛作用域: 指数仅 symbols; 非股票隐藏自选分组。 */
export function nextScopeForAssetSwitch(
  nextAssetType: string,
  currentScope: string,
): string {
  if (nextAssetType === 'index') return 'symbols'
  if (nextAssetType !== 'stock' && currentScope === 'watchlist_group') return 'symbols'
  return currentScope
}
