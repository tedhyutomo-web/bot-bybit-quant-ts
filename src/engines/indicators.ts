import type { Candle, TechnicalIndicators } from '../shared/types';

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

export function calculateVWAP(candles: Candle[], lookback = 48): number | null {
  const slice = candles.slice(-Math.min(candles.length, lookback));
  if (slice.length === 0) return null;
  let cumulativePV = 0;
  let cumulativeVol = 0;
  for (const c of slice) {
    if (!Number.isFinite(c.high) || !Number.isFinite(c.low) || !Number.isFinite(c.close) || !Number.isFinite(c.volume)) {
      return null;
    }
    const typical = (c.high + c.low + c.close) / 3;
    cumulativePV += typical * Math.max(0, c.volume);
    cumulativeVol += Math.max(0, c.volume);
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

export function calculateVolumeProfile(
  candles: Candle[],
  bins = 24
): { poc: number; vah: number; val: number } | null {
  if (candles.length < 20) return null;
  const minLow = Math.min(...candles.map((c) => c.low));
  const maxHigh = Math.max(...candles.map((c) => c.high));
  const range = maxHigh - minLow;
  if (!Number.isFinite(range) || range <= 0) return null;

  const step = range / bins;
  const binVolumes = new Array<number>(bins).fill(0);

  for (const c of candles) {
    if (!Number.isFinite(c.volume) || c.volume < 0) continue;
    const typical = (c.high + c.low + c.close) / 3;
    const idx = Math.min(bins - 1, Math.max(0, Math.floor((typical - minLow) / step)));
    binVolumes[idx] += c.volume;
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

  return {
    poc: minLow + (pocIdx + 0.5) * step,
    vah: minLow + (highIdx + 1) * step,
    val: minLow + lowIdx * step,
  };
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

export function computeAllTechnicalIndicators(candles: Candle[]): TechnicalIndicators {
  const closes = candles.map((c) => c.close);
  const latestClose = closes[closes.length - 1] ?? 0;
  const atr14 = calculateATR(candles, 14);
  const atrPct =
    atr14 !== null && Number.isFinite(latestClose) && latestClose > 0
      ? finiteOrNull((atr14 / latestClose) * 100)
      : null;

  return {
    ema9: calculateEMA(closes, 9),
    ema20: calculateEMA(closes, 20),
    ema50: calculateEMA(closes, 50),
    ema100: calculateEMA(closes, 100),
    ema200: calculateEMA(closes, 200),
    rsi14: calculateRSI(closes, 14),
    macd: calculateMACD(closes, 12, 26, 9),
    adx14: calculateADX(candles, 14),
    atr14,
    atrPct,
    bollinger: calculateBollingerBands(closes, 20, 2),
    vwap: calculateVWAP(candles, 48),
    stochRsi: calculateStochRSI(closes, 14, 14, 3, 3),
    volumeProfile: calculateVolumeProfile(candles, 24),
  };
}
