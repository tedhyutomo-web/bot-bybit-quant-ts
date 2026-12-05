import { validateCandleIntegrity } from './candleIntegrity';
import {
  DEFAULT_SIGNAL_WEIGHTS,
  MIN_PUBLISHING_SCORE,
  computeSignalCompositeRankScore,
  evaluateFinalEligibility,
  scoreQuantitativeComponents,
  validateSignalMetrics,
} from './signalRanker';
import {
  DEFAULT_VALIDATION_CONFIG,
  evaluateAdvancedValidation,
} from './validationEngine';
import {
  calculateRelativeVolume,
  computeAllTechnicalIndicators,
} from '../engines/indicators';
import { analyzeMarketStructure } from '../engines/marketStructure';
import { evaluateTradeRisk } from '../engines/riskEngine';
import { formatMakassarTime } from '../engines/timeUtils';
import type {
  Candle,
  ConfluenceStatus,
  CopyTraderPosition,
  DerivativesMetrics,
  InstrumentSpec,
  MarketScannerItem,
  MarketTicker,
  MultiTimeframeAnalysis,
  OrderBookSnapshot,
  RiskConfig,
  ScannerTag,
  SignalDirection,
  SignalStatus,
  SignalWeights,
  SourceOpinion,
  TradingSignal,
  ValidationConfig,
  WsHealthState,
} from '../shared/types';
import { nextSignalId, safeTickRound } from './scalper/constants';
import { analyzeMultiTimeframe } from './scalper/timeframeAnalyzer';
import { computeSignalPricesAndTargets } from './scalper/tpOptimizer';
import { buildStoppedSignal } from './scalper/stoppedSignal';

export { DEFAULT_SIGNAL_WEIGHTS } from './signalRanker';
export { safeTickRound, analyzeMultiTimeframe };

export function scoreScannerOpportunity(
  ticker: MarketTicker,
  candles15m: Candle[],
  orderBook: OrderBookSnapshot,
  derivatives: DerivativesMetrics
): MarketScannerItem {
  const integrity = validateCandleIntegrity(candles15m, '15', { minConfirmedCandles: 50 });
  const evalCandles = integrity.confirmedCandles;
  const indicators = computeAllTechnicalIndicators(evalCandles);
  const structure = analyzeMarketStructure(evalCandles);
  const relVol = calculateRelativeVolume(evalCandles, 20);
  const tags: ScannerTag[] = [];

  const dataValid =
    integrity.valid &&
    Number.isFinite(ticker.lastPrice) &&
    ticker.lastPrice > 0 &&
    indicators.atrPct !== null &&
    indicators.atrPct > 0 &&
    relVol.relativeVolume !== null;

  if (!dataValid) {
    return {
      symbol: ticker.symbol,
      marketType: ticker.marketType,
      isPriority: ticker.isPriority,
      lastPrice: ticker.lastPrice,
      priceChange24hPct: ticker.priceChange24hPct,
      turnover24h: ticker.turnover24h,
      spreadPct: ticker.spreadPct,
      atrPct: null,
      fundingRate: ticker.fundingRate,
      fundingStatus: derivatives.fundingStatus,
      openInterestChangePct24h: derivatives.openInterestChangePct24h,
      relativeVolume: null,
      orderBookImbalanceScore: Number(orderBook.imbalanceScore.toFixed(1)),
      opportunityScore: null,
      suggestedDirection: 'NEUTRAL',
      tags: [],
      liquidityGrade: 'LOW',
      dataValid: false,
      dataMode: ticker.dataMode,
      timestamp: ticker.timestamp,
    };
  }

  const atrPct = indicators.atrPct!;
  const relVolVal = relVol.relativeVolume!;

  if (relVol.volumeSpikeDetected || relVolVal >= 1.65) {
    tags.push('ABNORMAL_VOLUME');
  }
  if (Math.abs(derivatives.openInterestChangePct24h) >= 4.0) {
    tags.push('OI_SURGE');
  }
  if (ticker.fundingRate !== null && Math.abs(ticker.fundingRate) >= 0.0004) {
    tags.push('EXTREME_FUNDING');
  }
  if (atrPct >= 0.75 || Math.abs(ticker.priceChange24hPct) >= 4.5) {
    tags.push('HIGH_VOLATILITY');
  }
  if (Math.abs(orderBook.imbalanceScore) >= 18) {
    tags.push('ORDERBOOK_IMBALANCE');
  }
  if (structure.lastBOS?.direction === 'BULLISH') {
    tags.push('BREAKOUT');
  } else if (structure.lastBOS?.direction === 'BEARISH') {
    tags.push('BREAKDOWN');
  }

  if (
    ticker.fundingRate !== null &&
    ticker.fundingRate <= -0.0002 &&
    derivatives.openInterestChangePct24h > 2.5
  ) {
    tags.push('SHORT_SQUEEZE_RISK');
  } else if (
    ticker.fundingRate !== null &&
    ticker.fundingRate >= 0.00035 &&
    derivatives.openInterestChangePct24h > 2.5
  ) {
    tags.push('LONG_SQUEEZE_RISK');
  }

  const liquidityScore = Math.min(25, Math.max(0, (Math.log10(Math.max(1, ticker.turnover24h)) - 6) * 8));
  const spreadPenalty = Math.min(20, ticker.spreadPct * 120);
  const volumeScore = Math.min(20, relVolVal * 9);
  const volatilityHeadroomScore =
    atrPct > 0.2 && atrPct < 2.8 ? 15 : atrPct >= 2.8 ? 8 : 5;
  const derivativesScore =
    Math.min(15, Math.abs(derivatives.openInterestChangePct24h) * 2) +
    Math.min(10, Math.abs(orderBook.imbalanceScore) * 0.35);
  const structureBonus = structure.lastBOS || structure.lastCHoCH ? 12 : 4;
  const overextendedPenalty = Math.abs(ticker.priceChange24hPct) > 12 ? 12 : 0;

  const rawOpp =
    liquidityScore +
    volumeScore +
    volatilityHeadroomScore +
    derivativesScore +
    structureBonus -
    spreadPenalty -
    overextendedPenalty +
    (ticker.isPriority ? 6 : 0);

  const opportunityScore = Math.max(0, Math.min(100, Math.round(rawOpp)));

  let bullBias = 0;
  let bearBias = 0;
  const domPressure = orderBook.domMbo?.mboPressureScore ?? orderBook.imbalanceScore;
  if (structure.structureBias === 'BULLISH') bullBias += 2;
  else if (structure.structureBias === 'BEARISH') bearBias += 2;
  if (domPressure > 10) bullBias += 1.2;
  else if (domPressure < -10) bearBias += 1.2;
  if (indicators.macd && indicators.macd.histogram > 0) bullBias += 1;
  else if (indicators.macd && indicators.macd.histogram < 0) bearBias += 1;
  if (indicators.heavyAbsorption?.detected) {
    if (indicators.heavyAbsorption.direction === 'BULLISH') bullBias += 1.5;
    else if (indicators.heavyAbsorption.direction === 'BEARISH') bearBias += 1.5;
  }
  if (indicators.orderflow?.cvdTrend === 'BULLISH') bullBias += 0.8;
  else if (indicators.orderflow?.cvdTrend === 'BEARISH') bearBias += 0.8;
  if (tags.includes('SHORT_SQUEEZE_RISK')) bullBias += 1;
  if (tags.includes('LONG_SQUEEZE_RISK')) bearBias += 1;

  const suggestedDirection: SignalDirection =
    bullBias > bearBias + 0.3 ? 'LONG' : bearBias > bullBias + 0.3 ? 'SHORT' : 'NEUTRAL';

  const liquidityGrade: 'HIGH' | 'MEDIUM' | 'LOW' =
    ticker.turnover24h >= 50_000_000 && ticker.spreadPct <= 0.05
      ? 'HIGH'
      : ticker.turnover24h >= 10_000_000 && ticker.spreadPct <= 0.1
        ? 'MEDIUM'
        : 'LOW';

  return {
    symbol: ticker.symbol,
    marketType: ticker.marketType,
    isPriority: ticker.isPriority,
    lastPrice: ticker.lastPrice,
    priceChange24hPct: ticker.priceChange24hPct,
    turnover24h: ticker.turnover24h,
    spreadPct: ticker.spreadPct,
    atrPct: Number(atrPct.toFixed(3)),
    fundingRate: ticker.fundingRate,
    fundingStatus: derivatives.fundingStatus,
    openInterestChangePct24h: derivatives.openInterestChangePct24h,
    relativeVolume: Number(relVolVal.toFixed(2)),
    orderBookImbalanceScore: Number(orderBook.imbalanceScore.toFixed(1)),
    opportunityScore,
    suggestedDirection,
    tags,
    liquidityGrade,
    dataValid: true,
    dataMode: ticker.dataMode,
    timestamp: ticker.timestamp,
  };
}

export interface GenerateSignalInput {
  ticker: MarketTicker;
  instrument: InstrumentSpec;
  mtf: MultiTimeframeAnalysis;
  riskConfig: RiskConfig;
  weights?: SignalWeights;
  copyTraderPosition?: CopyTraderPosition | null;
  currentOpenPositions: number;
  lastEntryTimestampMs?: number | null; // Waktu entry posisi terakhir yang terbuka
  entryCooldownMs?: number;             // Jeda minimal antar entry (default 60 menit)
  maxConcurrentOrders?: number;         // Maksimal posisi aktif (default 2)
  todayRealizedLossPct: number;
  nowMs?: number;
  backtestMode?: boolean;
  validationConfig?: ValidationConfig;
  wsHealth?: WsHealthState | null;
  historicalStats?: {
    winRatePct: number | null;
    expectancyUsd: number | null;
    profitFactor: number | null;
  };
}

export function generateTradingSignal(input: GenerateSignalInput): TradingSignal {
  const {
    ticker,
    instrument,
    mtf,
    riskConfig,
    weights = DEFAULT_SIGNAL_WEIGHTS,
    copyTraderPosition,
    currentOpenPositions,
    todayRealizedLossPct,
    nowMs,
    backtestMode = false,
    validationConfig = DEFAULT_VALIDATION_CONFIG,
    wsHealth = null,
    historicalStats = { winRatePct: null, expectancyUsd: null, profitFactor: null },
  } = input;

  const now = nowMs ?? Date.now();
  const tf15 = mtf.timeframes['15'];

  const baseTimestamps = {
    signalCreatedAt: now,
    signalCreatedAtWib: formatMakassarTime(now),
    marketDataTimestamp: ticker.timestamp,
    marketDataTimestampWib: formatMakassarTime(ticker.timestamp),
    lastValidationTimestamp: now,
    lastValidationTimestampWib: formatMakassarTime(now),
    entryValidUntil: now + 45 * 60 * 1000,
    entryValidUntilWib: formatMakassarTime(now + 45 * 60 * 1000),
    signalExpiration: now + 4 * 3600 * 1000,
    signalExpirationWib: formatMakassarTime(now + 4 * 3600 * 1000),
    estimatedHoldingDuration: 'Estimasi 2–8 jam (Intraday Swing / Mini-Swing; bukan jaminan waktu target)',
    nextReviewTime: now + 15 * 60 * 1000,
    nextReviewTimeWib: formatMakassarTime(now + 15 * 60 * 1000),
  };

  const maxOrders = input.maxConcurrentOrders ?? 2;
  const cooldownMs = input.entryCooldownMs ?? 45 * 60 * 1000; // Default jeda 45 menit

  // GATE 0A: Batas Maksimal 2 Posisi Aktif
  if (currentOpenPositions >= maxOrders) {
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'RISK_REJECTED',
      reason: `Batas maksimal ${maxOrders} posisi aktif tercapai (${currentOpenPositions}/${maxOrders}).`,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic: { valid: true, missingMetrics: [], invalidMetrics: [], validationReason: 'OK' },
      historicalStats,
    });
  }

  // GATE 0B: Jeda Antar-Order (Cegah 2 Koin Masuk di Cuaca Pasar yang Sama)
  if (
    currentOpenPositions > 0 &&
    input.lastEntryTimestampMs &&
    now - input.lastEntryTimestampMs < cooldownMs
  ) {
    const sisaMenit = Math.ceil((cooldownMs - (now - input.lastEntryTimestampMs)) / 60000);
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'RISK_REJECTED',
      reason: `Jeda anti-korelasi aktif: tunggu ${sisaMenit} menit lagi sebelum membuka posisi kedua.`,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic: { valid: true, missingMetrics: [], invalidMetrics: [], validationReason: 'OK' },
      historicalStats,
    });
  }

  // STAGE 1: Strict Data Completeness Validation
  const validationDiagnostic = validateSignalMetrics({
    ticker,
    mtf,
    nowMs: now,
    maxTickerStaleMs: validationConfig.dataFreshnessThresholdMs,
  });
  if (!validationDiagnostic.valid) {
    const isStale = validationDiagnostic.invalidMetrics.some((m) => m.includes('stale'));
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: isStale && validationDiagnostic.missingMetrics.length === 0 ? 'DATA_STALE' : 'INSUFFICIENT_DATA',
      reason: validationDiagnostic.validationReason,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic,
      historicalStats,
    });
  }

  if (riskConfig.requireFundingData && mtf.derivatives.fundingStatus !== 'VALID') {
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'FUNDING_UNAVAILABLE',
      reason: `Data funding wajib tersedia namun berstatus ${mtf.derivatives.fundingStatus}.`,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic,
      historicalStats,
    });
  }

  if (mtf.hasConflict && mtf.conflictDetail) {
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'CONFLICTING_SIGNAL',
      reason: mtf.conflictDetail,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic,
      historicalStats,
    });
  }

  if (!mtf.setup15MValid) {
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'NO_TRADE',
      reason: 'Timeframe 15M belum membentuk setup struktur/momentum yang valid.',
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic,
      historicalStats,
    });
  }

  let bullVotes = 0;
  let bearVotes = 0;
  const tf240Adx = mtf.timeframes['240'].indicators.adx14;
  const macroWeight = tf240Adx !== null && tf240Adx < 20 ? 0.75 : 1.25;
  if (mtf.macroTrend4H === 'BULLISH') bullVotes += macroWeight;
  else if (mtf.macroTrend4H === 'BEARISH') bearVotes += macroWeight;

  if (mtf.primaryTrend1H === 'BULLISH') bullVotes += 2;
  else if (mtf.primaryTrend1H === 'BEARISH') bearVotes += 2;

  if (mtf.setupDirection15M === 'BULLISH') bullVotes += 2;
  else if (mtf.setupDirection15M === 'BEARISH') bearVotes += 2;

  if (mtf.entryTrigger5M === 'BULLISH') bullVotes += 1;
  else if (mtf.entryTrigger5M === 'BEARISH') bearVotes += 1;

  if (tf15.momentum.includes('BULL')) bullVotes += 1;
  else if (tf15.momentum.includes('BEAR')) bearVotes += 1;

  if (tf15.indicators.heavyAbsorption?.detected && tf15.indicators.heavyAbsorption.strength >= 55) {
    if (tf15.indicators.heavyAbsorption.direction === 'BULLISH') bullVotes += 1;
    else if (tf15.indicators.heavyAbsorption.direction === 'BEARISH') bearVotes += 1;
  }

  if (tf15.indicators.orderflow?.cvdTrend === 'BULLISH') bullVotes += 0.75;
  else if (tf15.indicators.orderflow?.cvdTrend === 'BEARISH') bearVotes += 0.75;

  const domScore = mtf.orderBook.domMbo?.mboPressureScore ?? mtf.orderBook.imbalanceScore;
  if (domScore > 12) bullVotes += 0.75;
  else if (domScore < -12) bearVotes += 0.75;

  const algoDirection: SignalDirection =
    bullVotes >= bearVotes + 1.4
      ? 'LONG'
      : bearVotes >= bullVotes + 1.4
        ? 'SHORT'
        : 'NEUTRAL';

  if (algoDirection === 'NEUTRAL' || mtf.independentConfirmations < 2) {
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'NO_TRADE',
      reason:
        algoDirection === 'NEUTRAL'
          ? 'Belum ada keunggulan arah kuantitatif yang cukup kuat across 4H/1H/15M.'
          : `Hanya ${mtf.independentConfirmations} kelompok indikator independen terkonfirmasi (minimum 2).`,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic,
      historicalStats,
    });
  }

  // GATE ANTI-CHASE (EMA14 EXTENSION): Tolak hanya jika harga melar > 1.3x ATR dari EMA14 15M
  const candles15m = tf15.integrity.confirmedCandles;
  const atr15 = tf15.indicators.atr14;
  if (candles15m.length >= 14 && atr15 !== null && atr15 > 0) {
    const k = 2 / (14 + 1);
    let ema14 = candles15m[0].close;
    for (let i = 1; i < candles15m.length; i++) {
      ema14 = candles15m[i].close * k + ema14 * (1 - k);
    }
    const extensionAtr = Math.abs(ticker.lastPrice - ema14) / atr15;
    if (extensionAtr > 1.3) {
      return buildStoppedSignal({
        id: nextSignalId(ticker.symbol, now),
        ticker,
        mtf,
        status: 'NO_TRADE',
        reason: `Anti-Chase (EMA14 Extension): Harga melar ${extensionAtr.toFixed(2)}x ATR dari EMA14 (> 1.30x), tunggu pullback.`,
        timestamps: baseTimestamps,
        weights,
        riskConfig,
        instrument,
        validationDiagnostic,
        historicalStats,
      });
    }
  }

  // STAGE 2: Quantitative Scoring (NO AI, NO placeholders)
  const rawBreakdown = scoreQuantitativeComponents({
    mtf,
    direction: algoDirection,
    weights,
    backtestMode,
  });

  const activeCopyPosition =
    !backtestMode &&
    copyTraderPosition &&
    copyTraderPosition.action !== 'REJECT_SIGNAL' &&
    copyTraderPosition.action !== 'DATA_UNAVAILABLE'
      ? copyTraderPosition
      : null;

  const copyOpinion: SourceOpinion = activeCopyPosition
    ? {
        source: 'COPY TRADER SIGNAL',
        direction: activeCopyPosition.direction,
        confidence: activeCopyPosition.traderQualityScore,
        available: true,
        providerName: activeCopyPosition.traderName,
        reasoning: `${activeCopyPosition.traderName} (${activeCopyPosition.action}): ${activeCopyPosition.rationale}`,
        timestamp: activeCopyPosition.openedAt,
      }
    : {
        source: 'COPY TRADER SIGNAL',
        direction: 'NEUTRAL',
        confidence: 0,
        available: false,
        reasoning: backtestMode
          ? 'Mode backtest historis (data Copy Trader live tidak digunakan).'
          : 'Tidak ada posisi Master Trader terverifikasi pada pair ini.',
        timestamp: now,
      };

  let confluenceStatus: ConfluenceStatus = 'QUANT_ONLY';
  let copyScoreModifier = 0;
  let copyModifierNote = '';

  if (copyOpinion.available && copyOpinion.direction !== 'NEUTRAL') {
    if (copyOpinion.direction === algoDirection) {
      confluenceStatus = 'CONFLUENCE SIGNAL';
      copyScoreModifier = 10;
      copyModifierNote = ` · Konfluensi Copy Trader (+10 poin)`;
    } else {
      confluenceStatus = 'CONFLICT';
      copyScoreModifier = -15;
      copyModifierNote = ` · Penalti divergensi Copy Trader ${copyOpinion.direction} (-15 poin)`;
    }
  }

  const adjustedTotalScore = Math.max(
    0,
    Math.min(100, rawBreakdown.weightedTotal + copyScoreModifier)
  );
  const confidenceBreakdown = {
    ...rawBreakdown,
    weightedTotal: adjustedTotalScore,
  };

  const eligibility = evaluateFinalEligibility(confidenceBreakdown.weightedTotal);

  const algoOpinion: SourceOpinion = {
    source: 'QUANTITATIVE ALGORITHM',
    direction: algoDirection,
    confidence: confidenceBreakdown.weightedTotal,
    available: true,
    reasoning: `${mtf.independentConfirmations} kelompok indikator independen selaras (${mtf.confirmationDetails.slice(0, 3).join('; ')})${copyModifierNote}.`,
    timestamp: now,
  };

  const sourceComparison: SourceOpinion[] = [algoOpinion, copyOpinion];

  const {
    entryPrice,
    entryZoneMin,
    entryZoneMax,
    stopLoss,
    takeProfit1,
    takeProfit2,
    takeProfit3,
    nearestObstacleDistance,
  } = computeSignalPricesAndTargets({
    direction: algoDirection,
    ticker,
    atr: tf15.indicators.atr14!,
    structure15m: tf15.structure,
    fundingRate: mtf.derivatives.fundingRate,
    instrument,
    riskConfig,
  });

  // VOLATILITY SHOCK FILTER: Tolak entry jika SL struktural melar > 2.5% (pasca-crash ekstrem)
  const rawSlDistPct = entryPrice > 0 ? (Math.abs(entryPrice - stopLoss) / entryPrice) * 100 : 0;
  if (rawSlDistPct > 2.5) {
    return buildStoppedSignal({
      id: nextSignalId(ticker.symbol, now),
      ticker,
      mtf,
      status: 'RISK_REJECTED',
      reason: `Volatility Shock Filter: Jarak SL struktural (${rawSlDistPct.toFixed(2)}%) melebihi batas aman 2.5%.`,
      timestamps: baseTimestamps,
      weights,
      riskConfig,
      instrument,
      validationDiagnostic,
      historicalStats,
    });
  }

  // Risk Management Veto Engine + 10-Gate Advanced Validation & Veto Engine (Highest Authority)
  const riskValidation = evaluateTradeRisk({
    direction: algoDirection,
    entryPrice,
    stopLoss,
    takeProfit1,
    takeProfit2,
    takeProfit3,
    spreadPct: ticker.spreadPct,
    turnover24h: ticker.turnover24h,
    fundingData: mtf.derivatives.fundingData,
    estimatedHoldingHours: 6,
    instrument,
    currentOpenPositions,
    todayRealizedLossPct,
    nearestObstacleDistance,
    nowMs: now,
    config: riskConfig,
  });

  const advancedValidation = evaluateAdvancedValidation({
    ticker,
    mtf,
    direction: algoDirection,
    entryPrice,
    entryZoneMin,
    entryZoneMax,
    stopLoss,
    takeProfit1,
    takeProfit2,
    takeProfit3,
    technicalScore: confidenceBreakdown.technicalScore,
    confidenceScore: confidenceBreakdown.weightedTotal,
    riskValidation,
    riskConfig,
    validationConfig,
    wsHealth,
    nowMs: now,
    backtestMode,
  });

  let status: SignalStatus = 'WATCHLIST';
  let stopConditionReason: string | undefined;

  if (advancedValidation.vetoStatus || !riskValidation.approved) {
    status =
      riskValidation.fundingSummary.fundingType === 'FUNDING_UNAVAILABLE' && riskConfig.requireFundingData
        ? 'FUNDING_UNAVAILABLE'
        : 'RISK_REJECTED';
    stopConditionReason =
      advancedValidation.vetoReasons[0] ?? `Veto Manajemen Risiko: ${riskValidation.vetoReasons[0]}`;
  } else if (!eligibility.eligibleForPublishing) {
    status = 'WATCHLIST';
    stopConditionReason = `Skor Kualitas Setup ${confidenceBreakdown.weightedTotal}/100 di bawah ambang batas publikasi (${MIN_PUBLISHING_SCORE}).`;
  } else if (!mtf.entry5MConfirmed) {
    status = 'WAITING_ENTRY';
    stopConditionReason = 'Setup 15M valid, namun konfirmasi entry pada timeframe 5M belum terbentuk.';
  } else if (ticker.lastPrice >= entryZoneMin && ticker.lastPrice <= entryZoneMax) {
    status = 'ENTRY_READY';
  } else {
    status = 'WAITING_ENTRY';
  }

  const fundingPctLabel =
    ticker.fundingRate !== null
      ? `${(ticker.fundingRate * 100).toFixed(4)}% / ${mtf.derivatives.fundingIntervalHours}j`
      : 'TIDAK TERSEDIA';

  const orderflow15 = tf15.indicators.orderflow;
  const hvn15 = tf15.indicators.hvnProfile;
  const absorption15 = tf15.indicators.heavyAbsorption;
  const domMbo = mtf.orderBook.domMbo;
  const orderflowNote = orderflow15
    ? ` · CVD ${orderflow15.cvdTrend} (Buy ${orderflow15.buyingPressurePct.toFixed(0)}%) · VA ${orderflow15.valueAreaPosition}`
    : '';

  const microParts: string[] = [];
  if (hvn15?.nearestHvn !== null && hvn15?.nearestHvn !== undefined) {
    microParts.push(
      `HVN @ ${hvn15.nearestHvn} (${hvn15.priceInHvnZone ? 'Zona HVN' : hvn15.priceInLvnPocket ? 'Kantong LVN' : 'Di luar HVN'})`
    );
  }
  if (absorption15?.detected) {
    microParts.push(
      `Heavy Absorption ${absorption15.direction} (${absorption15.strength}/100, RelVol ${absorption15.relVolume.toFixed(2)}x)`
    );
  } else {
    microParts.push('Heavy Absorption: Tidak Terdeteksi');
  }
  if (domMbo) {
    microParts.push(
      `MBO/DOM Pressure ${domMbo.mboPressureScore >= 0 ? '+' : ''}${domMbo.mboPressureScore.toFixed(0)} (${domMbo.dominantWallBias}, ${domMbo.bidWalls.length} Bid/${domMbo.askWalls.length} Ask Walls)`
    );
  }
  const microstructureSummary = microParts.join(' · ');

  const draftSignal: TradingSignal = {
    id: nextSignalId(ticker.symbol, now),
    pair: ticker.symbol,
    exchange: 'Bybit',
    category: instrument.category,
    marketType: ticker.marketType,
    direction: algoDirection,
    signalSource:
      confluenceStatus === 'CONFLUENCE SIGNAL'
        ? 'Intelijen Kuantitatif + Copy Trader'
        : 'Mesin Intelijen Kuantitatif',
    confidenceScore: confidenceBreakdown.weightedTotal,
    signalQualityGrade: eligibility.grade,
    entryType: mtf.entryType,
    dataMode: ticker.dataMode,

    entryPrice,
    entryZoneMin,
    entryZoneMax,
    stopLoss,
    takeProfit1,
    takeProfit2,
    takeProfit3,
    recommendedLeverage: riskValidation.recommendedLeverage,
    riskRewardRatio: riskValidation.grossRiskReward,
    netRiskRewardRatio: riskValidation.netRiskReward,
    positionSizeRecommendationUsd: Number(riskValidation.positionNotionalUsd.toFixed(2)),
    positionSizeRecommendationIdr: Math.round(riskValidation.positionNotionalIdr),
    positionQty: riskValidation.positionQty,
    riskPercentage: riskConfig.riskPerTradePct,

    ...baseTimestamps,

    trendDirection: `4H ${mtf.macroTrend4H} · 1H ${mtf.primaryTrend1H} · 15M ${mtf.setupDirection15M} · 5M ${mtf.entryTrigger5M} · 3M ${mtf.momentumConfirm3M ?? 'NEUTRAL'}`,
    marketStructureSummary: `15M Bias: ${tf15.structure.structureBias} (${tf15.structure.swingSequence.slice(-4).join('→') || 'Konsolidasi'})${tf15.structure.lastBOS ? ` · BOS @ ${tf15.structure.lastBOS.price.toFixed(2)}` : ''}${tf15.structure.lastCHoCH ? ` · CHoCH @ ${tf15.structure.lastCHoCH.price.toFixed(2)}` : ''}`,
    momentumSummary: `15M RSI ${tf15.indicators.rsi14 !== null ? tf15.indicators.rsi14.toFixed(1) : 'N/A'} · ADX ${tf15.indicators.adx14 !== null ? tf15.indicators.adx14.toFixed(1) : 'N/A'} · MACD Hist ${tf15.indicators.macd ? tf15.indicators.macd.histogram.toFixed(4) : 'N/A'}`,
    volumeConfirmation: `RelVol ${mtf.derivatives.relativeVolume !== null ? mtf.derivatives.relativeVolume.toFixed(2) : 'N/A'}x (${mtf.derivatives.volumeSpikeDetected ? 'Lonjakan Volume' : 'Normal'}) · OB Imbalance ${mtf.orderBook.imbalanceScore > 0 ? '+' : ''}${mtf.orderBook.imbalanceScore.toFixed(1)}${orderflowNote}`,
    fundingAnalysis: `Funding ${fundingPctLabel} (${riskValidation.fundingSummary.label})`,
    openInterestAnalysis: `OI ${ticker.openInterest.toLocaleString()} (${mtf.derivatives.openInterestChangePct24h >= 0 ? '+' : ''}${mtf.derivatives.openInterestChangePct24h.toFixed(2)}% 24j)`,
    supportResistanceSummary: `Support: ${tf15.structure.supportLevels.slice(0, 2).join(', ') || '—'} | Resistance: ${tf15.structure.resistanceLevels.slice(0, 2).join(', ') || '—'}`,
    algorithmExplanation: algoOpinion.reasoning,
    copyTraderConfirmation: copyOpinion.available ? copyOpinion.reasoning : null,

    confluenceStatus,
    sourceComparison,
    confidenceBreakdown,
    riskValidation,
    validationDiagnostic,
    historicalStats,

    marketRegime: mtf.marketRegime,
    strategyMode: mtf.strategyMode,
    microstructureSummary,

    validationScore: advancedValidation.validationScore,
    riskScore: advancedValidation.riskScore,
    advancedValidation,

    status,
    stopConditionReason,
  };

  draftSignal.compositeRankScore = computeSignalCompositeRankScore(draftSignal);
  return draftSignal;
}
