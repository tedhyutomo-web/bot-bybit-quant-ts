import type { DataMode, Timeframe } from './market';
import type { SignalWeights } from './signal';
import type { CopyTraderFilterConfig } from './trading';

export interface MarketNewsItem {
  id: string;
  title: string;
  source: string;
  publishedAt: number;
  publishedAtWib: string;
  relatedAssets: string[];
  relevance: 'HIGH' | 'MEDIUM' | 'LOW';
  sentiment: 'BULLISH' | 'BEARISH' | 'NEUTRAL';
  summary: string;
}

export interface TokenUnlockItem {
  id: string;
  asset: string;
  symbol: string;
  unlockDateWib: string;
  unlockAmountUsd: number;
  circulatingSupplyPct: number;
  riskLevel: 'HIGH' | 'MEDIUM' | 'LOW';
}

export interface MarketIntelligenceData {
  timestamp: number;
  fearGreedIndex: number;
  fearGreedLabel: 'Extreme Fear' | 'Fear' | 'Neutral' | 'Greed' | 'Extreme Greed';
  btcDominancePct: number;
  globalFundingAvgPct: number | null;
  totalOpenInterestUsd: number;
  news: MarketNewsItem[];
  tokenUnlocks: TokenUnlockItem[];
  fundamentalAlerts: {
    id: string;
    severity: 'HIGH' | 'MEDIUM' | 'LOW';
    asset: string;
    title: string;
    detail: string;
    timestampWib: string;
  }[];
}

export interface AppSettings {
  dataMode: 'AUTO' | 'DEMO';
  weights: SignalWeights;
  copyTraderFilters: CopyTraderFilterConfig;
  browserNotificationsEnabled: boolean;
  preferredTimeframe: Timeframe;
  mtfTimeframes?: Timeframe[];
  timezone: 'Asia/Makassar';
  autoScanEnabled: boolean; // default false (manual scanning)
}

export type WsConnectionStatus =
  | 'CONNECTING'
  | 'CONNECTED'
  | 'RECONNECTING'
  | 'DEGRADED'
  | 'DISCONNECTED'
  | 'ERROR';

export interface WsHealthState {
  status: WsConnectionStatus;
  connected: boolean;
  lastSuccessfulConnectionAt: number | null;
  lastMessageAt: number | null;
  reconnectCount: number;
  currentRetryAttempt: number;
  nextRetryDelayMs: number | null;
  lastError: string | null;
  heartbeatStatus: 'HEALTHY' | 'TIMEOUT' | 'IDLE';
  dataFreshnessMs: number | null;
  generationId: number;
  subscribedCount: number;
}

export interface ProviderHealth {
  bybitRest: {
    available: boolean;
    mode: DataMode;
    latencyMs: number | null;
    lastChecked: number;
    lastError: string | null;
    lastCandleTimestamp: number | null;
    lastCandleTimestampWib: string | null;
  };
  bybitWs: WsHealthState;
  fundingCacheCount: number;
  tradingViewMcp: { configured: boolean; fallbackActive: boolean };
  copyTraderAdapter: { configured: boolean; fallbackActive: boolean };
}

export interface AlertLog {
  id: string;
  signalId: string;
  pair: string;
  eventType:
    | 'SCANNER_DETECTED'
    | 'ENTRY_READY'
    | 'MISSED_ENTRY'
    | 'TP1_HIT'
    | 'TP2_HIT'
    | 'TP3_HIT'
    | 'SL_HIT'
    | 'INVALIDATED'
    | 'EXPIRED';
  message: string;
  timestamp: number;
  timestampWib: string;
  read: boolean;
}
