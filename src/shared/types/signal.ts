import type {
  CandleIntegrityReport,
  DataMode,
  DerivativesMetrics,
  FundingSettlementSummary,
  MarketStructure,
  MarketType,
  OrderBookSnapshot,
  SignalDirection,
  TechnicalIndicators,
  Timeframe,
} from './market';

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

export interface SignalWeights {
  technical: number; // default 30
  structure: number; // default 25
  volumeConfirmation: number; // default 20
  mtf: number; // default 15
  derivatives: number; // default 10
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

export type MarketRegime =
  | 'TRENDING_BULL'
  | 'TRENDING_BEAR'
  | 'SIDEWAYS_RANGE'
  | 'REVERSAL_TRANSITION';

export type SetupStrategyMode =
  | 'TREND_CONTINUATION'
  | 'RANGE_MEAN_REVERSION'
  | 'REVERSAL_ABSORPTION'
  | 'CONFLICT_BLOCKED';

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
  momentumConfirm3M?: 'BULLISH' | 'BEARISH' | 'NEUTRAL'; // 3M Momentum Confirmation
  precisionTiming1M: 'BULLISH' | 'BEARISH' | 'NEUTRAL';
  marketRegime?: MarketRegime;
  strategyMode?: SetupStrategyMode;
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
  backtestMode?: boolean;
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
  pnlAtTp1?: CompletePnlBreakdown;
  pnlAtTp2: CompletePnlBreakdown;
  grossRiskReward: number;
  netRiskReward: number;
  blendedNetRiskReward: number;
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

  marketRegime?: MarketRegime;
  strategyMode?: SetupStrategyMode;
  microstructureSummary?: string;

  validationScore?: number;
  riskScore?: number;
  compositeRankScore?: number;
  advancedValidation?: SignalValidationReport;

  status: SignalStatus;
  stopConditionReason?: string;
}

export type ValidationPreset = 'CONSERVATIVE' | 'BALANCED' | 'AGGRESSIVE';
export type ValidationStatus = 'VALID' | 'WARNING' | 'VETO';
export type VolatilityRegime = 'NORMAL' | 'HIGH' | 'EXTREME';
export type ValidationGateName =
  | 'liquidity'
  | 'spread'
  | 'netProfit'
  | 'slippage'
  | 'volume'
  | 'mtf'
  | 'entryDistance'
  | 'liquidationRisk'
  | 'dataIntegrity'
  | 'extremeVolatility';

export interface ValidationGateResult {
  gate: ValidationGateName;
  label: string;
  status: ValidationStatus;
  score: number; // 0-100
  reason: string;
  metrics?: Record<string, number | string | boolean | null>;
}

export interface ValidationConfig {
  preset: ValidationPreset;
  maxSpreadPct: number;
  minLiquidityTurnoverUsd: number;
  minOrderBookDepthUsd: number;
  minRelativeVolume: number;
  maxSlippagePct: number;
  minNetProfitUsd: number;
  minRiskReward: number;
  maxEntryDistancePct: number;
  maxLeverage: number;
  minLiquidationDistancePct: number;
  dataFreshnessThresholdMs: number;
  extremeVolatilityAtrPct: number;
  mtfTimeframes: Timeframe[];
}

export interface SignalValidationReport {
  validationStatus: ValidationStatus;
  vetoStatus: boolean;
  validationScore: number;
  technicalScore: number;
  riskScore: number;
  confidenceScore: number;
  volatilityRegime: VolatilityRegime;
  spreadPct: number;
  estimatedSlippagePct: number;
  estimatedSlippageUsd: number;
  liquidityStatus: 'ADEQUATE' | 'THIN' | 'INSUFFICIENT';
  orderBookDepthUsd: number;
  marketImpactPct: number;
  volumeConfirmationStatus: 'CONFIRMED' | 'WEAK' | 'UNCONFIRMED';
  mtfConfirmationStatus: 'ALIGNED' | 'PARTIAL' | 'CONFLICT';
  entryDistancePct: number;
  liquidationDistancePct: number;
  liquidationRiskLevel: 'LOW' | 'MODERATE' | 'HIGH' | 'CRITICAL';
  estimatedGrossPnlUsd: number;
  estimatedNetPnlUsd: number;
  estimatedNetPnlPct: number;
  totalTradingFeesUsd: number;
  dataAgeMs: number;
  finalTradingDecision:
    | 'PROCEED_TOP_RANKING'
    | 'WATCH_WITH_CAUTION'
    | 'REJECT_VETO'
    | 'NO_TRADE';
  validationReasons: string[];
  warningReasons: string[];
  vetoReasons: string[];
  gates: ValidationGateResult[];
  validatedAt: number;
  validatedAtWita: string;
}

export interface ValidationSummaryStats {
  totalCandidates: number;
  totalValid: number;
  totalWarning: number;
  totalVeto: number;
  totalNoTrade: number;
  top5Count: number;
  bestPickSymbol: string | null;
  lastUpdatedAt: number;
  lastUpdatedAtWita: string;
}

export interface ValidationHistoryEntry {
  id: string;
  signalId: string;
  symbol: string;
  direction: SignalDirection;
  timeframe: Timeframe;
  validationStatus: ValidationStatus | 'NO_TRADE';
  vetoStatus: boolean;
  technicalScore: number;
  validationScore: number;
  riskScore: number;
  confidenceScore: number;
  netProfitPotentialUsd: number;
  netProfitPotentialPct: number;
  netRiskReward: number;
  spreadPct: number;
  estimatedSlippagePct: number;
  volatilityRegime: VolatilityRegime;
  finalTradingDecision: string;
  signalStatus: SignalStatus;
  validationReasons: string[];
  warningReasons: string[];
  vetoReasons: string[];
  statusTransitionNote?: string | null;
  createdAt: number;
  createdAtWita: string;
  updatedAt: number;
  updatedAtWita: string;
}

export interface ValidationConfigAuditEntry {
  id: string;
  action: string;
  preset: ValidationPreset;
  changedFields: string[];
  previousJson: string;
  nextJson: string;
  createdAt: number;
  createdAtWita: string;
}
