import type {
  CompletePnlBreakdown,
  FundingSettlementSummary,
  SignalDirection,
} from '../shared/types';

export interface CompletePnlInput {
  direction: SignalDirection;
  qty: number;
  entryPrice: number;
  exitPrice: number;
  leverage: number;
  entryFeePct: number; // e.g., 0.055 for 0.055%
  exitFeePct: number;
  spreadPct: number; // bid-ask spread %
  entrySlippagePct: number;
  exitSlippagePct: number;
  fundingSettlement: FundingSettlementSummary;
  fillIncludesSpread?: boolean;
  fillIncludesSlippage?: boolean;
  riskLossUsd?: number; // for Net R:R calculation
  isSimulation?: boolean;
  feeBasisLabel?: 'ACTUAL' | 'ESTIMATED';
  requireFundingData?: boolean;
}

export function calculateCompleteNetPnl(input: CompletePnlInput): CompletePnlBreakdown {
  const {
    direction,
    qty,
    entryPrice,
    exitPrice,
    leverage,
    entryFeePct,
    exitFeePct,
    spreadPct,
    entrySlippagePct,
    exitSlippagePct,
    fundingSettlement,
    fillIncludesSpread = false,
    fillIncludesSlippage = false,
    riskLossUsd,
    isSimulation = true,
    feeBasisLabel = 'ESTIMATED',
    requireFundingData = false,
  } = input;

  if (
    direction === 'NEUTRAL' ||
    !Number.isFinite(qty) ||
    qty <= 0 ||
    !Number.isFinite(entryPrice) ||
    entryPrice <= 0 ||
    !Number.isFinite(exitPrice) ||
    exitPrice <= 0
  ) {
    return {
      grossPnlUsd: 0,
      entryFeeUsd: 0,
      exitFeeUsd: 0,
      totalTradingFeesUsd: 0,
      spreadCostUsd: 0,
      entrySlippageUsd: 0,
      exitSlippageUsd: 0,
      totalSlippageUsd: 0,
      fundingCashflowUsd: 0,
      fundingCostUsd: 0,
      netPnlUsd: 0,
      netRoiPct: 0,
      netRiskReward: 0,
      isSimulation,
      feeBasisLabel,
      fundingLabel: 'FUNDING_UNAVAILABLE',
      netProfitabilityValidated: false,
    };
  }

  const grossPnlUsd =
    direction === 'LONG'
      ? qty * (exitPrice - entryPrice)
      : qty * (entryPrice - exitPrice);

  const entryNotional = qty * entryPrice;
  const exitNotional = qty * exitPrice;

  const entryFeeUsd = entryNotional * (Math.max(0, entryFeePct) / 100);
  const exitFeeUsd = exitNotional * (Math.max(0, exitFeePct) / 100);
  const totalTradingFeesUsd = entryFeeUsd + exitFeeUsd;

  // Avoid double-counting spread/slippage if already reflected in fill prices
  const spreadCostUsd = fillIncludesSpread
    ? 0
    : entryNotional * (Math.max(0, spreadPct) / 100);

  const entrySlippageUsd = fillIncludesSlippage
    ? 0
    : entryNotional * (Math.max(0, entrySlippagePct) / 100);
  const exitSlippageUsd = fillIncludesSlippage
    ? 0
    : exitNotional * (Math.max(0, exitSlippagePct) / 100);
  const totalSlippageUsd = entrySlippageUsd + exitSlippageUsd;

  const fundingUnavailable = fundingSettlement.fundingType === 'FUNDING_UNAVAILABLE';
  const fundingCashflowUsd = fundingUnavailable ? 0 : fundingSettlement.signedCashflowUsd;
  const fundingCostUsd = -fundingCashflowUsd; // positive = cost paid, negative = income received

  // Net PnL = Gross PnL - Entry Fee - Exit Fee - Spread Cost - Slippage Cost - Net Funding Cost
  const netPnlUsd =
    grossPnlUsd -
    entryFeeUsd -
    exitFeeUsd -
    spreadCostUsd -
    totalSlippageUsd -
    fundingCostUsd;

  const marginUsed = leverage > 0 ? entryNotional / leverage : entryNotional;
  const netRoiPct = marginUsed > 0 ? (netPnlUsd / marginUsed) * 100 : 0;

  const effectiveRisk = riskLossUsd && riskLossUsd > 0 ? riskLossUsd : 0;
  const netRiskReward = effectiveRisk > 0 ? Math.max(0, netPnlUsd) / effectiveRisk : 0;

  const fundingLabel: CompletePnlBreakdown['fundingLabel'] =
    fundingSettlement.fundingType === 'HISTORICAL'
      ? 'HISTORICAL'
      : fundingSettlement.fundingType === 'SETTLED_ZERO'
        ? 'SETTLED_ZERO'
        : fundingSettlement.fundingType === 'PROJECTED_ESTIMATED'
          ? 'ESTIMATED_PROJECTION'
          : 'FUNDING_UNAVAILABLE';

  const netProfitabilityValidated = !(requireFundingData && fundingUnavailable);

  return {
    grossPnlUsd: Number(grossPnlUsd.toFixed(4)),
    entryFeeUsd: Number(entryFeeUsd.toFixed(4)),
    exitFeeUsd: Number(exitFeeUsd.toFixed(4)),
    totalTradingFeesUsd: Number(totalTradingFeesUsd.toFixed(4)),
    spreadCostUsd: Number(spreadCostUsd.toFixed(4)),
    entrySlippageUsd: Number(entrySlippageUsd.toFixed(4)),
    exitSlippageUsd: Number(exitSlippageUsd.toFixed(4)),
    totalSlippageUsd: Number(totalSlippageUsd.toFixed(4)),
    fundingCashflowUsd: Number(fundingCashflowUsd.toFixed(4)),
    fundingCostUsd: Number(fundingCostUsd.toFixed(4)),
    netPnlUsd: Number(netPnlUsd.toFixed(4)),
    netRoiPct: Number(netRoiPct.toFixed(2)),
    netRiskReward: Number(netRiskReward.toFixed(2)),
    isSimulation,
    feeBasisLabel,
    fundingLabel,
    netProfitabilityValidated,
  };
}
