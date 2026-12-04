import type { Candle, CandleIntegrityReport, Timeframe } from '../shared/types';

export const TIMEFRAME_MS: Record<Timeframe, number> = {
  '1': 60_000,
  '3': 3 * 60_000,
  '5': 5 * 60_000,
  '15': 15 * 60_000,
  '60': 60 * 60_000,
  '240': 240 * 60_000,
};

export interface CandleIntegrityOptions {
  nowMs?: number;
  minConfirmedCandles?: number;
  maxStaleMultiplier?: number; // e.g., latest candle should be within maxStaleMultiplier * tfMs
}

export function validateCandleIntegrity(
  rawCandles: Candle[],
  timeframe: Timeframe,
  options: CandleIntegrityOptions = {}
): CandleIntegrityReport {
  const tfMs = TIMEFRAME_MS[timeframe];
  const nowMs = options.nowMs ?? Date.now();
  const minConfirmed = options.minConfirmedCandles ?? 50;
  const maxStaleMs = Math.max(10 * 60_000, tfMs * (options.maxStaleMultiplier ?? 2.5));

  const issues: string[] = [];
  if (!Array.isArray(rawCandles) || rawCandles.length === 0) {
    return {
      timeframe,
      valid: false,
      totalReceived: 0,
      confirmedCount: 0,
      formingCandle: null,
      confirmedCandles: [],
      duplicateCount: 0,
      missingCandlesCount: 0,
      outOfOrderCount: 0,
      invalidOhlcvCount: 0,
      stale: true,
      dataAgeMs: Infinity,
      issues: [`Data candle TF ${timeframe}m kosong.`],
    };
  }

  let invalidOhlcvCount = 0;
  let outOfOrderCount = 0;
  let duplicateCount = 0;
  let lastRawTs = -Infinity;

  const byTs = new Map<number, Candle>();
  for (const c of rawCandles) {
    const validNums =
      Number.isFinite(c.timestamp) &&
      c.timestamp > 0 &&
      Number.isFinite(c.open) &&
      c.open > 0 &&
      Number.isFinite(c.high) &&
      c.high > 0 &&
      Number.isFinite(c.low) &&
      c.low > 0 &&
      Number.isFinite(c.close) &&
      c.close > 0 &&
      Number.isFinite(c.volume) &&
      c.volume >= 0 &&
      c.high >= c.low &&
      c.high >= Math.max(c.open, c.close) &&
      c.low <= Math.min(c.open, c.close);

    if (!validNums) {
      invalidOhlcvCount++;
      continue;
    }

    if (c.timestamp < lastRawTs) {
      outOfOrderCount++;
    }
    lastRawTs = c.timestamp;

    if (byTs.has(c.timestamp)) {
      duplicateCount++;
    }
    byTs.set(c.timestamp, c);
  }

  const ordered = Array.from(byTs.values()).sort((a, b) => a.timestamp - b.timestamp);

  // Separate closed confirmed candles vs currently forming candle
  const confirmedCandles: Candle[] = [];
  let formingCandle: Candle | null = null;

  for (const c of ordered) {
    if (c.timestamp + tfMs <= nowMs) {
      confirmedCandles.push(c);
    } else {
      formingCandle = c;
    }
  }

  // Count missing gaps in recent 60 confirmed candles (never fabricate missing bars)
  let missingCandlesCount = 0;
  const recentCheck = confirmedCandles.slice(-60);
  for (let i = 1; i < recentCheck.length; i++) {
    const gap = recentCheck[i].timestamp - recentCheck[i - 1].timestamp;
    if (gap > tfMs * 1.5) {
      missingCandlesCount += Math.round(gap / tfMs) - 1;
    }
  }

  const latestRef = formingCandle ?? confirmedCandles[confirmedCandles.length - 1];
  const dataAgeMs = latestRef ? Math.max(0, nowMs - latestRef.timestamp) : Infinity;
  const stale = dataAgeMs > maxStaleMs;

  if (invalidOhlcvCount > 0) {
    issues.push(`${invalidOhlcvCount} candle memiliki OHLCV invalid/NaN.`);
  }
  if (confirmedCandles.length < minConfirmed) {
    issues.push(`Jumlah candle terkonfirmasi (${confirmedCandles.length}) kurang dari minimum ${minConfirmed}.`);
  }
  if (missingCandlesCount > 2) {
    issues.push(`Terdeteksi ${missingCandlesCount} gap/candle hilang pada riwayat terbaru.`);
  }
  if (stale) {
    issues.push(`Data candle ${timeframe}m kedaluwarsa (usia ${Math.round(dataAgeMs / 60_000)} menit).`);
  }

  const valid =
    confirmedCandles.length >= minConfirmed &&
    invalidOhlcvCount === 0 &&
    !stale &&
    missingCandlesCount <= 3;

  return {
    timeframe,
    valid,
    totalReceived: rawCandles.length,
    confirmedCount: confirmedCandles.length,
    formingCandle,
    confirmedCandles,
    duplicateCount,
    missingCandlesCount,
    outOfOrderCount,
    invalidOhlcvCount,
    stale,
    dataAgeMs,
    issues,
  };
}
