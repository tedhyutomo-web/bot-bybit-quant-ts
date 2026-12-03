import type {
  Candle,
  HeavyAbsorptionSignal,
  HvnProfileMetrics,
  OrderflowMetrics,
  TechnicalIndicators,
  VolumeProfileBin,
} from '../shared/types';

function finiteOrNull(val: number): number | null {
  return Number.isFinite(val) ? val : null;
}

export function calculateEMA(values: number[], period: number): number | null {
  if (values.length < period || period <= 0) return null;
  if (values.some((v) => !Number.isFinite(v))) return null;
  const k = 2 / (period + 1);
  let ema = values.slice(0, period).reduce((acc, v) => acc + v, 0) / period;
  for (let i = period; i < values.length; i++) {
    ema = values[i] * k + ema * (1 - k);
  }
  return finiteOrNull(ema);
}

export function calculateEMASeries(values: number[], period: number): (number | null)[] {
  const result: (number | null)[] = new Array(values.length).fill(null);
  if (values.length < period || period <= 0) return result;
  if (values.some((v) => !Number.isFinite(v))) return result;
  const k = 2 / (period + 1);
  let ema = values.slice(0, period).reduce((acc, v) => acc + v, 0) / period;
  result[period - 1] = finiteOrNull(ema);
  for (let i = period; i < values.length; i++) {
    ema = values[i] * k + ema * (1 - k);
    result[i] = finiteOrNull(ema);
  }
  return result;
}

export function calculateRSI(closes: number[], period = 14): number | null {
  if (closes.length <= period || period <= 0) return null;
  if (closes.some((v) => !Number.isFinite(v) || v <= 0)) return null;

  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= period; i++) {
    const diff = closes[i] - closes[i - 1];
    if (diff >= 0) gainSum += diff;
    else lossSum += Math.abs(diff);
  }
  let avgGain = gainSum / period;
  let avgLoss = lossSum / period;

  for (let i = period + 1; i < closes.length; i++) {
    const diff = closes[i] - closes[i - 1];
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? Math.abs(diff) : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
  }

  if (avgLoss === 0) return avgGain === 0 ? 50 : 100;
  const rs = avgGain / avgLoss;
  return finiteOrNull(100 - 100 / (1 + rs));
}

export function calculateRSISeries(closes: number[], period = 14): (number | null)[] {
  const res: (number | null)[] = new Array(closes.length).fill(null);
  if (closes.length <= period || period <= 0) return res;
  if (closes.some((v) => !Number.isFinite(v) || v <= 0)) return res;

  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= period; i++) {
    const diff = closes[i] - closes[i - 1];
    if (diff >= 0) gainSum += diff;
    else lossSum += Math.abs(diff);
  }
  let avgGain = gainSum / period;
  let avgLoss = lossSum / period;
  res[period] = avgLoss === 0 ? (avgGain === 0 ? 50 : 100) : finiteOrNull(100 - 100 / (1 + avgGain / avgLoss));

  for (let i = period + 1; i < closes.length; i++) {
    const diff = closes[i] - closes[i - 1];
    const gain = diff > 0 ? diff : 0;
    const loss = diff < 0 ? Math.abs(diff) : 0;
    avgGain = (avgGain * (period - 1) + gain) / period;
    avgLoss = (avgLoss * (period - 1) + loss) / period;
    res[i] = avgLoss === 0 ? (avgGain === 0 ? 50 : 100) : finiteOrNull(100 - 100 / (1 + avgGain / avgLoss));
  }
  return res;
}

export function calculateMACD(
  closes: number[],
  fastPeriod = 12,
  slowPeriod = 26,
  signalPeriod = 9
): { line: number; signal: number; histogram: number } | null {
  if (closes.length < slowPeriod + signalPeriod) return null;
  if (closes.some((v) => !Number.isFinite(v) || v <= 0)) return null;

  const fastSeries = calculateEMASeries(closes, fastPeriod);
  const slowSeries = calculateEMASeries(closes, slowPeriod);
  const macdLineSeries: number[] = [];

  for (let i = 0; i < closes.length; i++) {
    const f = fastSeries[i];
    const s = slowSeries[i];
    if (f !== null && s !== null && Number.isFinite(f - s)) {
      macdLineSeries.push(f - s);
    }
  }

  if (macdLineSeries.length < signalPeriod) return null;
  const signalLine = calculateEMA(macdLineSeries, signalPeriod);
  if (signalLine === null) return null;

  const line = macdLineSeries[macdLineSeries.length - 1];
  const histogram = line - signalLine;
  if (!Number.isFinite(line) || !Number.isFinite(signalLine) || !Number.isFinite(histogram)) {
    return null;
  }
  return { line, signal: signalLine, histogram };
}

export function calculateATR(candles: Candle[], period = 14): number | null {
  if (candles.length <= period || period <= 0) return null;
  const trs: number[] = [];
  for (let i = 1; i < candles.length; i++) {
    const curr = candles[i];
    const prev = candles[i - 1];
    if (
      !Number.isFinite(curr.high) ||
      !Number.isFinite(curr.low) ||
      !Number.isFinite(prev.close) ||
      curr.high < curr.low
    ) {
      return null;
    }
    const tr = Math.max(
      curr.high - curr.low,
      Math.abs(curr.high - prev.close),
      Math.abs(curr.low - prev.close)
    );
    trs.push(tr);
  }
  if (trs.length < period) return null;
  let atr = trs.slice(0, period).reduce((a, b) => a + b, 0) / period;
  for (let i = period; i < trs.length; i++) {
    atr = (atr * (period - 1) + trs[i]) / period;
  }
  return finiteOrNull(atr);
}

export function calculateADX(candles: Candle[], period = 14): number | null {
  if (candles.length < period * 2 + 1 || period <= 0) return null;

  const trList: number[] = [];
  const plusDmList: number[] = [];
  const minusDmList: number[] = [];

  for (let i = 1; i < candles.length; i++) {
    const curr = candles[i];
    const prev = candles[i - 1];
    if (
      !Number.isFinite(curr.high) ||
      !Number.isFinite(curr.low) ||
      !Number.isFinite(prev.high) ||
      !Number.isFinite(prev.low) ||
      !Number.isFinite(prev.close)
    ) {
      return null;
    }
    const upMove = curr.high - prev.high;
    const downMove = prev.low - curr.low;
    plusDmList.push(upMove > downMove && upMove > 0 ? upMove : 0);
    minusDmList.push(downMove > upMove && downMove > 0 ? downMove : 0);
    trList.push(
      Math.max(
        curr.high - curr.low,
        Math.abs(curr.high - prev.close),
        Math.abs(curr.low - prev.close)
      )
    );
  }

  let smoothTr = trList.slice(0, period).reduce((a, b) => a + b, 0);
  let smoothPlusDm = plusDmList.slice(0, period).reduce((a, b) => a + b, 0);
  let smoothMinusDm = minusDmList.slice(0, period).reduce((a, b) => a + b, 0);

  const dxValues: number[] = [];
  for (let i = period; i < trList.length; i++) {
    smoothTr = smoothTr - smoothTr / period + trList[i];
    smoothPlusDm = smoothPlusDm - smoothPlusDm / period + plusDmList[i];
    smoothMinusDm = smoothMinusDm - smoothMinusDm / period + minusDmList[i];

    const plusDi = smoothTr <= 0 ? 0 : (100 * smoothPlusDm) / smoothTr;
    const minusDi = smoothTr <= 0 ? 0 : (100 * smoothMinusDm) / smoothTr;
    const sumDi = plusDi + minusDi;
    const dx = sumDi <= 0 ? 0 : (100 * Math.abs(plusDi - minusDi)) / sumDi;
    dxValues.push(dx);
  }

  if (dxValues.length < period) return null;
  let adx = dxValues.slice(0, period).reduce((a, b) => a + b, 0) / period;
  for (let i = period; i < dxValues.length; i++) {
    adx = (adx * (period - 1) + dxValues[i]) / period;
  }
  return finiteOrNull(adx);
}

export function calculateBollingerBands(
  closes: number[],
  period = 20,
  stdDevMultiplier = 2
): { upper: number; middle: number; lower: number; bandwidthPct: number } | null {
  if (closes.length < period || period <= 0) return null;
  const slice = closes.slice(-period);
  if (slice.some((v) => !Number.isFinite(v) || v <= 0)) return null;
  const middle = slice.reduce((a, b) => a + b, 0) / period;
  if (middle <= 0) return null;
  const variance =
    slice.reduce((acc, val) => acc + Math.pow(val - middle, 2), 0) / period;
  const stdDev = Math.sqrt(variance);
  const upper = middle + stdDevMultiplier * stdDev;
  const lower = middle - stdDevMultiplier * stdDev;
  const bandwidthPct = ((upper - lower) / middle) * 100;
  if (!Number.isFinite(bandwidthPct)) return null;
  return { upper, middle, lower, bandwidthPct };
}

const UTC_DAY_MS = 86_400_000;

export function calculateVWAP(candles: Candle[], _legacyLookback?: number): number | null {
  if (candles.length === 0) return null;
  const latestCandle = candles[candles.length - 1];
  if (!latestCandle || !Number.isFinite(latestCandle.timestamp) || latestCandle.timestamp <= 0) {
    return null;
  }

  // Daily Session VWAP: resets strictly at 00:00 UTC matching the latest candle's UTC day
  const latestUtcDay = Math.floor(latestCandle.timestamp / UTC_DAY_MS);
  let sessionStartIdx = candles.length - 1;
  while (
    sessionStartIdx > 0 &&
    Number.isFinite(candles[sessionStartIdx - 1].timestamp) &&
    Math.floor(candles[sessionStartIdx - 1].timestamp / UTC_DAY_MS) === latestUtcDay
  ) {
    sessionStartIdx--;
  }

  let cumulativePV = 0;
  let cumulativeVol = 0;
  for (let i = sessionStartIdx; i < candles.length; i++) {
    const c = candles[i];
    if (
      !Number.isFinite(c.high) ||
      !Number.isFinite(c.low) ||
      !Number.isFinite(c.close) ||
      !Number.isFinite(c.volume) ||
      c.high < c.low
    ) {
      return null;
    }
    const typical = (c.high + c.low + c.close) / 3;
    const vol = Math.max(0, c.volume);
    cumulativePV += typical * vol;
    cumulativeVol += vol;
  }

  if (cumulativeVol <= 0) return null;
  return finiteOrNull(cumulativePV / cumulativeVol);
}

export function calculateStochRSI(
  closes: number[],
  rsiPeriod = 14,
  stochPeriod = 14,
  kSmooth = 3,
  dSmooth = 3
): { k: number; d: number } | null {
  const rsiSeries = calculateRSISeries(closes, rsiPeriod).filter(
    (v): v is number => v !== null
  );
  if (rsiSeries.length < stochPeriod + kSmooth + dSmooth) return null;

  const rawStoch: number[] = [];
  for (let i = stochPeriod - 1; i < rsiSeries.length; i++) {
    const window = rsiSeries.slice(i - stochPeriod + 1, i + 1);
    const minRsi = Math.min(...window);
    const maxRsi = Math.max(...window);
    const denom = maxRsi - minRsi;
    rawStoch.push(denom === 0 ? 50 : ((rsiSeries[i] - minRsi) / denom) * 100);
  }

  const kSeries: number[] = [];
  for (let i = kSmooth - 1; i < rawStoch.length; i++) {
    const avg =
      rawStoch.slice(i - kSmooth + 1, i + 1).reduce((a, b) => a + b, 0) / kSmooth;
    kSeries.push(avg);
  }

  if (kSeries.length < dSmooth) return null;
  const d =
    kSeries.slice(-dSmooth).reduce((a, b) => a + b, 0) / dSmooth;
  const k = kSeries[kSeries.length - 1];
  if (!Number.isFinite(k) || !Number.isFinite(d)) return null;
  return { k, d };
}

export function calculateHvnProfile(
  candles: Candle[],
  bins = 24
): {
  profile: { poc: number; vah: number; val: number };
  hvnProfile: HvnProfileMetrics;
} | null {
  if (candles.length < 20 || bins < 6) return null;
  const minLow = Math.min(...candles.map((c) => c.low));
  const maxHigh = Math.max(...candles.map((c) => c.high));
  const range = maxHigh - minLow;
  if (!Number.isFinite(range) || range <= 0) return null;

  const step = range / bins;
  const binVolumes = new Array<number>(bins).fill(0);

  for (const c of candles) {
    if (
      !Number.isFinite(c.volume) ||
      c.volume < 0 ||
      !Number.isFinite(c.low) ||
      !Number.isFinite(c.high) ||
      c.high < c.low
    ) {
      continue;
    }
    if (c.volume === 0) continue;

    const candleSpan = c.high - c.low;
    if (candleSpan <= 0) {
      const idx = Math.min(bins - 1, Math.max(0, Math.floor((c.close - minLow) / step)));
      binVolumes[idx] += c.volume;
      continue;
    }

    const startBin = Math.min(bins - 1, Math.max(0, Math.floor((c.low - minLow) / step)));
    const endBin = Math.min(bins - 1, Math.max(0, Math.floor((c.high - minLow) / step)));

    for (let b = startBin; b <= endBin; b++) {
      const binLow = minLow + b * step;
      const binHigh = b === bins - 1 ? maxHigh : binLow + step;
      const overlap = Math.max(0, Math.min(c.high, binHigh) - Math.max(c.low, binLow));
      if (overlap > 0) {
        binVolumes[b] += c.volume * (overlap / candleSpan);
      }
    }
  }

  let pocIdx = 0;
  let maxVol = -1;
  let totalVol = 0;
  for (let i = 0; i < bins; i++) {
    totalVol += binVolumes[i];
    if (binVolumes[i] > maxVol) {
      maxVol = binVolumes[i];
      pocIdx = i;
    }
  }
  if (totalVol <= 0) return null;

  let lowIdx = pocIdx;
  let highIdx = pocIdx;
  let capturedVol = binVolumes[pocIdx];
  const targetVol = totalVol * 0.7;

  while (capturedVol < targetVol && (lowIdx > 0 || highIdx < bins - 1)) {
    const leftVol = lowIdx > 0 ? binVolumes[lowIdx - 1] : -1;
    const rightVol = highIdx < bins - 1 ? binVolumes[highIdx + 1] : -1;
    if (rightVol >= leftVol && highIdx < bins - 1) {
      highIdx++;
      capturedVol += binVolumes[highIdx];
    } else if (lowIdx > 0) {
      lowIdx--;
      capturedVol += binVolumes[lowIdx];
    } else {
      break;
    }
  }

  const poc = minLow + (pocIdx + 0.5) * step;
  const vah = minLow + (highIdx + 1) * step;
  const val = minLow + lowIdx * step;

  const meanVol = totalVol / bins;
  const variance = binVolumes.reduce((acc, v) => acc + Math.pow(v - meanVol, 2), 0) / bins;
  const stdVol = Math.sqrt(variance);
  const hvnThreshold = Math.max(meanVol + stdVol * 0.55, maxVol * 0.65);
  const lvnThreshold = Math.min(meanVol * 0.55, Math.max(0, meanVol - stdVol * 0.35));

  const profileBins: VolumeProfileBin[] = [];
  const hvnLevels: number[] = [];
  const lvnLevels: number[] = [];

  for (let i = 0; i < bins; i++) {
    const price = Number((minLow + (i + 0.5) * step).toFixed(4));
    const vol = binVolumes[i];
    const prevVol = i > 0 ? binVolumes[i - 1] : 0;
    const nextVol = i < bins - 1 ? binVolumes[i + 1] : 0;
    const isLocalPeak = vol >= prevVol && vol >= nextVol;
    const isLocalTrough = vol <= (i > 0 ? prevVol : Infinity) && vol <= (i < bins - 1 ? nextVol : Infinity);

    const isHvn = vol >= hvnThreshold || (i === pocIdx) || (isLocalPeak && vol >= meanVol * 1.25);
    const isLvn = !isHvn && (vol <= lvnThreshold || (isLocalTrough && vol < meanVol * 0.72));

    if (isHvn) hvnLevels.push(price);
    else if (isLvn) lvnLevels.push(price);

    profileBins.push({
      price,
      volume: Number(vol.toFixed(2)),
      isHvn,
      isLvn,
    });
  }

  const latestClose = candles[candles.length - 1].close;
  const nearestHvn =
    hvnLevels.length > 0
      ? hvnLevels.reduce((best, lvl) =>
          Math.abs(lvl - latestClose) < Math.abs(best - latestClose) ? lvl : best
        )
      : Number(poc.toFixed(4));
  const nearestLvn =
    lvnLevels.length > 0
      ? lvnLevels.reduce((best, lvl) =>
          Math.abs(lvl - latestClose) < Math.abs(best - latestClose) ? lvl : best
        )
      : null;

  const hvnDistancePct =
    nearestHvn !== null && latestClose > 0
      ? Number((((latestClose - nearestHvn) / latestClose) * 100).toFixed(2))
      : null;

  const zoneTolerance = Math.max(step * 0.75, latestClose * 0.003);
  const priceInHvnZone =
    nearestHvn !== null && Math.abs(latestClose - nearestHvn) <= zoneTolerance;
  const priceInLvnPocket =
    !priceInHvnZone && nearestLvn !== null && Math.abs(latestClose - nearestLvn) <= zoneTolerance;

  return {
    profile: { poc, vah, val },
    hvnProfile: {
      hvnLevels,
      lvnLevels,
      nearestHvn,
      nearestLvn,
      hvnDistancePct,
      priceInHvnZone,
      priceInLvnPocket,
      bins: profileBins,
    },
  };
}

export function calculateVolumeProfile(
  candles: Candle[],
  bins = 24
): { poc: number; vah: number; val: number } | null {
  return calculateHvnProfile(candles, bins)?.profile ?? null;
}

export function calculateRelativeVolume(candles: Candle[], lookback = 20): {
  currentVolume: number | null;
  averageVolume: number | null;
  relativeVolume: number | null;
  volumeSpikeDetected: boolean;
} {
  if (candles.length < lookback + 1) {
    return {
      currentVolume: null,
      averageVolume: null,
      relativeVolume: null,
      volumeSpikeDetected: false,
    };
  }
  const latest = candles[candles.length - 1];
  if (!Number.isFinite(latest.volume) || latest.volume <= 0) {
    return {
      currentVolume: Number.isFinite(latest.volume) ? latest.volume : null,
      averageVolume: null,
      relativeVolume: null,
      volumeSpikeDetected: false,
    };
  }
  const prevSlice = candles.slice(-(lookback + 1), -1);
  if (prevSlice.some((c) => !Number.isFinite(c.volume) || c.volume < 0)) {
    return {
      currentVolume: latest.volume,
      averageVolume: null,
      relativeVolume: null,
      volumeSpikeDetected: false,
    };
  }
  const avgVol = prevSlice.reduce((acc, c) => acc + c.volume, 0) / prevSlice.length;
  if (!Number.isFinite(avgVol) || avgVol <= 0) {
    return {
      currentVolume: latest.volume,
      averageVolume: null,
      relativeVolume: null,
      volumeSpikeDetected: false,
    };
  }
  const relativeVolume = latest.volume / avgVol;
  if (!Number.isFinite(relativeVolume)) {
    return {
      currentVolume: latest.volume,
      averageVolume: avgVol,
      relativeVolume: null,
      volumeSpikeDetected: false,
    };
  }
  return {
    currentVolume: latest.volume,
    averageVolume: avgVol,
    relativeVolume,
    volumeSpikeDetected: relativeVolume >= 1.8,
  };
}

export function calculateOrderflowMetrics(
  candles: Candle[],
  volumeProfile: { poc: number; vah: number; val: number } | null
): OrderflowMetrics | null {
  if (candles.length < 5) return null;
  const window = candles.slice(-20);

  let latestBarDelta = 0;
  let cvd20 = 0;
  let totalVol20 = 0;
  let buyVol20 = 0;

  for (let i = 0; i < window.length; i++) {
    const c = window[i];
    if (
      !Number.isFinite(c.open) ||
      !Number.isFinite(c.high) ||
      !Number.isFinite(c.low) ||
      !Number.isFinite(c.close) ||
      !Number.isFinite(c.volume) ||
      c.volume < 0 ||
      c.high < c.low
    ) {
      return null;
    }

    const span = c.high - c.low;
    let ratio = 0.5;
    if (span > 0) {
      ratio = Math.min(1, Math.max(0, (c.close - c.low) / span));
    } else if (c.close > c.open) {
      ratio = 1;
    } else if (c.close < c.open) {
      ratio = 0;
    }

    const barBuyVol = c.volume * ratio;
    const barDelta = c.volume * (2 * ratio - 1);
    buyVol20 += barBuyVol;
    totalVol20 += c.volume;
    cvd20 += barDelta;
    if (i === window.length - 1) {
      latestBarDelta = barDelta;
    }
  }

  const buyingPressurePct =
    totalVol20 > 0 ? Math.min(100, Math.max(0, (buyVol20 / totalVol20) * 100)) : 50;

  let cvdTrend: OrderflowMetrics['cvdTrend'] = 'NEUTRAL';
  if ((buyingPressurePct >= 55 && latestBarDelta >= 0) || cvd20 > totalVol20 * 0.12) {
    cvdTrend = 'BULLISH';
  } else if ((buyingPressurePct <= 45 && latestBarDelta <= 0) || cvd20 < -totalVol20 * 0.12) {
    cvdTrend = 'BEARISH';
  }

  const latestClose = window[window.length - 1].close;
  let valueAreaPosition: OrderflowMetrics['valueAreaPosition'] = 'UNKNOWN';
  let pocDistancePct: number | null = null;
  if (volumeProfile && Number.isFinite(volumeProfile.poc) && volumeProfile.poc > 0) {
    if (latestClose > volumeProfile.vah) valueAreaPosition = 'ABOVE_VAH';
    else if (latestClose < volumeProfile.val) valueAreaPosition = 'BELOW_VAL';
    else valueAreaPosition = 'IN_VALUE_AREA';
    pocDistancePct = Number((((latestClose - volumeProfile.poc) / volumeProfile.poc) * 100).toFixed(2));
  }

  return {
    latestBarDelta: Number(latestBarDelta.toFixed(2)),
    cvd20: Number(cvd20.toFixed(2)),
    cvdTrend,
    buyingPressurePct: Number(buyingPressurePct.toFixed(1)),
    valueAreaPosition,
    pocDistancePct,
  };
}

export function detectHeavyAbsorption(
  candles: Candle[],
  volumeProfile: { poc: number; vah: number; val: number } | null,
  hvnProfile: HvnProfileMetrics | null
): HeavyAbsorptionSignal | null {
  if (candles.length < 22) return null;

  const avgVol =
    candles
      .slice(-21, -1)
      .reduce((acc, c) => acc + (Number.isFinite(c.volume) && c.volume > 0 ? c.volume : 0), 0) / 20;
  if (!Number.isFinite(avgVol) || avgVol <= 0) return null;

  // Inspect the last 2 confirmed bars to capture immediate or 1-bar-ago absorption confirmation
  let best: HeavyAbsorptionSignal | null = null;
  for (const idx of [candles.length - 1, candles.length - 2]) {
    const c = candles[idx];
    if (
      !c ||
      !Number.isFinite(c.high) ||
      !Number.isFinite(c.low) ||
      !Number.isFinite(c.open) ||
      !Number.isFinite(c.close) ||
      !Number.isFinite(c.volume) ||
      c.high <= c.low
    ) {
      continue;
    }

    const span = c.high - c.low;
    const body = Math.abs(c.close - c.open);
    const lowerWick = Math.min(c.open, c.close) - c.low;
    const upperWick = c.high - Math.max(c.open, c.close);
    const closePos = (c.close - c.low) / span; // 0 = low, 1 = high
    const relVolume = c.volume / avgVol;
    const bodyRatio = body / span;

    // Effort vs Result: elevated volume compressed into small body or deep wick rejection
    const effortVsResultScore = Number(
      Math.min(10, relVolume / Math.max(0.18, bodyRatio + 0.1)).toFixed(2)
    );

    const keyLevels: number[] = [];
    if (volumeProfile) {
      keyLevels.push(volumeProfile.poc, volumeProfile.vah, volumeProfile.val);
    }
    if (hvnProfile) {
      keyLevels.push(...hvnProfile.hvnLevels);
    }
    const atKeyLevel = keyLevels.some(
      (lvl) =>
        Number.isFinite(lvl) &&
        lvl > 0 &&
        Math.min(Math.abs(c.low - lvl), Math.abs(c.high - lvl), Math.abs(c.close - lvl)) <=
          Math.max(span * 0.65, c.close * 0.0035)
    );

    const minRelVol = atKeyLevel ? 1.25 : 1.45;
    const lowerWickRatio = lowerWick / span;
    const upperWickRatio = upperWick / span;

    let direction: HeavyAbsorptionSignal['direction'] = 'NONE';
    let wickRatio = 0;

    if (
      relVolume >= minRelVol &&
      lowerWickRatio >= 0.4 &&
      closePos >= 0.55 &&
      lowerWick > upperWick * 1.4
    ) {
      direction = 'BULLISH';
      wickRatio = lowerWickRatio;
    } else if (
      relVolume >= minRelVol &&
      upperWickRatio >= 0.4 &&
      closePos <= 0.45 &&
      upperWick > lowerWick * 1.4
    ) {
      direction = 'BEARISH';
      wickRatio = upperWickRatio;
    } else if (
      relVolume >= 1.85 &&
      bodyRatio <= 0.25 &&
      atKeyLevel
    ) {
      // Stopping volume / high-churn absorption bar with tiny body at key HVN/VA level
      direction = closePos >= 0.55 ? 'BULLISH' : closePos <= 0.45 ? 'BEARISH' : 'NONE';
      wickRatio = Math.max(lowerWickRatio, upperWickRatio);
    }

    if (direction !== 'NONE') {
      const strength = Math.min(
        100,
        Math.round(
          Math.min(40, relVolume * 18) +
            Math.min(35, wickRatio * 60) +
            (atKeyLevel ? 20 : 5) +
            (idx === candles.length - 1 ? 5 : 0)
        )
      );
      const candidate: HeavyAbsorptionSignal = {
        detected: true,
        direction,
        strength,
        relVolume: Number(relVolume.toFixed(2)),
        wickRejectionRatio: Number(wickRatio.toFixed(2)),
        effortVsResultScore,
        atKeyLevel,
        reason:
          direction === 'BULLISH'
            ? `Bullish Heavy Absorption (RelVol ${relVolume.toFixed(2)}x, lower wick ${(wickRatio * 100).toFixed(0)}%${atKeyLevel ? ' di zona HVN/VA' : ''})`
            : `Bearish Heavy Absorption (RelVol ${relVolume.toFixed(2)}x, upper wick ${(wickRatio * 100).toFixed(0)}%${atKeyLevel ? ' di zona HVN/VA' : ''})`,
      };
      if (!best || candidate.strength > best.strength) {
        best = candidate;
      }
    }
  }

  if (best) return best;

  const latest = candles[candles.length - 1];
  const latestSpan = Math.max(1e-9, latest.high - latest.low);
  const latestBodyRatio = Math.abs(latest.close - latest.open) / latestSpan;
  const latestRelVol = latest.volume / avgVol;
  return {
    detected: false,
    direction: 'NONE',
    strength: 0,
    relVolume: Number(latestRelVol.toFixed(2)),
    wickRejectionRatio: Number(
      (
        Math.max(
          Math.min(latest.open, latest.close) - latest.low,
          latest.high - Math.max(latest.open, latest.close)
        ) / latestSpan
      ).toFixed(2)
    ),
    effortVsResultScore: Number(
      Math.min(10, latestRelVol / Math.max(0.18, latestBodyRatio + 0.1)).toFixed(2)
    ),
    atKeyLevel: Boolean(hvnProfile?.priceInHvnZone),
    reason: 'Belum ada absorpsi pasif ekstrem pada bar terakhir.',
  };
}

export function computeAllTechnicalIndicators(candles: Candle[]): TechnicalIndicators {
  const closes = candles.map((c) => c.close);
  const latestClose = closes[closes.length - 1] ?? 0;
  const atr14 = calculateATR(candles, 14);
  const atrPct =
    atr14 !== null && Number.isFinite(latestClose) && latestClose > 0
      ? finiteOrNull((atr14 / latestClose) * 100)
      : null;
  const hvnResult = calculateHvnProfile(candles, 24);
  const volumeProfile = hvnResult?.profile ?? null;
  const hvnProfile = hvnResult?.hvnProfile ?? null;

  const ema20Series = calculateEMASeries(closes, 20);
  const ema20 = ema20Series[ema20Series.length - 1] ?? null;
  const ema20Prev =
    ema20Series.length >= 6 ? ema20Series[ema20Series.length - 6] : null;
  const ema20SlopePct =
    ema20 !== null && ema20Prev !== null && ema20Prev > 0
      ? finiteOrNull(((ema20 - ema20Prev) / ema20Prev) * 100)
      : null;

  return {
    ema9: calculateEMA(closes, 9),
    ema20,
    ema50: calculateEMA(closes, 50),
    ema100: calculateEMA(closes, 100),
    ema200: calculateEMA(closes, 200),
    ema20SlopePct,
    rsi14: calculateRSI(closes, 14),
    macd: calculateMACD(closes, 12, 26, 9),
    adx14: calculateADX(candles, 14),
    atr14,
    atrPct,
    bollinger: calculateBollingerBands(closes, 20, 2),
    vwap: calculateVWAP(candles),
    stochRsi: calculateStochRSI(closes, 14, 14, 3, 3),
    volumeProfile,
    hvnProfile,
    heavyAbsorption: detectHeavyAbsorption(candles, volumeProfile, hvnProfile),
    orderflow: calculateOrderflowMetrics(candles, volumeProfile),
  };
}
