export type Timeframe = '1' | '5' | '15' | '60' | '240';

export type MarketType = 'USDT_PERP' | 'USDC_PERP';

export type DataMode = 'LIVE' | 'DEMO';

export type SignalDirection = 'LONG' | 'SHORT' | 'NEUTRAL';

export type SignalGrade = 'Excellent' | 'Very Good' | 'Good' | 'Moderate' | 'Reject';

export type EntryType =
  | 'Early Entry'
  | 'Confirmed Entry'
  | 'Breakout Entry'
  | 'Pullback Entry'
  | 'Reversal Entry';

export type SignalStatus =
  | 'WATCHLIST'
  | 'WAITING_ENTRY'
  | 'ENTRY_READY'
  | 'ACTIVE_SETUP'
  | 'TP1_HIT'
  | 'TP2_HIT'
  | 'TP3_HIT'
  | 'SL_HIT'
  | 'EXPIRED'
  | 'INVALIDATED'
  | 'NO_TRADE'
  | 'INSUFFICIENT_DATA'
  | 'CONFLICTING_SIGNAL'
  | 'RISK_REJECTED'
  | 'FUNDING_UNAVAILABLE'
  | 'DATA_STALE';

export type ConfluenceStatus =
  | 'CONFLUENCE SIGNAL'
  | 'CONFLICT'
  | 'PARTIAL ALIGNMENT'
  | 'QUANT_ONLY';

export type ScannerTag =
  | 'ABNORMAL_VOLUME'
  | 'OI_SURGE'
  | 'EXTREME_FUNDING'
  | 'HIGH_VOLATILITY'
  | 'ORDERBOOK_IMBALANCE'
  | 'BREAKOUT'
  | 'BREAKDOWN'
  | 'SHORT_SQUEEZE_RISK'
  | 'LONG_SQUEEZE_RISK';

export interface Candle {
  timestamp: number; // ms UTC (open time)
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  turnover: number;
}

export interface CandleIntegrityReport {
  timeframe: Timeframe;
  valid: boolean;
  totalReceived: number;
  confirmedCount: number;
  formingCandle: Candle | null;
  confirmedCandles: Candle[];
  duplicateCount: number;
  missingCandlesCount: number;
  outOfOrderCount: number;
  invalidOhlcvCount: number;
  stale: boolean;
  dataAgeMs: number;
  issues: string[];
}

export interface InstrumentSpec {
  symbol: string;
  baseCoin: string;
  quoteCoin: string;
  category: 'linear' | 'inverse';
  marketType: MarketType;
  isPriority: boolean;
  tickSize: number;
  qtyStep: number;
  minOrderQty: number;
  maxLeverage: number;
  fundingIntervalHours: number;
  status: 'Trading' | 'Unavailable';
}

export interface OrderBookLevel {
  price: number;
  size: number;
}

export interface OrderBookSnapshot {
  symbol: string;
  timestamp: number;
  bids: OrderBookLevel[];
  asks: OrderBookLevel[];
  bestBid: number;
  bestAsk: number;
  spreadPct: number;
  imbalanceRatio: number;
  imbalanceScore: number; // -100 to +100
}

export type FundingValidationStatus = 'VALID' | 'STALE' | 'FUNDING_UNAVAILABLE';
export type FundingType = 'HISTORICAL' | 'CURRENT' | 'PROJECTED_ESTIMATED';

export interface HistoricalFundingRecord {
  symbol: string;
  fundingRate: number;
  fundingRateTimestamp: number;
}

export interface FundingRateData {
  symbol: string;
  category: 'linear' | 'inverse';
  actualFundingRate: number | null;
  fundingIntervalHours: number;
  nextFundingTimestamp: number | null;
  receivedTimestamp: number;
  freshnessMs: number;
  dataSource: 'BYBIT_V5_LIVE' | 'BYBIT_V5_DEMO' | 'UNAVAILABLE';
  validationStatus: FundingValidationStatus;
  fundingType: FundingType;
  historicalRates: HistoricalFundingRecord[];
  errorMessage?: string;
}

export interface FundingSettlementSummary {
  direction: SignalDirection;
  fundingType: FundingType | 'SETTLED_ZERO' | 'FUNDING_UNAVAILABLE';
  settlementsCrossed: number;
  settlementTimestamps: number[];
  signedCashflowUsd: number; // positive = income, negative = expense
  fundingCostUsd: number; // positive = expense, negative = income
  isEstimated: boolean;
  label: string;
}

export interface DerivativesMetrics {
  openInterest: number;
  openInterestChangePct24h: number;
  fundingRate: number | null;
  fundingIntervalHours: number;
  nextFundingTime: number | null;
  fundingStatus: FundingValidationStatus;
  fundingData: FundingRateData;
  longShortRatio: number | null;
  estimatedLiquidationBias: 'SHORT_SQUEEZE' | 'LONG_SQUEEZE' | 'BALANCED' | null;
  currentVolume: number | null;
  averageVolume: number | null;
  relativeVolume: number | null;
  volumeSpikeDetected: boolean;
}

export interface MarketTicker {
  symbol: string;
  category: 'linear' | 'inverse';
  marketType: MarketType;
  isPriority: boolean;
  lastPrice: number;
  markPrice: number;
  indexPrice: number;
  priceChange24hPct: number;
  high24h: number;
  low24h: number;
  volume24h: number;
  turnover24h: number;
  bid1Price: number;
  ask1Price: number;
  spreadPct: number;
  fundingRate: number | null;
  nextFundingTime: number | null;
  openInterest: number;
  openInterestValue: number;
  timestamp: number;
  dataMode: DataMode;
}

export interface TechnicalIndicators {
  ema9: number | null;
  ema20: number | null;
  ema50: number | null;
  ema100: number | null;
  ema200: number | null;
  rsi14: number | null;
  macd: {
    line: number;
    signal: number;
    histogram: number;
  } | null;
  adx14: number | null;
  atr14: number | null;
  atrPct: number | null;
  bollinger: {
    upper: number;
    middle: number;
    lower: number;
    bandwidthPct: number;
  } | null;
  vwap: number | null;
  stochRsi: {
    k: number;
    d: number;
  } | null;
  volumeProfile: {
    poc: number;
    vah: number;
    val: number;
  } | null;
}

export interface MarketStructure {
  swingSequence: ('HH' | 'HL' | 'LH' | 'LL')[];
  trendDirection: 'BULLISH' | 'BEARISH' | 'SIDEWAYS';
  structureBias: 'BULLISH' | 'BEARISH' | 'RANGING';
  swingHigh: number | null;
  swingLow: number | null;
  lastBOS: {
    direction: 'BULLISH' | 'BEARISH';
    price: number;
    timestamp: number;
  } | null;
  lastCHoCH: {
    direction: 'BULLISH' | 'BEARISH';
    price: number;
    timestamp: number;
  } | null;
  breakoutDetected: boolean;
  breakdownDetected: boolean;
  retestDetected: boolean;
  orderBlocks: {
    type: 'BULLISH' | 'BEARISH';
    high: number;
    low: number;
    timestamp: number;
  }[];
  fairValueGaps: {
    type: 'BULLISH' | 'BEARISH';
    top: number;
    bottom: number;
    timestamp: number;
  }[];
  liquiditySweep: {
    type: 'BUY_SIDE_SWEEP' | 'SELL_SIDE_SWEEP';
    level: number;
    timestamp: number;
  } | null;
  supportLevels: number[];
  resistanceLevels: number[];
  fibonacci: {
    swingHigh: number;
    swingLow: number;
    level382: number;
    level500: number;
    level618: number;
    level786: number;
  } | null;
}

export interface TimeframeSnapshot {
  timeframe: Timeframe;
  label: string;
  role: string;
  candleCount: number;
  confirmedCandleCount: number;
  hasFormingCandle: boolean;
  latestClose: number;
  latestTimestamp: number;
  integrity: CandleIntegrityReport;
  trend: 'BULLISH' | 'BEARISH' | 'NEUTRAL';
  momentum: 'STRONG_BULL' | 'BULL' | 'NEUTRAL' | 'BEAR' | 'STRONG_BEAR';
  setupPattern: string;
  indicators: TechnicalIndicators;
  structure: MarketStructure;
}

export interface MultiTimeframeAnalysis {
  symbol: string;
  timestamp: number;
  dataMode: DataMode;
  timeframes: Record<Timeframe, TimeframeSnapshot>;
  derivatives: DerivativesMetrics;
  orderBook: OrderBookSnapshot;
  macroTrend4H: 'BULLISH' | 'BEARISH' | 'NEUTRAL'; // 4H Market Bias
  primaryTrend1H: 'BULLISH' | 'BEARISH' | 'NEUTRAL'; // 1H Trend Confirmation
  setupDirection15M: 'BULLISH' | 'BEARISH' | 'NEUTRAL'; // 15M Main Signal Setup
  entryTrigger5M: 'BULLISH' | 'BEARISH' | 'NEUTRAL'; // 5M Entry Confirmation
  precisionTiming1M: 'BULLISH' | 'BEARISH' | 'NEUTRAL';
  setup15MValid: boolean;
  entry5MConfirmed: boolean;
  hasConflict: boolean;
  conflictDetail: string | null;
  entryType: EntryType;
  independentConfirmations: number;
  confirmationDetails: string[];
}

export interface ValidationDiagnostic {
  valid: boolean;
  missingMetrics: string[];
  invalidMetrics: string[];
  dataSource: DataMode;
  timestamp: number;
  validationReason: string;
}

export interface MarketScannerItem {
  symbol: string;
  marketType: MarketType;
  isPriority: boolean;
  lastPrice: number;
  priceChange24hPct: number;
  turnover24h: number;
  spreadPct: number;
  atrPct: number | null;
  fundingRate: number | null;
  fundingStatus: FundingValidationStatus;
  openInterestChangePct24h: number;
  relativeVolume: number | null;
  orderBookImbalanceScore: number;
  opportunityScore: number | null; // null if INSUFFICIENT_DATA
  suggestedDirection: SignalDirection;
  tags: ScannerTag[];
  liquidityGrade: 'HIGH' | 'MEDIUM' | 'LOW';
  dataValid: boolean;
  dataMode: DataMode;
  timestamp: number;
}

export interface SourceOpinion {
  source: 'QUANTITATIVE ALGORITHM' | 'COPY TRADER SIGNAL';
  direction: SignalDirection;
  confidence: number;
  available: boolean;
  providerName?: string;
  reasoning: string;
  timestamp: number;
}

export interface ConfidenceBreakdown {
  technicalScore: number; // weight 30%
  structureScore: number; // weight 25%
  volumeScore: number; // weight 20%
  mtfScore: number; // weight 15%
  derivativesScore: number; // weight 10%
  weightedTotal: number;
  weightsUsed: SignalWeights;
}

export interface CompletePnlBreakdown {
  grossPnlUsd: number;
  entryFeeUsd: number;
  exitFeeUsd: number;
  totalTradingFeesUsd: number;
  spreadCostUsd: number;
  entrySlippageUsd: number;
  exitSlippageUsd: number;
  totalSlippageUsd: number;
  fundingCashflowUsd: number; // signed: + income, - expense
  fundingCostUsd: number; // signed cost: + expense, - income
  netPnlUsd: number;
  netRoiPct: number;
  netRiskReward: number;
  isSimulation: boolean;
  feeBasisLabel: 'ACTUAL' | 'ESTIMATED';
  fundingLabel: 'HISTORICAL' | 'SETTLED_ZERO' | 'ESTIMATED_PROJECTION' | 'FUNDING_UNAVAILABLE';
  netProfitabilityValidated: boolean;
}

export interface RiskConfig {
  capitalIdr: number;
  idrPerUsd: number;
  riskPerTradePct: number;
  dailyLossLimitPct: number;
  maxConcurrentPositions: number;
  maxLeverage: number;
  minRiskReward: number;
  marginMode: 'ISOLATED' | 'CROSS';
  maxSpreadPct: number;
  takerFeePct: number;
  makerFeePct: number;
  minLiquidityTurnoverUsd: number;
  requireFundingData: boolean;
}

export interface RiskValidationResult {
  approved: boolean;
  vetoReasons: string[];
  recommendedLeverage: number;
  positionQty: number;
  positionNotionalUsd: number;
  positionNotionalIdr: number;
  requiredMarginUsd: number;
  requiredMarginIdr: number;
  maxLossUsd: number;
  maxLossIdr: number;
  potentialProfitTp1Usd: number;
  potentialProfitTp2Usd: number;
  potentialProfitTp3Usd: number;
  estimatedFeesUsd: number;
  spreadCostUsd: number;
  estimatedSlippageUsd: number;
  estimatedFundingCostUsd: number;
  fundingSummary: FundingSettlementSummary;
  pnlAtTp2: CompletePnlBreakdown;
  grossRiskReward: number;
  netRiskReward: number;
  liquidationPrice: number;
  liquidationDistancePct: number;
}

export interface TradingSignal {
  id: string;
  pair: string;
  exchange: 'Bybit';
  category: 'linear' | 'inverse';
  marketType: MarketType;
  direction: SignalDirection;
  signalSource: string;
  confidenceScore: number; // Setup Quality Score 0-100 (NOT win probability!)
  signalQualityGrade: SignalGrade;
  entryType: EntryType;
  dataMode: DataMode;

  entryPrice: number;
  entryZoneMin: number;
  entryZoneMax: number;
  stopLoss: number;
  takeProfit1: number;
  takeProfit2: number;
  takeProfit3: number;
  recommendedLeverage: number;
  riskRewardRatio: number;
  netRiskRewardRatio: number;
  positionSizeRecommendationUsd: number;
  positionSizeRecommendationIdr: number;
  positionQty: number;
  riskPercentage: number;

  signalCreatedAt: number;
  signalCreatedAtWib: string;
  marketDataTimestamp: number;
  marketDataTimestampWib: string;
  lastValidationTimestamp: number;
  lastValidationTimestampWib: string;
  entryValidUntil: number;
  entryValidUntilWib: string;
  signalExpiration: number;
  signalExpirationWib: string;
  estimatedHoldingDuration: string;
  nextReviewTime: number;
  nextReviewTimeWib: string;

  trendDirection: string;
  marketStructureSummary: string;
  momentumSummary: string;
  volumeConfirmation: string;
  fundingAnalysis: string;
  openInterestAnalysis: string;
  supportResistanceSummary: string;
  algorithmExplanation: string;
  copyTraderConfirmation: string | null;

  confluenceStatus: ConfluenceStatus;
  sourceComparison: SourceOpinion[];
  confidenceBreakdown: ConfidenceBreakdown;
  riskValidation: RiskValidationResult;
  validationDiagnostic: ValidationDiagnostic;

  // Separated statistical performance metrics (never conflated with Setup Quality Score)
  historicalStats: {
    winRatePct: number | null;
    expectancyUsd: number | null;
    profitFactor: number | null;
  };

  status: SignalStatus;
  stopConditionReason?: string;
}

export interface MasterTrader {
  traderId: string;
  name: string;
  adapterSource: 'AUTHORIZED_API' | 'ADAPTER_DEMO';
  trackRecordDays: number;
  totalRoiPct: number;
  realizedPnlUsd: number;
  unrealizedPnlUsd: number | null;
  winRatePct: number;
  totalTrades: number;
  avgProfitUsd: number;
  avgLossUsd: number;
  profitFactor: number;
  maxDrawdownPct: number;
  avgHoldingHours: number;
  riskRewardRatio: number;
  activePositionsCount: number;
  monthlyConsistencyScore: number;
  liquidationCount: number;
  avgLeverage: number;
  topInstruments: string[];
  qualityScore: number;
  passesInitialFilter: boolean;
  filterFailures: string[];
  drawdownPenaltyApplied: number;
}

export type CopySignalAction =
  | 'FOLLOW_SIGNAL'
  | 'WAIT_FOR_PULLBACK'
  | 'WAIT_FOR_CONFIRMATION'
  | 'TOO_LATE_TO_ENTER'
  | 'REJECT_SIGNAL'
  | 'DATA_UNAVAILABLE';

export interface CopyTraderPosition {
  id: string;
  traderId: string;
  traderName: string;
  traderQualityScore: number;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  traderEntryPrice: number;
  currentMarketPrice: number;
  leverage: number;
  openedAt: number;
  openedAtWib: string;
  priceDeviationPct: number;
  viableEntryZone: [number, number];
  suggestedStopLoss: number;
  suggestedTakeProfit: number;
  estimatedRiskReward: number;
  action: CopySignalAction;
  rationale: string;
}

export interface CopyTraderFilterConfig {
  minTrackRecordDays: number;
  minClosedTrades: number;
  minProfitFactor: number;
  minWinRatePct: number;
  maxDrawdownPct: number;
  disallowRepeatedLiquidations: boolean;
}

export interface MarketNewsItem {
  id: string;
  title: string;
  source: string;
  publishedAt: number;
  publishedAtWib: string;
  relatedAssets: string[];
  relevance: 'HIGH' | 'MEDIUM' | 'LOW';
  sentiment: 'BULLISH' | 'BEARISH' | 'NEUTRAL';
  summary: string;
}

export interface TokenUnlockItem {
  id: string;
  asset: string;
  symbol: string;
  unlockDateWib: string;
  unlockAmountUsd: number;
  circulatingSupplyPct: number;
  riskLevel: 'HIGH' | 'MEDIUM' | 'LOW';
}

export interface MarketIntelligenceData {
  timestamp: number;
  fearGreedIndex: number;
  fearGreedLabel: 'Extreme Fear' | 'Fear' | 'Neutral' | 'Greed' | 'Extreme Greed';
  btcDominancePct: number;
  globalFundingAvgPct: number | null;
  totalOpenInterestUsd: number;
  news: MarketNewsItem[];
  tokenUnlocks: TokenUnlockItem[];
  fundamentalAlerts: {
    id: string;
    severity: 'HIGH' | 'MEDIUM' | 'LOW';
    asset: string;
    title: string;
    detail: string;
    timestampWib: string;
  }[];
}

export interface SignalWeights {
  technical: number; // default 30
  structure: number; // default 25
  volumeConfirmation: number; // default 20
  mtf: number; // default 15
  derivatives: number; // default 10
}

export interface AppSettings {
  dataMode: 'AUTO' | 'DEMO';
  weights: SignalWeights;
  copyTraderFilters: CopyTraderFilterConfig;
  browserNotificationsEnabled: boolean;
  preferredTimeframe: Timeframe;
  timezone: 'Asia/Jakarta';
  autoScanEnabled: boolean; // default false (manual scanning)
}

export type WsConnectionStatus =
  | 'CONNECTING'
  | 'CONNECTED'
  | 'RECONNECTING'
  | 'DEGRADED'
  | 'DISCONNECTED'
  | 'ERROR';

export interface WsHealthState {
  status: WsConnectionStatus;
  connected: boolean;
  lastSuccessfulConnectionAt: number | null;
  lastMessageAt: number | null;
  reconnectCount: number;
  currentRetryAttempt: number;
  nextRetryDelayMs: number | null;
  lastError: string | null;
  heartbeatStatus: 'HEALTHY' | 'TIMEOUT' | 'IDLE';
  dataFreshnessMs: number | null;
  generationId: number;
  subscribedCount: number;
}

export interface ProviderHealth {
  bybitRest: {
    available: boolean;
    mode: DataMode;
    latencyMs: number | null;
    lastChecked: number;
    lastError: string | null;
  };
  bybitWs: WsHealthState;
  fundingCacheCount: number;
  tradingViewMcp: { configured: boolean; fallbackActive: boolean };
  copyTraderAdapter: { configured: boolean; fallbackActive: boolean };
}

export interface PaperPosition {
  id: string;
  signalId: string | null;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  entryPrice: number;
  stopLoss: number;
  takeProfit1: number;
  takeProfit2: number;
  takeProfit3: number;
  qty: number;
  leverage: number;
  marginUsd: number;
  marginIdr: number;
  openedAt: number;
  openedAtWib: string;
  status: 'OPEN' | 'CLOSED';
  exitPrice?: number;
  closedAt?: number;
  closedAtWib?: string;
  realizedPnlUsd?: number;
  realizedPnlIdr?: number;
  feesPaidUsd: number;
  fundingCostUsd?: number;
  netPnlBreakdown?: CompletePnlBreakdown;
  rMultiple?: number;
  notes?: string;
}

export interface TradeJournalEntry {
  id: string;
  paperPositionId: string | null;
  signalId: string | null;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  entryPrice: number;
  exitPrice: number;
  qty: number;
  leverage: number;
  netPnlUsd: number;
  netPnlIdr: number;
  rMultiple: number;
  outcome: 'WIN' | 'LOSS' | 'BREAKEVEN';
  setupType: string;
  notes: string;
  createdAt: number;
  createdAtWib: string;
}

export interface BacktestConfig {
  symbol: string;
  timeframe: Timeframe;
  strategy: 'MTF_TREND_PULLBACK' | 'STRUCTURE_BOS_FVG' | 'MOMENTUM_SQUEEZE_BREAKOUT';
  initialCapitalUsd: number;
  riskPerTradePct: number;
  leverage: number;
  feePct: number;
  slippagePct: number;
  spreadPct?: number;
  walkForwardSplitPct: number;
}

export interface BacktestTrade {
  id: number;
  direction: 'LONG' | 'SHORT';
  entryTime: number;
  exitTime: number;
  entryPrice: number;
  exitPrice: number;
  stopLoss: number;
  takeProfit: number;
  grossPnlUsd: number;
  feesUsd: number;
  spreadCostUsd: number;
  slippageUsd: number;
  fundingCashflowUsd: number;
  pnlUsd: number;
  feesAndSlippageUsd: number;
  rMultiple: number;
  holdingHours: number;
  sampleSegment: 'IN_SAMPLE' | 'OUT_OF_SAMPLE';
  exitReason: 'TP_HIT' | 'SL_HIT' | 'SIGNAL_REVERSE' | 'END_OF_DATA';
}

export interface BacktestResult {
  config: BacktestConfig;
  candleCount: number;
  totalTrades: number;
  winRatePct: number;
  profitFactor: number;
  maxDrawdownPct: number;
  averageRMultiple: number;
  expectancyUsd: number;
  consecutiveLosses: number;
  averageHoldingHours: number;
  netRoiPct: number;
  netPnlAfterFeesUsd: number;
  totalFeesUsd: number;
  totalFundingCashflowUsd: number;
  finalEquityUsd: number;
  inSampleMetrics: {
    trades: number;
    winRatePct: number;
    profitFactor: number;
    netPnlUsd: number;
  };
  outOfSampleMetrics: {
    trades: number;
    winRatePct: number;
    profitFactor: number;
    netPnlUsd: number;
  };
  equityCurve: { time: number; equity: number; segment: 'IN_SAMPLE' | 'OUT_OF_SAMPLE' }[];
  trades: BacktestTrade[];
  lookAheadBiasVerified: true;
  fundingSourceLabel: 'HISTORICAL_BYBIT' | 'ESTIMATED_HISTORICAL' | 'NO_SETTLEMENT_CROSSED';
}

export interface AlertLog {
  id: string;
  signalId: string;
  pair: string;
  eventType:
    | 'SCANNER_DETECTED'
    | 'ENTRY_READY'
    | 'MISSED_ENTRY'
    | 'TP1_HIT'
    | 'TP2_HIT'
    | 'TP3_HIT'
    | 'SL_HIT'
    | 'INVALIDATED'
    | 'EXPIRED';
  message: string;
  timestamp: number;
  timestampWib: string;
  read: boolean;
}
