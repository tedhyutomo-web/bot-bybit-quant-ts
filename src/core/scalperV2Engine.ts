import { validateCandleIntegrity } from './candleIntegrity';
import {
  DEFAULT_SIGNAL_WEIGHTS,
  evaluateFinalEligibility,
  scoreQuantitativeComponents,
  validateSignalMetrics,
} from './signalRanker';
import {
  calculateRelativeVolume,
  computeAllTechnicalIndicators,
} from '../engines/indicators';
import { analyzeMarketStructure } from '../engines/marketStructure';
import { evaluateTradeRisk } from '../engines/riskEngine';
import { formatJakartaTime } from '../engines/timeUtils';
import type {
  Candle,
  ConfluenceStatus,
  CopyTraderPosition,
  DataMode,
  DerivativesMetrics,
  EntryType,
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
  Timeframe,
  TimeframeSnapshot,
  TradingSignal,
  ValidationDiagnostic,
} from '../shared/types';

export { DEFAULT_SIGNAL_WEIGHTS } from './signalRanker';

let signalSequence = 0;
function nextSignalId(symbol: string, now: number): string {
  signalSequence = (signalSequence + 1) % 100_000;
  return `SIG-${symbol}-${now}-${signalSequence}`;
}

const TIMEFRAME_META: Record<Timeframe, { label: string; role: string }> = {
  '240': { label: '4H Bias Makro', role: '4H — Market Bias' },
  '60': { label: '1H Tren Utama', role: '1H — Trend Confirmation' },
  '15': { label: '15M Setup Utama', role: '15M — Main Signal Setup' },
  '5': { label: '5M Konfirmasi Entry', role: '5M — Entry Confirmation' },
  '1': { label: '1M Presisi Mikro', role: '1M — Precision Timing' },
};

function detectSetupPattern(
  candles: Candle[],
  structure: ReturnType<typeof analyzeMarketStructure>,
  indicators: ReturnType<typeof computeAllTechnicalIndicators>
): string {
  if (candles.length < 3) return 'Data Terbatas';
  const last = candles[candles.length - 1];
  const prev = candles[candles.length - 2];

  const isBullEngulfing =
    last.close > last.open &&
    prev.close < prev.open &&
    last.close >= prev.open &&
    last.open <= prev.close;
  const isBearEngulfing =
    last.close < last.open &&
    prev.close > prev.open &&
    last.close <= prev.open &&
    last.open >= prev.close;

  const body = Math.abs(last.close - last.open);
  const lowerWick = Math.min(last.open, last.close) - last.low;
  const upperWick = last.high - Math.max(last.open, last.close);

  if (structure.retestDetected) return 'Breakout + Retest';
  if (structure.breakoutDetected && structure.lastBOS?.direction === 'BULLISH') return 'Breakout Struktur';
  if (structure.breakdownDetected && structure.lastBOS?.direction === 'BEARISH') return 'Breakdown Struktur';
  if (isBullEngulfing) return 'Bullish Engulfing';
  if (isBearEngulfing) return 'Bearish Engulfing';
  if (lowerWick > body * 1.8 && body > 0) return 'Rejection Support (Lower Wick)';
  if (upperWick > body * 1.8 && body > 0) return 'Rejection Resistance (Upper Wick)';
  if (indicators.atr14 && body > indicators.atr14 * 1.2) return 'Momentum Candle';
  if (structure.structureBias !== 'RANGING') return 'Pullback Tren';
  return 'Konsolidasi';
}

function classifyTimeframeSnapshot(
  timeframe: Timeframe,
  rawCandles: Candle[],
  nowMs = Date.now()
): TimeframeSnapshot {
  const minRequired = timeframe === '1' ? 30 : 50;
  const integrity = validateCandleIntegrity(rawCandles, timeframe, {
    nowMs,
    minConfirmedCandles: minRequired,
  });

  // Strictly use ONLY closed confirmed candles for indicator & structure calculation
  const evalCandles = integrity.confirmedCandles;
  const indicators = computeAllTechnicalIndicators(evalCandles);
  const structure = analyzeMarketStructure(evalCandles);
  const latestConfirmed = evalCandles[evalCandles.length - 1];
  const latestClose = latestConfirmed?.close ?? 0;
  const latestTimestamp = latestConfirmed?.timestamp ?? 0;

  let bullPoints = 0;
  let bearPoints = 0;

  if (indicators.ema9 !== null && indicators.ema20 !== null && indicators.ema50 !== null) {
    if (latestClose > indicators.ema20 && indicators.ema9 > indicators.ema20) bullPoints += 2;
    else if (latestClose < indicators.ema20 && indicators.ema9 < indicators.ema20) bearPoints += 2;
    if (indicators.ema20 > indicators.ema50) bullPoints += 1;
    else if (indicators.ema20 < indicators.ema50) bearPoints += 1;
  }

  // EMA200 sebagai konteks ringan (0.5) agar inersia tren lama tidak mengunci transisi sideways
  if (indicators.ema200 !== null) {
    if (latestClose > indicators.ema200) bullPoints += 0.5;
    else if (latestClose < indicators.ema200) bearPoints += 0.5;
  }

  if (indicators.vwap !== null) {
    if (latestClose > indicators.vwap) bullPoints += 1;
    else if (latestClose < indicators.vwap) bearPoints += 1;
  }

  let trend: 'BULLISH' | 'BEARISH' | 'NEUTRAL' = 'NEUTRAL';
  if (bullPoints >= bearPoints + 1.5) trend = 'BULLISH';
  else if (bearPoints >= bullPoints + 1.5) trend = 'BEARISH';

  // Sideways Regime Damping: ADX lemah + struktur ranging -> NEUTRAL
  if (
    indicators.adx14 !== null &&
    indicators.adx14 < 17.5 &&
    structure.structureBias === 'RANGING'
  ) {
    trend = 'NEUTRAL';
  }

  let momScore = 0;
  if (indicators.rsi14 !== null) {
    if (indicators.rsi14 >= 55 && indicators.rsi14 <= 74) momScore += 1;
    else if (indicators.rsi14 <= 45 && indicators.rsi14 >= 26) momScore -= 1;
    else if (indicators.rsi14 > 78) momScore -= 0.5;
    else if (indicators.rsi14 < 22) momScore += 0.5;
  }
  if (indicators.macd !== null) {
    if (indicators.macd.histogram > 0 && indicators.macd.line > indicators.macd.signal) momScore += 1.5;
    else if (indicators.macd.histogram < 0 && indicators.macd.line < indicators.macd.signal) momScore -= 1.5;
  }
  if (indicators.stochRsi !== null) {
    if (indicators.stochRsi.k > indicators.stochRsi.d && indicators.stochRsi.k < 85) momScore += 0.5;
    else if (indicators.stochRsi.k < indicators.stochRsi.d && indicators.stochRsi.k > 15) momScore -= 0.5;
  }

  let momentum: TimeframeSnapshot['momentum'] = 'NEUTRAL';
  if (momScore >= 2) momentum = 'STRONG_BULL';
  else if (momScore >= 0.8) momentum = 'BULL';
  else if (momScore <= -2) momentum = 'STRONG_BEAR';
  else if (momScore <= -0.8) momentum = 'BEAR';

  const setupPattern = detectSetupPattern(evalCandles, structure, indicators);

  return {
    timeframe,
    label: TIMEFRAME_META[timeframe].label,
    role: TIMEFRAME_META[timeframe].role,
    candleCount: evalCandles.length,
    confirmedCandleCount: integrity.confirmedCount,
    hasFormingCandle: integrity.formingCandle !== null,
    latestClose,
    latestTimestamp,
    integrity,
    trend,
    momentum,
    setupPattern,
    indicators,
    structure,
  };
}

export function analyzeMultiTimeframe(
  symbol: string,
  candlesByTf: Record<Timeframe, Candle[]>,
  derivatives: DerivativesMetrics,
  orderBook: OrderBookSnapshot,
  dataMode: DataMode,
  nowMs = Date.now()
): MultiTimeframeAnalysis {
  const tf240 = classifyTimeframeSnapshot('240', candlesByTf['240'] ?? [], nowMs);
  const tf60 = classifyTimeframeSnapshot('60', candlesByTf['60'] ?? [], nowMs);
  const tf15 = classifyTimeframeSnapshot('15', candlesByTf['15'] ?? [], nowMs);
  const tf5 = classifyTimeframeSnapshot('5', candlesByTf['5'] ?? [], nowMs);
  const tf1 = classifyTimeframeSnapshot('1', candlesByTf['1'] ?? [], nowMs);

  // Recompute confirmed 15M volume metrics strictly from confirmed 15M bars when available
  const confirmedRelVol = calculateRelativeVolume(tf15.integrity.confirmedCandles, 20);
  const enrichedDerivatives: DerivativesMetrics = {
    ...derivatives,
    currentVolume: confirmedRelVol.currentVolume ?? derivatives.currentVolume,
    averageVolume: confirmedRelVol.averageVolume ?? derivatives.averageVolume,
    relativeVolume: confirmedRelVol.relativeVolume ?? derivatives.relativeVolume,
    volumeSpikeDetected: confirmedRelVol.volumeSpikeDetected || derivatives.volumeSpikeDetected,
  };

  // Hierarchy: 4H (Market Bias) -> 1H (Trend Confirmation) -> 15M (Main Signal Setup) -> 5M (Entry Confirmation)
  const macroTrend4H = tf240.trend;
  const primaryTrend1H = tf60.trend;
  const setupDirection15M =
    tf15.structure.structureBias === 'BULLISH'
      ? 'BULLISH'
      : tf15.structure.structureBias === 'BEARISH'
        ? 'BEARISH'
        : tf15.trend;

  const entryTrigger5M =
    tf5.trend !== 'NEUTRAL'
      ? tf5.trend
      : tf5.momentum.includes('BULL')
        ? 'BULLISH'
        : tf5.momentum.includes('BEAR')
          ? 'BEARISH'
          : 'NEUTRAL';

  const precisionTiming1M = tf1.momentum.includes('BULL')
    ? 'BULLISH'
    : tf1.momentum.includes('BEAR')
      ? 'BEARISH'
      : 'NEUTRAL';

  // Detect 15M Main Signal Setup validity
  const setup15MValid =
    setupDirection15M !== 'NEUTRAL' &&
    (tf15.structure.lastBOS !== null ||
      tf15.structure.lastCHoCH !== null ||
      tf15.structure.breakoutDetected ||
      tf15.structure.breakdownDetected ||
      tf15.momentum !== 'NEUTRAL');

  // Toleransi Konflik 4H/1H: izinkan transisi tren jika 4H sudah melemah (ADX < 20) atau ada bukti pembalikan (CHoCH / Sweep)
  const reversalDir = primaryTrend1H !== 'NEUTRAL' ? primaryTrend1H : setupDirection15M;
  const hasReversalProof15M =
    (reversalDir !== 'NEUTRAL' && tf15.structure.lastCHoCH?.direction === reversalDir) ||
    (reversalDir === 'BULLISH' && tf15.structure.liquiditySweep?.type === 'SELL_SIDE_SWEEP') ||
    (reversalDir === 'BEARISH' && tf15.structure.liquiditySweep?.type === 'BUY_SIDE_SWEEP');

  const is4HExhausted =
    tf240.indicators.adx14 !== null && tf240.indicators.adx14 < 20;

  let hasConflict = false;
  let conflictDetail: string | null = null;
  if (
    macroTrend4H !== 'NEUTRAL' &&
    primaryTrend1H !== 'NEUTRAL' &&
    macroTrend4H !== primaryTrend1H
  ) {
    if (!hasReversalProof15M && !is4HExhausted) {
      hasConflict = true;
      conflictDetail = `Konflik timeframe besar: Bias 4H (${macroTrend4H}) bertentangan dengan Tren 1H (${primaryTrend1H}) tanpa CHoCH/Sweep terkonfirmasi.`;
    }
  } else if (
    macroTrend4H !== 'NEUTRAL' &&
    setupDirection15M !== 'NEUTRAL' &&
    macroTrend4H !== setupDirection15M &&
    primaryTrend1H === macroTrend4H &&
    !hasReversalProof15M
  ) {
    hasConflict = true;
    conflictDetail = `Setup 15M (${setupDirection15M}) berlawanan dengan Bias 4H & Tren 1H (${macroTrend4H}) dan belum ada bukti pembalikan tervalidasi.`;
  }

  // Detect 5M Entry Confirmation matching 15M setup
  const targetDir = setupDirection15M;
  const entry5MConfirmed =
    setup15MValid &&
    targetDir !== 'NEUTRAL' &&
    ((targetDir === 'BULLISH' && (tf5.trend === 'BULLISH' || tf5.momentum.includes('BULL'))) ||
      (targetDir === 'BEARISH' && (tf5.trend === 'BEARISH' || tf5.momentum.includes('BEAR'))));

  let entryType: EntryType = 'Confirmed Entry';
  if (tf15.structure.lastCHoCH || tf5.structure.liquiditySweep) {
    entryType = 'Reversal Entry';
  } else if (
    tf5.indicators.bollinger &&
    tf5.indicators.bollinger.bandwidthPct > 2.2 &&
    enrichedDerivatives.volumeSpikeDetected
  ) {
    entryType = 'Breakout Entry';
  } else if (
    (primaryTrend1H === 'BULLISH' && tf5.indicators.rsi14 !== null && tf5.indicators.rsi14 < 48) ||
    (primaryTrend1H === 'BEARISH' && tf5.indicators.rsi14 !== null && tf5.indicators.rsi14 > 52)
  ) {
    entryType = 'Pullback Entry';
  } else if (primaryTrend1H === 'NEUTRAL' && setupDirection15M !== 'NEUTRAL') {
    entryType = 'Early Entry';
  }

  const candidateBull =
    (macroTrend4H === 'BULLISH' ? 1.5 : 0) +
    (primaryTrend1H === 'BULLISH' ? 2 : 0) +
    (setupDirection15M === 'BULLISH' ? 1.5 : 0) >=
    (macroTrend4H === 'BEARISH' ? 1.5 : 0) +
      (primaryTrend1H === 'BEARISH' ? 2 : 0) +
      (setupDirection15M === 'BEARISH' ? 1.5 : 0);

  const dirLabel = candidateBull ? 'BULLISH' : 'BEARISH';
  const confirmationDetails: string[] = [];

  if (
    (candidateBull && tf60.trend === 'BULLISH') ||
    (!candidateBull && tf60.trend === 'BEARISH')
  ) {
    confirmationDetails.push(`Konfirmasi Tren 1H EMA (${dirLabel})`);
  }

  if (
    (candidateBull && (tf15.momentum.includes('BULL') || tf5.momentum.includes('BULL'))) ||
    (!candidateBull && (tf15.momentum.includes('BEAR') || tf5.momentum.includes('BEAR')))
  ) {
    confirmationDetails.push(`Konfluensi Momentum MACD/RSI 15M & 5M (${dirLabel})`);
  }

  if (
    (candidateBull && tf15.structure.structureBias === 'BULLISH') ||
    (!candidateBull && tf15.structure.structureBias === 'BEARISH') ||
    tf15.structure.lastBOS?.direction === dirLabel ||
    tf5.structure.lastCHoCH?.direction === dirLabel
  ) {
    confirmationDetails.push(
      `Struktur Pasar 15M ${tf15.structure.lastBOS ? 'BOS' : 'Swing'} (${dirLabel})`
    );
  }

  const relVol = enrichedDerivatives.relativeVolume;
  const obAligned = candidateBull ? orderBook.imbalanceScore > 8 : orderBook.imbalanceScore < -8;
  if ((relVol !== null && relVol >= 1.15) || Math.abs(enrichedDerivatives.openInterestChangePct24h) >= 1.5 || obAligned) {
    confirmationDetails.push(
      `Arus Volume & Derivatif (RelVol ${relVol !== null ? `${relVol.toFixed(2)}x` : 'N/A'}, OI ${enrichedDerivatives.openInterestChangePct24h.toFixed(1)}%, OB ${orderBook.imbalanceScore > 0 ? '+' : ''}${orderBook.imbalanceScore.toFixed(0)})`
    );
  }

  if (tf15.indicators.adx14 !== null && tf15.indicators.adx14 >= 20) {
    confirmationDetails.push(`Kekuatan Tren Terkonfirmasi (ADX 15M: ${tf15.indicators.adx14.toFixed(1)})`);
  }

  return {
    symbol,
    timestamp: nowMs,
    dataMode,
    timeframes: {
      '1': tf1,
      '5': tf5,
      '15': tf15,
      '60': tf60,
      '240': tf240,
    },
    derivatives: enrichedDerivatives,
    orderBook,
    macroTrend4H,
    primaryTrend1H,
    setupDirection15M,
    entryTrigger5M,
    precisionTiming1M,
    setup15MValid,
    entry5MConfirmed,
    hasConflict,
    conflictDetail,
    entryType,
    independentConfirmations: confirmationDetails.length,
    confirmationDetails,
  };
}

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
  if (structure.structureBias === 'BULLISH') bullBias += 2;
  else if (structure.structureBias === 'BEARISH') bearBias += 2;
  if (orderBook.imbalanceScore > 10) bullBias += 1;
  else if (orderBook.imbalanceScore < -10) bearBias += 1;
  if (indicators.macd && indicators.macd.histogram > 0) bullBias += 1;
  else if (indicators.macd && indicators.macd.histogram < 0) bearBias += 1;
  if (tags.includes('SHORT_SQUEEZE_RISK')) bullBias += 1;
  if (tags.includes('LONG_SQUEEZE_RISK')) bearBias += 1;

  const suggestedDirection: SignalDirection =
    bullBias > bearBias ? 'LONG' : bearBias > bullBias ? 'SHORT' : 'NEUTRAL';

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
  todayRealizedLossPct: number;
  nowMs?: number;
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
    historicalStats = { winRatePct: null, expectancyUsd: null, profitFactor: null },
  } = input;

  const now = nowMs ?? Date.now();
  const tf15 = mtf.timeframes['15'];
  const tf5 = mtf.timeframes['5'];

  const baseTimestamps = {
    signalCreatedAt: now,
    signalCreatedAtWib: formatJakartaTime(now),
    marketDataTimestamp: ticker.timestamp,
    marketDataTimestampWib: formatJakartaTime(ticker.timestamp),
    lastValidationTimestamp: now,
    lastValidationTimestampWib: formatJakartaTime(now),
    entryValidUntil: now + 45 * 60 * 1000,
    entryValidUntilWib: formatJakartaTime(now + 45 * 60 * 1000),
    signalExpiration: now + 4 * 3600 * 1000,
    signalExpirationWib: formatJakartaTime(now + 4 * 3600 * 1000),
    estimatedHoldingDuration: 'Estimasi 2–8 jam (Intraday Swing; bukan jaminan waktu target)',
    nextReviewTime: now + 15 * 60 * 1000,
    nextReviewTimeWib: formatJakartaTime(now + 15 * 60 * 1000),
  };

  // STAGE 1: Strict Data Completeness Validation
  const validationDiagnostic = validateSignalMetrics({ ticker, mtf, nowMs: now });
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

  // Funding Stop Condition ONLY when requireFundingData is enforced and funding is unavailable/stale
  if (
    riskConfig.requireFundingData &&
    mtf.derivatives.fundingStatus !== 'VALID'
  ) {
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

  // Conflict check across 4H/1H/15M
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

  // Must have valid 15M Main Signal Setup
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

  // Quantitative Direction Decision (4H Bias -> 1H Confirmation -> 15M Setup -> 5M Entry)
  let bullVotes = 0;
  let bearVotes = 0;
  if (mtf.macroTrend4H === 'BULLISH') bullVotes += 1.5;
  else if (mtf.macroTrend4H === 'BEARISH') bearVotes += 1.5;
  if (mtf.primaryTrend1H === 'BULLISH') bullVotes += 2;
  else if (mtf.primaryTrend1H === 'BEARISH') bearVotes += 2;
  if (mtf.setupDirection15M === 'BULLISH') bullVotes += 2;
  else if (mtf.setupDirection15M === 'BEARISH') bearVotes += 2;
  if (mtf.entryTrigger5M === 'BULLISH') bullVotes += 1;
  else if (mtf.entryTrigger5M === 'BEARISH') bearVotes += 1;

  if (tf15.momentum.includes('BULL')) bullVotes += 1;
  else if (tf15.momentum.includes('BEAR')) bearVotes += 1;

  if (mtf.orderBook.imbalanceScore > 12) bullVotes += 0.5;
  else if (mtf.orderBook.imbalanceScore < -12) bearVotes += 0.5;

  const algoDirection: SignalDirection =
    bullVotes >= bearVotes + 1.5
      ? 'LONG'
      : bearVotes >= bullVotes + 1.5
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

  // STAGE 2: Quantitative Scoring (NO AI, NO placeholders)
  const confidenceBreakdown = scoreQuantitativeComponents({
    mtf,
    direction: algoDirection,
    weights,
  });

  // STAGE 4: Quality Classification
  const eligibility = evaluateFinalEligibility(confidenceBreakdown.weightedTotal);

  const algoOpinion: SourceOpinion = {
    source: 'QUANTITATIVE ALGORITHM',
    direction: algoDirection,
    confidence: confidenceBreakdown.weightedTotal,
    available: true,
    reasoning: `${mtf.independentConfirmations} kelompok indikator independen selaras (${mtf.confirmationDetails.slice(0, 3).join('; ')}).`,
    timestamp: now,
  };

  const copyOpinion: SourceOpinion = copyTraderPosition
    ? {
        source: 'COPY TRADER SIGNAL',
        direction: copyTraderPosition.direction,
        confidence: copyTraderPosition.traderQualityScore,
        available: true,
        providerName: copyTraderPosition.traderName,
        reasoning: `${copyTraderPosition.traderName} (${copyTraderPosition.action}): ${copyTraderPosition.rationale}`,
        timestamp: copyTraderPosition.openedAt,
      }
    : {
        source: 'COPY TRADER SIGNAL',
        direction: 'NEUTRAL',
        confidence: 0,
        available: false,
        reasoning: 'Tidak ada posisi Master Trader terverifikasi pada pair ini.',
        timestamp: now,
      };

  const sourceComparison: SourceOpinion[] = [algoOpinion, copyOpinion];

  let confluenceStatus: ConfluenceStatus = 'QUANT_ONLY';
  let conflictReason: string | null = null;
  if (copyOpinion.available && copyOpinion.direction !== 'NEUTRAL') {
    if (copyOpinion.direction === algoDirection) {
      confluenceStatus = 'CONFLUENCE SIGNAL';
    } else {
      confluenceStatus = 'CONFLICT';
      conflictReason = `Copy Trader (${copyOpinion.direction}) bertentangan dengan Mesin Kuantitatif (${algoDirection}).`;
    }
  }

  // Entry, SL, TP1/TP2/TP3 berbasis Pullback ATR + Struktur 15M (Optimasi Harga & Fee Maker)
  const price = ticker.lastPrice;
  const atr = tf15.indicators.atr14!;
  const tickRound = (val: number) => {
    const dec = Math.max(0, Math.ceil(-Math.log10(instrument.tickSize)));
    return Number((Math.round(val / instrument.tickSize) * instrument.tickSize).toFixed(dec));
  };

  const effectiveAtr = Math.max(atr, price * 0.0038);
  const pullbackDist = Math.min(Math.max(effectiveAtr * 0.3, price * 0.0015), price * 0.0045);

  const rawPullbackEntry =
    algoDirection === 'LONG'
      ? Math.min(
          price - pullbackDist,
          ticker.bid1Price > 0 ? ticker.bid1Price - instrument.tickSize : price - pullbackDist
        )
      : Math.max(
          price + pullbackDist,
          ticker.ask1Price > 0 ? ticker.ask1Price + instrument.tickSize : price + pullbackDist
        );

  const entryPrice = tickRound(rawPullbackEntry);
  const entryZoneHalf = effectiveAtr * 0.25;
  const entryZoneMin = tickRound(entryPrice - entryZoneHalf);
  const entryZoneMax = tickRound(entryPrice + entryZoneHalf);

  let stopLoss: number;
  if (algoDirection === 'LONG') {
    const structSupport = tf15.structure.supportLevels[0];
    const atrStop = entryPrice - Math.max(effectiveAtr * 1.5, entryPrice * 0.0055);
    stopLoss = tickRound(
      structSupport &&
        structSupport < entryPrice &&
        entryPrice - structSupport < effectiveAtr * 2.8 &&
        entryPrice - structSupport >= entryPrice * 0.0055
        ? Math.min(atrStop, structSupport - effectiveAtr * 0.2)
        : atrStop
    );
  } else {
    const structResist = tf15.structure.resistanceLevels[0];
    const atrStop = entryPrice + Math.max(effectiveAtr * 1.5, entryPrice * 0.0055);
    stopLoss = tickRound(
      structResist &&
        structResist > entryPrice &&
        structResist - entryPrice < effectiveAtr * 2.8 &&
        structResist - entryPrice >= entryPrice * 0.0055
        ? Math.max(atrStop, structResist + effectiveAtr * 0.2)
        : atrStop
    );
  }

  const slDist = Math.abs(entryPrice - stopLoss);
  const safeTickSize =
    Number.isFinite(instrument.tickSize) && instrument.tickSize > 0 ? instrument.tickSize : 0.01;

  let tp1Target =
    algoDirection === 'LONG' ? entryPrice + slDist * 1.95 : entryPrice - slDist * 1.95;
  let tp2Target =
    algoDirection === 'LONG' ? entryPrice + slDist * 3.25 : entryPrice - slDist * 3.25;
  let tp3Target =
    algoDirection === 'LONG' ? entryPrice + slDist * 4.5 : entryPrice - slDist * 4.5;

  // Jarak minimal agar TP1 tetap Net PnL positif setelah fee, spread, dan funding
  const fundingRateAbsPct = Math.abs(mtf.derivatives.fundingRate ?? ticker.fundingRate ?? 0) * 100;
  const minPositiveNetMove =
    entryPrice *
    ((riskConfig.takerFeePct * 2 + Math.max(0.02, ticker.spreadPct) * 2 + fundingRateAbsPct + 0.05) /
      100);

  // S/R-Aware TP Optimization: front-run tembok S/R kuat 15M agar TP tidak tertahan sebelum memantul
  const minStructuralObstacleDist = Math.max(effectiveAtr * 0.95, slDist * 0.72);
  if (algoDirection === 'LONG') {
    const obstacles = [...tf15.structure.resistanceLevels]
      .filter((r) => Number.isFinite(r) && r > entryPrice + minStructuralObstacleDist)
      .sort((a, b) => a - b);
    const obs1 = obstacles[0];
    if (obs1 !== undefined) {
      if (obs1 <= tp1Target + effectiveAtr * 0.1) {
        const frontRunTp1 = obs1 - effectiveAtr * 0.15;
        if (frontRunTp1 > entryPrice + minPositiveNetMove) tp1Target = frontRunTp1;
        tp2Target = Math.max(tp2Target, tp1Target + Math.max(effectiveAtr * 0.4, slDist * 0.6));
        tp3Target = Math.max(tp3Target, tp2Target + Math.max(effectiveAtr * 0.6, slDist * 0.8));
      } else if (obs1 <= tp2Target + effectiveAtr * 0.1) {
        const frontRunTp2 = obs1 - effectiveAtr * 0.15;
        const minGap = Math.max(safeTickSize * 2, effectiveAtr * 0.25, slDist * 0.35);
        if (frontRunTp2 > entryPrice + minPositiveNetMove + minGap) {
          tp2Target = frontRunTp2;
          const adjTp2Dist = tp2Target - entryPrice;
          tp1Target = Math.min(
            tp2Target - minGap,
            Math.max(entryPrice + minPositiveNetMove, Math.min(tp1Target, entryPrice + adjTp2Dist * 0.6))
          );
          tp3Target = Math.max(obs1 + effectiveAtr * 0.8, tp3Target);
        }
      }
    }
  } else {
    const obstacles = [...tf15.structure.supportLevels]
      .filter((s) => Number.isFinite(s) && s < entryPrice - minStructuralObstacleDist)
      .sort((a, b) => b - a);
    const obs1 = obstacles[0];
    if (obs1 !== undefined) {
      if (obs1 >= tp1Target - effectiveAtr * 0.1) {
        const frontRunTp1 = obs1 + effectiveAtr * 0.15;
        if (frontRunTp1 < entryPrice - minPositiveNetMove) tp1Target = frontRunTp1;
        tp2Target = Math.min(tp2Target, tp1Target - Math.max(effectiveAtr * 0.4, slDist * 0.6));
        tp3Target = Math.min(tp3Target, tp2Target - Math.max(effectiveAtr * 0.6, slDist * 0.8));
      } else if (obs1 >= tp2Target - effectiveAtr * 0.1) {
        const frontRunTp2 = obs1 + effectiveAtr * 0.15;
        const minGap = Math.max(safeTickSize * 2, effectiveAtr * 0.25, slDist * 0.35);
        if (frontRunTp2 < entryPrice - minPositiveNetMove - minGap) {
          tp2Target = frontRunTp2;
          const adjTp2Dist = entryPrice - tp2Target;
          tp1Target = Math.max(
            tp2Target + minGap,
            Math.min(entryPrice - minPositiveNetMove, Math.max(tp1Target, entryPrice - adjTp2Dist * 0.6))
          );
          tp3Target = Math.min(obs1 - effectiveAtr * 0.8, tp3Target);
        }
      }
    }
  }

  const takeProfit1 = tickRound(tp1Target);
  let takeProfit2 = tickRound(tp2Target);
  let takeProfit3 = tickRound(tp3Target);

  if (algoDirection === 'LONG') {
    if (takeProfit2 <= takeProfit1) takeProfit2 = tickRound(takeProfit1 + Math.max(safeTickSize * 2, slDist * 0.5));
    if (takeProfit3 <= takeProfit2) takeProfit3 = tickRound(takeProfit2 + Math.max(safeTickSize * 2, slDist * 0.75));
  } else {
    if (takeProfit2 >= takeProfit1) takeProfit2 = tickRound(takeProfit1 - Math.max(safeTickSize * 2, slDist * 0.5));
    if (takeProfit3 >= takeProfit2) takeProfit3 = tickRound(takeProfit2 - Math.max(safeTickSize * 2, slDist * 0.75));
  }
   
  // Risk Management Veto Engine (Highest Authority)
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
    config: riskConfig,
  });

  let status: SignalStatus = 'WATCHLIST';
  let stopConditionReason: string | undefined;

  if (conflictReason) {
    status = 'CONFLICTING_SIGNAL';
    stopConditionReason = conflictReason;
  } else if (!riskValidation.approved) {
    status =
      riskValidation.fundingSummary.fundingType === 'FUNDING_UNAVAILABLE' && riskConfig.requireFundingData
        ? 'FUNDING_UNAVAILABLE'
        : 'RISK_REJECTED';
    stopConditionReason = `Veto Manajemen Risiko: ${riskValidation.vetoReasons[0]}`;
  } else if (!eligibility.eligibleForPublishing) {
    status = 'WATCHLIST';
    stopConditionReason = `Skor Kualitas Setup ${confidenceBreakdown.weightedTotal}/100 di bawah ambang batas publikasi (60).`;
  } else if (!mtf.entry5MConfirmed) {
    status = 'WAITING_ENTRY';
    stopConditionReason = 'Setup 15M valid, namun konfirmasi entry pada timeframe 5M belum terbentuk.';
  } else if (Math.abs(price - entryPrice) / price <= 0.006) {
    status = 'ENTRY_READY';
  } else {
    status = 'WAITING_ENTRY';
  }

  const fundingPctLabel =
    ticker.fundingRate !== null
      ? `${(ticker.fundingRate * 100).toFixed(4)}% / ${mtf.derivatives.fundingIntervalHours}j`
      : 'TIDAK TERSEDIA';

  return {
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

    trendDirection: `4H ${mtf.macroTrend4H} · 1H ${mtf.primaryTrend1H} · 15M ${mtf.setupDirection15M} · 5M ${mtf.entryTrigger5M}`,
    marketStructureSummary: `15M Bias: ${tf15.structure.structureBias} (${tf15.structure.swingSequence.slice(-4).join('→') || 'Konsolidasi'})${tf15.structure.lastBOS ? ` · BOS @ ${tf15.structure.lastBOS.price.toFixed(2)}` : ''}${tf15.structure.lastCHoCH ? ` · CHoCH @ ${tf15.structure.lastCHoCH.price.toFixed(2)}` : ''}`,
    momentumSummary: `15M RSI ${tf15.indicators.rsi14?.toFixed(1)} · ADX ${tf15.indicators.adx14?.toFixed(1)} · MACD Hist ${tf15.indicators.macd?.histogram.toFixed(4)}`,
    volumeConfirmation: `RelVol ${mtf.derivatives.relativeVolume?.toFixed(2)}x (${mtf.derivatives.volumeSpikeDetected ? 'Lonjakan Volume' : 'Normal'}) · OB Imbalance ${mtf.orderBook.imbalanceScore > 0 ? '+' : ''}${mtf.orderBook.imbalanceScore.toFixed(1)}`,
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

    status,
    stopConditionReason,
  };
}

function buildStoppedSignal(params: {
  id: string;
  ticker: MarketTicker;
  mtf: MultiTimeframeAnalysis;
  status: 'NO_TRADE' | 'INSUFFICIENT_DATA' | 'CONFLICTING_SIGNAL' | 'FUNDING_UNAVAILABLE' | 'DATA_STALE';
  reason: string;
  timestamps: Pick<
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
  weights: SignalWeights;
  riskConfig: RiskConfig;
  instrument: InstrumentSpec;
  validationDiagnostic: ValidationDiagnostic;
  historicalStats: { winRatePct: number | null; expectancyUsd: number | null; profitFactor: number | null };
}): TradingSignal {
  const { ticker, mtf, status, reason, timestamps, weights, riskConfig, instrument, validationDiagnostic, historicalStats } = params;
  const riskValidation = evaluateTradeRisk({
    direction: 'NEUTRAL',
    entryPrice: ticker.lastPrice,
    stopLoss: ticker.lastPrice,
    takeProfit1: ticker.lastPrice,
    takeProfit2: ticker.lastPrice,
    takeProfit3: ticker.lastPrice,
    spreadPct: ticker.spreadPct,
    turnover24h: ticker.turnover24h,
    fundingData: mtf.derivatives.fundingData,
    estimatedHoldingHours: 4,
    instrument,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    config: riskConfig,
  });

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
    entryPrice: ticker.lastPrice,
    entryZoneMin: ticker.lastPrice,
    entryZoneMax: ticker.lastPrice,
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
    status,
    stopConditionReason: reason,
  };
}
