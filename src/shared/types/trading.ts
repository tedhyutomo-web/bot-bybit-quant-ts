import type { DataMode, Timeframe } from './market';
import type { CompletePnlBreakdown } from './signal';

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
  strategy: 'QUANT_MTF_LIVE_SYNC';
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
  exitReason: 'TP_HIT' | 'SL_HIT' | 'BREAKEVEN_SL_HIT' | 'SIGNAL_REVERSE' | 'END_OF_DATA';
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
  mtfSynchronized?: boolean;
  degradedBacktestMode?: boolean;
  degradedReason?: string;
  scoreThresholdUsed?: number;
}

export type LivePaperTradeStatus = 'OPEN' | 'PARTIAL_TP1' | 'CLOSED';

export type LivePaperTradeExitReason =
  | 'TP2_HIT'
  | 'SL_HIT'
  | 'BREAKEVEN_SL_HIT'
  | 'MANUAL_RESET';

export interface LivePaperTrade {
  id: string;
  signalId: string;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  status: LivePaperTradeStatus;
  entryPrice: number;
  initialStopLoss: number;
  stopLoss: number;
  breakevenPrice: number;
  slMovedToBreakeven: boolean;
  takeProfit1: number;
  takeProfit2: number;
  takeProfit3: number;
  initialQty: number;
  remainingQty: number;
  leverage: number;
  marginUsd: number;
  riskUsd: number;
  spreadPct: number;
  takerFeePct: number;
  entryFundingRate: number;
  fundingIntervalHours: number;
  openedAt: number;
  openedAtWib: string;
  tp1HitAt: number | null;
  tp1HitAtWib: string | null;
  closedAt: number | null;
  closedAtWib: string | null;
  exitPrice: number | null;
  exitReason: LivePaperTradeExitReason | null;
  lastMarkPrice: number;
  lastUpdatedAt: number;
  highestPrice: number;
  lowestPrice: number;
  mfePct: number;
  mfeR: number;
  maePct: number;
  maeR: number;
  tp1RealizedPnlUsd: number;
  finalRealizedPnlUsd: number;
  totalRealizedPnlUsd: number;
  unrealizedPnlUsd: number;
  totalFeesUsd: number;
  totalSlippageUsd: number;
  totalSpreadCostUsd: number;
  totalFundingCashflowUsd: number;
  netRMultiple: number;
  confidenceScore: number;
  blendedNetRr: number;
  dataMode: DataMode;
}

export interface PaperTradingStats {
  initialCapitalUsd: number;
  currentEquityUsd: number;
  totalNetPnlUsd: number;
  netRoiPct: number;
  totalTrades: number;
  openTrades: number;
  partialTp1Trades: number;
  closedTrades: number;
  winningTrades: number;
  losingTrades: number;
  breakevenTrades: number;
  winRatePct: number;
  profitFactor: number;
  averageMfePct: number;
  averageMfeR: number;
  averageMaePct: number;
  averageMaeR: number;
  averageNetRMultiple: number;
  averageHoldingHours: number;
  totalFeesAndCostsUsd: number;
  totalFundingCashflowUsd: number;
  equityCurve: {
    time: number;
    timeWib: string;
    equityUsd: number;
    tradeId: string;
    symbol: string;
    netPnlUsd: number;
  }[];
}
