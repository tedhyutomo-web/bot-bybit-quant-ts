import type {
  CopySignalAction,
  CopyTraderFilterConfig,
  CopyTraderPosition,
  MasterTrader,
} from '../shared/types';
import { formatJakartaTime } from './timeUtils';

export const DEFAULT_COPY_TRADER_FILTERS: CopyTraderFilterConfig = {
  minTrackRecordDays: 90,
  minClosedTrades: 100,
  minProfitFactor: 1.5,
  minWinRatePct: 50,
  maxDrawdownPct: 20,
  disallowRepeatedLiquidations: true,
};

export interface RawMasterTraderInput {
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
}

export function evaluateMasterTrader(
  raw: RawMasterTraderInput,
  filters: CopyTraderFilterConfig = DEFAULT_COPY_TRADER_FILTERS
): MasterTrader {
  const filterFailures: string[] = [];

  if (raw.trackRecordDays < filters.minTrackRecordDays) {
    filterFailures.push(`Riwayat ${raw.trackRecordDays}h < minimum ${filters.minTrackRecordDays}h`);
  }
  if (raw.totalTrades < filters.minClosedTrades) {
    filterFailures.push(`Total transaksi ${raw.totalTrades} < minimum ${filters.minClosedTrades}`);
  }
  if (raw.profitFactor < filters.minProfitFactor) {
    filterFailures.push(
      `Profit Factor ${raw.profitFactor.toFixed(2)} < ${filters.minProfitFactor.toFixed(2)}`
    );
  }
  if (raw.winRatePct < filters.minWinRatePct) {
    filterFailures.push(`Win Rate ${raw.winRatePct.toFixed(1)}% < ${filters.minWinRatePct}%`);
  }
  if (raw.maxDrawdownPct > filters.maxDrawdownPct) {
    filterFailures.push(`Max Drawdown ${raw.maxDrawdownPct.toFixed(1)}% > maks ${filters.maxDrawdownPct}%`);
  }
  if (filters.disallowRepeatedLiquidations && raw.liquidationCount >= 2) {
    filterFailures.push(`Terdeteksi likuidasi berulang (${raw.liquidationCount} kejadian)`);
  }

  // Skor Kualitas berdasarkan konsistensi, Profit Factor, R:R, pengalaman & kontrol drawdown
  const consistencyScore = Math.min(100, Math.max(0, raw.monthlyConsistencyScore)) * 0.25;
  const pfScore = Math.min(100, (raw.profitFactor / 3.0) * 100) * 0.22;
  const rrScore = Math.min(100, (raw.riskRewardRatio / 3.0) * 100) * 0.15;
  const experienceScore =
    Math.min(100, (raw.trackRecordDays / 365) * 60 + (raw.totalTrades / 400) * 40) * 0.18;
  const drawdownControlScore = Math.max(0, 100 - raw.maxDrawdownPct * 2.5) * 0.20;

  const baseScore = consistencyScore + pfScore + rrScore + experienceScore + drawdownControlScore;

  // Penalti berat untuk drawdown ekstrem, likuidasi, atau leverage berlebih
  let drawdownPenaltyApplied = 0;
  if (raw.maxDrawdownPct > 20) {
    drawdownPenaltyApplied += (raw.maxDrawdownPct - 20) * 1.4;
  }
  if (raw.liquidationCount > 0) {
    drawdownPenaltyApplied += raw.liquidationCount * 10;
  }
  if (raw.avgLeverage > 15) {
    drawdownPenaltyApplied += (raw.avgLeverage - 15) * 1.2;
  }

  const qualityScore = Math.max(0, Math.min(100, Math.round(baseScore - drawdownPenaltyApplied)));

  return {
    ...raw,
    qualityScore,
    passesInitialFilter: filterFailures.length === 0,
    filterFailures,
    drawdownPenaltyApplied: Number(drawdownPenaltyApplied.toFixed(1)),
  };
}

export interface EvaluateCopyPositionInput {
  id: string;
  trader: MasterTrader;
  symbol: string;
  direction: 'LONG' | 'SHORT';
  traderEntryPrice: number;
  currentMarketPrice: number;
  leverage: number;
  openedAt: number;
  atr: number | null;
  nearestSupport: number | null;
  nearestResistance: number | null;
}

export function evaluateCopyTraderPosition(
  input: EvaluateCopyPositionInput
): CopyTraderPosition {
  const {
    id,
    trader,
    symbol,
    direction,
    traderEntryPrice,
    currentMarketPrice,
    leverage,
    openedAt,
    atr,
    nearestSupport,
    nearestResistance,
  } = input;

  if (
    !Number.isFinite(traderEntryPrice) ||
    traderEntryPrice <= 0 ||
    !Number.isFinite(currentMarketPrice) ||
    currentMarketPrice <= 0 ||
    atr === null ||
    !Number.isFinite(atr) ||
    atr <= 0
  ) {
    return {
      id,
      traderId: trader.traderId,
      traderName: trader.name,
      traderQualityScore: trader.qualityScore,
      symbol,
      direction,
      traderEntryPrice: Number.isFinite(traderEntryPrice) ? traderEntryPrice : 0,
      currentMarketPrice: Number.isFinite(currentMarketPrice) ? currentMarketPrice : 0,
      leverage,
      openedAt,
      openedAtWib: formatJakartaTime(openedAt),
      priceDeviationPct: 0,
      viableEntryZone: [0, 0],
      suggestedStopLoss: 0,
      suggestedTakeProfit: 0,
      estimatedRiskReward: 0,
      action: 'DATA_UNAVAILABLE',
      rationale: 'Data harga atau volatilitas (ATR) tidak lengkap untuk memvalidasi sinyal copy trader.',
    };
  }

  const rawMovePct =
    direction === 'LONG'
      ? ((currentMarketPrice - traderEntryPrice) / traderEntryPrice) * 100
      : ((traderEntryPrice - currentMarketPrice) / traderEntryPrice) * 100;

  const absDeviationPct = Math.abs(rawMovePct);

  const suggestedStopLoss =
    direction === 'LONG'
      ? Math.min(
          traderEntryPrice - atr * 1.4,
          nearestSupport ? nearestSupport * 0.997 : traderEntryPrice - atr * 1.6
        )
      : Math.max(
          traderEntryPrice + atr * 1.4,
          nearestResistance ? nearestResistance * 1.003 : traderEntryPrice + atr * 1.6
        );

  const slDistFromCurrent = Math.abs(currentMarketPrice - suggestedStopLoss);
  const suggestedTakeProfit =
    direction === 'LONG'
      ? Math.max(
          currentMarketPrice + slDistFromCurrent * 2.2,
          nearestResistance ?? currentMarketPrice + atr * 3.0
        )
      : Math.min(
          currentMarketPrice - slDistFromCurrent * 2.2,
          nearestSupport ?? currentMarketPrice - atr * 3.0
        );

  const rewardDist = Math.abs(suggestedTakeProfit - currentMarketPrice);
  const estimatedRiskReward =
    slDistFromCurrent > 0 ? Number((rewardDist / slDistFromCurrent).toFixed(2)) : 0;

  let action: CopySignalAction = 'WAIT_FOR_CONFIRMATION';
  let rationale = '';

  if (!trader.passesInitialFilter || trader.qualityScore < 65) {
    action = 'REJECT_SIGNAL';
    rationale = `Master trader tidak memenuhi kriteria kualitas (${trader.filterFailures.join('; ') || `Skor ${trader.qualityScore}/100`}).`;
  } else if (
    (direction === 'LONG' && currentMarketPrice <= suggestedStopLoss) ||
    (direction === 'SHORT' && currentMarketPrice >= suggestedStopLoss)
  ) {
    action = 'REJECT_SIGNAL';
    rationale = 'Harga pasar saat ini sudah menembus level invalidasi / Stop Loss struktural.';
  } else if (rawMovePct > 1.8) {
    action = 'TOO_LATE_TO_ENTER';
    rationale = `Harga sudah bergerak +${rawMovePct.toFixed(2)}% searah posisi trader. Mengejar harga merusak R:R (${estimatedRiskReward}:1).`;
  } else if (rawMovePct > 0.65 && rawMovePct <= 1.8) {
    action = 'WAIT_FOR_PULLBACK';
    rationale = `Harga berjarak +${rawMovePct.toFixed(2)}% dari entry trader. Tunggu pullback ke zona ideal dekat ${traderEntryPrice.toFixed(2)}.`;
  } else if (estimatedRiskReward < 1.8) {
    action = 'WAIT_FOR_CONFIRMATION';
    rationale = `Estimasi Risk/Reward (${estimatedRiskReward}:1) masih di bawah ambang optimal pada harga saat ini.`;
  } else {
    action = 'FOLLOW_SIGNAL';
    rationale = `Trader berkualitas (Skor ${trader.qualityScore}/100) dengan deviasi entry ${absDeviationPct.toFixed(2)}% dan R:R ${estimatedRiskReward}:1.`;
  }

  const zoneHalf = atr * 0.35;
  const viableEntryZone: [number, number] = [
    Number((traderEntryPrice - zoneHalf).toFixed(4)),
    Number((traderEntryPrice + zoneHalf).toFixed(4)),
  ];

  return {
    id,
    traderId: trader.traderId,
    traderName: trader.name,
    traderQualityScore: trader.qualityScore,
    symbol,
    direction,
    traderEntryPrice,
    currentMarketPrice,
    leverage,
    openedAt,
    openedAtWib: formatJakartaTime(openedAt),
    priceDeviationPct: Number(rawMovePct.toFixed(2)),
    viableEntryZone,
    suggestedStopLoss: Number(suggestedStopLoss.toFixed(4)),
    suggestedTakeProfit: Number(suggestedTakeProfit.toFixed(4)),
    estimatedRiskReward,
    action,
    rationale,
  };
}
