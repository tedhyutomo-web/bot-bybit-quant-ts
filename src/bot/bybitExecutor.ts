import { createHmac } from 'crypto';
import type { InstrumentSpec, MarketTicker, TradingSignal } from '../shared/types';

const BYBIT_BASE = (process.env.BYBIT_API_BASE || 'https://api.bybit.com').replace(/\/$/, '');
const API_KEY = (process.env.BYBIT_API_KEY || '').trim();
const API_SECRET = (process.env.BYBIT_API_SECRET || '').trim();
const RECV_WINDOW = '10000';
const MIN_ORDER_VALUE_USDT = 6.0; // Minimal $6 USDT agar lega di atas syarat $5 Bybit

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
      consecutiveLosses: 0,
      halfSizeActive: false,
      coolingOffActive: false,
      coolingOffHoursLeft: 0,
    };
  }

  const res = await signedBybitRequest<{
    list?: Array<{ symbol?: string; closedPnl?: string; updatedTime?: string }>;
  }>('GET', '/v5/position/closed-pnl', { category: 'linear', limit: 50 });

  const list = res.ok && res.result?.list ? res.result.list : [];

  // Hitung kekalahan beruntun dari transaksi paling baru (indeks 0)
  let consecutiveLosses = 0;
  for (const item of list) {
    if (Number(item.closedPnl || 0) < 0) consecutiveLosses++;
    else break;
  }

  const lastLossTime = consecutiveLosses > 0 ? Number(list[0]?.updatedTime || 0) : 0;
  const coolingUntil = lastLossTime + 24 * 3600 * 1000;
  const coolingOffActive = consecutiveLosses >= 3 && Date.now() < coolingUntil;
  const coolingOffHoursLeft = coolingOffActive ? (coolingUntil - Date.now()) / 3_600_000 : 0;
  const halfSizeActive = consecutiveLosses === 2;

  let wins = 0;
  let losses = 0;
  let sumWin = 0;
  let sumLoss = 0;
  let realizedPnlUsdt = 0;
  const coinMap = new Map<string, { wins: number; losses: number; netPnlUsdt: number }>();

  for (const item of list) {
    const sym = item.symbol || 'UNKNOWN';
    const pnl = Number(item.closedPnl || 0);
    realizedPnlUsdt += pnl;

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
      createdTime: Number(p.createdTime || p.updatedTime || Date.now()),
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
    createdTime: Number(o.createdTime || Date.now()),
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
    const ageMin = (now - o.createdTime) / 60_000;
    const ticker = tickers.find((t) => t.symbol === o.symbol);
    const livePrice = ticker?.lastPrice || 0;

    // Hitung drift menjauh dari harga order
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

export async function placeLimitMakerEntry(
  signal: TradingSignal,
  instrument: InstrumentSpec,
  equityUsdt: number,
  availableUsdt: number,
  halfSize = false
): Promise<string> {
  const side = signal.direction === 'LONG' ? 'Buy' : 'Sell';
  const MAX_SAFE_LEVERAGE = 10; // Batas pengaman atas agar koin mahal (mis. BTC) tidak loncat ke 30x-100x

  // 1. Hitung jatah margin sesuai porsi skor (40% Excellent, 25% Very Good, dibagi 2 jika CB Half-Size)
  const baseAllocPct = signal.confidenceScore >= 90 ? 0.4 : 0.25;
  const allocPct = halfSize ? baseAllocPct * 0.5 : baseAllocPct;
  const targetMarginUsdt = Math.min(equityUsdt * allocPct, availableUsdt * 0.9);

  // 2. Hitung nilai posisi minimal yang sah di Bybit (mana lebih besar: $6 atau minOrderQty * harga)
  const decimals = Math.max(0, Math.round(-Math.log10(instrument.qtyStep)));
  const minQtyByUsd =
    Math.ceil(MIN_ORDER_VALUE_USDT / signal.entryPrice / instrument.qtyStep) * instrument.qtyStep;
  const minRequiredQty = Math.max(instrument.minOrderQty, minQtyByUsd);
  const minRequiredNotional = minRequiredQty * signal.entryPrice;

  // 3. Ambil leverage terendah yang cukup untuk membuka posisi minimal menggunakan jatah margin tersebut
  const rawMinLev = targetMarginUsdt > 0 ? Math.ceil(minRequiredNotional / targetMarginUsdt) : 1;
  const lev = Math.max(1, Math.min(rawMinLev, instrument.maxLeverage, MAX_SAFE_LEVERAGE));

  // 4. Hitung kuantitas final & pastikan saldo tersedia benar-benar mencukupi
  const targetNotionalUsdt = Math.max(minRequiredNotional, targetMarginUsdt * lev);
  let qtyNum =
    Math.floor(targetNotionalUsdt / signal.entryPrice / instrument.qtyStep) * instrument.qtyStep;
  qtyNum = Math.max(qtyNum, minRequiredQty);

  const actualNotional = qtyNum * signal.entryPrice;
  const requiredMargin = actualNotional / lev;
  if (requiredMargin > availableUsdt * 0.95) {
    return `⏭️ [SKIP MODAL KURANG] ${signal.pair} butuh margin ~$${requiredMargin.toFixed(2)} (Lev ${lev}x), tersedia $${availableUsdt.toFixed(2)}`;
  }

  const qtyStr = qtyNum.toFixed(decimals);
  const notionalEst = actualNotional.toFixed(2);
  const entryStr = roundToStep(signal.entryPrice, instrument.tickSize);
  const slDist = Math.abs(signal.entryPrice - signal.stopLoss);
  const fastTp1Price =
    signal.direction === 'LONG'
      ? signal.entryPrice + slDist * 1.3
      : signal.entryPrice - slDist * 1.3;

  const slStr = roundToStep(signal.stopLoss, instrument.tickSize);
  const tp1Str = roundToStep(fastTp1Price, instrument.tickSize);
  
  if (!LIVE_EXECUTION_ENABLED) {
    return `🧪 [DRY-RUN] Limit GTC ${side} ${signal.pair} | Qty: ${qtyStr} (~$${notionalEst}) | Entry: ${entryStr} | SL: ${slStr} | TP1: ${tp1Str} | Lev: ${lev}x`;
  }

  // 1. Pastikan akun Unified menggunakan mode Isolated Margin
  await signedBybitRequest('POST', '/v5/account/set-margin-mode', {
    setMarginMode: 'ISOLATED_MARGIN',
  });

  // 2. Set Leverage
  await signedBybitRequest('POST', '/v5/position/set-leverage', {
    category: 'linear',
    symbol: signal.pair,
    buyLeverage: String(lev),
    sellLeverage: String(lev),
  });

  // 3. Pasang Order Limit (GTC) + SL & TP1 (jual habis 100% di TP1)
  const orderRes = await signedBybitRequest<{ orderId?: string }>('POST', '/v5/order/create', {
    category: 'linear',
    symbol: signal.pair,
    side,
    orderType: 'Limit',
    qty: qtyStr,
    price: entryStr,
    timeInForce: 'GTC',
    stopLoss: slStr,
    takeProfit: tp1Str,
    tpslMode: 'Full',
  });

  if (orderRes.ok) {
    return `🚀 [LIVE ORDER #${orderRes.result?.orderId}] Limit GTC ${side} ${signal.pair} @ ${entryStr} (Qty: ${qtyStr} / ~$${notionalEst}, Lev: ${lev}x, SL: ${slStr}, TP1: ${tp1Str})`;
  }
  return `⚠️ [ORDER GAGAL] ${signal.pair}: ${orderRes.retMsg} (code ${orderRes.retCode})`;
}

export async function manageActivePositions(
  positions: BybitPosition[],
  getInstrument: (sym: string) => InstrumentSpec
): Promise<{ logs: string[]; hasAction: boolean }> {
  const logs: string[] = [];
  let hasAction = false;

  for (const pos of positions) {
    if (pos.avgPrice <= 0 || pos.markPrice <= 0) continue;
    const isLong = pos.side === 'Buy';
    const pnlPct = isLong
      ? ((pos.markPrice - pos.avgPrice) / pos.avgPrice) * 100
      : ((pos.avgPrice - pos.markPrice) / pos.avgPrice) * 100;

    const spec = getInstrument(pos.symbol);

    // Stale Time-Stop: Jika posisi > 24 jam, belum pernah aktif Trailing, dan profit harga < +0.30% -> tutup agar hemat funding fee
    const ageHours = (Date.now() - pos.createdTime) / 3_600_000;
    if (ageHours >= 24 && pos.trailingStop === 0 && pnlPct < 0.3) {
      const closeSide = isLong ? 'Sell' : 'Buy';
      if (!LIVE_EXECUTION_ENABLED) {
        logs.push(`🧪 [DRY-RUN STALE 24H] Tutup ${pos.symbol} (${ageHours.toFixed(1)}j, PnL: ${pnlPct.toFixed(2)}%)`);
        continue;
      }
      const closeRes = await signedBybitRequest('POST', '/v5/order/create', {
        category: 'linear',
        symbol: pos.symbol,
        side: closeSide,
        orderType: 'Market',
        qty: String(pos.size),
        reduceOnly: true,
      });
      if (closeRes.ok) hasAction = true;
      logs.push(
        closeRes.ok
          ? `⌛ [STALE TIME-STOP 24H] ${pos.symbol} ditutup otomatis (${ageHours.toFixed(1)}j stagnan, PnL: ${pnlPct.toFixed(2)}%)`
          : `⚠️ [STALE CLOSE GAGAL] ${pos.symbol}: ${closeRes.retMsg}`
      );
      continue;
    }
    
    // =========================================================================
    // PILIHAN B (2 TINGKAT SCRATCH & TRAILING STOP)
    // Tingkat 2 (>= +0.70% harga / +1.40% ROI 2x): SL+ +0.40% & Trailing 0.25%
    // Tingkat 1 (>= +0.50% harga / +1.00% ROI 2x): Geser SL+ +0.20% (tanpa trailing)
    // =========================================================================
    const be1Num = Number(
      roundToStep(isLong ? pos.avgPrice * 1.002 : pos.avgPrice * 0.998, spec.tickSize)
    );
    const needTier1SL = isLong
      ? pos.stopLoss < be1Num
      : pos.stopLoss === 0 || pos.stopLoss > be1Num;

    if (pnlPct >= 0.7 && pos.trailingStop === 0) {
      // TINGKAT 2: Kunci SL di +0.40% + Aktifkan Trailing Stop 0.25%
      const trailingDist = roundToStep(pos.markPrice * 0.0025, spec.tickSize);
      const be2Price = roundToStep(
        isLong ? pos.avgPrice * 1.004 : pos.avgPrice * 0.996,
        spec.tickSize
      );

      if (!LIVE_EXECUTION_ENABLED) {
        logs.push(
          `🧪 [DRY-RUN TINGKAT 2] ${pos.symbol} (+${pnlPct.toFixed(2)}%) -> SL+ ${be2Price} (+0.40%) & Trailing ${trailingDist} (0.25%)`
        );
        continue;
      }

      const res = await signedBybitRequest('POST', '/v5/position/trading-stop', {
        category: 'linear',
        symbol: pos.symbol,
        positionIdx: 0,
        stopLoss: be2Price,
        trailingStop: trailingDist,
        tpslMode: 'Full',
      });

      if (res.ok) hasAction = true;
      logs.push(
        res.ok
          ? `🛡️ [SCRATCH TINGKAT 2 AKTIF] ${pos.symbol} (+${pnlPct.toFixed(2)}%) -> SL+ ${be2Price} (+0.40%) & Trailing ${trailingDist} (0.25%)`
          : `⚠️ [TINGKAT 2 GAGAL] ${pos.symbol}: ${res.retMsg}`
      );
    } else if (pnlPct >= 0.5 && pos.trailingStop === 0 && needTier1SL) {
      // TINGKAT 1: Hanya geser SL ke +0.20% (ruang napas tanpa trailing)
      const be1Price = roundToStep(be1Num, spec.tickSize);

      if (!LIVE_EXECUTION_ENABLED) {
        logs.push(
          `🧪 [DRY-RUN TINGKAT 1] ${pos.symbol} (+${pnlPct.toFixed(2)}%) -> Geser SL+ ke ${be1Price} (+0.20%)`
        );
        continue;
      }

      const res = await signedBybitRequest('POST', '/v5/position/trading-stop', {
        category: 'linear',
        symbol: pos.symbol,
        positionIdx: 0,
        stopLoss: be1Price,
        tpslMode: 'Full',
      });

      if (res.ok) hasAction = true;
      logs.push(
        res.ok
          ? `🔒 [SCRATCH TINGKAT 1 AKTIF] ${pos.symbol} (+${pnlPct.toFixed(2)}%) -> SL+ digeser ke ${be1Price} (+0.20%)`
          : `⚠️ [TINGKAT 1 GAGAL] ${pos.symbol}: ${res.retMsg}`
      );
    } else {
      logs.push(
        `📌 [POSISI AKTIF] ${pos.symbol} ${pos.side} | Qty: ${pos.size} | PnL Harga: ${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}% ($${pos.unrealisedPnl.toFixed(2)})`
      );
    }
  }

  return { logs, hasAction };
}
