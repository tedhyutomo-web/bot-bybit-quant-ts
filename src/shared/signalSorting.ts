import type { MarketScannerItem, SignalStatus, TradingSignal } from './types';

export type SignalSortCriterion = 'Highest Confidence' | 'Net R:R' | 'Setup Recency';
export type SortDirection = 'desc' | 'asc';

export const SIGNAL_SORT_OPTIONS: {
  value: SignalSortCriterion;
  label: string;
  description: string;
}[] = [
  {
    value: 'Highest Confidence',
    label: 'Highest Confidence',
    description: 'Skor keyakinan kuantitatif (0–100)',
  },
  {
    value: 'Net R:R',
    label: 'Net R:R',
    description: 'Blended Net Risk:Reward setelah seluruh biaya',
  },
  {
    value: 'Setup Recency',
    label: 'Setup Recency',
    description: 'Waktu setup terbaru (WITA)',
  },
];

export function getSignalNetRr(sig: TradingSignal): number {
  const blended = sig.riskValidation?.blendedNetRiskReward;
  if (typeof blended === 'number' && Number.isFinite(blended) && blended > 0) {
    return blended;
  }
  const net = sig.netRiskRewardRatio;
  return typeof net === 'number' && Number.isFinite(net) ? net : 0;
}

function getActionablePriority(status: SignalStatus): number {
  if (status === 'ENTRY_READY') return 3;
  if (status === 'WAITING_ENTRY' || status === 'ACTIVE_SETUP') return 2;
  if (status === 'TP1_HIT' || status === 'TP2_HIT' || status === 'TP3_HIT') return 1;
  return 0;
}

export function sortSignalsByCriterion(
  signals: TradingSignal[],
  criterion: SignalSortCriterion,
  direction: SortDirection = 'desc'
): TradingSignal[] {
  const dir = direction === 'asc' ? 1 : -1;
  return [...signals].sort((a, b) => {
    const valA =
      criterion === 'Highest Confidence'
        ? a.confidenceScore
        : criterion === 'Net R:R'
          ? getSignalNetRr(a)
          : a.signalCreatedAt;
    const valB =
      criterion === 'Highest Confidence'
        ? b.confidenceScore
        : criterion === 'Net R:R'
          ? getSignalNetRr(b)
          : b.signalCreatedAt;

    if (valA !== valB) {
      return (valA - valB) * dir;
    }

    const prioDiff = getActionablePriority(b.status) - getActionablePriority(a.status);
    if (prioDiff !== 0) return prioDiff;
    if (b.confidenceScore !== a.confidenceScore) return b.confidenceScore - a.confidenceScore;
    const rrDiff = getSignalNetRr(b) - getSignalNetRr(a);
    if (rrDiff !== 0) return rrDiff;
    if (b.signalCreatedAt !== a.signalCreatedAt) return b.signalCreatedAt - a.signalCreatedAt;
    return a.pair.localeCompare(b.pair);
  });
}

export function sortScannerItemsByCriterion(
  items: MarketScannerItem[],
  signalByPair: ReadonlyMap<string, TradingSignal>,
  criterion: SignalSortCriterion,
  direction: SortDirection = 'desc'
): MarketScannerItem[] {
  const dir = direction === 'asc' ? 1 : -1;

  const getValue = (item: MarketScannerItem): number | null => {
    const sig = signalByPair.get(item.symbol);
    if (criterion === 'Highest Confidence') {
      if (sig) return sig.confidenceScore;
      return typeof item.opportunityScore === 'number' && Number.isFinite(item.opportunityScore)
        ? item.opportunityScore
        : null;
    }
    if (criterion === 'Net R:R') {
      return sig ? getSignalNetRr(sig) : null;
    }
    return sig ? sig.signalCreatedAt : item.timestamp;
  };

  return [...items].sort((a, b) => {
    const valA = getValue(a);
    const valB = getValue(b);

    if (valA === null && valB === null) {
      return (b.opportunityScore ?? -1) - (a.opportunityScore ?? -1) || a.symbol.localeCompare(b.symbol);
    }
    if (valA === null) return 1;
    if (valB === null) return -1;

    if (valA !== valB) {
      return (valA - valB) * dir;
    }

    const sigA = signalByPair.get(a.symbol);
    const sigB = signalByPair.get(b.symbol);
    const confA = sigA?.confidenceScore ?? a.opportunityScore ?? -1;
    const confB = sigB?.confidenceScore ?? b.opportunityScore ?? -1;
    if (confB !== confA) return confB - confA;
    const rrA = sigA ? getSignalNetRr(sigA) : -1;
    const rrB = sigB ? getSignalNetRr(sigB) : -1;
    if (rrB !== rrA) return rrB - rrA;
    return a.symbol.localeCompare(b.symbol);
  });
}
