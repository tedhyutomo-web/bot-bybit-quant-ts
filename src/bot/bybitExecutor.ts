import { createHmac } from 'crypto';
import type { InstrumentSpec, TradingSignal } from '../shared/types';

const BYBIT_BASE = (process.env.BYBIT_API_BASE || 'https://api.bybit.com').replace(/\/$/, '');
const API_KEY = (process.env.BYBIT_API_KEY || '').trim();
const API_SECRET = (process.env.BYBIT_API_SECRET || '').trim();
const RECV_WINDOW = '10000';

export const LIVE_EXECUTION_ENABLED =
  process.env.ENABLE_LIVE_EXECUTION === 'true' && Boolean(API_KEY && API_SECRET);

export interface BybitPosition {
  symbol: string;
  side: 'Buy' | 'Sell' | 'None';
  size: number;
  avgPrice: number;
  markPrice: number;
  unrealisedPnl: number;
  stopLoss: number;
  takeProfit: number;
  trailingStop: number;
}

export interface BybitOpenOrder {
  orderId: string;
  symbol: string;
  side: 'Buy' | 'Sell';
  price: number;
  qty: number;
  reduceOnly: boolean;
}

function roundToStep(value: number, step: number): string {
  if (!Number.isFinite(value) || !Number.isFinite(step) || step <= 0) return String(value);
  const decimals = Math.max(0, Math.round(-Math.log10(step)));
  const rounded = Math.floor(value / step) * step;
  return rounded.toFixed(decimals);
}

async function signedBybitRequest<T>(
  method: 'GET' | 'POST',
  path: string,
  params: Record<string, unknown> = {}
): Promise<{ ok: boolean; retCode: number; retMsg: string; result?: T }> {
  if (!API_KEY || !API_SECRET) {
    return { ok: false, retCode: -1, retMsg: 'BYBIT_API_KEY / SECRET kosong di Secrets' };
  }

  const timestamp = Date.now().toString();
  let url = `${BYBIT_BASE}${path}`;
  let payloadStr = '';

  if (method === 'GET') {
    const qs = new URLSearchParams(
      Object.entries(params).map(([k, v]) => [k, String(v)])
    ).toString();
    payloadStr = qs;
    if (qs) url += `?${qs}`;
  } else {
    payloadStr = JSON.stringify(params);
  }

  const signBase = timestamp + API_KEY + RECV_WINDOW + payloadStr;
  const signature = createHmac('sha256', API_SECRET).update(signBase).digest('hex');

  const headers: Record<string, string> = {
    'X-BAPI-API-KEY': API_KEY,
    'X-BAPI-TIMESTAMP': timestamp,
    'X-BAPI-SIGN': signature,
    'X-BAPI-RECV-WINDOW': RECV_WINDOW,
    'X-BAPI-SIGN-TYPE': '2',
    Accept: 'application/json',
  };
  if (method === 'POST') headers['Content-Type'] = 'application/json';

  try {
    const res = await fetch(url, {
      method,
      headers,
      body: method === 'POST' ? payloadStr : undefined,
      signal: AbortSignal.timeout(10_000),
    });
    const json = (await res.json()) as { retCode?: number; retMsg?: string; result?: T };
    const retCode = json.retCode ?? -1;
    return {
      ok: retCode === 0,
      retCode,
      retMsg: json.retMsg || `HTTP ${res.status}`,
      result: json.result,
    };
  } catch (err) {
    return { ok: false, retCode: -1, retMsg: String(err) };
  }
}

export async function getOpenPositions(): Promise<BybitPosition[]> {
  if (!API_KEY || !API_SECRET) return [];
  const res = await signedBybitRequest<{ list?: Array<Record<string, string>> }>(
    'GET',
    '/v5/position/list',
    { category: 'linear', settleCoin: 'USDT' }
  );
  if (!res.ok || !res.result?.list) return [];

  return res.result.list
    .map((p) => ({
      symbol: p.symbol,
      side: (p.side as 'Buy' | 'Sell' | 'None') || 'None',
      size: Number(p.size || 0),
      avgPrice: Number(p.avgPrice || 0),
      markPrice: Number(p.markPrice || 0),
      unrealisedPnl: Number(p.unrealisedPnl || 0),
      stopLoss: Number(p.stopLoss || 0),
      takeProfit: Number(p.takeProfit || 0),
      trailingStop: Number(p.trailingStop || 0),
    }))
    .filter((p) => p.size > 0 && p.side !== 'None');
}

export async function getOpenOrders(): Promise<BybitOpenOrder[]> {
  if (!API_KEY || !API_SECRET) return [];
  const res = await signedBybitRequest<{ list?: Array<Record<string, unknown>> }>(
    'GET',
    '/v5/order/realtime',
    { category: 'linear', settleCoin: 'USDT' }
  );
  if (!res.ok || !res.result?.list) return [];

  return res.result.list.map((o) => ({
    orderId: String(o.orderId),
    symbol: String(o.symbol),
    side: o.side as 'Buy' | 'Sell',
    price: Number(o.price || 0),
    qty: Number(o.qty || 0),
    reduceOnly: Boolean(o.reduceOnly),
  }));
}

export async function placeLimitMakerEntry(
  signal: TradingSignal,
  instrument: InstrumentSpec
): Promise<string> {
  const side = signal.direction === 'LONG' ? 'Buy' : 'Sell';
  const qtyNum = Math.max(signal.positionQty, instrument.minOrderQty);
  const qtyStr = roundToStep(qtyNum, instrument.qtyStep);
  const entryStr = roundToStep(signal.entryPrice, instrument.tickSize);
  const slStr = roundToStep(signal.stopLoss, instrument.tickSize);
  const tp1Str = roundToStep(signal.takeProfit1, instrument.tickSize);
  const lev = Math.min(signal.recommendedLeverage, instrument.maxLeverage);

  if (!LIVE_EXECUTION_ENABLED) {
    return `🧪 [DRY-RUN] Siap pasang Limit Maker ${side} ${signal.pair} | Qty: ${qtyStr} | Entry: ${entryStr} | SL: ${slStr} | TP1: ${tp1Str} | Lev: ${lev}x`;
  }

  // 1. Set Leverage (abaikan kode 110043 jika leverage sudah sama)
  await signedBybitRequest('POST', '/v5/position/set-leverage', {
    category: 'linear',
    symbol: signal.pair,
    buyLeverage: String(lev),
    sellLeverage: String(lev),
  });

  // 2. Pasang Limit Maker (PostOnly = fee 0.02%) + SL & TP1 (100% jual di TP1)
  const orderRes = await signedBybitRequest<{ orderId?: string }>('POST', '/v5/order/create', {
    category: 'linear',
    symbol: signal.pair,
    side,
    orderType: 'Limit',
    qty: qtyStr,
    price: entryStr,
    timeInForce: 'PostOnly',
    stopLoss: slStr,
    takeProfit: tp1Str,
    tpslMode: 'Full',
  });

  if (orderRes.ok) {
    return `🚀 [LIVE ORDER #${orderRes.result?.orderId}] Limit Maker ${side} ${signal.pair} @ ${entryStr} (Qty: ${qtyStr}, SL: ${slStr}, TP1: ${tp1Str})`;
  }
  return `⚠️ [ORDER GAGAL] ${signal.pair}: ${orderRes.retMsg} (code ${orderRes.retCode})`;
}

export async function manageActivePositions(
  positions: BybitPosition[],
  getInstrument: (sym: string) => InstrumentSpec
): Promise<string[]> {
  const logs: string[] = [];

  for (const pos of positions) {
    if (pos.avgPrice <= 0 || pos.markPrice <= 0) continue;
    const isLong = pos.side === 'Buy';
    const pnlPct = isLong
      ? ((pos.markPrice - pos.avgPrice) / pos.avgPrice) * 100
      : ((pos.avgPrice - pos.markPrice) / pos.avgPrice) * 100;

    const spec = getInstrument(pos.symbol);

    // Aktifkan Native Trailing Stop Bybit (0.30%) + geser SL ke Break-Even (+0.15%) saat profit >= +0.70%
    if (pnlPct >= 0.7 && pos.trailingStop === 0) {
      const trailingDist = roundToStep(pos.markPrice * 0.003, spec.tickSize);
      const bePrice = roundToStep(
        isLong ? pos.avgPrice * 1.0015 : pos.avgPrice * 0.9985,
        spec.tickSize
      );

      if (!LIVE_EXECUTION_ENABLED) {
        logs.push(
          `🧪 [DRY-RUN TRAILING] ${pos.symbol} (+${pnlPct.toFixed(2)}%) -> Aktifkan Trailing ${trailingDist} & SL+ ${bePrice}`
        );
        continue;
      }

      const res = await signedBybitRequest('POST', '/v5/position/trading-stop', {
        category: 'linear',
        symbol: pos.symbol,
        positionIdx: 0,
        stopLoss: bePrice,
        trailingStop: trailingDist,
        tpslMode: 'Full',
      });

      logs.push(
        res.ok
          ? `🛡️ [TRAILING AKTIF] ${pos.symbol} (+${pnlPct.toFixed(2)}%) -> SL+ ${bePrice} & Trailing ${trailingDist}`
          : `⚠️ [TRAILING GAGAL] ${pos.symbol}: ${res.retMsg}`
      );
    } else {
      logs.push(
        `📌 [POSISI AKTIF] ${pos.symbol} ${pos.side} | Qty: ${pos.size} | PnL: ${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}% ($${pos.unrealisedPnl.toFixed(2)})`
      );
    }
  }

  return logs;
}
