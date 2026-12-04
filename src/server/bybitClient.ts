import { analyzeDomMbo } from '../engines/domMbo';
import WebSocket from 'ws';
import {
  FundingRateCache,
  validateFundingDataFreshness,
} from '../core/fundingEngine';
import { calculateRelativeVolume } from '../engines/indicators';
import { logApiUsage } from './db';
import type {
  Candle,
  DataMode,
  DerivativesMetrics,
  FundingRateData,
  HistoricalFundingRecord,
  InstrumentSpec,
  MarketTicker,
  MarketType,
  OrderBookSnapshot,
  Timeframe,
  WsConnectionStatus,
  WsHealthState,
} from '../shared/types';

const RAW_BYBIT_BASE = (process.env.BYBIT_API_BASE || 'https://api.bybit.com').replace(/\/$/, '');
const RAW_BYBIT_WS_URL = process.env.BYBIT_WS_URL || 'wss://stream.bybit.com/v5/public/linear';
const ALLOW_TESTNET = process.env.BYBIT_ALLOW_TESTNET === 'true';

const BYBIT_BASE =
  !ALLOW_TESTNET && /testnet/i.test(RAW_BYBIT_BASE)
    ? 'https://api.bybit.com'
    : RAW_BYBIT_BASE;
const BYBIT_WS_URL =
  !ALLOW_TESTNET && /testnet/i.test(RAW_BYBIT_WS_URL)
    ? 'wss://stream.bybit.com/v5/public/linear'
    : RAW_BYBIT_WS_URL;

const WS_INITIAL_BACKOFF_MS = 1000;
const WS_MAX_BACKOFF_MS = 30_000;
const WS_MAX_RETRIES = 8;
const WS_HEARTBEAT_INTERVAL_MS = 20_000;
const WS_HEARTBEAT_TIMEOUT_MS = 35_000;
const WS_STABILITY_RESET_MS = 10_000;

export const PRIORITY_SYMBOLS = ['XAUUSDT', 'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT'];

export const CORE_INSTRUMENTS: InstrumentSpec[] = [
  { symbol: 'XAUUSDT', baseCoin: 'XAU', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: true, tickSize: 0.1, qtyStep: 0.001, minOrderQty: 0.001, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'BTCUSDT', baseCoin: 'BTC', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: true, tickSize: 0.1, qtyStep: 0.001, minOrderQty: 0.001, maxLeverage: 100, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'ETHUSDT', baseCoin: 'ETH', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: true, tickSize: 0.01, qtyStep: 0.01, minOrderQty: 0.01, maxLeverage: 100, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'SOLUSDT', baseCoin: 'SOL', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: true, tickSize: 0.01, qtyStep: 0.1, minOrderQty: 0.1, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'XRPUSDT', baseCoin: 'XRP', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: true, tickSize: 0.0001, qtyStep: 1, minOrderQty: 1, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'AVAXUSDT', baseCoin: 'AVAX', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.01, qtyStep: 0.1, minOrderQty: 0.1, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'LINKUSDT', baseCoin: 'LINK', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.001, qtyStep: 0.1, minOrderQty: 0.1, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'SUIUSDT', baseCoin: 'SUI', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.0001, qtyStep: 1, minOrderQty: 1, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'DOGEUSDT', baseCoin: 'DOGE', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.00001, qtyStep: 10, minOrderQty: 10, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'NEARUSDT', baseCoin: 'NEAR', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.001, qtyStep: 0.1, minOrderQty: 0.1, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'INJUSDT', baseCoin: 'INJ', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.001, qtyStep: 0.1, minOrderQty: 0.1, maxLeverage: 25, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'ARBUSDT', baseCoin: 'ARB', quoteCoin: 'USDT', category: 'linear', marketType: 'USDT_PERP', isPriority: false, tickSize: 0.0001, qtyStep: 1, minOrderQty: 1, maxLeverage: 25, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'BTCPERP', baseCoin: 'BTC', quoteCoin: 'USDC', category: 'linear', marketType: 'USDC_PERP', isPriority: false, tickSize: 0.5, qtyStep: 0.001, minOrderQty: 0.001, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
  { symbol: 'ETHPERP', baseCoin: 'ETH', quoteCoin: 'USDC', category: 'linear', marketType: 'USDC_PERP', isPriority: false, tickSize: 0.05, qtyStep: 0.01, minOrderQty: 0.01, maxLeverage: 50, fundingIntervalHours: 8, status: 'Trading' },
];

interface DemoProfile {
  basePrice: number;
  trendBias: number;
  volatility: number;
  turnover24h: number;
  fundingRate: number;
  oiChangePct: number;
  obImbalance: number;
  relVolMult: number;
}

const DEMO_PROFILES: Record<string, DemoProfile> = {
  XAUUSDT: { basePrice: 2742.5, trendBias: 1, volatility: 0.0038, turnover24h: 485_000_000, fundingRate: 0.00008, oiChangePct: 5.4, obImbalance: 28, relVolMult: 2.1 },
  BTCUSDT: { basePrice: 94280.0, trendBias: 1, volatility: 0.0052, turnover24h: 6_420_000_000, fundingRate: 0.00011, oiChangePct: 4.1, obImbalance: 22, relVolMult: 1.75 },
  ETHUSDT: { basePrice: 3318.4, trendBias: 1, volatility: 0.0061, turnover24h: 2_890_000_000, fundingRate: 0.00014, oiChangePct: 3.2, obImbalance: 16, relVolMult: 1.45 },
  SOLUSDT: { basePrice: 218.6, trendBias: 1, volatility: 0.0085, turnover24h: 1_940_000_000, fundingRate: -0.00024, oiChangePct: 6.8, obImbalance: 31, relVolMult: 2.35 },
  XRPUSDT: { basePrice: 1.842, trendBias: -1, volatility: 0.0079, turnover24h: 1_120_000_000, fundingRate: 0.00042, oiChangePct: 4.9, obImbalance: -24, relVolMult: 1.85 },
  AVAXUSDT: { basePrice: 41.25, trendBias: 0, volatility: 0.0072, turnover24h: 340_000_000, fundingRate: 0.00009, oiChangePct: 1.1, obImbalance: 4, relVolMult: 1.05 },
  LINKUSDT: { basePrice: 19.64, trendBias: 1, volatility: 0.0068, turnover24h: 410_000_000, fundingRate: 0.00012, oiChangePct: 3.7, obImbalance: 19, relVolMult: 1.58 },
  SUIUSDT: { basePrice: 3.412, trendBias: -1, volatility: 0.0094, turnover24h: 620_000_000, fundingRate: 0.00039, oiChangePct: 5.2, obImbalance: -27, relVolMult: 1.92 },
  DOGEUSDT: { basePrice: 0.3842, trendBias: 1, volatility: 0.0088, turnover24h: 980_000_000, fundingRate: 0.00021, oiChangePct: 2.9, obImbalance: 14, relVolMult: 1.4 },
  NEARUSDT: { basePrice: 6.48, trendBias: 0, volatility: 0.0075, turnover24h: 215_000_000, fundingRate: 0.00007, oiChangePct: -0.8, obImbalance: -5, relVolMult: 0.95 },
  INJUSDT: { basePrice: 28.4, trendBias: 1, volatility: 0.0082, turnover24h: 185_000_000, fundingRate: -0.00018, oiChangePct: 4.4, obImbalance: 21, relVolMult: 1.72 },
  ARBUSDT: { basePrice: 1.045, trendBias: -1, volatility: 0.0076, turnover24h: 165_000_000, fundingRate: 0.00015, oiChangePct: 1.9, obImbalance: -15, relVolMult: 1.28 },
  BTCPERP: { basePrice: 94295.0, trendBias: 1, volatility: 0.0052, turnover24h: 490_000_000, fundingRate: 0.0001, oiChangePct: 3.5, obImbalance: 18, relVolMult: 1.5 },
  ETHPERP: { basePrice: 3320.1, trendBias: 1, volatility: 0.0061, turnover24h: 245_000_000, fundingRate: 0.00012, oiChangePct: 2.8, obImbalance: 14, relVolMult: 1.35 },
};

const TF_MINUTES: Record<Timeframe, number> = {
  '1': 1,
  '3': 3,
  '5': 5,
  '15': 15,
  '60': 60,
  '240': 240,
};

function parseNullableFinite(raw: string | number | undefined | null): number | null {
  if (raw === undefined || raw === null || raw === '') return null;
  const num = Number(raw);
  return Number.isFinite(num) ? num : null;
}

export class BybitMarketClient {
  private ws: WebSocket | null = null;
  private wsGenerationId = 0;
  private wsStatus: WsConnectionStatus = 'DISCONNECTED';
  private wsConnected = false;
  private wsLastSuccessfulConnectionAt: number | null = null;
  private wsLastMsgAt: number | null = null;
  private wsReconnectCount = 0;
  private wsRetryAttempt = 0;
  private wsNextRetryDelayMs: number | null = null;
  private wsLastError: string | null = null;
  private wsHeartbeatStatus: WsHealthState['heartbeatStatus'] = 'IDLE';

  private reconnectTimer: NodeJS.Timeout | null = null;
  private pingTimer: NodeJS.Timeout | null = null;
  private watchdogTimer: NodeJS.Timeout | null = null;
  private stabilityTimer: NodeJS.Timeout | null = null;

  private liveTickers = new Map<string, MarketTicker>();
  private liveOrderBooks = new Map<string, OrderBookSnapshot>();
  private instrumentMap = new Map<string, InstrumentSpec>(
    CORE_INSTRUMENTS.map((i) => [i.symbol, i])
  );
  private fundingCache = new FundingRateCache();

  private restAvailable = false;
  private lastRestLatencyMs: number | null = null;
  private lastRestChecked = 0;
  private lastRestError: string | null = null;
  private forceDemoMode = false;

  private listeners = new Set<
    (event: { type: 'ticker'; data: MarketTicker } | { type: 'ws_health'; data: WsHealthState }) => void
  >();

  public subscribe(
    listener: (
      event: { type: 'ticker'; data: MarketTicker } | { type: 'ws_health'; data: WsHealthState }
    ) => void
  ): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  private emitWsHealth(): void {
    const state = this.getWsHealthState();
    for (const fn of this.listeners) {
      fn({ type: 'ws_health', data: state });
    }
  }

  public setForceDemoMode(demo: boolean): void {
    const changed = this.forceDemoMode !== demo;
    this.forceDemoMode = demo;
    if (changed) {
      if (demo) {
        this.stopWebSocket('Mode DEMO aktif — koneksi WebSocket live dinonaktifkan.');
      } else {
        this.wsRetryAttempt = 0;
        this.wsLastError = null;
        this.startWebSocket();
      }
    }
  }

  public getWsHealthState(): WsHealthState {
    const now = Date.now();
    const dataFreshnessMs =
      this.wsLastMsgAt !== null ? Math.max(0, now - this.wsLastMsgAt) : null;
    return {
      status: this.wsStatus,
      connected: this.wsConnected && !this.forceDemoMode,
      lastSuccessfulConnectionAt: this.wsLastSuccessfulConnectionAt,
      lastMessageAt: this.wsLastMsgAt,
      reconnectCount: this.wsReconnectCount,
      currentRetryAttempt: this.wsRetryAttempt,
      nextRetryDelayMs: this.wsNextRetryDelayMs,
      lastError: this.wsLastError,
      heartbeatStatus: this.wsHeartbeatStatus,
      dataFreshnessMs,
      generationId: this.wsGenerationId,
      subscribedCount: CORE_INSTRUMENTS.length,
    };
  }

  public getHealth() {
    return {
      bybitRest: {
        available: this.restAvailable && !this.forceDemoMode,
        mode: (this.restAvailable && !this.forceDemoMode ? 'LIVE' : 'DEMO') as DataMode,
        latencyMs: this.lastRestLatencyMs,
        lastChecked: this.lastRestChecked,
        lastError: this.lastRestError,
      },
      bybitWs: this.getWsHealthState(),
      fundingCacheCount: this.fundingCache.size(),
    };
  }

  public getInstruments(): InstrumentSpec[] {
    return Array.from(this.instrumentMap.values());
  }

  public getInstrument(symbol: string): InstrumentSpec {
    return (
      this.instrumentMap.get(symbol) ?? {
        symbol,
        baseCoin: symbol.replace(/USDT|PERP$/, ''),
        quoteCoin: symbol.endsWith('PERP') ? 'USDC' : 'USDT',
        category: 'linear',
        marketType: symbol.endsWith('PERP') ? 'USDC_PERP' : 'USDT_PERP',
        isPriority: PRIORITY_SYMBOLS.includes(symbol),
        tickSize: 0.01,
        qtyStep: 0.01,
        minOrderQty: 0.01,
        maxLeverage: 25,
        fundingIntervalHours: 8,
        status: 'Trading',
      }
    );
  }

  private async fetchWithRetry<T>(
    url: string,
    endpointLabel: string,
    retries = 2
  ): Promise<T | null> {
    if (this.forceDemoMode) return null;
    for (let attempt = 0; attempt <= retries; attempt++) {
      const start = Date.now();
      try {
        const res = await fetch(url, {
          headers: { Accept: 'application/json' },
          signal: AbortSignal.timeout(4500),
        });
        const latency = Date.now() - start;
        if (res.status === 429) {
          this.lastRestError = 'Rate limit Bybit (HTTP 429)';
          await new Promise((r) => setTimeout(r, 450 * Math.pow(2, attempt)));
          continue;
        }
        if (!res.ok) {
          this.lastRestError = `HTTP ${res.status} (${res.statusText})`;
          logApiUsage({
            provider: 'BybitV5',
            endpoint: endpointLabel,
            status: `HTTP_${res.status}`,
            latencyMs: latency,
            errorMessage: res.statusText,
          });
          return null;
        }
        const json = (await res.json()) as { retCode?: number; retMsg?: string; result?: T };
        if (json.retCode !== 0 || !json.result) {
          this.lastRestError = json.retMsg || 'Respons retCode Bybit tidak valid';
          logApiUsage({
            provider: 'BybitV5',
            endpoint: endpointLabel,
            status: 'INVALID_RET_CODE',
            latencyMs: latency,
            errorMessage: json.retMsg || 'Missing result',
          });
          return null;
        }
        this.restAvailable = true;
        this.lastRestLatencyMs = latency;
        this.lastRestChecked = Date.now();
        this.lastRestError = null;
        logApiUsage({
          provider: 'BybitV5',
          endpoint: endpointLabel,
          status: 'OK',
          latencyMs: latency,
        });
        return json.result;
      } catch (err) {
        if (attempt === retries) {
          const msg = err instanceof Error ? err.message : 'Fetch error';
          this.restAvailable = false;
          this.lastRestChecked = Date.now();
          this.lastRestError = msg;
          logApiUsage({
            provider: 'BybitV5',
            endpoint: endpointLabel,
            status: 'NETWORK_ERROR',
            latencyMs: Date.now() - start,
            errorMessage: msg,
          });
          return null;
        }
        await new Promise((r) => setTimeout(r, 250 * Math.pow(2, attempt)));
      }
    }
    return null;
  }

  public async refreshInstruments(): Promise<void> {
    type BybitInstrumentResp = {
      nextPageCursor?: string;
      list?: Array<{
        symbol: string;
        baseCoin: string;
        quoteCoin: string;
        status: string;
        fundingInterval?: number;
        priceFilter?: { tickSize?: string };
        lotSizeFilter?: { qtyStep?: string; minOrderQty?: string };
        leverageFilter?: { maxLeverage?: string };
      }>;
    };

    const activeFromExchange = new Set<string>();
    let cursor = '';

    do {
      const qs = new URLSearchParams({ category: 'linear', limit: '500' });
      if (cursor) qs.set('cursor', cursor);

      const res = await this.fetchWithRetry<BybitInstrumentResp>(
        `${BYBIT_BASE}/v5/market/instruments-info?${qs.toString()}`,
        'instruments-info',
        1
      );
      if (!res?.list || res.list.length === 0) break;

      for (const item of res.list) {
        if (item.quoteCoin !== 'USDT' && item.quoteCoin !== 'USDC') continue;
        activeFromExchange.add(item.symbol);
        const existing = this.instrumentMap.get(item.symbol);

        const marketType: MarketType = item.quoteCoin === 'USDC' ? 'USDC_PERP' : 'USDT_PERP';
        const fundingIntervalHours =
          item.fundingInterval && Number.isFinite(Number(item.fundingInterval))
            ? Math.max(1, Number(item.fundingInterval) / 60)
            : existing?.fundingIntervalHours ?? 8;

        this.instrumentMap.set(item.symbol, {
          symbol: item.symbol,
          baseCoin: item.baseCoin,
          quoteCoin: item.quoteCoin,
          category: 'linear',
          marketType,
          isPriority: PRIORITY_SYMBOLS.includes(item.symbol),
          tickSize: Number(item.priceFilter?.tickSize || existing?.tickSize || 0.01),
          qtyStep: Number(item.lotSizeFilter?.qtyStep || existing?.qtyStep || 0.01),
          minOrderQty: Number(item.lotSizeFilter?.minOrderQty || existing?.minOrderQty || 0.01),
          maxLeverage: Number(item.leverageFilter?.maxLeverage || existing?.maxLeverage || 50),
          fundingIntervalHours,
          status: item.status === 'Trading' ? 'Trading' : 'Unavailable',
        });
      }

      cursor = res.nextPageCursor?.trim() || '';
    } while (cursor);

    if (activeFromExchange.size > 0) {
      for (const [sym, spec] of this.instrumentMap.entries()) {
        if (!activeFromExchange.has(sym)) {
          this.instrumentMap.set(sym, { ...spec, status: 'Unavailable' });
        }
      }
    }
  }

  public async getTickers(): Promise<MarketTicker[]> {
    type BybitTickersResp = {
      list?: Array<{
        symbol: string;
        lastPrice: string;
        markPrice: string;
        indexPrice: string;
        price24hPcnt: string;
        highPrice24h: string;
        lowPrice24h: string;
        volume24h: string;
        turnover24h: string;
        bid1Price: string;
        ask1Price: string;
        fundingRate: string;
        nextFundingTime?: string;
        openInterest: string;
        openInterestValue: string;
      }>;
    };

    const res = await this.fetchWithRetry<BybitTickersResp>(
      `${BYBIT_BASE}/v5/market/tickers?category=linear`,
      'tickers',
      1
    );

    if (res?.list && res.list.length > 0 && !this.forceDemoMode) {
      const now = Date.now();
      const matched: MarketTicker[] = [];

      for (const raw of res.list) {
        if (!raw.symbol.endsWith('USDT') && !this.instrumentMap.has(raw.symbol)) continue;
        const spec = this.getInstrument(raw.symbol);
        const last = Number(raw.lastPrice);
        if (!Number.isFinite(last) || last <= 0) continue;

        const bid = Number(raw.bid1Price) || last;
        const ask = Number(raw.ask1Price) || last;
        const spreadPct = last > 0 ? Math.max(0.001, ((ask - bid) / last) * 100) : 0.02;

        const fundingRate = parseNullableFinite(raw.fundingRate);
        const nextFundingTime = parseNullableFinite(raw.nextFundingTime);

        const ticker: MarketTicker = {
          symbol: raw.symbol,
          category: spec.category,
          marketType: spec.marketType,
          isPriority: spec.isPriority,
          lastPrice: last,
          markPrice: Number(raw.markPrice) || last,
          indexPrice: Number(raw.indexPrice) || last,
          priceChange24hPct: Number((Number(raw.price24hPcnt) * 100).toFixed(2)),
          high24h: Number(raw.highPrice24h) || last,
          low24h: Number(raw.lowPrice24h) || last,
          volume24h: Number(raw.volume24h) || 0,
          turnover24h: Number(raw.turnover24h) || 0,
          bid1Price: bid,
          ask1Price: ask,
          spreadPct: Number(spreadPct.toFixed(4)),
          fundingRate,
          nextFundingTime: nextFundingTime && nextFundingTime > 0 ? nextFundingTime : null,
          openInterest: Number(raw.openInterest) || 0,
          openInterestValue: Number(raw.openInterestValue) || 0,
          timestamp: now,
          dataMode: 'LIVE',
        };
        this.liveTickers.set(raw.symbol, ticker);
        matched.push(ticker);
      }

      if (matched.length > 0) {
        return matched.sort(
          (a, b) => Number(b.isPriority) - Number(a.isPriority) || b.turnover24h - a.turnover24h
        );
      }
    }

    return CORE_INSTRUMENTS.map((spec) => this.buildDemoTicker(spec));
  }

  public async getScreenedSymbols(
    topN = 10,
    excludedSymbols: Set<string> = new Set()
  ): Promise<string[]> {
    const NON_CRYPTO_CONTRACTS = new Set([
      'MSTRUSDT', 'TSLAUSDT', 'NVDAUSDT', 'AAPLUSDT', 'MSFTUSDT',
      'AMZNUSDT', 'GOOGLUSDT', 'METAUSDT', 'COINUSDT', 'SPYUSDT', 'QQQUSDT',
      'SOXLUSDT', 'SOXSUSDT', 'SNDKUSDT', 'NBISUSDT', 'XAUUSDT', 'XAGUSDT',
    ]);

    // Cross-check ke pasar Spot Bybit agar 100% hanya koin kripto asli yang lolos
    const spotSymbols = new Set<string>();
    if (!this.forceDemoMode) {
      type BybitSpotResp = { list?: Array<{ symbol: string }> };
      const spotRes = await this.fetchWithRetry<BybitSpotResp>(
        `${BYBIT_BASE}/v5/market/tickers?category=spot`,
        'spot-tickers-filter',
        1
      );
      if (spotRes?.list) {
        for (const item of spotRes.list) {
          if (item.symbol?.endsWith('USDT')) {
            spotSymbols.add(item.symbol);
          }
        }
      }
    }

    const tickers = await this.getTickers();
    const validUsdt = tickers.filter((t) => {
      if (!t.symbol.endsWith('USDT')) return false;
      if (excludedSymbols.has(t.symbol) || NON_CRYPTO_CONTRACTS.has(t.symbol)) return false;

      // Jika data Spot tersedia, pastikan pair (termasuk versi 1000x seperti 1000PEPEUSDT) ada di Spot
      if (spotSymbols.size > 0) {
        const normalizedSym = t.symbol.replace(/^1000+/, '');
        if (!spotSymbols.has(t.symbol) && !spotSymbols.has(normalizedSym)) {
          return false;
        }
      }

      const spec = this.getInstrument(t.symbol);
      return spec.status === 'Trading' && t.turnover24h >= 15_000_000 && t.spreadPct <= 0.08;
    });

    // Prioritaskan koin yang sedang aktif bergerak (1.5% - 18% dalam 24j) + likuiditas tinggi
    const activeMovers = validUsdt
      .filter((t) => Math.abs(t.priceChange24hPct) >= 1.5 && Math.abs(t.priceChange24hPct) <= 18)
      .sort((a, b) => {
        const scoreA = Math.abs(a.priceChange24hPct) * Math.log10(Math.max(10, a.turnover24h));
        const scoreB = Math.abs(b.priceChange24hPct) * Math.log10(Math.max(10, b.turnover24h));
        return scoreB - scoreA;
      });

    const selected = activeMovers.slice(0, topN).map((t) => t.symbol);

    // Jika pasar sedang sangat sepi (< topN), lengkapi dari koin dengan volume terbesar
    if (selected.length < topN) {
      const byTurnover = [...validUsdt].sort((a, b) => b.turnover24h - a.turnover24h);
      for (const t of byTurnover) {
        if (selected.length >= topN) break;
        if (!selected.includes(t.symbol)) selected.push(t.symbol);
      }
    }

    return selected;
  }

  public async getFundingRateData(
    symbol: string,
    category: 'linear' | 'inverse' = 'linear',
    forceRefresh = false
  ): Promise<FundingRateData> {
    const cleanSymbol = symbol.trim().toUpperCase();
    const spec = this.getInstrument(cleanSymbol);
    const intervalHours = spec.fundingIntervalHours || 8;

    if (this.forceDemoMode) {
      return this.buildDemoFundingData(cleanSymbol, category, intervalHours);
    }

    if (!forceRefresh) {
      const cached = this.fundingCache.get(category, cleanSymbol);
      if (cached && cached.validationStatus === 'VALID') {
        return cached;
      }
    }

    return this.fundingCache.getOrFetch(category, cleanSymbol, async () => {
      const now = Date.now();
      type TickerSingleResp = {
        list?: Array<{
          symbol: string;
          fundingRate?: string;
          nextFundingTime?: string;
        }>;
      };
      type FundingHistResp = {
        list?: Array<{
          symbol: string;
          fundingRate: string;
          fundingRateTimestamp: string;
        }>;
      };

      const [tickerRes, histRes] = await Promise.all([
        this.fetchWithRetry<TickerSingleResp>(
          `${BYBIT_BASE}/v5/market/tickers?category=${category}&symbol=${encodeURIComponent(cleanSymbol)}`,
          `ticker-funding-${cleanSymbol}`,
          1
        ),
        this.fetchWithRetry<FundingHistResp>(
          `${BYBIT_BASE}/v5/market/funding/history?category=${category}&symbol=${encodeURIComponent(cleanSymbol)}&limit=50`,
          `funding-history-${cleanSymbol}`,
          1
        ),
      ]);

      const historicalRates: HistoricalFundingRecord[] = (histRes?.list ?? [])
        .map((r) => ({
          symbol: r.symbol || cleanSymbol,
          fundingRate: Number(r.fundingRate),
          fundingRateTimestamp: Number(r.fundingRateTimestamp),
        }))
        .filter(
          (r) =>
            Number.isFinite(r.fundingRate) &&
            Number.isFinite(r.fundingRateTimestamp) &&
            r.fundingRateTimestamp > 0
        )
        .sort((a, b) => a.fundingRateTimestamp - b.fundingRateTimestamp);

      const tickerItem = tickerRes?.list?.[0];
      const liveCachedTicker = this.liveTickers.get(cleanSymbol);
      const actualFundingRate =
        parseNullableFinite(tickerItem?.fundingRate) ??
        (liveCachedTicker?.dataMode === 'LIVE' ? liveCachedTicker.fundingRate : null);
      const nextFundingTimestamp =
        parseNullableFinite(tickerItem?.nextFundingTime) ??
        (liveCachedTicker?.dataMode === 'LIVE' ? liveCachedTicker.nextFundingTime : null);

      if (actualFundingRate === null) {
        if (!this.restAvailable) {
          return this.buildDemoFundingData(cleanSymbol, category, intervalHours);
        }
        return {
          symbol: cleanSymbol,
          category,
          actualFundingRate: null,
          fundingIntervalHours: intervalHours,
          nextFundingTimestamp,
          receivedTimestamp: now,
          freshnessMs: Infinity,
          dataSource: 'UNAVAILABLE',
          validationStatus: 'FUNDING_UNAVAILABLE',
          fundingType: 'CURRENT',
          historicalRates,
          errorMessage: `Funding rate aktual untuk ${cleanSymbol} gagal diambil dari Bybit V5.`,
        };
      }

      return validateFundingDataFreshness(
        {
          symbol: cleanSymbol,
          category,
          actualFundingRate,
          fundingIntervalHours: intervalHours,
          nextFundingTimestamp,
          receivedTimestamp: now,
          freshnessMs: 0,
          dataSource: 'BYBIT_V5_LIVE',
          validationStatus: 'VALID',
          fundingType: 'CURRENT',
          historicalRates,
        },
        now
      );
    });
  }

  public async getCandles(
    symbol: string,
    timeframe: Timeframe,
    limit = 160
  ): Promise<{ candles: Candle[]; dataMode: DataMode }> {
    type BybitKlineResp = {
      list?: string[][];
    };

    if (!this.forceDemoMode) {
      const res = await this.fetchWithRetry<BybitKlineResp>(
        `${BYBIT_BASE}/v5/market/kline?category=linear&symbol=${encodeURIComponent(symbol)}&interval=${timeframe}&limit=${limit}`,
        `kline-${symbol}-${timeframe}`,
        1
      );
      if (res?.list && res.list.length > 20) {
        const candles: Candle[] = res.list
          .map((row) => ({
            timestamp: Number(row[0]),
            open: Number(row[1]),
            high: Number(row[2]),
            low: Number(row[3]),
            close: Number(row[4]),
            volume: Number(row[5]),
            turnover: Number(row[6]),
          }))
          .filter((c) => Number.isFinite(c.close) && c.close > 0 && Number.isFinite(c.timestamp))
          .sort((a, b) => a.timestamp - b.timestamp);

        if (candles.length >= 20) {
          return { candles, dataMode: 'LIVE' };
        }
      }
    }

    return { candles: this.buildDemoCandles(symbol, timeframe, limit), dataMode: 'DEMO' };
  }

  public async getOrderBook(symbol: string): Promise<OrderBookSnapshot> {
    type BybitOrderBookResp = {
      b?: [string, string][];
      a?: [string, string][];
      ts?: number;
    };

    if (!this.forceDemoMode) {
      const res = await this.fetchWithRetry<BybitOrderBookResp>(
        `${BYBIT_BASE}/v5/market/orderbook?category=linear&symbol=${encodeURIComponent(symbol)}&limit=50`,
        `orderbook-${symbol}`,
        1
      );
      if (res?.b?.length && res?.a?.length) {
        const bids = res.b.map(([p, s]) => ({ price: Number(p), size: Number(s) }));
        const asks = res.a.map(([p, s]) => ({ price: Number(p), size: Number(s) }));
        const bestBid = bids[0].price;
        const bestAsk = asks[0].price;
        const mid = (bestBid + bestAsk) / 2;
        const spreadPct = mid > 0 ? ((bestAsk - bestBid) / mid) * 100 : 0.02;
        const bidSum = bids.slice(0, 12).reduce((acc, l) => acc + l.size * l.price, 0);
        const askSum = asks.slice(0, 12).reduce((acc, l) => acc + l.size * l.price, 0);
        const imbalanceRatio = askSum > 0 ? bidSum / askSum : 1;
        const imbalanceScore = ((bidSum - askSum) / Math.max(1, bidSum + askSum)) * 100;

        const snap: OrderBookSnapshot = {
          symbol,
          timestamp: res.ts || Date.now(),
          bids,
          asks,
          bestBid,
          bestAsk,
          spreadPct: Number(spreadPct.toFixed(4)),
          imbalanceRatio: Number(imbalanceRatio.toFixed(2)),
          imbalanceScore: Number(imbalanceScore.toFixed(1)),
          domMbo: analyzeDomMbo(bids, asks, mid),
        };
        this.liveOrderBooks.set(symbol, snap);
        return snap;
      }
    }

    return this.buildDemoOrderBook(symbol);
  }

  public async getDerivativesMetrics(
    symbol: string,
    ticker: MarketTicker,
    candles15m: Candle[]
  ): Promise<DerivativesMetrics> {
    const profile = DEMO_PROFILES[symbol] ?? DEMO_PROFILES.BTCUSDT;
    const nowMs = Date.now();
    const confirmed15m = candles15m.filter((c) => c.timestamp + 15 * 60_000 <= nowMs);
    const relVol = calculateRelativeVolume(
      confirmed15m.length >= 21 ? confirmed15m : candles15m,
      20
    );
    const fundingData = await this.getFundingRateData(symbol, ticker.category);

    let oiChangePct = ticker.dataMode === 'DEMO' ? profile.oiChangePct : 0;
    let longShortRatio: number | null =
      ticker.dataMode === 'LIVE'
        ? null
        : Number((1 + profile.obImbalance / 100).toFixed(2));

    if (!this.forceDemoMode && ticker.dataMode === 'LIVE') {
      type RatioResp = { list?: { buyRatio: string; sellRatio: string }[] };
      const ratioRes = await this.fetchWithRetry<RatioResp>(
        `${BYBIT_BASE}/v5/market/account-ratio?category=linear&symbol=${encodeURIComponent(symbol)}&period=1h&limit=1`,
        `ratio-${symbol}`,
        0
      );
      if (ratioRes?.list?.[0]) {
        const buy = Number(ratioRes.list[0].buyRatio);
        const sell = Number(ratioRes.list[0].sellRatio);
        if (sell > 0 && Number.isFinite(buy)) {
          longShortRatio = Number((buy / sell).toFixed(2));
        }
      }

      type OiResp = { list?: { openInterest: string }[] };
      const oiRes = await this.fetchWithRetry<OiResp>(
        `${BYBIT_BASE}/v5/market/open-interest?category=linear&symbol=${encodeURIComponent(symbol)}&intervalTime=1h&limit=24`,
        `oi-${symbol}`,
        0
      );
      if (oiRes?.list && oiRes.list.length >= 2) {
        const latestOi = Number(oiRes.list[0].openInterest);
        const oldOi = Number(oiRes.list[oiRes.list.length - 1].openInterest);
        if (oldOi > 0 && Number.isFinite(latestOi)) {
          oiChangePct = Number((((latestOi - oldOi) / oldOi) * 100).toFixed(2));
        }
      }
    }

    const activeFundingRate = fundingData.actualFundingRate ?? ticker.fundingRate;
    const estimatedLiquidationBias: DerivativesMetrics['estimatedLiquidationBias'] =
      activeFundingRate === null
        ? null
        : activeFundingRate <= -0.0002 && oiChangePct > 2
          ? 'SHORT_SQUEEZE'
          : activeFundingRate >= 0.00035 && oiChangePct > 2
            ? 'LONG_SQUEEZE'
            : 'BALANCED';

    return {
      openInterest: ticker.openInterest,
      openInterestChangePct24h: oiChangePct,
      fundingRate: activeFundingRate,
      fundingIntervalHours: fundingData.fundingIntervalHours,
      nextFundingTime: fundingData.nextFundingTimestamp ?? ticker.nextFundingTime,
      fundingStatus: fundingData.validationStatus,
      fundingData,
      longShortRatio,
      estimatedLiquidationBias,
      currentVolume: relVol.currentVolume,
      averageVolume: relVol.averageVolume,
      relativeVolume: relVol.relativeVolume,
      volumeSpikeDetected: relVol.volumeSpikeDetected,
    };
  }

  // --- Hardened WebSocket Connection Manager ---

  public startWebSocket(): void {
    if (this.forceDemoMode) {
      this.wsStatus = 'DISCONNECTED';
      this.wsConnected = false;
      this.emitWsHealth();
      return;
    }
    if (
      this.ws &&
      (this.ws.readyState === WebSocket.CONNECTING || this.ws.readyState === WebSocket.OPEN)
    ) {
      return;
    }
    this.connectSocket();
  }

  public reconnectWebSocket(): WsHealthState {
    this.wsRetryAttempt = 0;
    this.wsNextRetryDelayMs = null;
    this.wsLastError = null;
    this.cleanupActiveSocket();
    if (!this.forceDemoMode) {
      this.connectSocket();
    } else {
      this.wsStatus = 'DISCONNECTED';
      this.emitWsHealth();
    }
    return this.getWsHealthState();
  }

  public stopWebSocket(reason = 'Koneksi WebSocket dihentikan secara manual.'): WsHealthState {
    this.wsGenerationId++;
    this.cleanupActiveSocket();
    this.wsConnected = false;
    this.wsStatus = 'DISCONNECTED';
    this.wsHeartbeatStatus = 'IDLE';
    this.wsNextRetryDelayMs = null;
    this.wsLastError = reason;
    this.emitWsHealth();
    return this.getWsHealthState();
  }

  private clearWsTimers(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.pingTimer) {
      clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
    if (this.watchdogTimer) {
      clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
    if (this.stabilityTimer) {
      clearTimeout(this.stabilityTimer);
      this.stabilityTimer = null;
    }
  }

  private cleanupActiveSocket(): void {
    this.clearWsTimers();
    const existing = this.ws;
    this.ws = null;
    if (existing) {
      try {
        existing.removeAllListeners();
        if (existing.readyState === WebSocket.OPEN || existing.readyState === WebSocket.CONNECTING) {
          existing.terminate();
        }
      } catch {
        // Abaikan error saat cleanup
      }
    }
  }

  private connectSocket(): void {
    this.cleanupActiveSocket();
    const genId = ++this.wsGenerationId;
    this.wsStatus = this.wsRetryAttempt > 0 ? 'RECONNECTING' : 'CONNECTING';
    this.wsConnected = false;
    this.wsHeartbeatStatus = 'IDLE';
    this.emitWsHealth();

    try {
      const ws = new WebSocket(BYBIT_WS_URL);
      this.ws = ws;

      ws.on('open', () => {
        if (genId !== this.wsGenerationId) return;
        this.wsConnected = true;
        this.wsStatus = 'CONNECTED';
        this.wsLastSuccessfulConnectionAt = Date.now();
        this.wsLastMsgAt = Date.now();
        this.wsHeartbeatStatus = 'HEALTHY';
        this.wsNextRetryDelayMs = null;
        this.wsLastError = null;

        const args = CORE_INSTRUMENTS.slice(0, 10).map((i) => `tickers.${i.symbol}`);
        ws.send(JSON.stringify({ op: 'subscribe', args }));

        // Reset retry attempt ONLY after sustained stability
        this.stabilityTimer = setTimeout(() => {
          if (genId !== this.wsGenerationId || !this.wsConnected) return;
          this.wsRetryAttempt = 0;
          this.emitWsHealth();
        }, WS_STABILITY_RESET_MS);

        // Periodic heartbeat ping
        this.pingTimer = setInterval(() => {
          if (genId !== this.wsGenerationId) return;
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ op: 'ping' }));
          }
        }, WS_HEARTBEAT_INTERVAL_MS);

        // Heartbeat timeout watchdog
        this.watchdogTimer = setInterval(() => {
          if (genId !== this.wsGenerationId) return;
          if (
            this.wsLastMsgAt !== null &&
            Date.now() - this.wsLastMsgAt > WS_HEARTBEAT_TIMEOUT_MS
          ) {
            this.wsHeartbeatStatus = 'TIMEOUT';
            this.wsLastError = 'Timeout heartbeat WebSocket Bybit (>35 detik tanpa pesan).';
            this.emitWsHealth();
            ws.terminate();
          }
        }, 10_000);

        this.emitWsHealth();
      });

      ws.on('message', (raw) => {
        if (genId !== this.wsGenerationId) return;
        this.wsLastMsgAt = Date.now();
        this.wsHeartbeatStatus = 'HEALTHY';

        try {
          const msg = JSON.parse(raw.toString()) as {
            topic?: string;
            data?: Record<string, string>;
          };
          if (msg.topic?.startsWith('tickers.') && msg.data?.symbol) {
            const sym = msg.data.symbol;
            const existing = this.liveTickers.get(sym);
            if (existing && msg.data.lastPrice) {
              const lastPrice = Number(msg.data.lastPrice);
              if (!Number.isFinite(lastPrice) || lastPrice <= 0) return;

              const parsedFunding = parseNullableFinite(msg.data.fundingRate);
              const parsedNextFunding = parseNullableFinite(msg.data.nextFundingTime);
              const updated: MarketTicker = {
                ...existing,
                lastPrice,
                markPrice: msg.data.markPrice ? Number(msg.data.markPrice) : existing.markPrice,
                fundingRate: parsedFunding ?? existing.fundingRate,
                nextFundingTime: parsedNextFunding ?? existing.nextFundingTime,
                timestamp: Date.now(),
                dataMode: 'LIVE',
              };
              this.liveTickers.set(sym, updated);
              for (const fn of this.listeners) {
                fn({ type: 'ticker', data: updated });
              }
            }
          }
        } catch {
          // Abaikan frame WS tidak valid
        }
      });

      ws.on('close', (code) => {
        if (genId !== this.wsGenerationId) return;
        this.clearWsTimers();
        this.ws = null;
        this.wsConnected = false;
        this.wsHeartbeatStatus = 'IDLE';
        if (!this.wsLastError && code !== 1000) {
          this.wsLastError = `Koneksi WebSocket terputus (kode ${code}).`;
        }
        this.scheduleReconnect(genId);
      });

      ws.on('error', (err) => {
        if (genId !== this.wsGenerationId) return;
        this.wsConnected = false;
        this.wsLastError = err instanceof Error ? err.message : 'Galat koneksi WebSocket Bybit';
        try {
          ws.close();
        } catch {
          // ignore
        }
      });
    } catch (err) {
      if (genId !== this.wsGenerationId) return;
      this.wsConnected = false;
      this.wsLastError = err instanceof Error ? err.message : 'Gagal inisialisasi WebSocket Bybit';
      this.scheduleReconnect(genId);
    }
  }

  private scheduleReconnect(genId: number): void {
    if (genId !== this.wsGenerationId || this.reconnectTimer || this.forceDemoMode) return;

    if (this.wsRetryAttempt >= WS_MAX_RETRIES) {
      this.wsStatus = 'DEGRADED';
      this.wsNextRetryDelayMs = null;
      this.wsLastError = `Batas percobaan rekoneksi otomatis tercapai (${WS_MAX_RETRIES}x). Gunakan Rekoneksi Manual.`;
      this.emitWsHealth();
      return;
    }

    const baseDelay = Math.min(
      WS_MAX_BACKOFF_MS,
      WS_INITIAL_BACKOFF_MS * Math.pow(2, this.wsRetryAttempt)
    );
    const jitter = Math.round(baseDelay * (Math.random() * 0.25));
    const delayMs = baseDelay + jitter;

    this.wsRetryAttempt += 1;
    this.wsReconnectCount += 1;
    this.wsStatus = 'RECONNECTING';
    this.wsNextRetryDelayMs = delayMs;
    this.emitWsHealth();

    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (genId !== this.wsGenerationId || this.forceDemoMode) return;
      this.connectSocket();
    }, delayMs);
  }

  // --- Deterministic DEMO Builders ---

  private buildDemoFundingData(
    symbol: string,
    category: 'linear' | 'inverse',
    fundingIntervalHours: number
  ): FundingRateData {
    const profile = DEMO_PROFILES[symbol] ?? DEMO_PROFILES.BTCUSDT;
    const now = Date.now();
    const intervalMs = fundingIntervalHours * 3600_000;
    const nextFundingTimestamp = Math.ceil(now / intervalMs) * intervalMs;

    const historicalRates: HistoricalFundingRecord[] = [];
    for (let i = 30; i >= 1; i--) {
      const ts = nextFundingTimestamp - i * intervalMs;
      const wave = Math.sin(i * 0.45) * 0.00004;
      historicalRates.push({
        symbol,
        fundingRate: Number((profile.fundingRate + wave).toFixed(6)),
        fundingRateTimestamp: ts,
      });
    }

    return {
      symbol,
      category,
      actualFundingRate: profile.fundingRate,
      fundingIntervalHours,
      nextFundingTimestamp,
      receivedTimestamp: now,
      freshnessMs: 0,
      dataSource: 'BYBIT_V5_DEMO',
      validationStatus: 'VALID',
      fundingType: 'CURRENT',
      historicalRates,
    };
  }

  private buildDemoTicker(spec: InstrumentSpec): MarketTicker {
    const profile = DEMO_PROFILES[spec.symbol] ?? DEMO_PROFILES.BTCUSDT;
    const candles = this.buildDemoCandles(spec.symbol, '15', 96);
    const latest = candles[candles.length - 1];
    const oldest = candles[0];
    const lastPrice = latest.close;
    const changePct = oldest.close > 0 ? ((lastPrice - oldest.close) / oldest.close) * 100 : 0;
    const spreadPct = spec.isPriority ? 0.018 : 0.036;
    const halfSpread = (lastPrice * (spreadPct / 100)) / 2;
    const intervalMs = spec.fundingIntervalHours * 3600_000;
    const nextFundingTime = Math.ceil(Date.now() / intervalMs) * intervalMs;

    return {
      symbol: spec.symbol,
      category: spec.category,
      marketType: spec.marketType,
      isPriority: spec.isPriority,
      lastPrice,
      markPrice: Number((lastPrice * 1.0001).toFixed(4)),
      indexPrice: Number((lastPrice * 0.9999).toFixed(4)),
      priceChange24hPct: Number(changePct.toFixed(2)),
      high24h: Math.max(...candles.map((c) => c.high)),
      low24h: Math.min(...candles.map((c) => c.low)),
      volume24h: Math.round(profile.turnover24h / lastPrice),
      turnover24h: profile.turnover24h,
      bid1Price: Number((lastPrice - halfSpread).toFixed(4)),
      ask1Price: Number((lastPrice + halfSpread).toFixed(4)),
      spreadPct,
      fundingRate: profile.fundingRate,
      nextFundingTime,
      openInterest: Math.round((profile.turnover24h * 0.42) / lastPrice),
      openInterestValue: Math.round(profile.turnover24h * 0.42),
      timestamp: Date.now(),
      dataMode: 'DEMO',
    };
  }

  private buildDemoCandles(symbol: string, timeframe: Timeframe, limit: number): Candle[] {
    const profile = DEMO_PROFILES[symbol] ?? DEMO_PROFILES.BTCUSDT;
    const tfMinutes = TF_MINUTES[timeframe];
    const tfMs = tfMinutes * 60_000;
    const nowAligned = Math.floor(Date.now() / tfMs) * tfMs;
    const startTs = nowAligned - limit * tfMs;

    const symHash = symbol.split('').reduce((acc, ch) => acc + ch.charCodeAt(0), 0);
    const tfScale = Math.sqrt(tfMinutes / 15);
    const candles: Candle[] = [];

    let price = profile.basePrice * (1 - profile.trendBias * profile.volatility * tfScale * 8.5);

    for (let i = 0; i < limit; i++) {
      const slowWave = Math.sin((i + symHash) * 0.24) * profile.volatility * tfScale * 1.3;
      const fastWave = Math.cos((i + symHash) * 0.62) * profile.volatility * tfScale * 0.85;
      const drift = profile.trendBias * profile.volatility * tfScale * 0.16;

      const liveMicro =
        i === limit - 1 ? Math.sin(Date.now() / 15_000 + symHash) * profile.volatility * 0.25 : 0;

      const open = price;
      const pctMove = drift + slowWave * 0.32 + fastWave * 0.25 + liveMicro;
      const close = Math.max(0.0001, open * (1 + pctMove));
      const wickAmp = Math.abs(open * profile.volatility * tfScale * 0.48);
      const high = Math.max(open, close) + wickAmp * (0.6 + ((i * 7) % 5) * 0.15);
      const low = Math.min(open, close) - wickAmp * (0.6 + ((i * 3) % 5) * 0.15);

      const baseBarVol = (profile.turnover24h / 96 / Math.max(1, open)) * (tfMinutes / 15);
      const spike = i === limit - 1 ? profile.relVolMult : i % 11 === 0 ? 1.7 : 0.85 + ((i * 13) % 7) * 0.06;
      const volume = Math.max(1, Number((baseBarVol * spike).toFixed(2)));

      candles.push({
        timestamp: startTs + i * tfMs,
        open: Number(open.toFixed(5)),
        high: Number(high.toFixed(5)),
        low: Number(low.toFixed(5)),
        close: Number(close.toFixed(5)),
        volume,
        turnover: Number((volume * close).toFixed(2)),
      });
      price = close;
    }

    return candles;
  }

  private buildDemoOrderBook(symbol: string): OrderBookSnapshot {
    const profile = DEMO_PROFILES[symbol] ?? DEMO_PROFILES.BTCUSDT;
    const ticker = this.buildDemoTicker(this.getInstrument(symbol));
    const mid = ticker.lastPrice;
    const halfSpread = (mid * (ticker.spreadPct / 100)) / 2;
    const bestBid = Number((mid - halfSpread).toFixed(4));
    const bestAsk = Number((mid + halfSpread).toFixed(4));

    const bidBias = profile.obImbalance > 0 ? 1 + profile.obImbalance / 50 : 1;
    const askBias = profile.obImbalance < 0 ? 1 + Math.abs(profile.obImbalance) / 50 : 1;

    const bids = Array.from({ length: 12 }, (_, idx) => ({
      price: Number((bestBid * (1 - idx * 0.0004)).toFixed(4)),
      size: Number((((18 + idx * 4) * bidBias * 1000) / Math.max(1, mid)).toFixed(3)),
    }));
    const asks = Array.from({ length: 12 }, (_, idx) => ({
      price: Number((bestAsk * (1 + idx * 0.0004)).toFixed(4)),
      size: Number((((18 + idx * 4) * askBias * 1000) / Math.max(1, mid)).toFixed(3)),
    }));

    const bidSum = bids.reduce((a, b) => a + b.price * b.size, 0);
    const askSum = asks.reduce((a, b) => a + b.price * b.size, 0);
    const imbalanceRatio = askSum > 0 ? Number((bidSum / askSum).toFixed(2)) : 1;
    const imbalanceScore = Number((((bidSum - askSum) / Math.max(1, bidSum + askSum)) * 100).toFixed(1));

    return {
      symbol,
      timestamp: Date.now(),
      bids,
      asks,
      bestBid,
      bestAsk,
      spreadPct: ticker.spreadPct,
      imbalanceRatio,
      imbalanceScore,
      domMbo: analyzeDomMbo(bids, asks, mid),
    };
  }
}

export const bybitClient = new BybitMarketClient();
