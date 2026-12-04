import type { Timeframe } from '../../shared/types';

export const TIMEFRAME_META: Record<Timeframe, { label: string; role: string }> = {
  '240': { label: '4H Bias Makro', role: '4H — Market Bias' },
  '60': { label: '1H Tren Utama', role: '1H — Trend Confirmation' },
  '15': { label: '15M Setup Utama', role: '15M — Main Signal Setup' },
  '5': { label: '5M Validasi Setup', role: '5M — Setup Validation' },
  '3': { label: '3M Momentum', role: '3M — Momentum Confirmation' },
  '1': { label: '1M Presisi Mikro', role: '1M — Entry Timing' },
};

let signalSequence = 0;

export function nextSignalId(symbol: string, now: number): string {
  signalSequence = (signalSequence + 1) % 100_000;
  return `SIG-${symbol}-${now}-${signalSequence}`;
}

export function safeTickRound(value: number, tickSize: number): number {
  if (!Number.isFinite(value)) return 0;
  const safeTick = Number.isFinite(tickSize) && tickSize > 0 ? tickSize : 0.01;
  const dec = Math.min(12, Math.max(0, Math.ceil(-Math.log10(safeTick))));
  const rounded = Math.round(value / safeTick) * safeTick;
  return Number.isFinite(rounded) ? Number(rounded.toFixed(dec)) : 0;
}
