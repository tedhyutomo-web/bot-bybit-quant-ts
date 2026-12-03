import { calculateProspectiveFundingProjection } from '../core/fundingEngine';
import { calculateCompleteNetPnl } from '../core/pnlCalculator';
import type {
  FundingRateData,
  InstrumentSpec,
  RiskConfig,
  RiskValidationResult,
  SignalDirection,
} from '../shared/types';

export const DEFAULT_RISK_CONFIG: RiskConfig = {
  capitalIdr: 10_000_000,
  idrPerUsd: 16_200,
  riskPerTradePct: 0.75,
  dailyLossLimitPct: 2.0,
  maxConcurrentPositions: 2,
  maxLeverage: 10,
  minRiskReward: 2.0,
  marginMode: 'ISOLATED',
  maxSpreadPct: 0.12,
  takerFeePct: 0.055,
  makerFeePct: 0.02,
  minLiquidityTurnoverUsd: 10_000_000,
  requireFundingData: false,
};

export function roundToStep(value: number, step: number): number {
  if (!Number.isFinite(value) || value <= 0) return 0;
  const safeStep = Number.isFinite(step) && step > 0 ? step : 0.01;
  const decimals = Math.min(12, Math.max(0, Math.ceil(-Math.log10(safeStep))));
  const stepped = Math.floor(value / safeStep + 1e-9) * safeStep;
  return Number(stepped.toFixed(decimals));
}

export function computeSlippagePerSidePct(spreadPct: number): number {
  const safeSpread = Number.isFinite(spreadPct) && spreadPct >= 0 ? spreadPct : 0.03;
  return Math.max(0.015, safeSpread * 0.5);
}

export function computeBreakevenPrice(
  direction: 'LONG' | 'SHORT',
  entryPrice: number,
  takerFeePct: number,
  spreadPct: number
): number {
  if (!Number.isFinite(entryPrice) || entryPrice <= 0) return 0;
  const safeSpread = Number.isFinite(spreadPct) && spreadPct >= 0 ? spreadPct : 0.02;
  const safeFee = Number.isFinite(takerFeePct) && takerFeePct >= 0 ? takerFeePct : 0.055;
  const slippagePerSidePct = computeSlippagePerSidePct(safeSpread);
  const roundTripCostPct = safeFee * 2 + safeSpread + slippagePerSidePct * 2;
  const raw =
    direction === 'LONG'
      ? entryPrice * (1 + roundTripCostPct / 100)
      : entryPrice * (1 - roundTripCostPct / 100);
  return Number(raw.toFixed(6));
}

export const MIN_BLENDED_NET_RR = 1.8;

export interface RiskEvaluationInput {
  direction: SignalDirection;
  entryPrice: number;
  stopLoss: number;
  takeProfit1: number;
  takeProfit2: number;
  takeProfit3: number;
  spreadPct: number;
  turnover24h?: number;
  fundingData: FundingRateData;
  estimatedHoldingHours: number;
  instrument: InstrumentSpec;
  currentOpenPositions: number;
  todayRealizedLossPct: number;
  requestedLeverage?: number;
  nearestObstacleDistance?: number | null;
  nowMs?: number;
  config: RiskConfig;
}

export function evaluateTradeRisk(input: RiskEvaluationInput): RiskValidationResult {
  const vetoReasons: string[] = [];
  const {
    direction,
    entryPrice,
    stopLoss,
    takeProfit1,
    takeProfit2,
    takeProfit3,
    spreadPct,
    turnover24h,
    fundingData,
    estimatedHoldingHours,
    instrument,
    currentOpenPositions,
    todayRealizedLossPct,
    requestedLeverage,
    nearestObstacleDistance,
    nowMs,
    config,
  } = input;

  if (direction === 'NEUTRAL') {
    vetoReasons.push('Arah sinyal NEUTRAL (tidak ada keunggulan arah yang jelas).');
  }

  if (
    !Number.isFinite(entryPrice) ||
    entryPrice <= 0 ||
    !Number.isFinite(stopLoss) ||
    stopLoss <= 0 ||
    !Number.isFinite(takeProfit1) ||
    takeProfit1 <= 0 ||
    !Number.isFinite(takeProfit2) ||
    takeProfit2 <= 0
  ) {
    vetoReasons.push('Harga Entry, Stop Loss, atau Take Profit tidak valid.');
  }

  if (direction === 'LONG') {
    if (stopLoss >= entryPrice || takeProfit1 <= entryPrice) {
      vetoReasons.push('Geometri LONG tidak valid: SL harus di bawah Entry dan TP1 di atas Entry.');
    }
    if (takeProfit1 >= takeProfit2 || takeProfit2 >= takeProfit3) {
      vetoReasons.push('Hierarki target LONG tidak konsisten (wajib TP1 < TP2 < TP3).');
    }
  }
  if (direction === 'SHORT') {
    if (stopLoss <= entryPrice || takeProfit1 >= entryPrice) {
      vetoReasons.push('Geometri SHORT tidak valid: SL harus di atas Entry dan TP1 di bawah Entry.');
    }
    if (takeProfit1 <= takeProfit2 || takeProfit2 <= takeProfit3) {
      vetoReasons.push('Hierarki target SHORT tidak konsisten (wajib TP1 > TP2 > TP3).');
    }
  }

  if (currentOpenPositions >= config.maxConcurrentPositions) {
    vetoReasons.push(
      `Batas maksimal posisi bersamaan tercapai (${currentOpenPositions}/${config.maxConcurrentPositions}).`
    );
  }

  if (todayRealizedLossPct >= config.dailyLossLimitPct) {
    vetoReasons.push(
      `Batas kerugian harian tercapai (${todayRealizedLossPct.toFixed(2)}% >= ${config.dailyLossLimitPct.toFixed(2)}%).`
    );
  }

  if (!Number.isFinite(spreadPct) || spreadPct > config.maxSpreadPct) {
    vetoReasons.push(
      `Spread terlalu lebar (${Number.isFinite(spreadPct) ? spreadPct.toFixed(4) : 'invalid'}% > maks ${config.maxSpreadPct.toFixed(4)}%).`
    );
  }

  if (
    turnover24h !== undefined &&
    Number.isFinite(turnover24h) &&
    turnover24h < config.minLiquidityTurnoverUsd
  ) {
    vetoReasons.push(
      `Likuiditas 24j ($${Math.round(turnover24h).toLocaleString()}) di bawah batas minimum ($${config.minLiquidityTurnoverUsd.toLocaleString()}).`
    );
  }

  if (instrument.status !== 'Trading') {
    vetoReasons.push(`Instrumen ${instrument.symbol} saat ini tidak berstatus Trading di Bybit.`);
  }

  const capitalUsd = config.capitalIdr / Math.max(1, config.idrPerUsd);
  const riskBudgetUsd = capitalUsd * (config.riskPerTradePct / 100);
  const slDistance = Math.abs(entryPrice - stopLoss);
  const slDistancePct = entryPrice > 0 ? (slDistance / entryPrice) * 100 : 0;

  if (!Number.isFinite(slDistance) || slDistance <= 0 || slDistancePct < 0.05) {
    vetoReasons.push('Jarak Stop Loss terlalu sempit (< 0.05%), rentan tersentuh noise pasar.');
  }

  // Position size determined strictly by nominal risk budget & SL distance (never inflated by leverage)
  const rawQty = slDistance > 0 ? riskBudgetUsd / slDistance : 0;
  const positionQty = roundToStep(rawQty, instrument.qtyStep);

  if (positionQty < instrument.minOrderQty) {
    vetoReasons.push(
      `Kuantitas posisi (${positionQty}) di bawah minOrderQty Bybit (${instrument.minOrderQty} ${instrument.baseCoin}).`
    );
  }

  const positionNotionalUsd = positionQty * entryPrice;

  const maintenanceMarginRate = 0.005;
  const safeMaxLevForSl =
    slDistancePct > 0 ? Math.floor(100 / (slDistancePct * 1.65 + maintenanceMarginRate * 100)) : 1;
  const targetLeverage = requestedLeverage ?? Math.min(config.maxLeverage, Math.max(1, safeMaxLevForSl));
  const recommendedLeverage = Math.max(
    1,
    Math.min(targetLeverage, config.maxLeverage, instrument.maxLeverage)
  );

  if (requestedLeverage && requestedLeverage > config.maxLeverage) {
    vetoReasons.push(
      `Leverage diminta (${requestedLeverage}x) melebihi batas maksimal konfigurasi (${config.maxLeverage}x).`
    );
  }

  const requiredMarginUsd = recommendedLeverage > 0 ? positionNotionalUsd / recommendedLeverage : positionNotionalUsd;
  const requiredMarginIdr = requiredMarginUsd * config.idrPerUsd;

  if (requiredMarginUsd > capitalUsd * 0.85) {
    vetoReasons.push(
      `Margin dibutuhkan ($${requiredMarginUsd.toFixed(2)}) melebihi 85% modal referensi ($${capitalUsd.toFixed(2)}).`
    );
  }

  // Funding Projection (prospective — explicitly labeled ESTIMATED if crossing settlement, or 0 if not)
  const now = nowMs ?? Date.now();
  const fundingSummary = calculateProspectiveFundingProjection({
    direction,
    positionValueUsd: positionNotionalUsd,
    openedAtMs: now,
    estimatedHoldingHours,
    fundingData,
    requireFundingData: config.requireFundingData,
  });

  if (config.requireFundingData && fundingSummary.fundingType === 'FUNDING_UNAVAILABLE') {
    vetoReasons.push('Data funding rate wajib tersedia tetapi gagal diambil atau kedaluwarsa (FUNDING_UNAVAILABLE).');
  }

  const slippagePerSidePct = computeSlippagePerSidePct(spreadPct);
  const spreadCostEstUsd = positionNotionalUsd * (Math.max(0, spreadPct) / 100);
  const roundTripFeesEstUsd = positionNotionalUsd * ((config.takerFeePct * 2) / 100);
  const roundTripSlipEstUsd = positionNotionalUsd * ((slippagePerSidePct * 2) / 100);
  const fundingLossPortionUsd = Math.max(0, fundingSummary.fundingCostUsd);

  const rawMaxLossUsd = positionQty * slDistance;
  const maxLossUsd =
    rawMaxLossUsd + roundTripFeesEstUsd + spreadCostEstUsd + roundTripSlipEstUsd + fundingLossPortionUsd;
  const maxLossIdr = maxLossUsd * config.idrPerUsd;

  const pnlAtTp1 = calculateCompleteNetPnl({
    direction,
    qty: positionQty,
    entryPrice,
    exitPrice: takeProfit1,
    leverage: recommendedLeverage,
    entryFeePct: config.takerFeePct,
    exitFeePct: config.takerFeePct,
    spreadPct: Number.isFinite(spreadPct) ? spreadPct : 0,
    entrySlippagePct: slippagePerSidePct,
    exitSlippagePct: slippagePerSidePct,
    fundingSettlement: fundingSummary,
    riskLossUsd: maxLossUsd,
    isSimulation: true,
    feeBasisLabel: 'ESTIMATED',
    requireFundingData: config.requireFundingData,
  });

  const pnlAtTp2 = calculateCompleteNetPnl({
    direction,
    qty: positionQty,
    entryPrice,
    exitPrice: takeProfit2,
    leverage: recommendedLeverage,
    entryFeePct: config.takerFeePct,
    exitFeePct: config.takerFeePct,
    spreadPct: Number.isFinite(spreadPct) ? spreadPct : 0,
    entrySlippagePct: slippagePerSidePct,
    exitSlippagePct: slippagePerSidePct,
    fundingSettlement: fundingSummary,
    riskLossUsd: maxLossUsd,
    isSimulation: true,
    feeBasisLabel: 'ESTIMATED',
    requireFundingData: config.requireFundingData,
  });

  const pnlAtTp3 = calculateCompleteNetPnl({
    direction,
    qty: positionQty,
    entryPrice,
    exitPrice: takeProfit3,
    leverage: recommendedLeverage,
    entryFeePct: config.takerFeePct,
    exitFeePct: config.takerFeePct,
    spreadPct: Number.isFinite(spreadPct) ? spreadPct : 0,
    entrySlippagePct: slippagePerSidePct,
    exitSlippagePct: slippagePerSidePct,
    fundingSettlement: fundingSummary,
    riskLossUsd: maxLossUsd,
    isSimulation: true,
    feeBasisLabel: 'ESTIMATED',
    requireFundingData: config.requireFundingData,
  });

  const tp2Dist = Math.abs(takeProfit2 - entryPrice);
  const grossRiskReward = slDistance > 0 ? tp2Dist / slDistance : 0;
  const netRiskReward = pnlAtTp2.netRiskReward;

  // Blended Net R:R: realistic partial take-profit (50% closed at TP1 + 50% closed at TP2)
  const blendedNetPnlUsd = (pnlAtTp1.netPnlUsd + pnlAtTp2.netPnlUsd) / 2;
  const blendedNetRiskReward =
    maxLossUsd > 0 && blendedNetPnlUsd > 0 ? blendedNetPnlUsd / maxLossUsd : 0;

  if (
    nearestObstacleDistance !== undefined &&
    nearestObstacleDistance !== null &&
    Number.isFinite(nearestObstacleDistance) &&
    slDistance > 0 &&
    nearestObstacleDistance < slDistance * 1.4
  ) {
    vetoReasons.push(
      `Ruang gerak ke Support/Resistance terdekat (${nearestObstacleDistance.toFixed(4)}) terlalu sempit (< 1.4x jarak Stop Loss).`
    );
  }

  if (pnlAtTp1.netPnlUsd <= 0) {
    vetoReasons.push(
      `Biaya transaksi (fee, spread, slippage, funding) membuat Net PnL pada TP1 tidak positif ($${pnlAtTp1.netPnlUsd.toFixed(2)}).`
    );
  }

  if (pnlAtTp2.netPnlUsd <= 0) {
    vetoReasons.push(
      `Biaya transaksi (fee, spread, slippage, funding) membuat Net PnL pada TP2 negatif ($${pnlAtTp2.netPnlUsd.toFixed(2)}).`
    );
  } else if (netRiskReward < config.minRiskReward) {
    vetoReasons.push(
      `Net Risk/Reward setelah seluruh biaya (${netRiskReward.toFixed(2)}) di bawah minimum 1:${config.minRiskReward.toFixed(1)}.`
    );
  } else if (blendedNetRiskReward < MIN_BLENDED_NET_RR) {
    vetoReasons.push(
      `Blended Net Risk/Reward (50% TP1 + 50% TP2 = 1:${blendedNetRiskReward.toFixed(2)}) di bawah minimum 1:${MIN_BLENDED_NET_RR.toFixed(1)}.`
    );
  }

  const imr = 1 / recommendedLeverage;
  const liqBuffer = Math.max(0.005, imr - maintenanceMarginRate);
  const liquidationPrice =
    direction === 'LONG'
      ? entryPrice * (1 - liqBuffer)
      : entryPrice * (1 + liqBuffer);

  const liquidationDistancePct =
    entryPrice > 0 ? (Math.abs(entryPrice - liquidationPrice) / entryPrice) * 100 : 0;

  if (liquidationDistancePct <= slDistancePct * 1.15) {
    vetoReasons.push(
      `Jarak likuidasi (${liquidationDistancePct.toFixed(2)}%) terlalu dekat ke Stop Loss (${slDistancePct.toFixed(2)}%). Kurangi leverage.`
    );
  }

  return {
    approved: vetoReasons.length === 0,
    vetoReasons,
    recommendedLeverage,
    positionQty,
    positionNotionalUsd,
    positionNotionalIdr: positionNotionalUsd * config.idrPerUsd,
    requiredMarginUsd,
    requiredMarginIdr,
    maxLossUsd,
    maxLossIdr,
    potentialProfitTp1Usd: Math.max(0, pnlAtTp1.netPnlUsd),
    potentialProfitTp2Usd: Math.max(0, pnlAtTp2.netPnlUsd),
    potentialProfitTp3Usd: Math.max(0, pnlAtTp3.netPnlUsd),
    estimatedFeesUsd: pnlAtTp2.totalTradingFeesUsd,
    spreadCostUsd: pnlAtTp2.spreadCostUsd,
    estimatedSlippageUsd: pnlAtTp2.totalSlippageUsd,
    estimatedFundingCostUsd: pnlAtTp2.fundingCostUsd,
    fundingSummary,
    pnlAtTp1,
    pnlAtTp2,
    grossRiskReward: Number(grossRiskReward.toFixed(2)),
    netRiskReward: Number(netRiskReward.toFixed(2)),
    blendedNetRiskReward: Number(blendedNetRiskReward.toFixed(2)),
    liquidationPrice,
    liquidationDistancePct: Number(liquidationDistancePct.toFixed(2)),
  };
}
