// Batch 3A: src/lib/api 桶入口 —— 对外导出与拆分前 src/lib/api.ts 完全一致。
// 统一请求底座固定为 ./core；其他子域只能通过 core 的 request()/requestRaw() 发起请求。

import { settingsApi } from './settings'
import { marketApi } from './market'
import { watchlistApi } from './watchlist'
import { screenerApi } from './screener'
import { regimeApi } from './regime'
import { backtestApi } from './backtest'
import { factorApi } from './factor'
import { miningApi } from './mining'
import { strategyBacktestApi } from './backtest'
import { pipelineApi } from './pipeline'
import { dataApi } from './data'
import { extDataApi } from './extData'
import { financialsApi } from './financials'
import { stockAnalysisApi } from './stockAnalysis'
import { reviewApi } from './review'
import { strategyApi } from './strategy'
import { monitorApi } from './monitor'
import { paperApi } from './paper'
import { monitorAlertsApi } from './monitor'
import { strategyEngineApi } from './strategy'
import { fundFlowApi } from './fundFlow'
import { newsApi } from './news'
import { pickerApi } from './news'

export { ApiError, friendlyStreamError, request, requestRaw } from './core'
export type { RequestOptions } from './core'
export type { CapabilityLimits, CapabilitiesResponse, MinuteKlineRow, MinuteKlineSession, PriceLimitInfo, KlineRow, CandleMarker, KlineDailyResponse, ChipBin, ChipZone, ChipDistribution, CandlePatternInfo, CandlePatternCatalog, CandlePatternMatch, KlineDailyLatestResponse } from './types'
export type { FinancialStatus, FinancialMetricRecord, FinancialIncomeRecord, FinancialBalanceSheetRecord, FinancialCashFlowRecord, FinancialSharesRecord, AiFinancialReport } from './financials'
export type { LevelType, PriceLevel, LevelSeries, StockLevels, AiStockReport } from './stockAnalysis'
export type { IndexInstrument, IndexQuote } from './market'
export type { WatchlistEntry, WatchlistGroupColor, WatchlistGroup, WatchlistImportCandidate, WatchlistImportResult, Quote } from './watchlist'
export type { ScreenerStrategy, StrategyLoadError, ScreenerResult, ScreenerResultSummary, ScreenerCachedSummary, ScreenerRunAllSummary, ScreenerCachedResult, MarketSnapshotRow, OverviewDimensionRankItem, OverviewMarket } from './screener'
export { REGIME_STATE_LABELS, REGIME_STATE_COLORS, MARKET_PHASE_LABELS, MARKET_PHASE_COLORS, MARKET_PHASE_ORDER } from './regime'
export type { RpsRotationData, RegimeState, RegimeRow, RegimeHistory, RegimeStateItem, RegimeStates, RegimeCoverage, RegimeBreadthBucket, RegimeBreadthPoint, RegimeBreadth, MarketPhase, MainlineMemberStat, PhaseSegment, PhaseSegments, MainlineRow, MainlineLeader, MainlineFilter, MainlineResult, LimitLadderStock, LimitLadderSentiment, LimitLadderTier, LimitLadderResult, ResearchReport, ImaResearchReport, SectorRotationPoint, SectorCrossEvent, SectorRotationSector, SectorRotation, SectorRotationUniverseItem } from './regime'
export type { AiReviewReport, DragonTigerStockItem, DragonTigerHotMoney, DragonTigerPayload, AuctionBenchmarkItem, AuctionBenchmarkPayload, AuctionScanItem, AuctionScanPayload, XtickSupplementStatus, XtickBidHistoryRow, XtickBidHistoryPayload } from './review'
export type { StrategyParamDef, CompositeChildInfo, StrategyDetail, ScoringDirection, StrategyBuildResult, StrategyBuildStreamEvent, StrategyCodeSaveResult, AiIterateRound, AiIterateResult, CustomSignalCondition, CustomSignal, CustomSignalFieldGroup, CustomSignalOptions, CustomSignalAIGenerateResult } from './strategy'
export { genRuleId } from './monitor'
export type { MonitorCondition, StrategyNotifyEvent, SectorKind, SectorEventKind, SectorMonitorTarget, AbnormalWindowInfo, AbnormalStatus, AbnormalRow, AbnormalOverview, IntradaySignalKey, AbnormalIntradayRow, AbnormalIntradayPayload, MonitorRule, Lot, VDBasicFilter, MonitorRuleOptions, BuySellHit, BuySellHitsResponse, AlertEvent } from './monitor'
export type { PaperAccount, PaperAccountSummary, PaperCompareRow, PaperArenaSource, PaperHolding, PaperNavItem, PaperOverview, PaperOrder, PaperAutoRule, PaperFill } from './paper'
export type { BacktestResult, StrategyBacktestTrade, StrategyBacktestResult } from './backtest'
export type { FactorColumn, FactorKind, FactorStability, FactorLibraryItem, FactorDslError, FactorValidateResponse, FactorTrialResponse, GroupStat, BacktestCandidate, FactorBacktestResult, FactorBatchItem, FactorBatchResult, FactorBacktestRunStatus, FactorBacktestRunRequest, FactorBacktestRun } from './factor'
export type { MiningBudgetProfile, MiningRunStatus, MiningAvailability, MiningRequestV1, MiningRunProgress, MiningRun, AutoScreening, MiningAutoStartPayload, MiningAutoStartResponse, MiningResultSummary, MiningFactorRow, MiningRegimeRow, MiningFoldRow, MiningCandidateGate, MiningCandidateRow, MiningTelemetry, MiningRequestSummary, MiningResult, MiningEvent, MiningScheduleConfig, ResearchCandidateKind, ResearchCandidateStatus, ResearchCandidate, ResearchCandidateCreate } from './mining'
export type { EndpointItem, EndpointManifest, SettingsState, SaveTickflowKeyResult, DataSourceItem, PluginDataSourceItem, ProviderField, CapabilityCandidate, CapabilityRoute, OpenBBStatus, CapabilityMatrix, DataSourceLoadError, DataSourcesResponse, DataSourceTestResult, PluginKeyResult, DatasetConfig, AuthConfig, CustomSourceConfig, WecomBotStatus, ApiTokenRecord, Preferences, EmailSmtpConfig, MonitorExtFieldItem, StrategyAlertEvent } from './settings'
export type { FundFlowIntradayItem, FundFlowIntraday, FundFlowAmountRow, FundFlowStockBlock, FundFlowSectorBlock, FundFlowMarginDay, FundFlowBoard } from './fundFlow'
export type { NewsCandidate, NewsHotStock, NewsHotSectorStock, NewsHotSectorMapping, NewsHotConfirmation, NewsHotMapping, NewsHotEvent, NewsMxSource, NewsMxHotStatus, NewsHotResponse, NewsMessage, NewsSourceHealth, NewsHealth, NewsPushType, NewsPushStatus, NewsThemeRow, NewsThemeBoard, PickerSourceItem, PickerSourceGroup, PickerSourcesResponse, PickerRunRequest, PickerRow, PickerRunResponse } from './news'
export type { PipelineJob, PipelineJobSummary } from './pipeline'
export type { DataStatus, EnrichedField } from './data'
export type { ExtDataField, ExtPullAuth, PullConfig, ExtDataBackfillResult, ExtDataDetectUrlRequest, ExtDataDetectUrlResult, ExtDataConfig, ExtDataRowsResult, DimensionMembersResult, DimensionIntradayPoint, DimensionIntradayResult, AnalysisColumn, AnalysisMenu } from './extData'

// ===== API surface =====
export const api = {
  ...settingsApi,
  ...marketApi,
  ...watchlistApi,
  ...screenerApi,
  ...regimeApi,
  ...backtestApi,
  ...factorApi,
  ...miningApi,
  ...strategyBacktestApi,
  ...pipelineApi,
  ...dataApi,
  ...extDataApi,
  ...financialsApi,
  ...stockAnalysisApi,
  ...reviewApi,
  ...strategyApi,
  ...monitorApi,
  ...paperApi,
  ...monitorAlertsApi,
  ...strategyEngineApi,
  ...fundFlowApi,
  ...newsApi,
  ...pickerApi,
}
