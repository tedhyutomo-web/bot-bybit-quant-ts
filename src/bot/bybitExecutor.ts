import { createHmac } from 'crypto';
import type { InstrumentSpec, MarketTicker, TradingSignal } from '../shared/types';

const BYBIT_BASE = (process.env.BYBIT_API_BASE || 'https://api.bybit.com').replace(/\/$/, '');
const API_KEY = (process.env.BYBIT_API_KEY || '').trim();
const API_SECRET = (process.env.BYBIT_API_SECRET || '').trim();
const RECV_WINDOW = '10000';
const MIN_ORDER_VALUE_USDT = 6.0; // Minimal $6 USDT agar lega di atas syarat $5 Bybit
const MAX_SAFE_LEVERAGE = 10; // Pengaman atas agar koin mahal tidak lompat ke 50x-100x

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
  createdTime: number;
  updatedTime: number;
}

export interface BybitOpenOrder {
  orderId: string;
  symbol: string;
  side: 'Buy' | 'Sell';
  price: number;
  qty: number;
  reduceOnly: boolean;
  createdTime: number;
}

export interface WalletBalance {
  equityUsdt: number;
  availableUsdt: number;
}

export interface CoinStat {
  symbol: string;
  wins: number;
  losses: number;
  winRatePct: number;
  netPnlUsdt: number;
}

export interface ClosedTradeRecord {
  tradeId: string;
  timestampMs: number;
  symbol: string;
  side: string;
  status: 'TP' | 'SL' | 'BE';
  entryPrice: number;
  exitPrice: number;
  qty: number;
  closedPnl: number;
}

export interface PerformanceStats {
  totalTrades: number;
  wins: number;
  losses: number;
  winRatePct: number;
  avgWinUsdt: number;
  avgLossUsdt: number;
  realizedPnlUsdt: number;
  surplusUsdt: number;
  surplusPct: number;
  byCoin: CoinStat[];
  recentTrades: ClosedTradeRecord[];
  consecutiveLosses: number;
  halfSizeActive: boolean;
  coolingOffActive: boolean;
  coolingOffHoursLeft: number;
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

export async function getUsdtBalance(fallbackUsdt = 11.7): Promise<WalletBalance> {
  if (!API_KEY || !API_SECRET) return { equityUsdt: fallbackUsdt, availableUsdt: fallbackUsdt };
  const res = await signedBybitRequest<{
    list?: Array<{
      totalAvailableBalance?: string;
      coin?: Array<{ coin?: string; equity?: string; walletBalance?: string }>;
    }>;
  }>('GET', '/v5/account/wallet-balance', { accountType: 'UNIFIED', coin: 'USDT' });

  if (!res.ok || !res.result?.list?.[0]) {
    return { equityUsdt: fallbackUsdt, availableUsdt: fallbackUsdt };
  }

  const acct = res.result.list[0];
  const usdtCoin = acct.coin?.find((c) => c.coin === 'USDT');
  const equityUsdt = Number(usdtCoin?.equity || usdtCoin?.walletBalance || fallbackUsdt);
  const availableUsdt = Number(acct.totalAvailableBalance || equityUsdt);

  return {
    equityUsdt: Number.isFinite(equityUsdt) && equityUsdt > 0 ? equityUsdt : fallbackUsdt,
    availableUsdt: Number.isFinite(availableUsdt) && availableUsdt >= 0 ? availableUsdt : fallbackUsdt,
  };
}

export async function getCoinCooldowns(cooldownHours = 8) {
  const cooldownMap = new Map<string, number>();
  if (!API_KEY || !API_SECRET) return cooldownMap;

  const res = await signedBybitRequest<{
    list?: Array<{ symbol?: string; closedPnl?: string; updatedTime?: string }>;
  }>('GET', '/v5/position/closed-pnl', { category: 'linear', limit: 50 });

  const list = res.ok && res.result?.list ? res.result.list : [];
  const seenSymbols = new Set<string>();
  const now = Date.now();
  const cooldownMs = cooldownHours * 3_600_000;

  for (const item of list) {
    const sym = item.symbol;
    if (!sym || seenSymbols.has(sym)) continue;
    seenSymbols.add(sym); // Hanya cek transaksi terakhir dari masing-masing koin

    const pnl = Number(item.closedPnl || 0);
    const updatedTime = Number(item.updatedTime || 0);
    if (pnl < 0 && updatedTime > 0 && now - updatedTime < cooldownMs) {
      const hoursLeft = (cooldownMs - (now - updatedTime)) / 3_600_000;
      cooldownMap.set(sym, hoursLeft);
    }
  }

  return cooldownMap;
}

export async function getPerformanceStats(
  initialCapitalUsdt: number,
  currentEquityUsdt: number
): Promise<PerformanceStats> {
  const surplusUsdt = currentEquityUsdt - initialCapitalUsdt;
  const surplusPct = initialCapitalUsdt > 0 ? (surplusUsdt / initialCapitalUsdt) * 100 : 0;

  if (!API_KEY || !API_SECRET) {
    return {
      totalTrades: 0,
      wins: 0,
      losses: 0,
      winRatePct: 0,
      avgWinUsdt: 0,
      avgLossUsdt: 0,
      realizedPnlUsdt: 0,
      surplusUsdt,
      surplusPct,
      byCoin: [],
      recentTrades: [],
      consecutiveLosses: 0,
      halfSizeActive: false,
      coolingOffActive: false,
      coolingOffHoursLeft: 0,
    };
  }

  const res = await signedBybitRequest<{
    list?: Array<{
      orderId?: string;
      symbol?: string;
      side?: string;
      qty?: string;
      closedSize?: string;
      avgEntryPrice?: string;
      avgExitPrice?: string;
      closedPnl?: string;
      updatedTime?: string;
      createdTime?: string;
    }>;
  }>('GET', '/v5/position/closed-pnl', { category: 'linear', limit: 50 });

  const list = res.ok && res.result?.list ? res.result.list : [];

  let consecutiveLosses = 0;
  for (const item of list) {
    if (Number(item.closedPnl || 0) < 0) consecutiveLosses++;
    else break;
  }

  const coolingOffActive = false;
  const coolingOffHoursLeft = 0;
  const halfSizeActive = consecutiveLosses === 2;

  let wins = 0;
  let losses = 0;
  let sumWin = 0;
  let sumLoss = 0;
  let realizedPnlUsdt = 0;
  const coinMap = new Map<string, { wins: number; losses: number; netPnlUsdt: number }>();
  const recentTrades: ClosedTradeRecord[] = [];

  for (const item of list) {
    const sym = item.symbol || 'UNKNOWN';
    const pnl = Number(item.closedPnl || 0);
    const ts = Number(item.updatedTime || item.createdTime || Date.now());
    realizedPnlUsdt += pnl;

    // Di Bybit closed-pnl, side 'Sell' berarti menutup posisi LONG, 'Buy' menutup SHORT
    const arah = item.side === 'Sell' ? 'LONG' : item.side === 'Buy' ? 'SHORT' : item.side || '';
    const tradeId = item.orderId || `${sym}_${ts}_${pnl.toFixed(4)}`;

    recentTrades.push({
      tradeId,
      timestampMs: ts,
      symbol: sym,
      side: arah,
      status: pnl > 0 ? 'TP' : pnl < 0 ? 'SL' : 'BE',
      entryPrice: Number(item.avgEntryPrice || 0),
      exitPrice: Number(item.avgExitPrice || 0),
      qty: Number(item.closedSize || item.qty || 0),
      closedPnl: pnl,
    });

    const entry = coinMap.get(sym) || { wins: 0, losses: 0, netPnlUsdt: 0 };
    entry.netPnlUsdt += pnl;
    if (pnl > 0) {
      wins++;
      sumWin += pnl;
      entry.wins++;
    } else {
      losses++;
      sumLoss += pnl;
      entry.losses++;
    }
    coinMap.set(sym, entry);
  }

  // Balik urutan agar yang terlama dicatat lebih dulu (kronologis dari atas ke bawah di Sheets)
  recentTrades.reverse();

  const totalTrades = list.length;
  const winRatePct = totalTrades > 0 ? (wins / totalTrades) * 100 : 0;
  const byCoin: CoinStat[] = Array.from(coinMap.entries()).map(([symbol, st]) => ({
    symbol,
    wins: st.wins,
    losses: st.losses,
    winRatePct: st.wins + st.losses > 0 ? (st.wins / (st.wins + st.losses)) * 100 : 0,
    netPnlUsdt: st.netPnlUsdt,
  }));

  return {
    totalTrades,
    wins,
    losses,
    winRatePct,
    avgWinUsdt: wins > 0 ? sumWin / wins : 0,
    avgLossUsdt: losses > 0 ? sumLoss / losses : 0,
    realizedPnlUsdt,
    surplusUsdt,
    surplusPct,
    byCoin,
    recentTrades,
    consecutiveLosses,
    halfSizeActive,
    coolingOffActive,
    coolingOffHoursLeft,
  };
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
      createdTime: Number(p.createdTime || 0),
      updatedTime: Number(p.updatedTime || 0),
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
    createdTime: Number(o.createdTime || 0),
  }));
}

export async function cancelStaleOpenOrders(
  openOrders: BybitOpenOrder[],
  tickers: MarketTicker[],
  maxAgeMin = 30,
  maxDriftPct = 0.006
): Promise<{ logs: string[]; cancelledIds: Set<string> }> {
  const logs: string[] = [];
  const cancelledIds = new Set<string>();
  const now = Date.now();

  for (const o of openOrders) {
    if (o.reduceOnly) continue; // Jangan pernah batalkan order TP/SL
    const ageMin = o.createdTime > 0 ? (now - o.createdTime) / 60_000 : 0;
    const ticker = tickers.find((t) => t.symbol === o.symbol);
    const livePrice = ticker?.lastPrice || 0;

    const driftPct =
      livePrice > 0 && o.price > 0
        ? o.side === 'Buy'
          ? (livePrice - o.price) / o.price
          : (o.price - livePrice) / o.price
        : 0;

    if (ageMin >= maxAgeMin || driftPct >= maxDriftPct) {
      const reason =
        ageMin >= maxAgeMin
          ? `Timeout ${ageMin.toFixed(0)}m >= ${maxAgeMin}m`
          : `Drift +${(driftPct * 100).toFixed(2)}% >= ${(maxDriftPct * 100).toFixed(2)}%`;

      if (!LIVE_EXECUTION_ENABLED) {
        logs.push(`🧪 [DRY-RUN CANCEL] ${o.symbol} #${o.orderId} (${reason})`);
        cancelledIds.add(o.orderId);
        continue;
      }

      const res = await signedBybitRequest('POST', '/v5/order/cancel', {
        category: 'linear',
        symbol: o.symbol,
        orderId: o.orderId,
      });

      if (res.ok) {
        cancelledIds.add(o.orderId);
        logs.push(`🧹 [ORDER BATAL OTOMATIS] ${o.symbol} #${o.orderId} dibatalkan (${reason})`);
      } else {
        logs.push(`⚠️ [GAGAL BATAL ORDER] ${o.symbol} #${o.orderId}: ${res.retMsg}`);
      }
    }
  }

  return { logs, cancelledIds };
}

export async function cancelOrderById(symbol: string, orderId: string): Promise<boolean> {
  if (!LIVE_EXECUTION_ENABLED) return true;
  const res = await signedBybitRequest('POST', '/v5/order/cancel', {
    category: 'linear',
    symbol,
    orderId,
  });
  return res.ok;
}

async function getFreshLastPrice(symbol: string, fallbackPrice: number): Promise<number> {
  try {
    const url = `${BYBIT_BASE}/v5/market/tickers?category=linear&symbol=${symbol}`;
    const res = await fetch(url, { signal: AbortSignal.timeout(5_000) });
    const json = (await res.json()) as {
      retCode?: number;
      result?: { list?: Array<{ lastPrice?: string }> };
    };
    const fresh = Number(json.result?.list?.[0]?.lastPrice || 0);
    return fresh > 0 ? fresh : fallbackPrice;
  } catch {
    return fallbackPrice;
  }
}

export async function placeLimitMakerEntry(
  signal: TradingSignal,
  instrument: InstrumentSpec,
  equityUsdt: number,
  availableUsdt: number,
  halfSize = false,
  livePrice = 0
): Promise<string> {
  const side = signal.direction === 'LONG' ? 'Buy' : 'Sell';

  // 0. Anti-Instant-Cancel PostOnly: tarik harga live segar 1ms sebelum kirim order (minimal 2 tick aman dari harga live)
  const freshLivePrice = await getFreshLastPrice(signal.pair, livePrice);
  let safeEntryPrice = signal.entryPrice;
  if (freshLivePrice > 0 && instrument.tickSize > 0) {
    const buffer = instrument.tickSize * 2;
    if (signal.direction === 'LONG' && safeEntryPrice >= freshLivePrice) {
      safeEntryPrice = freshLivePrice - buffer;
    } else if (signal.direction === 'SHORT' && safeEntryPrice <= freshLivePrice) {
      safeEntryPrice = freshLivePrice + buffer;
    }
  }

  // Pastikan harga yang digeser tidak menabrak SL atau TP1
  const validBracket =
    signal.direction === 'LONG'
      ? safeEntryPrice > signal.stopLoss && safeEntryPrice < signal.takeProfit1
      : safeEntryPrice < signal.stopLoss && safeEntryPrice > signal.takeProfit1;
  if (!validBracket) {
    return `⏭️ [SKIP POSTONLY] ${signal.pair} harga live terlalu dekat dengan SL/TP1`;
  }

  // 1. Jatah margin sesuai skor (40% Excellent, 25% Very Good, dibagi 2 jika CB Half-Size)
  const baseAllocPct = signal.confidenceScore >= 90 ? 0.4 : 0.25;
  const allocPct = halfSize ? baseAllocPct * 0.5 : baseAllocPct;
  const targetMarginUsdt = Math.min(equityUsdt * allocPct, availableUsdt * 0.9);

  // 2. Nilai posisi minimal yang sah di Bybit (mana lebih besar: $6 atau minOrderQty * harga)
  const decimals = Math.max(0, Math.round(-Math.log10(instrument.qtyStep)));
  const minQtyByUsd =
    Math.ceil(MIN_ORDER_VALUE_USDT / safeEntryPrice / instrument.qtyStep) * instrument.qtyStep;
  const minRequiredQty = Math.max(instrument.minOrderQty, minQtyByUsd);
  const minRequiredNotional = minRequiredQty * safeEntryPrice;

  // 3. Ambil leverage terendah yang sanggup membuka posisi minimal menggunakan jatah margin tersebut
  const rawMinLev = targetMarginUsdt > 0 ? Math.ceil(minRequiredNotional / targetMarginUsdt) : 1;
  const lev = Math.max(1, Math.min(rawMinLev, instrument.maxLeverage, MAX_SAFE_LEVERAGE));

  // 4. Hitung kuantitas final & pastikan saldo tersedia mencukupi
  const targetNotionalUsdt = Math.max(minRequiredNotional, targetMarginUsdt * lev);
  let qtyNum =
    Math.floor(targetNotionalUsdt / safeEntryPrice / instrument.qtyStep) * instrument.qtyStep;
  qtyNum = Math.max(qtyNum, minRequiredQty);

  const actualNotional = qtyNum * safeEntryPrice;
  const requiredMargin = actualNotional / lev;
  if (requiredMargin > availableUsdt * 0.95) {
    return `⏭️ [SKIP MODAL KURANG] ${signal.pair} butuh margin ~$${requiredMargin.toFixed(2)} (Lev ${lev}x), tersedia $${availableUsdt.toFixed(2)}`;
  }

  const qtyStr = qtyNum.toFixed(decimals);
  const notionalEst = actualNotional.toFixed(2);
  const entryStr = roundToStep(safeEntryPrice, instrument.tickSize);
  const slStr = roundToStep(signal.stopLoss, instrument.tickSize);
  const tpStr = roundToStep(signal.takeProfit1, instrument.tickSize);

  if (!LIVE_EXECUTION_ENABLED) {
    return `🧪 [DRY-RUN] Limit GTC ${side} ${signal.pair} | Qty: ${qtyStr} (~$${notionalEst}) | Entry: ${entryStr} | SL: ${slStr} | TP1: ${tpStr} | Lev: ${lev}x`;
  }

  await signedBybitRequest('POST', '/v5/account/set-margin-mode', {
    setMarginMode: 'ISOLATED_MARGIN',
  });

  await signedBybitRequest('POST', '/v5/position/set-leverage', {
    category: 'linear',
    symbol: signal.pair,
    buyLeverage: String(lev),
    sellLeverage: String(lev),
  });

  const orderRes = await signedBybitRequest<{ orderId?: string }>('POST', '/v5/order/create', {
    category: 'linear',
    symbol: signal.pair,
    side,
    orderType: 'Limit',
    qty: qtyStr,
    price: entryStr,
    timeInForce: 'PostOnly',
    stopLoss: slStr,
    takeProfit: tpStr,
    tpslMode: 'Full',
  });

  if (orderRes.ok) {
    return `🚀 [LIVE ORDER #${orderRes.result?.orderId}] Limit PostOnly (Maker) ${side} ${signal.pair} @ ${entryStr} (Qty: ${qtyStr} / ~$${notionalEst}, Lev: ${lev}x, SL: ${slStr}, TP1: ${tpStr})`;
  }
  return `⚠️ [ORDER GAGAL] ${signal.pair}: ${orderRes.retMsg} (code ${orderRes.retCode})`;
}

async function getPeakPriceSinceEntry(
  symbol: string,
  isLong: boolean,
  createdTimeMs: number,
  currentMarkPrice: number
): Promise<number> {
  if (createdTimeMs <= 0) return currentMarkPrice;
  try {
    const url = `${BYBIT_BASE}/v5/market/kline?category=linear&symbol=${symbol}&interval=5&limit=120`;
    const res = await fetch(url, { signal: AbortSignal.timeout(8_000) });
    const json = (await res.json()) as { retCode?: number; result?: { list?: string[][] } };
    const list = json.retCode === 0 && json.result?.list ? json.result.list : [];

    let peak = currentMarkPrice;
    for (const k of list) {
      const startTime = Number(k[0] || 0);
      if (startTime < createdTimeMs) continue; // Abaikan candle sebelum posisi dibuka
      const high = Number(k[2] || 0);
      const low = Number(k[3] || 0);
      if (isLong && high > peak) peak = high;
      if (!isLong && low > 0 && low < peak) peak = low;
    }
    return peak;
  } catch {
    return currentMarkPrice;
  }
}

export async function manageActivePositions(
  positions: BybitPosition[],
  getTickSize?: (symbol: string) => number
): Promise<{ logs: string[]; hasAction: boolean }> {
  const logs: string[] = [];
  let hasAction = false;

  for (const pos of positions) {
    if (pos.avgPrice <= 0 || pos.markPrice <= 0) continue;
    const isLong = pos.side === 'Buy';
    const pnlPct = isLong
      ? ((pos.markPrice - pos.avgPrice) / pos.avgPrice) * 100
      : ((pos.avgPrice - pos.markPrice) / pos.avgPrice) * 100;

    logs.push(
      `📌 [POSISI AKTIF] ${pos.symbol} ${pos.side} | Qty: ${pos.size} | PnL Harga: ${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}% ($${pos.unrealisedPnl.toFixed(2)}) | SL: ${pos.stopLoss} | TP1: ${pos.takeProfit}`
    );

    // Wajib ada SL & TP aktif agar bisa menghitung R dan progres ke TP
    if (pos.stopLoss <= 0 || pos.takeProfit <= 0) continue;

    const peakPrice = await getPeakPriceSinceEntry(pos.symbol, isLong, pos.createdTime, pos.markPrice);
    const profitDist = isLong ? peakPrice - pos.avgPrice : pos.avgPrice - peakPrice;
    if (profitDist <= 0) continue;

    const tpDist = Math.abs(pos.takeProfit - pos.avgPrice);
    const slStillInLoss = isLong ? pos.stopLoss < pos.avgPrice : pos.stopLoss > pos.avgPrice;
    const initialRiskDist = slStillInLoss ? Math.abs(pos.avgPrice - pos.stopLoss) : 0;

    let targetNewSl: number | null = null;
    let tierLabel = '';

    // Tahap 2 (Prioritas jika harga langsung melesat >= 70% menuju TP1 / ~+1.35R) -> Kunci di 35% TP1 (~+0.65R)
    if (tpDist > 0 && profitDist >= tpDist * 0.7) {
      targetNewSl = isLong ? pos.avgPrice + tpDist * 0.35 : pos.avgPrice - tpDist * 0.35;
      tierLabel = 'Tahap 2 (Lock +35% TP / ~0.65R)';
    }
    // Tahap 1 (SL masih di zona rugi & profit >= +0.95R) -> Geser ke BE + 0.15R (min +0.15% tutup fee)
    else if (slStillInLoss && initialRiskDist > 0 && profitDist >= initialRiskDist * 0.90) {
      const lockDist = Math.max(initialRiskDist * 0.15, pos.avgPrice * 0.0015);
      targetNewSl = isLong ? pos.avgPrice + lockDist : pos.avgPrice - lockDist;
      tierLabel = 'Tahap 1 (BE+ Lock +0.15R)';
    }

    if (targetNewSl === null) continue;

    // Pastikan SL baru hanya bergerak ke arah yang lebih menguntungkan & aman dari harga pasar saat ini
    const isStrictlyBetter = isLong
      ? targetNewSl > pos.stopLoss && targetNewSl < pos.markPrice
      : targetNewSl < pos.stopLoss && targetNewSl > pos.markPrice;
    if (!isStrictlyBetter) continue;

    const tickSize = getTickSize ? getTickSize(pos.symbol) : 0;
    const newSlStr = tickSize > 0 ? roundToStep(targetNewSl, tickSize) : targetNewSl.toPrecision(6);

    if (!LIVE_EXECUTION_ENABLED) {
      logs.push(`🧪 [DRY-RUN PROFIT LOCK] ${pos.symbol} ${tierLabel} | SL: ${pos.stopLoss} -> ${newSlStr}`);
      hasAction = true;
      continue;
    }

    const res = await signedBybitRequest('POST', '/v5/position/trading-stop', {
      category: 'linear',
      symbol: pos.symbol,
      stopLoss: newSlStr,
      tpslMode: 'Full',
      positionIdx: 0,
    });

    if (res.ok) {
      logs.push(`🛡️ [PROFIT LOCK AKTIF] ${pos.symbol} ${tierLabel} | SL digeser: ${pos.stopLoss} -> ${newSlStr}`);
      hasAction = true;
    } else {
      logs.push(`⚠️ [GAGAL GESER SL] ${pos.symbol}: ${res.retMsg} (code ${res.retCode})`);
    }
  }

  return { logs, hasAction };
}
