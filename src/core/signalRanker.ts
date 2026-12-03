import type {
  ConfidenceBreakdown,
  DerivativesMetrics,
  MarketTicker,
  MultiTimeframeAnalysis,
  SignalGrade,
  SignalWeights,
  TradingSignal,
  ValidationDiagnostic,
} from '../shared/types';

export const DEFAULT_SIGNAL_WEIGHTS: SignalWeights = {
  technical: 30,
  structure: 25,
  volumeConfirmation: 20,
  mtf: 15,
  derivatives: 10,
};

function isFinitePositive(n: number | null | undefined): n is number {
  return typeof n === 'number' && Number.isFinite(n) && n > 0;
}

function isFiniteNumber(n: number | null | undefined): n is number {
  return typeof n === 'number' && Number.isFinite(n);
}

/**
 * STAGE 1: Data Completeness Validation
 * Strictly forbids default/neutral/placeholder/zero fallbacks.
 * Any missing or invalid critical metric produces valid: false -> INSUFFICIENT_DATA.
 */
export function validateSignalMetrics(params: {
  ticker: MarketTicker;
  mtf: MultiTimeframeAnalysis;
  nowMs?: number;
  maxTickerStaleMs?: number;
}): ValidationDiagnostic {
  const { ticker, mtf, nowMs = Date.now(), maxTickerStaleMs = 180_000 } = params;
  const missingMetrics: string[] = [];
  const invalidMetrics: string[] = [];

  // Market data & freshness checks
  if (!isFinitePositive(ticker.lastPrice)) {
    missingMetrics.push('ticker.lastPrice');
  }
  if (!isFiniteNumber(ticker.timestamp) || ticker.timestamp <= 0) {
    invalidMetrics.push('ticker.timestamp');
  } else if (nowMs - ticker.timestamp > maxTickerStaleMs) {
    invalidMetrics.push(`ticker.stale(${Math.round((nowMs - ticker.timestamp) / 1000)}s)`);
  }

  // Required MTF Candle Integrity (4H, 1H, 15M, 5M)
  const requiredTfs: ('240' | '60' | '15' | '5')[] = ['240', '60', '15', '5'];
  for (const tf of requiredTfs) {
    const snap = mtf.timeframes[tf];
    if (!snap) {
      missingMetrics.push(`tf${tf}`);
      continue;
    }
    if (!snap.integrity.valid) {
      if (snap.integrity.confirmedCount < 50) {
        missingMetrics.push(`tf${tf}.candles(${snap.integrity.confirmedCount}<50)`);
      }
      if (snap.integrity.stale) {
        invalidMetrics.push(`tf${tf}.stale`);
      }
      if (snap.integrity.invalidOhlcvCount > 0) {
        invalidMetrics.push(`tf${tf}.ohlcv(${snap.integrity.invalidOhlcvCount})`);
      }
      if (snap.integrity.missingCandlesCount > 3) {
        invalidMetrics.push(`tf${tf}.missingBars(${snap.integrity.missingCandlesCount})`);
      }
    }
  }

  // 15M Critical Technical Metrics
  const tf15 = mtf.timeframes['15'];
  if (tf15) {
    const ind = tf15.indicators;
    if (!isFiniteNumber(ind.rsi14) || ind.rsi14 < 0 || ind.rsi14 > 100) {
      (ind.rsi14 === null ? missingMetrics : invalidMetrics).push('15M.rsi14');
    }
    if (!isFinitePositive(ind.ema9)) (ind.ema9 === null ? missingMetrics : invalidMetrics).push('15M.ema9');
    if (!isFinitePositive(ind.ema20)) (ind.ema20 === null ? missingMetrics : invalidMetrics).push('15M.ema20');
    if (!isFinitePositive(ind.ema50)) (ind.ema50 === null ? missingMetrics : invalidMetrics).push('15M.ema50');
    if (!ind.macd || !isFiniteNumber(ind.macd.line) || !isFiniteNumber(ind.macd.signal) || !isFiniteNumber(ind.macd.histogram)) {
      (ind.macd === null ? missingMetrics : invalidMetrics).push('15M.macd');
    }
    if (!isFinitePositive(ind.atr14)) (ind.atr14 === null ? missingMetrics : invalidMetrics).push('15M.atr14');
    if (!isFiniteNumber(ind.adx14) || ind.adx14 < 0 || ind.adx14 > 100) {
      (ind.adx14 === null ? missingMetrics : invalidMetrics).push('15M.adx14');
    }
    if (!ind.bollinger || !isFinitePositive(ind.bollinger.middle)) {
      (ind.bollinger === null ? missingMetrics : invalidMetrics).push('15M.bollinger');
    }
    if (!isFinitePositive(ind.vwap)) {
      (ind.vwap === null ? missingMetrics : invalidMetrics).push('15M.vwap');
    }

    // Structural Metrics
    const st = tf15.structure;
    if (!st || !st.trendDirection || !st.structureBias) {
      missingMetrics.push('15M.marketStructure');
    } else {
      if (!isFinitePositive(st.swingHigh)) missingMetrics.push('15M.swingHigh');
      if (!isFinitePositive(st.swingLow)) missingMetrics.push('15M.swingLow');
      if (st.supportLevels.length === 0 && st.resistanceLevels.length === 0) {
        missingMetrics.push('15M.supportResistance');
      }
    }
  }

  // 1H & 5M & 4H required indicators
  const tf60 = mtf.timeframes['60'];
  if (tf60) {
    if (!isFinitePositive(tf60.indicators.ema20)) missingMetrics.push('1H.ema20');
    if (!isFinitePositive(tf60.indicators.ema50)) missingMetrics.push('1H.ema50');
    if (!isFiniteNumber(tf60.indicators.rsi14)) missingMetrics.push('1H.rsi14');
    if (!isFinitePositive(tf60.indicators.atr14)) missingMetrics.push('1H.atr14');
  }

  const tf5 = mtf.timeframes['5'];
  if (tf5) {
    if (!isFinitePositive(tf5.indicators.ema20)) missingMetrics.push('5M.ema20');
    if (!isFiniteNumber(tf5.indicators.rsi14)) missingMetrics.push('5M.rsi14');
    if (!isFinitePositive(tf5.indicators.atr14)) missingMetrics.push('5M.atr14');
  }

  const tf240 = mtf.timeframes['240'];
  if (tf240) {
    if (!isFinitePositive(tf240.indicators.ema20)) missingMetrics.push('4H.ema20');
    if (!isFinitePositive(tf240.indicators.ema50)) missingMetrics.push('4H.ema50');
  }

  // Volume Metrics (no placeholder 1 or 0!)
  const deriv: DerivativesMetrics = mtf.derivatives;
  if (!isFinitePositive(deriv.currentVolume)) {
    (deriv.currentVolume === null ? missingMetrics : invalidMetrics).push('volume.currentVolume');
  }
  if (!isFinitePositive(deriv.averageVolume)) {
    (deriv.averageVolume === null ? missingMetrics : invalidMetrics).push('volume.averageVolume');
  }
  if (!isFinitePositive(deriv.relativeVolume)) {
    (deriv.relativeVolume === null ? missingMetrics : invalidMetrics).push('volume.relativeVolume');
  }

  const valid = missingMetrics.length === 0 && invalidMetrics.length === 0;
  const reasons: string[] = [];
  if (missingMetrics.length > 0) {
    reasons.push(`Metrik hilang: ${missingMetrics.slice(0, 6).join(', ')}`);
  }
  if (invalidMetrics.length > 0) {
    reasons.push(`Metrik tidak valid/stale: ${invalidMetrics.slice(0, 6).join(', ')}`);
  }

  return {
    valid,
    missingMetrics,
    invalidMetrics,
    dataSource: ticker.dataMode,
    timestamp: nowMs,
    validationReason: valid
      ? 'Seluruh metrik teknikal, struktur, volume, dan integritas candle tervalidasi.'
      : reasons.join(' | '),
  };
}

export const MIN_PUBLISHING_SCORE = 75;

/**
 * STAGE 2: Quantitative Scoring (Strict 0 Baseline — Tanpa Skor Inflasi)
 */
export function scoreQuantitativeComponents(params: {
  mtf: MultiTimeframeAnalysis;
  direction: 'LONG' | 'SHORT';
  weights?: SignalWeights;
}): ConfidenceBreakdown {
  const { mtf, direction, weights = DEFAULT_SIGNAL_WEIGHTS } = params;
  const tf15 = mtf.timeframes['15'];
  const tf5 = mtf.timeframes['5'];
  const tf60 = mtf.timeframes['60'];
  const desired = direction === 'LONG' ? 'BULLISH' : 'BEARISH';

  // 1. Technical Analysis Score (0-100, mulai dari 0)
  let techRaw = 0;
  const { ema9, ema20, ema50, adx14 } = tf15.indicators;
  if (ema9 !== null && ema20 !== null && ema50 !== null) {
    if (
      (direction === 'LONG' && ema9 > ema20 && ema20 > ema50) ||
      (direction === 'SHORT' && ema9 < ema20 && ema20 < ema50)
    ) {
      techRaw += 24;
    } else if (
      (direction === 'LONG' && tf15.latestClose > ema20 && ema9 > ema20) ||
      (direction === 'SHORT' && tf15.latestClose < ema20 && ema9 < ema20)
    ) {
      techRaw += 18;
    } else if (
      (direction === 'LONG' && tf15.latestClose > ema20) ||
      (direction === 'SHORT' && tf15.latestClose < ema20)
    ) {
      techRaw += 10;
    }
  }
  if (adx14 !== null && adx14 >= 20) techRaw += 16;
  if (adx14 !== null && adx14 >= 28) techRaw += 8;
  if (
    (direction === 'LONG' && tf15.momentum.includes('BULL')) ||
    (direction === 'SHORT' && tf15.momentum.includes('BEAR'))
  ) {
    techRaw += tf15.momentum.includes('STRONG') ? 22 : 15;
  }
  if (
    (direction === 'LONG' && tf60.momentum.includes('BULL')) ||
    (direction === 'SHORT' && tf60.momentum.includes('BEAR'))
  ) {
    techRaw += tf60.momentum.includes('STRONG') ? 18 : 14;
  }
  if (
    (direction === 'LONG' && tf5.momentum.includes('BULL')) ||
    (direction === 'SHORT' && tf5.momentum.includes('BEAR'))
  ) {
    techRaw += 12;
  }
  const technicalScore = Math.max(0, Math.min(100, Math.round(techRaw)));

  // 2. Market Structure Score (0-100, mulai dari 0)
  let structRaw = 0;
  if (tf15.structure.structureBias === desired) structRaw += 34;
  if (tf15.structure.trendDirection === desired) structRaw += 10;
  if (tf15.structure.lastBOS?.direction === desired) {
    structRaw += 22;
  } else if (tf15.structure.lastCHoCH?.direction === desired) {
    structRaw += 22;
  }
  if (
    (direction === 'LONG' && tf15.structure.breakoutDetected) ||
    (direction === 'SHORT' && tf15.structure.breakdownDetected)
  ) {
    structRaw += 14;
  }
  if (tf15.structure.retestDetected) structRaw += 10;
  if (tf15.structure.orderBlocks.some((ob) => ob.type === desired)) structRaw += 8;
  if (tf15.structure.fairValueGaps.some((fvg) => fvg.type === desired)) structRaw += 6;
  const structureScore = Math.max(0, Math.min(100, Math.round(structRaw)));

  // 3. Volume Confirmation Score (0-100, mulai dari 0)
  const relVol = mtf.derivatives.relativeVolume ?? 0;
  let volRaw = Math.min(54, Math.round(relVol * 32));
  if (mtf.derivatives.volumeSpikeDetected) volRaw += 20;
  else if (relVol >= 1.2) volRaw += 14;

  const obScore = mtf.orderBook.imbalanceScore;
  if ((direction === 'LONG' && obScore > 10) || (direction === 'SHORT' && obScore < -10)) {
    volRaw += 26;
  } else if ((direction === 'LONG' && obScore > 0) || (direction === 'SHORT' && obScore < 0)) {
    volRaw += 12;
  }
  const volumeScore = Math.max(0, Math.min(100, Math.round(volRaw)));

  // 4. Multi-Timeframe Alignment Score (0-100, mulai dari 0)
  let mtfRaw = 0;
  const hasLowerTfAlignment =
    mtf.primaryTrend1H === desired || mtf.setupDirection15M === desired;
  if (mtf.macroTrend4H === desired) {
    mtfRaw += 28;
  } else if (hasLowerTfAlignment && mtf.macroTrend4H === 'NEUTRAL') {
    mtfRaw += 12;
  }
  if (mtf.primaryTrend1H === desired) mtfRaw += 28;
  if (mtf.setupDirection15M === desired) mtfRaw += 24;
  if (mtf.entryTrigger5M === desired) mtfRaw += 20;
  const mtfScore = Math.max(0, Math.min(100, Math.round(mtfRaw)));

  // 5. Derivatives Metrics Score (0-100, mulai dari 0)
  let derivActive = 0;
  let derivAcc = 0;

  derivActive++;
  derivAcc += Math.min(100, Math.round(Math.abs(mtf.derivatives.openInterestChangePct24h) * 18));

  if (mtf.derivatives.fundingRate !== null && mtf.derivatives.fundingStatus === 'VALID') {
    derivActive++;
    const adverse =
      (direction === 'LONG' && mtf.derivatives.fundingRate > 0.0005) ||
      (direction === 'SHORT' && mtf.derivatives.fundingRate < -0.0005);
    derivAcc += adverse ? 25 : 80;
  }

  derivActive++;
  const obAligned =
    (direction === 'LONG' && obScore >= 0) || (direction === 'SHORT' && obScore <= 0);
  derivAcc += obAligned
    ? Math.min(100, 40 + Math.round(Math.abs(obScore) * 2))
    : Math.max(0, 30 - Math.round(Math.abs(obScore)));

  const derivativesScore = derivActive > 0 ? Math.round(derivAcc / derivActive) : 0;

  const weightSum =
    weights.technical +
    weights.structure +
    weights.volumeConfirmation +
    weights.mtf +
    (derivActive > 0 ? weights.derivatives : 0);

  const weightedRaw =
    technicalScore * weights.technical +
    structureScore * weights.structure +
    volumeScore * weights.volumeConfirmation +
    mtfScore * weights.mtf +
    (derivActive > 0 ? derivativesScore * weights.derivatives : 0);

  const weightedTotal = weightSum > 0 ? Math.round(weightedRaw / weightSum) : 0;

  return {
    technicalScore,
    structureScore,
    volumeScore,
    mtfScore,
    derivativesScore,
    weightedTotal,
    weightsUsed: weights,
  };
}

/**
 * STAGE 4: Final Signal Eligibility & Grade Classification
 */
export function evaluateFinalEligibility(score: number): {
  grade: SignalGrade;
  eligibleForPublishing: boolean;
} {
  if (score >= 90) return { grade: 'Excellent', eligibleForPublishing: true };
  if (score >= 82) return { grade: 'Very Good', eligibleForPublishing: true };
  if (score >= MIN_PUBLISHING_SCORE) return { grade: 'Good', eligibleForPublishing: true };
  if (score >= 60) return { grade: 'Moderate', eligibleForPublishing: false };
  return { grade: 'Reject', eligibleForPublishing: false };
}

/**
 * STAGE 3: Signal Ranking
 */
export function rankSignals(signals: TradingSignal[]): {
  actionable: TradingSignal[];
  rejectedOrBlocked: TradingSignal[];
} {
  const actionable = signals
    .filter(
      (s) =>
        s.direction !== 'NEUTRAL' &&
        s.validationDiagnostic.valid &&
        s.status !== 'INSUFFICIENT_DATA' &&
        s.status !== 'NO_TRADE' &&
        s.status !== 'RISK_REJECTED' &&
        s.status !== 'CONFLICTING_SIGNAL' &&
        s.status !== 'FUNDING_UNAVAILABLE' &&
        s.status !== 'DATA_STALE' &&
        s.confidenceScore >= MIN_PUBLISHING_SCORE
    )
    .sort(
      (a, b) =>
        b.confidenceScore - a.confidenceScore ||
        b.netRiskRewardRatio - a.netRiskRewardRatio ||
        b.signalCreatedAt - a.signalCreatedAt
    );

  const actionableSet = new Set(actionable);
  const rejectedOrBlocked = signals
    .filter((s) => !actionableSet.has(s))
    .sort((a, b) => b.signalCreatedAt - a.signalCreatedAt);

  return { actionable, rejectedOrBlocked };
}
