import { calculateCompleteNetPnl } from './pnlCalculator';
import { computeSlippagePerSidePct, MIN_BLENDED_NET_RR } from '../engines/riskEngine';
import type {
  MarketTicker,
  MultiTimeframeAnalysis,
  RiskConfig,
  RiskValidationResult,
  SignalDirection,
  SignalValidationReport,
  Timeframe,
  ValidationConfig,
  ValidationGateResult,
  ValidationPreset,
  ValidationStatus,
  VolatilityRegime,
  WsHealthState,
} from '../shared/types';

function formatWitaTime(ts: number): string {
  return new Date(ts).toLocaleString('sv-SE', { timeZone: 'Asia/Makassar' }) + ' WITA';
}

export const VALIDATION_PRESETS: Record<ValidationPreset, ValidationConfig> = {
  CONSERVATIVE: {
    preset: 'CONSERVATIVE',
    maxSpreadPct: 0.06,
    minLiquidityTurnoverUsd: 30_000_000,
    minOrderBookDepthUsd: 25_000,
    minRelativeVolume: 1.2,
    maxSlippagePct: 0.08,
    minNetProfitUsd: 0.15,
    minRiskReward: 2.0,
    maxEntryDistancePct: 0.45,
    maxLeverage: 10,
    minLiquidationDistancePct: 5.0,
    dataFreshnessThresholdMs: 120_000,
    extremeVolatilityAtrPct: 2.5,
    mtfTimeframes: ['1', '5', '15', '60', '240'],
  },
  BALANCED: {
    preset: 'BALANCED',
    maxSpreadPct: 0.12,
    minLiquidityTurnoverUsd: 10_000_000,
    minOrderBookDepthUsd: 10_000,
    minRelativeVolume: 0.9,
    maxSlippagePct: 0.15,
    minNetProfitUsd: 0.05, // Modifikasi Gate 3 khusus modal kecil (~$11)
    minRiskReward: 1.5,
    maxEntryDistancePct: 0.85,
    maxLeverage: 15, // Selaras dengan MAX_SAFE_LEVERAGE = 15
    minLiquidationDistancePct: 3.5,
    dataFreshnessThresholdMs: 180_000,
    extremeVolatilityAtrPct: 3.5,
    mtfTimeframes: ['1', '5', '15', '60', '240'],
  },
  AGGRESSIVE: {
    preset: 'AGGRESSIVE',
    maxSpreadPct: 0.18,
    minLiquidityTurnoverUsd: 5_000_000,
    minOrderBookDepthUsd: 5_000,
    minRelativeVolume: 0.75,
    maxSlippagePct: 0.25,
    minNetProfitUsd: 0.02,
    minRiskReward: 1.4,
    maxEntryDistancePct: 1.35,
    maxLeverage: 15,
    minLiquidationDistancePct: 2.5,
    dataFreshnessThresholdMs: 240_000,
    extremeVolatilityAtrPct: 4.5,
    mtfTimeframes: ['1', '5', '15', '60', '240'],
  },
};

export const DEFAULT_VALIDATION_CONFIG: ValidationConfig = VALIDATION_PRESETS.BALANCED;

const ALL_TIMEFRAMES: Timeframe[] = ['1', '3', '5', '15', '60', '240'];

function clampNum(val: unknown, fallback: number, min: number, max: number): number {
  const num = Number(val);
  if (!Number.isFinite(num)) return fallback;
  return Math.min(max, Math.max(min, num));
}

export function sanitizeValidationConfig(
  raw: Partial<ValidationConfig> | undefined,
  base: ValidationConfig = DEFAULT_VALIDATION_CONFIG
): ValidationConfig {
  const preset: ValidationPreset =
    raw?.preset === 'CONSERVATIVE' || raw?.preset === 'BALANCED' || raw?.preset === 'AGGRESSIVE'
      ? raw.preset
      : base.preset;
  const presetBase = VALIDATION_PRESETS[preset];

  const requestedTfs = Array.isArray(raw?.mtfTimeframes)
    ? raw.mtfTimeframes.filter((tf): tf is Timeframe => ALL_TIMEFRAMES.includes(tf as Timeframe))
    : base.mtfTimeframes;
  const tfSet = new Set<Timeframe>(requestedTfs);
  tfSet.add('5');
  tfSet.add('15');
  tfSet.add('60');
  const mtfTimeframes = ALL_TIMEFRAMES.filter((tf) => tfSet.has(tf));

  return {
    preset,
    maxSpreadPct: clampNum(raw?.maxSpreadPct, presetBase.maxSpreadPct, 0.01, 0.35),
    minLiquidityTurnoverUsd: clampNum(
      raw?.minLiquidityTurnoverUsd,
      presetBase.minLiquidityTurnoverUsd,
      1_000_000,
      500_000_000
    ),
    minOrderBookDepthUsd: clampNum(
      raw?.minOrderBookDepthUsd,
      presetBase.minOrderBookDepthUsd,
      1_000,
      1_000_000
    ),
    minRelativeVolume: clampNum(raw?.minRelativeVolume, presetBase.minRelativeVolume, 0.4, 5.0),
    maxSlippagePct: clampNum(raw?.maxSlippagePct, presetBase.maxSlippagePct, 0.02, 0.5),
    minNetProfitUsd: clampNum(raw?.minNetProfitUsd, presetBase.minNetProfitUsd, 0.01, 500),
    minRiskReward: clampNum(raw?.minRiskReward, presetBase.minRiskReward, 1.2, 5.0),
    maxEntryDistancePct: clampNum(raw?.maxEntryDistancePct, presetBase.maxEntryDistancePct, 0.1, 3.0),
    maxLeverage: Math.round(clampNum(raw?.maxLeverage, presetBase.maxLeverage, 1, 25)),
    minLiquidationDistancePct: clampNum(
      raw?.minLiquidationDistancePct,
      presetBase.minLiquidationDistancePct,
      1.5,
      25.0
    ),
    dataFreshnessThresholdMs: Math.round(
      clampNum(raw?.dataFreshnessThresholdMs, presetBase.dataFreshnessThresholdMs, 15_000, 300_000)
    ),
    extremeVolatilityAtrPct: clampNum(
      raw?.extremeVolatilityAtrPct,
      presetBase.extremeVolatilityAtrPct,
      1.0,
      10.0
    ),
    mtfTimeframes,
  };
}

export interface AdvancedValidationInput {
  ticker: MarketTicker;
  mtf: MultiTimeframeAnalysis;
  direction: SignalDirection;
  entryPrice: number;
  entryZoneMin: number;
  entryZoneMax: number;
  stopLoss: number;
  takeProfit1: number;
  takeProfit2: number;
  takeProfit3: number;
  technicalScore: number;
  confidenceScore: number;
  riskValidation: RiskValidationResult;
  riskConfig: RiskConfig;
  validationConfig?: ValidationConfig;
  wsHealth?: WsHealthState | null;
  nowMs?: number;
  backtestMode?: boolean;
}

export function evaluateAdvancedValidation(
  input: AdvancedValidationInput
): SignalValidationReport {
  const {
    ticker,
    mtf,
    direction,
    entryPrice,
    entryZoneMin,
    entryZoneMax,
    stopLoss,
    takeProfit1,
    takeProfit2,
    technicalScore,
    confidenceScore,
    riskValidation,
    riskConfig,
    wsHealth,
    backtestMode = false,
  } = input;

  const cfg = sanitizeValidationConfig(input.validationConfig ?? DEFAULT_VALIDATION_CONFIG);
  const now = input.nowMs ?? Date.now();
  const tf15 = mtf.timeframes['15'];
  const desired = direction === 'LONG' ? 'BULLISH' : direction === 'SHORT' ? 'BEARISH' : 'NEUTRAL';

  const gates: ValidationGateResult[] = [];
  const validationReasons: string[] = [];
  const warningReasons: string[] = [];
  const vetoReasons: string[] = [];

  // Gate 1: Liquidity Validation
  const ob = mtf.orderBook;
  const bids = Array.isArray(ob?.bids) ? ob.bids : [];
  const asks = Array.isArray(ob?.asks) ? ob.asks : [];
  const bidDepthUsd = bids
    .slice(0, 20)
    .reduce((acc, lvl) => acc + (Number.isFinite(lvl.price * lvl.size) ? lvl.price * lvl.size : 0), 0);
  const askDepthUsd = asks
    .slice(0, 20)
    .reduce((acc, lvl) => acc + (Number.isFinite(lvl.price * lvl.size) ? lvl.price * lvl.size : 0), 0);
  const orderBookDepthUsd = bidDepthUsd + askDepthUsd;
  const executionSideDepthUsd =
    direction === 'LONG' ? askDepthUsd : direction === 'SHORT' ? bidDepthUsd : Math.min(bidDepthUsd, askDepthUsd);
  const posNotional = Math.max(0, riskValidation.positionNotionalUsd);
  const marketImpactPct = backtestMode
    ? 0.01
    : executionSideDepthUsd > 0
      ? Number(Math.min(5, (posNotional / executionSideDepthUsd) * 15).toFixed(4))
      : 5;

  let liquidityStatus: SignalValidationReport['liquidityStatus'] = 'ADEQUATE';
  let liqGateStatus: ValidationStatus = 'VALID';
  let liqGateScore = 95;
  let liqReason = `Likuiditas memadai: Turnover 24j $${Math.round(ticker.turnover24h).toLocaleString()} & kedalaman OB $${Math.round(orderBookDepthUsd).toLocaleString()}.`;

  if (!backtestMode) {
    if (bids.length === 0 || asks.length === 0 || orderBookDepthUsd <= 0) {
      liquidityStatus = 'INSUFFICIENT';
      liqGateStatus = 'VETO';
      liqGateScore = 0;
      liqReason = 'Data likuiditas Order Book tidak tersedia.';
    } else if (!Number.isFinite(ticker.turnover24h) || ticker.turnover24h < cfg.minLiquidityTurnoverUsd) {
      liquidityStatus = 'INSUFFICIENT';
      liqGateStatus = 'VETO';
      liqGateScore = 15;
      liqReason = `Turnover 24j ($${Math.round(ticker.turnover24h).toLocaleString()}) di bawah batas minimum ($${cfg.minLiquidityTurnoverUsd.toLocaleString()}).`;
    } else if (
      orderBookDepthUsd < cfg.minOrderBookDepthUsd ||
      (posNotional > 0 && executionSideDepthUsd < posNotional * 1.5)
    ) {
      liquidityStatus = 'INSUFFICIENT';
      liqGateStatus = 'VETO';
      liqGateScore = 20;
      liqReason = `Kedalaman Order Book ($${Math.round(executionSideDepthUsd).toLocaleString()}) terlalu tipis untuk ukuran posisi ($${posNotional.toFixed(0)}).`;
    } else if (orderBookDepthUsd < cfg.minOrderBookDepthUsd * 1.6 || marketImpactPct >= 0.08) {
      liquidityStatus = 'THIN';
      liqGateStatus = 'WARNING';
      liqGateScore = 62;
      liqReason = `Kedalaman Order Book relatif tipis ($${Math.round(orderBookDepthUsd).toLocaleString()}).`;
    }
  }
  gates.push({
    gate: 'liquidity',
    label: 'Validasi Likuiditas & Kedalaman Order Book',
    status: liqGateStatus,
    score: liqGateScore,
    reason: liqReason,
    metrics: { turnover24h: Math.round(ticker.turnover24h), orderBookDepthUsd: Math.round(orderBookDepthUsd), marketImpactPct },
  });

  // Gate 2: Spread Validation
  const obMid = ob && ob.bestBid > 0 && ob.bestAsk > 0 ? (ob.bestBid + ob.bestAsk) / 2 : 0;
  const computedObSpread = obMid > 0 && ob.bestAsk >= ob.bestBid ? ((ob.bestAsk - ob.bestBid) / obMid) * 100 : null;
  const spreadPct =
    computedObSpread !== null && Number.isFinite(computedObSpread)
      ? Number.isFinite(ticker.spreadPct) && ticker.spreadPct >= 0
        ? Math.max(Number(computedObSpread.toFixed(4)), ticker.spreadPct)
        : Number(computedObSpread.toFixed(4))
      : Number.isFinite(ticker.spreadPct)
        ? ticker.spreadPct
        : Infinity;

  let spreadStatus: ValidationStatus = 'VALID';
  let spreadScore = 95;
  let spreadReason = `Spread ketat (${spreadPct.toFixed(4)}% <= ${cfg.maxSpreadPct.toFixed(4)}%).`;
  if (!Number.isFinite(spreadPct) || spreadPct < 0) {
    spreadStatus = 'VETO';
    spreadScore = 0;
    spreadReason = 'Spread bid-ask tidak valid.';
  } else if (spreadPct > cfg.maxSpreadPct) {
    spreadStatus = 'VETO';
    spreadScore = 10;
    spreadReason = `Spread ${spreadPct.toFixed(4)}% melebihi batas maksimum (${cfg.maxSpreadPct.toFixed(4)}%).`;
  } else if (spreadPct >= cfg.maxSpreadPct * 0.75) {
    spreadStatus = 'WARNING';
    spreadScore = 65;
    spreadReason = `Spread ${spreadPct.toFixed(4)}% mendekati batas maksimum.`;
  } else {
    spreadScore = Math.max(70, Math.round(100 - (spreadPct / cfg.maxSpreadPct) * 30));
  }
  gates.push({
    gate: 'spread',
    label: 'Validasi Spread Bid-Ask',
    status: spreadStatus,
    score: spreadScore,
    reason: spreadReason,
    metrics: { spreadPct: Number.isFinite(spreadPct) ? spreadPct : null, maxSpreadPct: cfg.maxSpreadPct },
  });

  // Gate 4: Slippage Validation
  const atrPct = tf15?.indicators.atrPct ?? null;
  const depthRatioPenalty = backtestMode
    ? 0
    : executionSideDepthUsd > 0 && posNotional > 0
      ? Math.min(0.25, (posNotional / executionSideDepthUsd) * 0.45)
      : 0.25;
  const volSlipComponent = atrPct !== null && Number.isFinite(atrPct) ? Math.max(0, atrPct - 0.6) * 0.018 : 0.02;
  const baseSideSlip = computeSlippagePerSidePct(Number.isFinite(spreadPct) ? spreadPct : 0.05);
  const estSlipPerSidePct = backtestMode
    ? baseSideSlip
    : Math.max(baseSideSlip, Number((spreadPct * 0.35 + depthRatioPenalty * 0.5 + volSlipComponent).toFixed(4)));
  const estimatedSlippagePct = Number((estSlipPerSidePct * 2).toFixed(4));

  let slipStatus: ValidationStatus = 'VALID';
  let slipScore = 92;
  let slipReason = `Estimasi slippage round-trip ${estimatedSlippagePct.toFixed(3)}% (maks ${cfg.maxSlippagePct.toFixed(3)}%).`;
  if (!backtestMode && (bids.length === 0 || asks.length === 0 || executionSideDepthUsd <= 0)) {
    slipStatus = 'VETO';
    slipScore = 0;
    slipReason = 'Slippage tidak dapat diperkirakan karena Order Book kosong.';
  } else if (estimatedSlippagePct > cfg.maxSlippagePct) {
    slipStatus = 'VETO';
    slipScore = 15;
    slipReason = `Estimasi slippage (${estimatedSlippagePct.toFixed(3)}%) melebihi batas (${cfg.maxSlippagePct.toFixed(3)}%).`;
  } else if (estimatedSlippagePct >= cfg.maxSlippagePct * 0.75) {
    slipStatus = 'WARNING';
    slipScore = 64;
    slipReason = `Estimasi slippage (${estimatedSlippagePct.toFixed(3)}%) mendekati batas toleransi.`;
  } else {
    slipScore = Math.max(70, Math.round(100 - (estimatedSlippagePct / cfg.maxSlippagePct) * 28));
  }
  gates.push({
    gate: 'slippage',
    label: 'Validasi Estimasi Slippage',
    status: slipStatus,
    score: slipScore,
    reason: slipReason,
    metrics: { estimatedSlippagePct, maxSlippagePct: cfg.maxSlippagePct },
  });

  // Gate 3: Net Profit Validation (Dimodifikasi untuk modal kecil)
  const slDistance = Math.abs(entryPrice - stopLoss);
  const rawMaxLoss = riskValidation.positionQty * slDistance;
  const roundTripFeeUsd = posNotional * ((riskConfig.takerFeePct * 2) / 100);
  const spreadCostUsd = posNotional * (Math.max(0, Number.isFinite(spreadPct) ? spreadPct : 0) / 100);
  const dynamicSlippageUsd = posNotional * (estimatedSlippagePct / 100);
  const fundingCostLossPortion = Math.max(0, riskValidation.fundingSummary.fundingCostUsd);
  const effectiveRiskUsd =
    rawMaxLoss + roundTripFeeUsd + spreadCostUsd + dynamicSlippageUsd + fundingCostLossPortion;

  const dynTp1 = calculateCompleteNetPnl({
    direction,
    qty: riskValidation.positionQty,
    entryPrice,
    exitPrice: takeProfit1,
    leverage: riskValidation.recommendedLeverage,
    entryFeePct: riskConfig.takerFeePct,
    exitFeePct: riskConfig.takerFeePct,
    spreadPct: Number.isFinite(spreadPct) ? spreadPct : 0,
    entrySlippagePct: estSlipPerSidePct,
    exitSlippagePct: estSlipPerSidePct,
    fundingSettlement: riskValidation.fundingSummary,
    riskLossUsd: effectiveRiskUsd,
    isSimulation: true,
    feeBasisLabel: 'ESTIMATED',
    requireFundingData: riskConfig.requireFundingData,
  });

  const dynTp2 = calculateCompleteNetPnl({
    direction,
    qty: riskValidation.positionQty,
    entryPrice,
    exitPrice: takeProfit2,
    leverage: riskValidation.recommendedLeverage,
    entryFeePct: riskConfig.takerFeePct,
    exitFeePct: riskConfig.takerFeePct,
    spreadPct: Number.isFinite(spreadPct) ? spreadPct : 0,
    entrySlippagePct: estSlipPerSidePct,
    exitSlippagePct: estSlipPerSidePct,
    fundingSettlement: riskValidation.fundingSummary,
    riskLossUsd: effectiveRiskUsd,
    isSimulation: true,
    feeBasisLabel: 'ESTIMATED',
    requireFundingData: riskConfig.requireFundingData,
  });

  const blendedDynNetUsd = (dynTp1.netPnlUsd + dynTp2.netPnlUsd) / 2;
  const blendedDynRr = effectiveRiskUsd > 0 && blendedDynNetUsd > 0 ? blendedDynNetUsd / effectiveRiskUsd : 0;
  const totalCostsUsd =
    dynTp2.totalTradingFeesUsd + dynTp2.spreadCostUsd + dynTp2.totalSlippageUsd + Math.max(0, dynTp2.fundingCostUsd);
  const costRatioOfGross = dynTp2.grossPnlUsd > 0 ? totalCostsUsd / dynTp2.grossPnlUsd : 1;

  let netStatus: ValidationStatus = 'VALID';
  let netScore = 92;
  let netReason = `Net Profit TP2 +$${dynTp2.netPnlUsd.toFixed(2)} (Net R:R 1:${dynTp2.netRiskReward.toFixed(2)}).`;

  if (!riskValidation.approved && riskValidation.vetoReasons.length > 0) {
    netStatus = 'VETO';
    netScore = 10;
    netReason = riskValidation.vetoReasons[0];
  } else if (dynTp1.netPnlUsd <= 0 || dynTp2.netPnlUsd < cfg.minNetProfitUsd) {
    netStatus = 'VETO';
    netScore = 10;
    netReason = `Net Profit estimasi (TP1 $${dynTp1.netPnlUsd.toFixed(3)}, TP2 $${dynTp2.netPnlUsd.toFixed(3)}) di bawah minimum +$${cfg.minNetProfitUsd.toFixed(2)}.`;
  } else if (dynTp2.netRiskReward < cfg.minRiskReward || blendedDynRr < Math.min(MIN_BLENDED_NET_RR, cfg.minRiskReward * 0.9)) {
    netStatus = 'VETO';
    netScore = 20;
    netReason = `Net R:R aktual (${dynTp2.netRiskReward.toFixed(2)} / Blended ${blendedDynRr.toFixed(2)}) di bawah minimum 1:${cfg.minRiskReward.toFixed(2)}.`;
  } else if (costRatioOfGross > 0.42) {
    netStatus = 'WARNING';
    netScore = 62;
    netReason = `Biaya transaksi memakan ${(costRatioOfGross * 100).toFixed(0)}% dari Gross Profit.`;
  } else {
    netScore = Math.min(100, Math.round(70 + Math.min(30, dynTp2.netRiskReward * 8)));
  }

  gates.push({
    gate: 'netProfit',
    label: 'Validasi Net Profit & Biaya Transaksi',
    status: netStatus,
    score: netScore,
    reason: netReason,
    metrics: { grossPnlUsd: dynTp2.grossPnlUsd, netPnlUsd: dynTp2.netPnlUsd, netRiskReward: dynTp2.netRiskReward },
  });

  // Gate 5: Volume Confirmation
  const relVol = mtf.derivatives.relativeVolume;
  const isBreakoutEntry = mtf.entryType === 'Breakout Entry';
  const isStructuralBreakout =
    Boolean(tf15?.structure.breakoutDetected) || Boolean(tf15?.structure.breakdownDetected);
  const cvdTrend = tf15?.indicators.orderflow?.cvdTrend ?? 'NEUTRAL';
  let volumeConfirmationStatus: SignalValidationReport['volumeConfirmationStatus'] = 'CONFIRMED';
  let volGateStatus: ValidationStatus = 'VALID';
  let volGateScore = 90;
  let volReason = `Volume terkonfirmasi (RelVol ${relVol !== null ? relVol.toFixed(2) : 'N/A'}x).`;

  if (relVol === null || !Number.isFinite(relVol)) {
    volumeConfirmationStatus = 'UNCONFIRMED';
    volGateStatus = 'VETO';
    volGateScore = 0;
    volReason = 'Metrik Volume Relatif tidak tersedia.';
  } else if (isBreakoutEntry && relVol < Math.max(1.15, cfg.minRelativeVolume)) {
    volumeConfirmationStatus = 'UNCONFIRMED';
    volGateStatus = 'VETO';
    volGateScore = 15;
    volReason = `Breakout Entry tanpa volume memadai (RelVol ${relVol.toFixed(2)}x).`;
  } else if (relVol < cfg.minRelativeVolume) {
    volumeConfirmationStatus = 'UNCONFIRMED';
    volGateStatus = 'VETO';
    volGateScore = 20;
    volReason = `Volume relatif (${relVol.toFixed(2)}x) di bawah batas minimum (${cfg.minRelativeVolume.toFixed(2)}x).`;
  } else if (
    (isStructuralBreakout && relVol < 1.1) ||
    relVol < cfg.minRelativeVolume * 1.12 ||
    (desired !== 'NEUTRAL' && cvdTrend !== 'NEUTRAL' && cvdTrend !== desired)
  ) {
    volumeConfirmationStatus = 'WEAK';
    volGateStatus = 'WARNING';
    volGateScore = 66;
    volReason = `Konfirmasi volume moderat (RelVol ${relVol.toFixed(2)}x, CVD ${cvdTrend}).`;
  } else {
    volGateScore = Math.min(100, Math.round(70 + Math.min(30, relVol * 14)));
  }

  gates.push({
    gate: 'volume',
    label: 'Konfirmasi Volume & Orderflow',
    status: volGateStatus,
    score: volGateScore,
    reason: volReason,
    metrics: { relativeVolume: relVol, cvdTrend },
  });

  // Gate 6: Multi-Timeframe Validation
  let mtfConfirmationStatus: SignalValidationReport['mtfConfirmationStatus'] = 'ALIGNED';
  let mtfGateStatus: ValidationStatus = 'VALID';
  let mtfGateScore = 92;
  let mtfReason = 'Seluruh timeframe aktif selaras dengan arah setup.';

  const isReversalOrRange =
    mtf.strategyMode === 'REVERSAL_ABSORPTION' || mtf.strategyMode === 'RANGE_MEAN_REVERSION';
  const opp1H = desired !== 'NEUTRAL' && mtf.primaryTrend1H !== 'NEUTRAL' && mtf.primaryTrend1H !== desired;
  const opp15M = desired !== 'NEUTRAL' && mtf.setupDirection15M !== 'NEUTRAL' && mtf.setupDirection15M !== desired;
  const opp5M = desired !== 'NEUTRAL' && mtf.entryTrigger5M !== 'NEUTRAL' && mtf.entryTrigger5M !== desired;
  const opp3M =
    desired !== 'NEUTRAL' &&
    mtf.momentumConfirm3M &&
    mtf.momentumConfirm3M !== 'NEUTRAL' &&
    mtf.momentumConfirm3M !== desired;
  const opp1M = desired !== 'NEUTRAL' && mtf.precisionTiming1M !== 'NEUTRAL' && mtf.precisionTiming1M !== desired;

  if (mtf.hasConflict) {
    mtfConfirmationStatus = 'CONFLICT';
    mtfGateStatus = 'VETO';
    mtfGateScore = 10;
    mtfReason = mtf.conflictDetail ?? 'Konflik tren besar Multi-Timeframe terdeteksi.';
  } else if ((opp1H && !isReversalOrRange) || opp15M) {
    mtfConfirmationStatus = 'CONFLICT';
    mtfGateStatus = 'VETO';
    mtfGateScore = 20;
    mtfReason = `Struktur utama (1H ${mtf.primaryTrend1H} / 15M ${mtf.setupDirection15M}) bertentangan dengan ${direction}.`;
  } else if (opp5M || opp3M || opp1M) {
    mtfConfirmationStatus = 'PARTIAL';
    mtfGateStatus = 'WARNING';
    mtfGateScore = opp5M ? 62 : 76;
    const divergentTfs = [opp5M ? '5M' : null, opp3M ? '3M' : null, opp1M ? '1M' : null]
      .filter(Boolean)
      .join('/');
    mtfReason = `Divergensi ringan pada TF mikro (${divergentTfs}).`;
  }

  gates.push({
    gate: 'mtf',
    label: 'Validasi Multi-Timeframe (1m–4H)',
    status: mtfGateStatus,
    score: mtfGateScore,
    reason: mtfReason,
    metrics: { macro4H: mtf.macroTrend4H, primary1H: mtf.primaryTrend1H, setup15M: mtf.setupDirection15M },
  });

  // Gate 7: Entry Distance Validation (Anti-FOMO)
  const lastPrice = ticker.lastPrice;
  const entryDistancePct =
    entryPrice > 0 && Number.isFinite(lastPrice)
      ? Number(((Math.abs(lastPrice - entryPrice) / entryPrice) * 100).toFixed(4))
      : 0;
  const inEntryZone = lastPrice >= entryZoneMin && lastPrice <= entryZoneMax;
  const chasedPastTarget =
    (direction === 'LONG' && lastPrice >= takeProfit1) ||
    (direction === 'SHORT' && lastPrice <= takeProfit1);

  let entryDistStatus: ValidationStatus = 'VALID';
  let entryDistScore = 95;
  let entryDistReason = inEntryZone
    ? `Harga berada di zona entry ideal (jarak ${entryDistancePct.toFixed(3)}%).`
    : `Jarak ke entry ideal ${entryDistancePct.toFixed(3)}% (batas ${cfg.maxEntryDistancePct.toFixed(2)}%).`;

  if (chasedPastTarget) {
    entryDistStatus = 'VETO';
    entryDistScore = 10;
    entryDistReason = 'Harga pasar sudah melampaui TP1 (anti-FOMO).';
  } else if (!inEntryZone && entryDistancePct > cfg.maxEntryDistancePct) {
    entryDistStatus = 'VETO';
    entryDistScore = 15;
    entryDistReason = `Harga menjauh ${entryDistancePct.toFixed(2)}% dari zona entry.`;
  } else if (!inEntryZone || entryDistancePct >= cfg.maxEntryDistancePct * 0.7) {
    entryDistStatus = 'WARNING';
    entryDistScore = 68;
    entryDistReason = `Harga sedikit di luar zona entry optimal (${entryDistancePct.toFixed(2)}%).`;
  }

  gates.push({
    gate: 'entryDistance',
    label: 'Validasi Jarak Entry (Anti-FOMO)',
    status: entryDistStatus,
    score: entryDistScore,
    reason: entryDistReason,
    metrics: { entryDistancePct, inEntryZone },
  });

  // Gate 8: Liquidation Risk Validation
  const liqDistPct = riskValidation.liquidationDistancePct;
  const slDistPct = entryPrice > 0 ? (slDistance / entryPrice) * 100 : 0;
  let liquidationRiskLevel: SignalValidationReport['liquidationRiskLevel'] = 'LOW';
  let liqRiskStatus: ValidationStatus = 'VALID';
  let liqRiskScore = 94;
  let liqRiskReason = `Jarak likuidasi aman (${liqDistPct.toFixed(2)}% vs SL ${slDistPct.toFixed(2)}%, Lev ${riskValidation.recommendedLeverage}x).`;

  if (riskValidation.recommendedLeverage > cfg.maxLeverage) {
    liquidationRiskLevel = 'CRITICAL';
    liqRiskStatus = 'VETO';
    liqRiskScore = 10;
    liqRiskReason = `Leverage (${riskValidation.recommendedLeverage}x) melebihi batas (${cfg.maxLeverage}x).`;
  } else if (liqDistPct < cfg.minLiquidationDistancePct || liqDistPct <= slDistPct * 1.15) {
    liquidationRiskLevel = 'CRITICAL';
    liqRiskStatus = 'VETO';
    liqRiskScore = 15;
    liqRiskReason = `Jarak likuidasi (${liqDistPct.toFixed(2)}%) terlalu dekat ke SL (${slDistPct.toFixed(2)}%).`;
  } else if (liqDistPct < cfg.minLiquidationDistancePct * 1.35 || (atrPct !== null && liqDistPct < atrPct * 3.0)) {
    liquidationRiskLevel = 'MODERATE';
    liqRiskStatus = 'WARNING';
    liqRiskScore = 68;
    liqRiskReason = `Buffer jarak likuidasi (${liqDistPct.toFixed(2)}%) moderat.`;
  } else {
    liqRiskScore = Math.min(100, Math.round(70 + Math.min(30, liqDistPct * 2.5)));
  }

  gates.push({
    gate: 'liquidationRisk',
    label: 'Validasi Risiko Likuidasi & Leverage',
    status: liqRiskStatus,
    score: liqRiskScore,
    reason: liqRiskReason,
    metrics: { recommendedLeverage: riskValidation.recommendedLeverage, liquidationDistancePct: liqDistPct },
  });

  // Gate 9: Market Data Integrity & Freshness
  const tickerAgeMs = Number.isFinite(ticker.timestamp) ? Math.max(0, now - ticker.timestamp) : Infinity;
  const obAgeMs = !backtestMode && Number.isFinite(ob?.timestamp) ? Math.max(0, now - ob.timestamp) : 0;
  const dataAgeMs = Math.max(tickerAgeMs, obAgeMs);

  const failedIntegrityTfs: string[] = [];
  const warningIntegrityTfs: string[] = [];
  for (const tf of cfg.mtfTimeframes) {
    const snap = mtf.timeframes[tf];
    if (!snap || !snap.integrity.valid) failedIntegrityTfs.push(tf);
    else if (snap.integrity.missingCandlesCount > 0 || snap.integrity.stale) warningIntegrityTfs.push(tf);
  }

  let dataGateStatus: ValidationStatus = 'VALID';
  let dataGateScore = 96;
  let dataGateReason = `Data pasar segar (usia ${Math.round(dataAgeMs / 1000)} dtk).`;

  if (failedIntegrityTfs.length > 0) {
    dataGateStatus = 'VETO';
    dataGateScore = 0;
    dataGateReason = `Integritas OHLCV gagal pada TF: ${failedIntegrityTfs.join(', ')}.`;
  } else if (dataAgeMs > cfg.dataFreshnessThresholdMs) {
    dataGateStatus = 'VETO';
    dataGateScore = 10;
    dataGateReason = `Data kedaluwarsa (${Math.round(dataAgeMs / 1000)} dtk).`;
  } else if (!backtestMode && wsHealth && wsHealth.status === 'ERROR') {
    dataGateStatus = 'VETO';
    dataGateScore = 15;
    dataGateReason = `WebSocket error (${wsHealth.lastError ?? 'terputus'}).`;
  } else if (warningIntegrityTfs.length > 0 || dataAgeMs >= cfg.dataFreshnessThresholdMs * 0.75) {
    dataGateStatus = 'WARNING';
    dataGateScore = 70;
    dataGateReason = `Usia data mendekati ambang batas atau terdapat gap ringan.`;
  }

  gates.push({
    gate: 'dataIntegrity',
    label: 'Validasi Integritas & Kesegaran Data',
    status: dataGateStatus,
    score: dataGateScore,
    reason: dataGateReason,
    metrics: { dataAgeMs: Number.isFinite(dataAgeMs) ? dataAgeMs : null },
  });

  // Gate 10: Extreme Volatility Detection
  const latest15 = tf15?.integrity.confirmedCandles[tf15.integrity.confirmedCandles.length - 1];
  const lastBarRangePct =
    latest15 && latest15.close > 0 ? ((latest15.high - latest15.low) / latest15.close) * 100 : 0;
  const absChange24h = Math.abs(ticker.priceChange24hPct);
  let volatilityRegime: VolatilityRegime = 'NORMAL';
  let volRegimeStatus: ValidationStatus = 'VALID';
  let volRegimeScore = 92;
  let volRegimeReason = `Volatilitas normal (ATR 15M ${atrPct !== null ? atrPct.toFixed(2) : 'N/A'}%).`;

  if (
    (atrPct !== null && atrPct > cfg.extremeVolatilityAtrPct) ||
    lastBarRangePct > cfg.extremeVolatilityAtrPct * 1.8 ||
    absChange24h >= 22
  ) {
    volatilityRegime = 'EXTREME';
    volRegimeStatus = 'VETO';
    volRegimeScore = 15;
    volRegimeReason = `Volatilitas EKSTREM (ATR15 ${atrPct?.toFixed(2) ?? 'N/A'}%, 24j ${ticker.priceChange24hPct.toFixed(1)}%) — risiko stop-hunt tinggi.`;
  } else if (
    (atrPct !== null && atrPct >= cfg.extremeVolatilityAtrPct * 0.65) ||
    lastBarRangePct >= cfg.extremeVolatilityAtrPct * 1.1 ||
    absChange24h >= 8
  ) {
    volatilityRegime = 'HIGH';
    volRegimeStatus = 'WARNING';
    volRegimeScore = 68;
    volRegimeReason = `Volatilitas TINGGI (ATR15 ${atrPct?.toFixed(2) ?? 'N/A'}%).`;
  }

  gates.push({
    gate: 'extremeVolatility',
    label: 'Deteksi Rezim Volatilitas Ekstrem',
    status: volRegimeStatus,
    score: volRegimeScore,
    reason: volRegimeReason,
    metrics: { volatilityRegime, atrPct, lastBarRangePct: Number(lastBarRangePct.toFixed(3)) },
  });

  for (const gate of gates) {
    if (gate.status === 'VETO') vetoReasons.push(`[${gate.label}] ${gate.reason}`);
    else if (gate.status === 'WARNING') warningReasons.push(`[${gate.label}] ${gate.reason}`);
    else validationReasons.push(`[${gate.label}] ${gate.reason}`);
  }

  const vetoStatus = vetoReasons.length > 0;
  const validationStatus: SignalValidationReport['validationStatus'] = vetoStatus
    ? 'VETO'
    : warningReasons.length > 0
      ? 'WARNING'
      : 'VALID';

  const avgGateScore = gates.length > 0 ? gates.reduce((sum, g) => sum + g.score, 0) / gates.length : 0;
  const validationScore = vetoStatus
    ? Math.min(45, Math.round(avgGateScore))
    : Math.max(0, Math.min(100, Math.round(avgGateScore)));

  const riskScore = Math.round(
    liqRiskScore * 0.3 + spreadScore * 0.2 + slipScore * 0.2 + volRegimeScore * 0.15 + entryDistScore * 0.15
  );

  const finalTradingDecision: SignalValidationReport['finalTradingDecision'] =
    direction === 'NEUTRAL'
      ? 'NO_TRADE'
      : vetoStatus
        ? 'REJECT_VETO'
        : validationStatus === 'WARNING'
          ? 'WATCH_WITH_CAUTION'
          : 'PROCEED_TOP_RANKING';

  return {
    validationStatus,
    vetoStatus,
    validationScore,
    technicalScore,
    riskScore,
    confidenceScore,
    volatilityRegime,
    spreadPct: Number.isFinite(spreadPct) ? spreadPct : 0,
    estimatedSlippagePct,
    estimatedSlippageUsd: dynTp2.totalSlippageUsd,
    liquidityStatus,
    orderBookDepthUsd: Math.round(orderBookDepthUsd),
    marketImpactPct,
    volumeConfirmationStatus,
    mtfConfirmationStatus,
    entryDistancePct,
    liquidationDistancePct: liqDistPct,
    liquidationRiskLevel,
    estimatedGrossPnlUsd: dynTp2.grossPnlUsd,
    estimatedNetPnlUsd: dynTp2.netPnlUsd,
    estimatedNetPnlPct: dynTp2.netRoiPct,
    totalTradingFeesUsd: dynTp2.totalTradingFeesUsd,
    dataAgeMs: Number.isFinite(dataAgeMs) ? dataAgeMs : 0,
    finalTradingDecision,
    validationReasons,
    warningReasons,
    vetoReasons,
    gates,
    validatedAt: now,
    validatedAtWita: formatWitaTime(now),
  };
}
