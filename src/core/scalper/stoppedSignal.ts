import { evaluateTradeRisk } from '../../engines/riskEngine';
import type {
  InstrumentSpec,
  MarketTicker,
  MultiTimeframeAnalysis,
  RiskConfig,
  SignalWeights,
  TradingSignal,
  ValidationDiagnostic,
} from '../../shared/types';

export type StoppedSignalStatus =
  | 'NO_TRADE'
  | 'INSUFFICIENT_DATA'
  | 'CONFLICTING_SIGNAL'
  | 'FUNDING_UNAVAILABLE'
  | 'DATA_STALE';

export type SignalTimestamps = Pick<
  TradingSignal,
  | 'signalCreatedAt'
  | 'signalCreatedAtWib'
  | 'marketDataTimestamp'
  | 'marketDataTimestampWib'
  | 'lastValidationTimestamp'
  | 'lastValidationTimestampWib'
  | 'entryValidUntil'
  | 'entryValidUntilWib'
  | 'signalExpiration'
  | 'signalExpirationWib'
  | 'estimatedHoldingDuration'
  | 'nextReviewTime'
  | 'nextReviewTimeWib'
>;

export function buildStoppedSignal(params: {
  id: string;
  ticker: MarketTicker;
  mtf: MultiTimeframeAnalysis;
  status: StoppedSignalStatus;
  reason: string;
  timestamps: SignalTimestamps;
  weights: SignalWeights;
  riskConfig: RiskConfig;
  instrument: InstrumentSpec;
  validationDiagnostic: ValidationDiagnostic;
  historicalStats: { winRatePct: number | null; expectancyUsd: number | null; profitFactor: number | null };
}): TradingSignal {
  const { ticker, mtf, status, reason, timestamps, weights, riskConfig, instrument, validationDiagnostic, historicalStats } = params;
  const safePrice = Number.isFinite(ticker.lastPrice) && ticker.lastPrice > 0 ? ticker.lastPrice : 0;
  const riskValidation = evaluateTradeRisk({
    direction: 'NEUTRAL',
    entryPrice: safePrice,
    stopLoss: safePrice,
    takeProfit1: safePrice,
    takeProfit2: safePrice,
    takeProfit3: safePrice,
    spreadPct: Number.isFinite(ticker.spreadPct) ? ticker.spreadPct : 0.02,
    turnover24h: Number.isFinite(ticker.turnover24h) ? ticker.turnover24h : 0,
    fundingData: mtf.derivatives.fundingData,
    estimatedHoldingHours: 4,
    instrument,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    config: riskConfig,
  });

  const isNoTrade = status === 'NO_TRADE';
  const spreadPct = Number.isFinite(ticker.spreadPct) ? ticker.spreadPct : 0;
  const bidDepth = mtf.orderBook.bids
    .slice(0, 20)
    .reduce((acc, lvl) => acc + (Number.isFinite(lvl.price * lvl.size) ? lvl.price * lvl.size : 0), 0);
  const askDepth = mtf.orderBook.asks
    .slice(0, 20)
    .reduce((acc, lvl) => acc + (Number.isFinite(lvl.price * lvl.size) ? lvl.price * lvl.size : 0), 0);
  const obDepth = Math.round(bidDepth + askDepth);
  const atrPct = mtf.timeframes['15']?.indicators.atrPct ?? null;
  const volatilityRegime =
    atrPct !== null && atrPct > 3.5 ? 'EXTREME' : atrPct !== null && atrPct >= 2.2 ? 'HIGH' : 'NORMAL';

  return {
    id: params.id,
    pair: ticker.symbol,
    exchange: 'Bybit',
    category: instrument.category,
    marketType: ticker.marketType,
    direction: 'NEUTRAL',
    signalSource: 'Mesin Intelijen Kuantitatif',
    confidenceScore: 0,
    signalQualityGrade: 'Reject',
    entryType: mtf.entryType,
    dataMode: ticker.dataMode,
    entryPrice: safePrice,
    entryZoneMin: safePrice,
    entryZoneMax: safePrice,
    stopLoss: 0,
    takeProfit1: 0,
    takeProfit2: 0,
    takeProfit3: 0,
    recommendedLeverage: 1,
    riskRewardRatio: 0,
    netRiskRewardRatio: 0,
    positionSizeRecommendationUsd: 0,
    positionSizeRecommendationIdr: 0,
    positionQty: 0,
    riskPercentage: riskConfig.riskPerTradePct,
    ...timestamps,
    trendDirection: `4H ${mtf.macroTrend4H} · 1H ${mtf.primaryTrend1H} · 15M ${mtf.setupDirection15M} · 5M ${mtf.entryTrigger5M}`,
    marketStructureSummary: 'Tidak ada setup struktur yang layak transaksi',
    momentumSummary: 'Momentum belum selaras atau data belum lengkap',
    volumeConfirmation: `RelVol ${mtf.derivatives.relativeVolume !== null ? `${mtf.derivatives.relativeVolume.toFixed(2)}x` : 'N/A'}`,
    fundingAnalysis:
      ticker.fundingRate !== null ? `Funding ${(ticker.fundingRate * 100).toFixed(4)}%` : 'Funding Tidak Tersedia',
    openInterestAnalysis: `OI Δ24j ${mtf.derivatives.openInterestChangePct24h.toFixed(2)}%`,
    supportResistanceSummary: '—',
    algorithmExplanation: reason,
    copyTraderConfirmation: null,
    confluenceStatus: status === 'CONFLICTING_SIGNAL' ? 'CONFLICT' : 'QUANT_ONLY',
    sourceComparison: [],
    confidenceBreakdown: {
      technicalScore: 0,
      structureScore: 0,
      volumeScore: 0,
      mtfScore: 0,
      derivativesScore: 0,
      weightedTotal: 0,
      weightsUsed: weights,
    },
    riskValidation,
    validationDiagnostic,
    historicalStats,
    marketRegime: mtf.marketRegime,
    strategyMode: mtf.strategyMode,
    microstructureSummary: [
      mtf.timeframes['15']?.indicators.hvnProfile?.nearestHvn
        ? `HVN @ ${mtf.timeframes['15'].indicators.hvnProfile.nearestHvn}`
        : null,
      mtf.timeframes['15']?.indicators.heavyAbsorption?.detected
        ? `Absorption ${mtf.timeframes['15'].indicators.heavyAbsorption.direction} (${mtf.timeframes['15'].indicators.heavyAbsorption.strength}/100)`
        : null,
      mtf.orderBook.domMbo
        ? `MBO/DOM ${mtf.orderBook.domMbo.mboPressureScore >= 0 ? '+' : ''}${mtf.orderBook.domMbo.mboPressureScore.toFixed(0)} (${mtf.orderBook.domMbo.dominantWallBias})`
        : null,
    ]
      .filter(Boolean)
      .join(' · ') || undefined,
    validationScore: 0,
    riskScore: 0,
    compositeRankScore: 0,
    advancedValidation: {
      validationStatus: isNoTrade ? 'WARNING' : 'VETO',
      vetoStatus: !isNoTrade,
      validationScore: 0,
      technicalScore: 0,
      riskScore: 0,
      confidenceScore: 0,
      volatilityRegime,
      spreadPct,
      estimatedSlippagePct: 0,
      estimatedSlippageUsd: 0,
      liquidityStatus: obDepth > 10_000 ? 'ADEQUATE' : 'INSUFFICIENT',
      orderBookDepthUsd: obDepth,
      marketImpactPct: 0,
      volumeConfirmationStatus: 'UNCONFIRMED',
      mtfConfirmationStatus: status === 'CONFLICTING_SIGNAL' ? 'CONFLICT' : 'PARTIAL',
      entryDistancePct: 0,
      liquidationDistancePct: 0,
      liquidationRiskLevel: 'LOW',
      estimatedGrossPnlUsd: 0,
      estimatedNetPnlUsd: 0,
      estimatedNetPnlPct: 0,
      totalTradingFeesUsd: 0,
      dataAgeMs: Math.max(0, timestamps.signalCreatedAt - ticker.timestamp),
      finalTradingDecision: isNoTrade ? 'NO_TRADE' : 'REJECT_VETO',
      validationReasons: [],
      warningReasons: isNoTrade ? [reason] : [],
      vetoReasons: isNoTrade ? [] : [reason],
      gates: [],
      validatedAt: timestamps.signalCreatedAt,
      validatedAtWita: timestamps.signalCreatedAtWib,
    },
    status,
    stopConditionReason: reason,
  };
}
