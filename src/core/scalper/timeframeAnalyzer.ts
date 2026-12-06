import { validateCandleIntegrity } from '../candleIntegrity';
import {
  calculateRelativeVolume,
  computeAllTechnicalIndicators,
} from '../../engines/indicators';
import { analyzeMarketStructure } from '../../engines/marketStructure';
import type {
  Candle,
  DataMode,
  DerivativesMetrics,
  EntryType,
  MultiTimeframeAnalysis,
  OrderBookSnapshot,
  Timeframe,
  TimeframeSnapshot,
} from '../../shared/types';
import { TIMEFRAME_META } from './constants';

export function detectSetupPattern(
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

  if (indicators.heavyAbsorption?.detected) {
    return indicators.heavyAbsorption.direction === 'BULLISH'
      ? 'Bullish Heavy Absorption'
      : 'Bearish Heavy Absorption';
  }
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

export function classifyTimeframeSnapshot(
  timeframe: Timeframe,
  rawCandles: Candle[],
  nowMs = Date.now()
): TimeframeSnapshot {
  const minRequired = timeframe === '1' || timeframe === '3' ? 30 : 50;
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
  const slopePct = indicators.ema20SlopePct ?? 0;

  if (indicators.ema9 !== null && indicators.ema20 !== null && indicators.ema50 !== null) {
    if (latestClose > indicators.ema20 && indicators.ema9 > indicators.ema20) bullPoints += 2;
    else if (latestClose < indicators.ema20 && indicators.ema9 < indicators.ema20) bearPoints += 2;

    // Weight EMA20 vs EMA50 only when slope doesn't actively contradict stale EMA memory
    if (indicators.ema20 > indicators.ema50 && slopePct >= -0.05) bullPoints += 1;
    else if (indicators.ema20 < indicators.ema50 && slopePct <= 0.05) bearPoints += 1;
  }

  if (indicators.ema20SlopePct !== null && indicators.ema20SlopePct !== undefined) {
    if (indicators.ema20SlopePct >= 0.07) bullPoints += 1;
    else if (indicators.ema20SlopePct <= -0.07) bearPoints += 1;
  }

  // Long-term EMA200 acts as light context (0.5) so stale bullish/bearish inertia does not trap sideways transitions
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

  // Sideways Regime Damping: flat slope + low ADX + ranging structure -> NEUTRAL instead of lagging trend bias
  if (
    indicators.adx14 !== null &&
    indicators.adx14 < 17.5 &&
    Math.abs(slopePct) < 0.08 &&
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

function aggregate1mTo3m(candles1m: Candle[]): Candle[] {
  if (!Array.isArray(candles1m) || candles1m.length < 3) return [];
  const sorted = [...candles1m].sort((a, b) => a.timestamp - b.timestamp);
  const buckets = new Map<number, Candle[]>();
  const tf3Ms = 3 * 60_000;
  for (const c of sorted) {
    const bucketTs = Math.floor(c.timestamp / tf3Ms) * tf3Ms;
    const list = buckets.get(bucketTs) ?? [];
    list.push(c);
    buckets.set(bucketTs, list);
  }
  return Array.from(buckets.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([ts, group]) => ({
      timestamp: ts,
      open: group[0].open,
      high: Math.max(...group.map((g) => g.high)),
      low: Math.min(...group.map((g) => g.low)),
      close: group[group.length - 1].close,
      volume: group.reduce((s, g) => s + g.volume, 0),
      turnover: group.reduce((s, g) => s + g.turnover, 0),
    }));
}

export function analyzeMultiTimeframe(
  symbol: string,
  candlesByTf: Partial<Record<Timeframe, Candle[]>> & {
    '1': Candle[];
    '5': Candle[];
    '15': Candle[];
    '60': Candle[];
    '240': Candle[];
  },
  derivatives: DerivativesMetrics,
  orderBook: OrderBookSnapshot,
  dataMode: DataMode,
  nowMs = Date.now(),
  activeTimeframes?: Timeframe[]
): MultiTimeframeAnalysis {
  const tf240 = classifyTimeframeSnapshot('240', candlesByTf['240'] ?? [], nowMs);
  const tf60 = classifyTimeframeSnapshot('60', candlesByTf['60'] ?? [], nowMs);
  const tf15 = classifyTimeframeSnapshot('15', candlesByTf['15'] ?? [], nowMs);
  const tf5 = classifyTimeframeSnapshot('5', candlesByTf['5'] ?? [], nowMs);
  const raw3 = candlesByTf['3'] && candlesByTf['3'].length > 0
    ? candlesByTf['3']
    : aggregate1mTo3m(candlesByTf['1'] ?? []);
  const tf3 = classifyTimeframeSnapshot('3', raw3, nowMs);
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

  const macroTrend4H = tf240.trend;
  const primaryTrend1H = tf60.trend;
  const absorption15 = tf15.indicators.heavyAbsorption;
  const orderflow15 = tf15.indicators.orderflow;
  const domPressure = orderBook.domMbo?.mboPressureScore ?? orderBook.imbalanceScore;

  // Determine 15M setup direction adaptively across Trend, Sideways Mean-Reversion, and Absorption Reversal
  let setupDirection15M: 'BULLISH' | 'BEARISH' | 'NEUTRAL' = 'NEUTRAL';
  if (tf15.structure.structureBias === 'BULLISH' || tf15.structure.structureBias === 'BEARISH') {
    setupDirection15M = tf15.structure.structureBias;
  } else if (absorption15?.detected && absorption15.strength >= 55) {
    setupDirection15M = absorption15.direction === 'BULLISH' ? 'BULLISH' : 'BEARISH';
  } else if (tf15.structure.liquiditySweep) {
    setupDirection15M =
      tf15.structure.liquiditySweep.type === 'SELL_SIDE_SWEEP' ? 'BULLISH' : 'BEARISH';
  } else if (tf15.structure.lastCHoCH) {
    setupDirection15M = tf15.structure.lastCHoCH.direction;
  } else if (tf15.structure.lastBOS) {
    setupDirection15M = tf15.structure.lastBOS.direction;
  } else if (
    orderflow15?.valueAreaPosition === 'ABOVE_VAH' &&
    (tf15.momentum.includes('BEAR') || orderflow15.cvdTrend === 'BEARISH')
  ) {
    setupDirection15M = 'BEARISH';
  } else if (
    orderflow15?.valueAreaPosition === 'BELOW_VAL' &&
    (tf15.momentum.includes('BULL') || orderflow15.cvdTrend === 'BULLISH')
  ) {
    setupDirection15M = 'BULLISH';
  } else if (tf15.trend !== 'NEUTRAL') {
    setupDirection15M = tf15.trend;
  } else if (tf15.momentum.includes('BULL') && primaryTrend1H !== 'BEARISH') {
    setupDirection15M = 'BULLISH';
  } else if (tf15.momentum.includes('BEAR') && primaryTrend1H !== 'BULLISH') {
    setupDirection15M = 'BEARISH';
  }

  const absorption5 = tf5.indicators.heavyAbsorption;
  const entryTrigger5M =
    tf5.trend !== 'NEUTRAL'
      ? tf5.trend
      : absorption5?.detected && absorption5.strength >= 55
        ? absorption5.direction === 'BULLISH'
          ? 'BULLISH'
          : 'BEARISH'
        : tf5.momentum.includes('BULL')
          ? 'BULLISH'
          : tf5.momentum.includes('BEAR')
            ? 'BEARISH'
            : 'NEUTRAL';

  const momentumConfirm3M: 'BULLISH' | 'BEARISH' | 'NEUTRAL' =
    tf3.trend !== 'NEUTRAL'
      ? tf3.trend
      : tf3.momentum.includes('BULL')
        ? 'BULLISH'
        : tf3.momentum.includes('BEAR')
          ? 'BEARISH'
          : 'NEUTRAL';

  const precisionTiming1M = tf1.momentum.includes('BULL')
    ? 'BULLISH'
    : tf1.momentum.includes('BEAR')
      ? 'BEARISH'
      : 'NEUTRAL';

  const setup15MValid =
    setupDirection15M !== 'NEUTRAL' &&
    (tf15.structure.lastBOS !== null ||
      tf15.structure.lastCHoCH !== null ||
      tf15.structure.breakoutDetected ||
      tf15.structure.breakdownDetected ||
      Boolean(absorption15?.detected) ||
      tf15.structure.liquiditySweep !== null ||
      tf15.momentum !== 'NEUTRAL');

  // Reversal proofs allow early counter-trend transitions when lagging 4H hasn't flipped yet
  const targetDir = setupDirection15M !== 'NEUTRAL' ? setupDirection15M : primaryTrend1H;
  const reversalDir = setupDirection15M !== 'NEUTRAL' ? setupDirection15M : primaryTrend1H;
  const hasReversalProof15M =
    (reversalDir !== 'NEUTRAL' && tf15.structure.lastCHoCH?.direction === reversalDir) ||
    (reversalDir === 'BULLISH' && tf15.structure.liquiditySweep?.type === 'SELL_SIDE_SWEEP') ||
    (reversalDir === 'BEARISH' && tf15.structure.liquiditySweep?.type === 'BUY_SIDE_SWEEP') ||
    Boolean(
      reversalDir !== 'NEUTRAL' &&
        absorption15?.detected &&
        absorption15.strength >= 55 &&
        absorption15.direction === reversalDir
    );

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
      conflictDetail = `Konflik timeframe besar: Bias 4H (${macroTrend4H}) bertentangan dengan Tren 1H (${primaryTrend1H}) tanpa CHoCH/Absorption/Sweep terkonfirmasi.`;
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

  // Classify Market Regime & Strategy Mode
  const adx15 = tf15.indicators.adx14 ?? 20;
  const adx60 = tf60.indicators.adx14 ?? 20;
  const isSidewaysRegime =
    macroTrend4H === 'NEUTRAL' ||
    (adx15 < 20 && adx60 < 22 && tf15.structure.structureBias === 'RANGING');

  let marketRegime: MultiTimeframeAnalysis['marketRegime'] = 'SIDEWAYS_RANGE';
  let strategyMode: MultiTimeframeAnalysis['strategyMode'] = 'TREND_CONTINUATION';

  if (hasConflict) {
    marketRegime =
      macroTrend4H === 'BULLISH'
        ? 'TRENDING_BULL'
        : macroTrend4H === 'BEARISH'
          ? 'TRENDING_BEAR'
          : 'SIDEWAYS_RANGE';
    strategyMode = 'CONFLICT_BLOCKED';
  } else if (
    macroTrend4H !== 'NEUTRAL' &&
    (primaryTrend1H === 'BEARISH' || primaryTrend1H === 'BULLISH') &&
    macroTrend4H !== primaryTrend1H
  ) {
    marketRegime = 'REVERSAL_TRANSITION';
    strategyMode = 'REVERSAL_ABSORPTION';
  } else if (isSidewaysRegime) {
    marketRegime = 'SIDEWAYS_RANGE';
    strategyMode =
      absorption15?.detected || tf15.structure.liquiditySweep
        ? 'RANGE_MEAN_REVERSION'
        : 'TREND_CONTINUATION';
  } else {
    marketRegime =
      primaryTrend1H === 'BULLISH' || macroTrend4H === 'BULLISH'
        ? 'TRENDING_BULL'
        : 'TRENDING_BEAR';
    strategyMode = 'TREND_CONTINUATION';
  }

  const domAligned5M =
    (targetDir === 'BULLISH' && (domPressure >= 18 || tf5.indicators.orderflow?.cvdTrend === 'BULLISH')) ||
    (targetDir === 'BEARISH' && (domPressure <= -18 || tf5.indicators.orderflow?.cvdTrend === 'BEARISH'));

  const absorptionAligned5M =
    absorption5?.detected &&
    ((targetDir === 'BULLISH' && absorption5.direction === 'BULLISH') ||
      (targetDir === 'BEARISH' && absorption5.direction === 'BEARISH'));

  const entry5MConfirmed =
    setup15MValid &&
    targetDir !== 'NEUTRAL' &&
    ((targetDir === 'BULLISH' &&
      (tf5.trend === 'BULLISH' ||
        tf5.momentum.includes('BULL') ||
        Boolean(absorptionAligned5M) ||
        domAligned5M)) ||
      (targetDir === 'BEARISH' &&
        (tf5.trend === 'BEARISH' ||
          tf5.momentum.includes('BEAR') ||
          Boolean(absorptionAligned5M) ||
          domAligned5M)));

  let entryType: EntryType = 'Confirmed Entry';
  if (
    tf15.structure.lastCHoCH ||
    tf5.structure.liquiditySweep ||
    tf15.structure.liquiditySweep ||
    absorption15?.detected ||
    absorption5?.detected
  ) {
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
    (macroTrend4H === 'BULLISH' ? 1.25 : 0) +
    (primaryTrend1H === 'BULLISH' ? 2 : 0) +
    (setupDirection15M === 'BULLISH' ? 2 : 0) +
    (absorption15?.detected && absorption15.direction === 'BULLISH' ? 1 : 0) >=
    (macroTrend4H === 'BEARISH' ? 1.25 : 0) +
      (primaryTrend1H === 'BEARISH' ? 2 : 0) +
      (setupDirection15M === 'BEARISH' ? 2 : 0) +
      (absorption15?.detected && absorption15.direction === 'BEARISH' ? 1 : 0);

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
    tf15.structure.lastCHoCH?.direction === dirLabel ||
    tf5.structure.lastCHoCH?.direction === dirLabel
  ) {
    confirmationDetails.push(
      `Struktur Pasar 15M ${tf15.structure.lastCHoCH ? 'CHoCH' : tf15.structure.lastBOS ? 'BOS' : 'Swing'} (${dirLabel})`
    );
  }

  if (
    (candidateBull && absorption15?.detected && absorption15.direction === 'BULLISH') ||
    (!candidateBull && absorption15?.detected && absorption15.direction === 'BEARISH')
  ) {
    confirmationDetails.push(absorption15.reason);
  }

  if (tf15.indicators.hvnProfile?.priceInHvnZone) {
    confirmationDetails.push(
      `Zona HVN Profile 15M (${tf15.indicators.hvnProfile.nearestHvn ?? '—'})`
    );
  }

  const relVol = enrichedDerivatives.relativeVolume;
  const obAligned = candidateBull ? domPressure > 8 : domPressure < -8;
  if ((relVol !== null && relVol >= 1.15) || Math.abs(enrichedDerivatives.openInterestChangePct24h) >= 1.5 || obAligned) {
    confirmationDetails.push(
      `Arus Volume & MBO/DOM (RelVol ${relVol !== null ? `${relVol.toFixed(2)}x` : 'N/A'}, OI ${enrichedDerivatives.openInterestChangePct24h.toFixed(1)}%, DOM ${domPressure > 0 ? '+' : ''}${domPressure.toFixed(0)})`
    );
  }

  if (tf15.indicators.adx14 !== null && tf15.indicators.adx14 >= 20) {
    confirmationDetails.push(`Kekuatan Tren Terkonfirmasi (ADX 15M: ${tf15.indicators.adx14.toFixed(1)})`);
  }

  if (
    (!activeTimeframes || activeTimeframes.includes('3')) &&
    ((candidateBull && momentumConfirm3M === 'BULLISH') ||
      (!candidateBull && momentumConfirm3M === 'BEARISH'))
  ) {
    confirmationDetails.push(`Konfirmasi Momentum 3M (${dirLabel})`);
  }

  return {
    symbol,
    timestamp: nowMs,
    dataMode,
    timeframes: {
      '1': tf1,
      '3': tf3,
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
    momentumConfirm3M,
    precisionTiming1M,
    marketRegime,
    strategyMode,
    setup15MValid,
    entry5MConfirmed,
    hasConflict,
    conflictDetail,
    entryType,
    independentConfirmations: confirmationDetails.length,
    confirmationDetails,
  };
}
