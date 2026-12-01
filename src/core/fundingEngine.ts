import type {
  FundingRateData,
  FundingSettlementSummary,
  HistoricalFundingRecord,
  SignalDirection,
} from '../shared/types';

const DEFAULT_FUNDING_CACHE_TTL_MS = 120_000; // 2 minutes freshness for current ticker funding
const DEFAULT_MAX_STALE_MS = 180_000; // 3 minutes strict freshness cutoff

export function validateFundingDataFreshness(
  funding: FundingRateData,
  nowMs = Date.now(),
  maxStaleMs = DEFAULT_MAX_STALE_MS
): FundingRateData {
  if (
    funding.actualFundingRate === null ||
    !Number.isFinite(funding.actualFundingRate) ||
    !Number.isFinite(funding.receivedTimestamp) ||
    funding.receivedTimestamp <= 0 ||
    funding.fundingIntervalHours <= 0
  ) {
    return {
      ...funding,
      validationStatus: 'FUNDING_UNAVAILABLE',
      freshnessMs: Infinity,
      errorMessage: funding.errorMessage || 'Funding rate aktual tidak tersedia atau invalid.',
    };
  }

  const freshnessMs = Math.max(0, nowMs - funding.receivedTimestamp);
  if (freshnessMs > maxStaleMs) {
    return {
      ...funding,
      freshnessMs,
      validationStatus: 'STALE',
      errorMessage: `Data funding kedaluwarsa (${Math.round(freshnessMs / 1000)}d).`,
    };
  }

  return {
    ...funding,
    freshnessMs,
    validationStatus: 'VALID',
  };
}

/**
 * Computes signed funding cash flow for a single settlement event.
 * Positive funding rate: LONG pays (< 0 cashflow), SHORT receives (> 0 cashflow).
 * Negative funding rate: LONG receives (> 0 cashflow), SHORT pays (< 0 cashflow).
 */
export function computeSingleSettlementCashflow(
  direction: SignalDirection,
  positionValueAtSettlementUsd: number,
  fundingRate: number
): number {
  if (
    direction === 'NEUTRAL' ||
    !Number.isFinite(positionValueAtSettlementUsd) ||
    positionValueAtSettlementUsd <= 0 ||
    !Number.isFinite(fundingRate)
  ) {
    return 0;
  }

  const fee = positionValueAtSettlementUsd * fundingRate;
  if (direction === 'LONG') {
    // Positive rate => LONG pays (-fee); Negative rate => LONG receives (-fee > 0)
    return -fee;
  }
  // SHORT: Positive rate => SHORT receives (+fee); Negative rate => SHORT pays (+fee < 0)
  return fee;
}

/**
 * Determines exact settlement timestamps crossed between openedAtMs and closedAtMs
 * anchored to known nextFundingTimestamp and fundingIntervalHours.
 */
export function getCrossedSettlementTimestamps(
  openedAtMs: number,
  closedAtMs: number,
  anchorSettlementMs: number,
  fundingIntervalHours: number
): number[] {
  if (
    !Number.isFinite(openedAtMs) ||
    !Number.isFinite(closedAtMs) ||
    !Number.isFinite(anchorSettlementMs) ||
    closedAtMs <= openedAtMs ||
    fundingIntervalHours <= 0
  ) {
    return [];
  }

  const intervalMs = fundingIntervalHours * 3600_000;
  // Walk backwards or forwards from anchorSettlementMs to find first settlement > openedAtMs
  const stepsFromAnchor = Math.floor((openedAtMs - anchorSettlementMs) / intervalMs) + 1;
  let ts = anchorSettlementMs + stepsFromAnchor * intervalMs;

  const crossed: number[] = [];
  while (ts <= closedAtMs) {
    if (ts > openedAtMs) {
      crossed.push(ts);
    }
    ts += intervalMs;
    if (crossed.length > 500) break; // safety guard
  }
  return crossed;
}

/**
 * Historical funding settlement calculation (for Backtesting & closed positions).
 * Strictly only charges/credits funding if a settlement timestamp was actually crossed.
 */
export function calculateHistoricalFundingSettlement(params: {
  direction: SignalDirection;
  positionValueAtSettlementUsd: number;
  openedAtMs: number;
  closedAtMs: number;
  historicalRates: HistoricalFundingRecord[];
  fundingIntervalHours: number;
  fallbackCurrentRate?: number | null;
}): FundingSettlementSummary {
  const {
    direction,
    positionValueAtSettlementUsd,
    openedAtMs,
    closedAtMs,
    historicalRates,
    fundingIntervalHours,
    fallbackCurrentRate = null,
  } = params;

  if (direction === 'NEUTRAL' || closedAtMs <= openedAtMs || positionValueAtSettlementUsd <= 0) {
    return {
      direction,
      fundingType: 'SETTLED_ZERO',
      settlementsCrossed: 0,
      settlementTimestamps: [],
      signedCashflowUsd: 0,
      fundingCostUsd: 0,
      isEstimated: false,
      label: 'Tidak melewati settlement funding',
    };
  }

  // Match actual historical settlement timestamps strictly inside (openedAtMs, closedAtMs]
  const matched = historicalRates
    .filter((r) => r.fundingRateTimestamp > openedAtMs && r.fundingRateTimestamp <= closedAtMs)
    .sort((a, b) => a.fundingRateTimestamp - b.fundingRateTimestamp);

  if (matched.length > 0) {
    let signedCashflow = 0;
    for (const rec of matched) {
      signedCashflow += computeSingleSettlementCashflow(
        direction,
        positionValueAtSettlementUsd,
        rec.fundingRate
      );
    }
    return {
      direction,
      fundingType: 'HISTORICAL',
      settlementsCrossed: matched.length,
      settlementTimestamps: matched.map((m) => m.fundingRateTimestamp),
      signedCashflowUsd: Number(signedCashflow.toFixed(6)),
      fundingCostUsd: Number((-signedCashflow).toFixed(6)),
      isEstimated: false,
      label: `Historis Bybit (${matched.length} settlement dilewati)`,
    };
  }

  // No explicit historical record matched in window — check if any UTC settlement boundary was crossed
  const intervalMs = Math.max(1, fundingIntervalHours) * 3600_000;
  const firstBoundary = Math.floor(openedAtMs / intervalMs) * intervalMs + intervalMs;
  const crossed = getCrossedSettlementTimestamps(
    openedAtMs,
    closedAtMs,
    firstBoundary,
    fundingIntervalHours
  );

  if (crossed.length === 0) {
    return {
      direction,
      fundingType: 'SETTLED_ZERO',
      settlementsCrossed: 0,
      settlementTimestamps: [],
      signedCashflowUsd: 0,
      fundingCostUsd: 0,
      isEstimated: false,
      label: 'Tidak melewati jadwal settlement funding',
    };
  }

  if (fallbackCurrentRate !== null && Number.isFinite(fallbackCurrentRate)) {
    const signedCashflow =
      crossed.length *
      computeSingleSettlementCashflow(direction, positionValueAtSettlementUsd, fallbackCurrentRate);
    return {
      direction,
      fundingType: 'PROJECTED_ESTIMATED',
      settlementsCrossed: crossed.length,
      settlementTimestamps: crossed,
      signedCashflowUsd: Number(signedCashflow.toFixed(6)),
      fundingCostUsd: Number((-signedCashflow).toFixed(6)),
      isEstimated: true,
      label: `Estimasi (${crossed.length} settlement, data historis rentang tersebut tidak tersedia)`,
    };
  }

  return {
    direction,
    fundingType: 'FUNDING_UNAVAILABLE',
    settlementsCrossed: crossed.length,
    settlementTimestamps: crossed,
    signedCashflowUsd: 0,
    fundingCostUsd: 0,
    isEstimated: true,
    label: 'FUNDING_UNAVAILABLE',
  };
}

/**
 * Prospective funding projection for upcoming open/planned positions.
 * Uses actual current Bybit funding rate and exact nextFundingTimestamp;
 * NEVER treats future funding as guaranteed, always clearly labeled as ESTIMATED_PROJECTION.
 */
export function calculateProspectiveFundingProjection(params: {
  direction: SignalDirection;
  positionValueUsd: number;
  openedAtMs: number;
  estimatedHoldingHours: number;
  fundingData: FundingRateData;
  requireFundingData?: boolean;
}): FundingSettlementSummary {
  const {
    direction,
    positionValueUsd,
    openedAtMs,
    estimatedHoldingHours,
    fundingData,
    requireFundingData = false,
  } = params;

  const validated = validateFundingDataFreshness(fundingData, openedAtMs);
  if (validated.validationStatus !== 'VALID' || validated.actualFundingRate === null) {
    if (requireFundingData) {
      return {
        direction,
        fundingType: 'FUNDING_UNAVAILABLE',
        settlementsCrossed: 0,
        settlementTimestamps: [],
        signedCashflowUsd: 0,
        fundingCostUsd: 0,
        isEstimated: true,
        label: 'FUNDING_UNAVAILABLE (Data funding gagal/kedaluwarsa)',
      };
    }
    return {
      direction,
      fundingType: 'FUNDING_UNAVAILABLE',
      settlementsCrossed: 0,
      settlementTimestamps: [],
      signedCashflowUsd: 0,
      fundingCostUsd: 0,
      isEstimated: true,
      label: 'Proyeksi funding belum tersedia (opsional)',
    };
  }

  const closedAtEst = openedAtMs + Math.max(0, estimatedHoldingHours) * 3600_000;
  const anchor =
    validated.nextFundingTimestamp && validated.nextFundingTimestamp > openedAtMs
      ? validated.nextFundingTimestamp
      : Math.ceil(openedAtMs / (validated.fundingIntervalHours * 3600_000)) *
        (validated.fundingIntervalHours * 3600_000);

  const crossed = getCrossedSettlementTimestamps(
    openedAtMs,
    closedAtEst,
    anchor,
    validated.fundingIntervalHours
  );

  if (crossed.length === 0) {
    return {
      direction,
      fundingType: 'SETTLED_ZERO',
      settlementsCrossed: 0,
      settlementTimestamps: [],
      signedCashflowUsd: 0,
      fundingCostUsd: 0,
      isEstimated: false,
      label: 'Estimasi durasi belum melewati jadwal settlement berikutnya (0 funding)',
    };
  }

  const signedCashflow =
    crossed.length *
    computeSingleSettlementCashflow(direction, positionValueUsd, validated.actualFundingRate);

  return {
    direction,
    fundingType: 'PROJECTED_ESTIMATED',
    settlementsCrossed: crossed.length,
    settlementTimestamps: crossed,
    signedCashflowUsd: Number(signedCashflow.toFixed(6)),
    fundingCostUsd: Number((-signedCashflow).toFixed(6)),
    isEstimated: true,
    label: `Proyeksi Estimasi (${crossed.length}x @ ${(validated.actualFundingRate * 100).toFixed(4)}% — dapat berubah sebelum settlement)`,
  };
}

/**
 * In-memory Funding Cache with TTL + Request Deduplication by category:symbol
 */
export class FundingRateCache {
  private cache = new Map<string, { data: FundingRateData; expiresAt: number }>();
  private inflight = new Map<string, Promise<FundingRateData>>();

  public getKey(category: string, symbol: string): string {
    return `${category}:${symbol.toUpperCase()}`;
  }

  public get(category: string, symbol: string, nowMs = Date.now()): FundingRateData | null {
    const key = this.getKey(category, symbol);
    const entry = this.cache.get(key);
    if (!entry) return null;
    if (nowMs > entry.expiresAt) {
      this.cache.delete(key);
      return null;
    }
    return validateFundingDataFreshness(entry.data, nowMs);
  }

  public set(
    category: string,
    symbol: string,
    data: FundingRateData,
    ttlMs = DEFAULT_FUNDING_CACHE_TTL_MS
  ): void {
    const key = this.getKey(category, symbol);
    this.cache.set(key, {
      data,
      expiresAt: Date.now() + ttlMs,
    });
  }

  public async getOrFetch(
    category: string,
    symbol: string,
    fetcher: () => Promise<FundingRateData>,
    ttlMs = DEFAULT_FUNDING_CACHE_TTL_MS
  ): Promise<FundingRateData> {
    const cached = this.get(category, symbol);
    if (cached && cached.validationStatus === 'VALID') {
      return cached;
    }

    const key = this.getKey(category, symbol);
    const existingPromise = this.inflight.get(key);
    if (existingPromise) {
      return existingPromise;
    }

    const promise = fetcher()
      .then((res) => {
        if (res.validationStatus === 'VALID') {
          this.set(category, symbol, res, ttlMs);
        }
        return res;
      })
      .finally(() => {
        this.inflight.delete(key);
      });

    this.inflight.set(key, promise);
    return promise;
  }

  public size(): number {
    return this.cache.size;
  }
}
