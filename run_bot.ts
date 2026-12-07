import { appendFileSync } from 'fs';
import {
  cancelOrderById,
  cancelStaleOpenOrders,
  getCoinCooldowns,
  getOpenOrders,
  getOpenPositions,
  getPerformanceStats,
  getUsdtBalance,
  LIVE_EXECUTION_ENABLED,
  manageActivePositions,
  placeLimitMakerEntry,
  type BybitPosition,
  type PerformanceStats,
  type WalletBalance,
} from './src/bot/bybitExecutor';
import { setupNonUsBybitProxy } from './src/bot/proxyFinder';
import { analyzeMultiTimeframe, generateTradingSignal } from './src/core/scalperV2Engine';
import { rankSignals } from './src/core/signalRanker';
import { DEFAULT_RISK_CONFIG } from './src/engines/riskEngine';
import { bybitClient } from './src/server/bybitClient';
import type { Candle, Timeframe, TradingSignal } from './src/shared/types';

const SCREENER_TOP_N = 10; // Scan otomatis 10 koin paling aktif & likuid di Bybit
const COIN_COOLDOWN_HOURS = 8; // Blokir sementara koin yang baru saja kena SL (8 jam)
const TIMEFRAMES: Timeframe[] = ['240', '60', '15', '5', '3', '1'];
const INITIAL_CAPITAL_USDT = 11.7;
const MIN_EXECUTION_SCORE = 80;

const EXCELLENT_SCORE = 90;

type CoinTier = 'VIP' | 'PRE_VIP' | 'NORMAL' | 'PRE_KANDANG' | 'EX_KANDANG';
type CoinStat = PerformanceStats['byCoin'][number];

function classifyCoinTier(
  symbol: string,
  stat: CoinStat | undefined,
  releasedKandang: Set<string>
): CoinTier {
  const wins = stat?.wins ?? 0;
  const losses = stat?.losses ?? 0;
  const winRatePct = stat?.winRatePct ?? 0;
  const netPnl = stat?.netPnlUsdt ?? 0;
  const netWin = wins - losses;
  const netLoss = losses - wins;

  // 1. Koin yang pernah masuk Kandang & masa tahanannya sudah habis
  if (releasedKandang.has(symbol)) {
    if (netLoss >= 2) return 'EX_KANDANG';
    if (netLoss === 1) return 'PRE_KANDANG';
    // Jika netLoss <= 0 (sudah seimbang/positif), status Ex-Kandang otomatis tereset ke bawah
  }

  // 2. VIP: Net Win >= 3, WR >= 70%, Net PnL > 0
  if (netWin >= 3 && winRatePct >= 70 && netPnl > 0) return 'VIP';

  // 3. Pre-VIP: Net Win >= 2, WR >= 60%, Net PnL > 0
  if (netWin >= 2 && winRatePct >= 60 && netPnl > 0) return 'PRE_VIP';

  // 4. Pre-Kandang awal: khusus koin yang memulai karir dengan 0W/1L
  if (wins === 0 && losses === 1) return 'PRE_KANDANG';

  return 'NORMAL';
}

function getTierBadge(tier: CoinTier): string {
  if (tier === 'VIP') return '👑 VIP';
  if (tier === 'PRE_VIP') return '⭐ Pre-VIP';
  if (tier === 'PRE_KANDANG') return '⚠️ Pre-Kandang';
  if (tier === 'EX_KANDANG') return '🔓 Ex-Kandang';
  return 'Normal';
}

function getPriorityRank(tier: CoinTier, score: number): number {
  if (tier === 'VIP' && score >= MIN_EXECUTION_SCORE) return 1;
  if (tier === 'PRE_VIP' && score >= EXCELLENT_SCORE) return 2;
  if (tier === 'NORMAL' && score >= EXCELLENT_SCORE) return 3;
  if (tier === 'PRE_VIP' && score >= MIN_EXECUTION_SCORE) return 4;
  if (tier === 'NORMAL' && score >= MIN_EXECUTION_SCORE) return 5;
  if (tier === 'PRE_KANDANG' && score >= EXCELLENT_SCORE) return 6;
  if (tier === 'EX_KANDANG' && score >= EXCELLENT_SCORE) return 7;
  return 8;
}

const POST_TP_EMA_LEN = 7; // Ubah ke 14 jika ingin wajib koreksi sampai EMA14 15m
const POST_TP_LOOKBACK_MS = 6 * 3_600_000; // Cek syarat pullback untuk TP dalam 6 jam terakhir

function hasPostTpPullback(
  candles15m: Candle[],
  tpTimeMs: number,
  direction: 'LONG' | 'SHORT',
  emaLen = POST_TP_EMA_LEN
): boolean {
  if (candles15m.length < emaLen) return true;
  const k = 2 / (emaLen + 1);
  let ema = candles15m[0].close;

  for (let i = 0; i < candles15m.length; i++) {
    const c = candles15m[i];
    if (i > 0) ema = c.close * k + ema * (1 - k);

    // Cek hanya candle 15m yang berjalan/terbentuk setelah waktu TP
    const cTime = Number((c as unknown as { timestamp?: number; time?: number; startTime?: number }).timestamp ??
      (c as unknown as { time?: number }).time ??
      (c as unknown as { startTime?: number }).startTime ?? 0);
    if (cTime >= tpTimeMs - 15 * 60_000) {
      if (direction === 'LONG' && c.low <= ema) return true;
      if (direction === 'SHORT' && c.high >= ema) return true;
    }
  }
  return false;
}

async function sendToGoogleSheets(payload: Record<string, unknown>) {
  const webhook = process.env.GOOGLE_SHEETS_WEBHOOK_URL?.trim();
  if (!webhook) return;
  try {
    const res = await fetch(webhook, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(10_000),
    });
    console.log('📤 Laporan Google Sheets:', await res.text());
  } catch (err) {
    console.error('⚠️ Gagal kirim ke Google Sheets:', err);
  }
}

async function fetchKandangFromSheets() {
  const activeKandang = new Map<string, { level: number; sisaHari: number }>();
  const releasedKandang = new Set<string>();
  const webhook = process.env.GOOGLE_SHEETS_WEBHOOK_URL?.trim();
  if (!webhook) return { activeKandang, releasedKandang };
  try {
    const res = await fetch(webhook, { method: 'GET', signal: AbortSignal.timeout(10_000) });
    const json = (await res.json()) as {
      ok?: boolean;
      activeKandang?: Array<{ symbol: string; level: number; sisaHari: number }>;
      releasedKandang?: string[];
    };
    if (json.ok) {
      if (Array.isArray(json.activeKandang)) {
        for (const item of json.activeKandang) {
          activeKandang.set(item.symbol, { level: item.level, sisaHari: item.sisaHari });
        }
      }
      if (Array.isArray(json.releasedKandang)) {
        for (const sym of json.releasedKandang) {
          releasedKandang.add(sym);
        }
      }
    }
  } catch (err) {
    console.error('⚠️ Gagal baca Kandang_Koin (lanjut tanpa blokir kandang):', err);
  }
  return { activeKandang, releasedKandang };
}

async function syncKandangToSheets(byCoin: PerformanceStats['byCoin']) {
  const webhook = process.env.GOOGLE_SHEETS_WEBHOOK_URL?.trim();
  if (!webhook || byCoin.length === 0) return;
  try {
    const res = await fetch(webhook, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'SYNC_KANDANG', byCoin }),
      signal: AbortSignal.timeout(10_000),
    });
    const text = await res.text();
    console.log('🔒 Sync Kandang_Koin:', text);
  } catch (err) {
    console.error('⚠️ Gagal sync Kandang_Koin:', err);
  }
}

async function syncTradesToSheets(trades: PerformanceStats['recentTrades']) {
  const webhook = process.env.GOOGLE_SHEETS_WEBHOOK_URL?.trim();
  if (!webhook || trades.length === 0) return;
  try {
    const res = await fetch(webhook, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'SYNC_TRADES', trades }),
      signal: AbortSignal.timeout(10_000),
    });
    const text = await res.text();
    console.log('📒 Sync Riwayat_Trade:', text);
  } catch (err) {
    console.error('⚠️ Gagal sync Riwayat_Trade:', err);
  }
}

function writeGitHubStepSummary(params: {
  modeData: string;
  screenedSymbols: string[];
  cooldowns: Map<string, number>;
  wallet: WalletBalance;
  perf: PerformanceStats;
  openPositions: BybitPosition[];
  actionable: TradingSignal[];
  rejectedOrBlocked: TradingSignal[];
  execLogs: string[];
  coinTierMap: Map<string, CoinTier>;
  totalEntryReadyCount: number;
}) {
  const summaryPath = process.env.GITHUB_STEP_SUMMARY?.trim();
  if (!summaryPath) return;

  const {
    modeData,
    screenedSymbols,
    cooldowns,
    wallet,
    perf,
    openPositions,
    actionable,
    rejectedOrBlocked,
    execLogs,
    coinTierMap,
    totalEntryReadyCount,
  } = params;
  const waktuWita = new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Makassar' }) + ' WITA';
  const perCoinStr =
    perf.byCoin.length > 0
      ? perf.byCoin
          .map(
            (c) =>
              `${c.symbol}: ${c.wins}W/${c.losses}L (${c.winRatePct.toFixed(0)}%, ${c.netPnlUsdt >= 0 ? '+' : ''}$${c.netPnlUsdt.toFixed(2)})`
          )
          .join(' | ')
      : 'Belum ada transaksi tertutup';

  const cooldownStr =
    cooldowns.size > 0
      ? Array.from(cooldowns.entries())
          .map(([sym, hrs]) => `${sym} (${hrs.toFixed(1)}j)`)
          .join(', ')
      : 'Tidak ada';

  const posLines =
    openPositions.length > 0
      ? openPositions
          .map(
            (p) =>
              `- **${p.symbol} (${p.side})**: Qty \`${p.size}\` | Entry \`${p.avgPrice}\` | Mark \`${p.markPrice}\` | PnL: \`$${p.unrealisedPnl.toFixed(2)}\` | SL \`${p.stopLoss}\` / TP1 \`${p.takeProfit}\``
          )
          .join('\n')
      : '- Tidak ada posisi aktif (Cash is King)';

  const radarLines = [
    ...actionable.map((s) => {
      const tier = coinTierMap.get(s.pair) ?? 'NORMAL';
      let diag = '✅ LOLOS';
      if (s.confidenceScore < MIN_EXECUTION_SCORE) {
        diag = `⏭️ Skor < ${MIN_EXECUTION_SCORE}`;
      } else if (tier === 'PRE_KANDANG' && s.confidenceScore < EXCELLENT_SCORE) {
        diag = `⛔ Pre-Kandang wajib ≥ ${EXCELLENT_SCORE}`;
      } else if (tier === 'EX_KANDANG' && (s.confidenceScore < EXCELLENT_SCORE || totalEntryReadyCount !== 1)) {
        diag = `⛔ Ex-Kandang wajib ≥ ${EXCELLENT_SCORE} & satu-satunya siap`;
      }
      return `| ${s.pair} | ${getTierBadge(tier)} | ${s.direction} | ${s.confidenceScore}/100 (${s.signalQualityGrade}) | ${s.status} | ${diag} |`;
    }),
    ...rejectedOrBlocked.map((r) => {
      const tier = coinTierMap.get(r.pair) ?? 'NORMAL';
      const reason = r.stopConditionReason || r.riskValidation.vetoReasons[0] || 'Belum memenuhi syarat';
      return `| ${r.pair} | ${getTierBadge(tier)} | ${r.direction} | ${r.confidenceScore}/100 | ${r.status} | ❌ ${reason} |`;
    }),
  ].join('\n');

  const aksiLines = execLogs.length > 0 ? execLogs.map((l) => `- ${l}`).join('\n') : '- Tidak ada aksi eksekusi baru';

  const md = [
    `### 🤖 Ringkasan Patroli Bybit Quant Bot (${waktuWita})`,
    `- **Mode:** \`${LIVE_EXECUTION_ENABLED ? 'LIVE REAL MONEY' : 'DRY-RUN'}\` (${modeData})`,
    `- **Saldo:** \`$${wallet.equityUsdt.toFixed(2)}\` (Tersedia: \`$${wallet.availableUsdt.toFixed(2)}\`) | **Surplus:** \`${perf.surplusUsdt >= 0 ? '+' : ''}$${perf.surplusUsdt.toFixed(2)} (${perf.surplusPct >= 0 ? '+' : ''}${perf.surplusPct.toFixed(2)}%)\``,
    `- **Performa (50 Trade):** \`${perf.wins}W / ${perf.losses}L\` | **Win Rate:** \`${perf.winRatePct.toFixed(1)}%\` | **Avg Win:** \`+$${perf.avgWinUsdt.toFixed(2)}\` | **Avg Loss:** \`$${perf.avgLossUsdt.toFixed(2)}\``,
    `- **Win Rate Per Koin:** ${perCoinStr}`,
    `- **Dynamic Screener (Top ${screenedSymbols.length}):** \`${screenedSymbols.join(', ')}\``,
    `- **Cooldown Koin (Pasca-SL):** ${cooldownStr}`,
    ``,
    `#### 📌 Posisi Aktif`,
    posLines,
    ``,
    `#### 📡 Radar Diagnosa Koin`,
    `| Pair | Kasta | Arah | Skor | Status | Diagnosa |`,
    `| :--- | :---: | :---: | :---: | :---: | :--- |`,
    radarLines,
    ``,
    `#### ⚡ Log Aksi`,
    aksiLines,
    `\n`,
  ].join('\n');

  try {
    appendFileSync(summaryPath, md, 'utf-8');
  } catch (err) {
    console.error('⚠️ Gagal tulis GitHub Step Summary:', err);
  }
}

async function main() {
  console.log(
    `🚀 Memulai Patroli Bybit Quant Bot | Eksekusi: ${LIVE_EXECUTION_ENABLED ? 'LIVE REAL MONEY' : 'DRY-RUN (AMAN)'}`
  );

  // 1. Atur jalur koneksi (Prioritas: Relay Vercel Singapura)
  const bybitBase = process.env.BYBIT_API_BASE?.trim();
  const relaySecret = process.env.RELAY_SECRET?.trim();

  if (bybitBase) {
    console.log('✅ Jalur Relay Vercel Singapura aktif.');
    if (relaySecret) {
      const originalFetch = globalThis.fetch;
      globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
        const urlStr = typeof input === 'string' ? input : input.toString();
        if (urlStr.startsWith(bybitBase)) {
          const headers = new Headers(init?.headers);
          headers.set('x-relay-secret', relaySecret);
          return originalFetch(input, { ...init, headers });
        }
        return originalFetch(input, init);
      }) as typeof fetch;
    }
  } else {
    const activeProxy = await setupNonUsBybitProxy();
    if (activeProxy) {
      const originalFetch = globalThis.fetch;
      globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
        const urlStr = typeof input === 'string' ? input : input.toString();
        if (urlStr.includes('bybit.com')) {
          return originalFetch(input, { ...init, proxy: activeProxy } as RequestInit);
        }
        return originalFetch(input, init);
      }) as typeof fetch;
    }
  }

  // 2. Refresh seluruh instrumen Bybit (dengan paginasi), cek saldo, cooldown, posisi & order
  await bybitClient.refreshInstruments();
  const [wallet, openPositions, rawOpenOrders, tickers, coinCooldowns] = await Promise.all([
    getUsdtBalance(INITIAL_CAPITAL_USDT),
    getOpenPositions(),
    getOpenOrders(),
    bybitClient.getTickers(),
    getCoinCooldowns(COIN_COOLDOWN_HOURS),
  ]);
  const perf = await getPerformanceStats(INITIAL_CAPITAL_USDT, wallet.equityUsdt);

  console.log(
    `💰 Saldo Bybit: $${wallet.equityUsdt.toFixed(2)} (Tersedia: $${wallet.availableUsdt.toFixed(2)}) | ` +
      `Surplus: ${perf.surplusUsdt >= 0 ? '+' : ''}$${perf.surplusUsdt.toFixed(2)} (${perf.surplusPct >= 0 ? '+' : ''}${perf.surplusPct.toFixed(2)}%)`
  );
  console.log(
    `🏆 Performa (50 Trade): ${perf.wins}W/${perf.losses}L | Win Rate: ${perf.winRatePct.toFixed(1)}% | ` +
      `Avg Win: +$${perf.avgWinUsdt.toFixed(2)} | Avg Loss: $${perf.avgLossUsdt.toFixed(2)}`
  );

  if (coinCooldowns.size > 0) {
    const cdList = Array.from(coinCooldowns.entries())
      .map(([s, h]) => `${s} (${h.toFixed(1)}j)`)
      .join(', ');
    console.log(`⏳ Cooldown Pasca-SL aktif: ${cdList}`);
  }

  const execLogs: string[] = [];
  let hasRealAction = false;

  // 2B. Bersihkan order antre PostOnly yang timeout (>= 30m) atau drift (>= 0.85%)
  const { logs: cancelLogs, cancelledIds } = await cancelStaleOpenOrders(rawOpenOrders, tickers, 30, 0.0085);
  if (cancelLogs.length > 0) {
    execLogs.push(...cancelLogs);
    if (cancelledIds.size > 0) hasRealAction = true;
  }
  const openOrders = rawOpenOrders.filter((o) => !cancelledIds.has(o.orderId));

  // 2C. Pantau posisi aktif (TP1 & SL dijaga langsung oleh server Bybit)
  if (openPositions.length > 0) {
    const managed = await manageActivePositions(
      openPositions,
      (sym) => bybitClient.getInstrument(sym).tickSize
    );
    execLogs.push(...managed.logs);
    if (managed.hasAction) hasRealAction = true;
  }

  const BOT_RISK_CONFIG = {
    ...DEFAULT_RISK_CONFIG,
    capitalIdr: 10_000_000, // Modal referensi untuk 10-Gate Filter
    idrPerUsd: 16_200,
    riskPerTradePct: 0.75,
    maxConcurrentPositions: 2,
    maxLeverage: 10, // Selaras dengan Gate 8 (BALANCED)
  };

  // 2D. Sinkronisasi & ambil daftar koin Kandang + Ex-Kandang (Google Sheets)
  await syncTradesToSheets(perf.recentTrades);
  await syncKandangToSheets(perf.byCoin);
  const { activeKandang: kandangMap, releasedKandang } = await fetchKandangFromSheets();
  if (kandangMap.size > 0) {
    const kList = Array.from(kandangMap.entries())
      .map(([sym, info]) => `${sym} (Lv.${info.level}, sisa ${info.sisaHari}h)`)
      .join(', ');
    console.log(`🔒 Koin di Kandang (diblokir dari Screener): ${kList}`);
  }

  // Petakan statistik & Kasta tiap koin secara deterministik
  const coinStatMap = new Map<string, CoinStat>();
  const coinTierMap = new Map<string, CoinTier>();
  const vipSymbols: string[] = [];

  for (const c of perf.byCoin) {
    coinStatMap.set(c.symbol, c);
    const tier = classifyCoinTier(c.symbol, c, releasedKandang);
    coinTierMap.set(c.symbol, tier);
    if (tier === 'VIP') vipSymbols.push(c.symbol);
  }
  for (const sym of releasedKandang) {
    if (!coinTierMap.has(sym)) {
      coinTierMap.set(sym, classifyCoinTier(sym, coinStatMap.get(sym), releasedKandang));
    }
  }

  // 3. Dynamic Screener (Top 10) + Koin VIP selalu ikut di-scan (kecuali cooldown/kandang)
  const excludedSymbols = new Set<string>([
    ...coinCooldowns.keys(),
    ...kandangMap.keys(),
  ]);
  const baseScreened = await bybitClient.getScreenedSymbols(SCREENER_TOP_N, excludedSymbols);
  const screenedSet = new Set<string>(baseScreened);
  for (const vip of vipSymbols) {
    if (!excludedSymbols.has(vip)) screenedSet.add(vip);
  }
  const screenedSymbols = Array.from(screenedSet);
  console.log(
    `🔎 Dynamic Screener (${screenedSymbols.length} koin${vipSymbols.length > 0 ? ` termasuk VIP: ${vipSymbols.join(', ')}` : ''}): ${screenedSymbols.join(', ')}`
  );

  const signals: TradingSignal[] = [];
  for (const symbol of screenedSymbols) {
    const ticker = tickers.find((t) => t.symbol === symbol);
    if (!ticker) continue;

    const candles15mMap = new Map<string, Candle[]>();
    const candlesByTf = {} as Record<Timeframe, Candle[]>;
    let dataMode = ticker.dataMode;

    for (const tf of TIMEFRAMES) {
      const res = await bybitClient.getCandles(symbol, tf, 160);
      candlesByTf[tf] = res.candles;
      if (res.dataMode === 'DEMO') dataMode = 'DEMO';
    }

    candles15mMap.set(symbol, candlesByTf['15'] ?? []);
    const orderBook = await bybitClient.getOrderBook(symbol);
    const derivatives = await bybitClient.getDerivativesMetrics(symbol, ticker, candlesByTf['15']);
    const mtf = analyzeMultiTimeframe(symbol, candlesByTf, derivatives, orderBook, dataMode);

    signals.push(
      generateTradingSignal({
        ticker,
        instrument: bybitClient.getInstrument(symbol),
        mtf,
        riskConfig: BOT_RISK_CONFIG,
        currentOpenPositions: openPositions.length,
        todayRealizedLossPct: 0,
      })
    );
  }

  const { actionable, rejectedOrBlocked } = rankSignals(signals);

  // Urutan 7 Lapis Kasta -> Skor -> Net RRR -> Win Rate (VIP) -> Turnover 24 Jam (USDT)
  const liquidityMap = new Map<string, number>();
  for (const t of tickers) {
    const raw = t as unknown as { turnover24h?: number | string; volume24h?: number | string };
    liquidityMap.set(t.symbol, Number(raw.turnover24h ?? raw.volume24h ?? 0));
  }

  actionable.sort((a, b) => {
    const tierA = coinTierMap.get(a.pair) ?? 'NORMAL';
    const tierB = coinTierMap.get(b.pair) ?? 'NORMAL';
    const rankA = getPriorityRank(tierA, a.confidenceScore);
    const rankB = getPriorityRank(tierB, b.confidenceScore);
    if (rankA !== rankB) return rankA - rankB;

    if (b.confidenceScore !== a.confidenceScore) {
      return b.confidenceScore - a.confidenceScore;
    }
    const rrrDiff = Number(b.netRiskRewardRatio.toFixed(1)) - Number(a.netRiskRewardRatio.toFixed(1));
    if (rrrDiff !== 0) return rrrDiff;

    if (tierA === 'VIP' && tierB === 'VIP') {
      const wrDiff = (coinStatMap.get(b.pair)?.winRatePct ?? 0) - (coinStatMap.get(a.pair)?.winRatePct ?? 0);
      if (wrDiff !== 0) return wrDiff;
    }

    return (liquidityMap.get(b.pair) ?? 0) - (liquidityMap.get(a.pair) ?? 0);
  });

  const modeData = signals[0]?.dataMode ?? 'UNKNOWN';
  const totalEntryReadyCount = actionable.filter(
    (s) => s.status === 'ENTRY_READY' && s.confidenceScore >= MIN_EXECUTION_SCORE
  ).length;

  console.log(`\n📊 Hasil Scan (${modeData} MODE) | Posisi Aktif: ${openPositions.length} | Order Antre: ${openOrders.length}`);
  console.log(`- Sinyal Layak: ${actionable.length} | Siap Entry: ${totalEntryReadyCount} | Ditolak/Menunggu: ${rejectedOrBlocked.length}`);

  // 4. Eksekusi sinyal terbaik sesuai aturan kasta (maks 2 posisi aktif)
  let activeCount = openPositions.length + openOrders.filter((o) => !o.reduceOnly).length;

  for (const s of actionable) {
    const tier = coinTierMap.get(s.pair) ?? 'NORMAL';
    const isTierQualified =
      tier === 'EX_KANDANG'
        ? s.confidenceScore >= EXCELLENT_SCORE && totalEntryReadyCount === 1
        : tier === 'PRE_KANDANG'
          ? s.confidenceScore >= EXCELLENT_SCORE
          : s.confidenceScore >= MIN_EXECUTION_SCORE;

    console.log(
      `${isTierQualified ? '✅' : '⏭️'} [${s.status}] ${s.pair} (${getTierBadge(tier)}) ${s.direction} | ` +
        `Skor: ${s.confidenceScore}/100 (${s.signalQualityGrade}) | Entry: ${s.entryPrice} | SL: ${s.stopLoss} | TP1: ${s.takeProfit1} | Net RRR: 1:${s.netRiskRewardRatio}`
    );

    const hasOpenPosition = openPositions.some((p) => p.symbol === s.pair);
    const existingOrder = openOrders.find(
      (o) => o.symbol === s.pair && !o.reduceOnly && !cancelledIds.has(o.orderId)
    );

    if (modeData === 'LIVE' && s.status === 'ENTRY_READY' && isTierQualified && !hasOpenPosition) {

      // Post-TP Pullback Reset: jika trade terakhir koin ini adalah TP di arah yang sama (< 6 jam), wajib sentuh EMA7/14 15m dulu
      const lastTrade = [...perf.recentTrades].reverse().find((t) => t.symbol === s.pair);
      if (
        lastTrade &&
        lastTrade.status === 'TP' &&
        lastTrade.side === s.direction &&
        Date.now() - lastTrade.timestampMs < POST_TP_LOOKBACK_MS
      ) {
        const c15 = candles15mMap.get(s.pair) ?? [];
        if (!hasPostTpPullback(c15, lastTrade.timestampMs, s.direction)) {
          execLogs.push(
            `⏳ [WAIT PULLBACK POST-TP] ${s.pair} ${s.direction} baru TP, menunggu koreksi ke EMA${POST_TP_EMA_LEN} 15m dulu`
          );
          continue;
        }
      }
      
      // Dynamic Re-Quote: jika ada order antre lama di arah sama & harga bergeser >= 0.15%, batalkan dulu
      let readyToPlace = !existingOrder;
      if (existingOrder) {
        const sameDirection =
          (existingOrder.side === 'Buy' && s.direction === 'LONG') ||
          (existingOrder.side === 'Sell' && s.direction === 'SHORT');
        const diffPct = Math.abs(s.entryPrice - existingOrder.price) / existingOrder.price;

        if (sameDirection && diffPct >= 0.0015) {
          const ok = await cancelOrderById(s.pair, existingOrder.orderId);
          if (ok) {
            cancelledIds.add(existingOrder.orderId);
            activeCount = Math.max(0, activeCount - 1);
            readyToPlace = true;
            hasRealAction = true;
            execLogs.push(
              `🔄 [DYNAMIC RE-QUOTE] ${s.pair} order lama @ ${existingOrder.price} dibatalkan (geser ${(diffPct * 100).toFixed(2)}%), update ke @ ${s.entryPrice}`
            );
          }
        }
      }

      // Slot Preemption: jika slot penuh karena order antre koin lain, batalkan antrean lama demi sinyal baru yang ENTRY_READY
      if (readyToPlace && activeCount >= BOT_RISK_CONFIG.maxConcurrentPositions) {
        const otherPendingOrder = openOrders.find(
          (o) => o.symbol !== s.pair && !o.reduceOnly && !cancelledIds.has(o.orderId)
        );
        if (otherPendingOrder) {
          const ok = await cancelOrderById(otherPendingOrder.symbol, otherPendingOrder.orderId);
          if (ok) {
            cancelledIds.add(otherPendingOrder.orderId);
            activeCount = Math.max(0, activeCount - 1);
            hasRealAction = true;
            execLogs.push(
              `♻️ [SLOT PREEMPTION] Batalkan antrean lama ${otherPendingOrder.symbol} @ ${otherPendingOrder.price} demi sinyal baru ${s.pair} (${s.confidenceScore}/100)`
            );
          }
        }
      }
      
      if (readyToPlace && activeCount < BOT_RISK_CONFIG.maxConcurrentPositions) {
        const livePrice = tickers.find((t) => t.symbol === s.pair)?.lastPrice || 0;
        const msg = await placeLimitMakerEntry(
          s,
          bybitClient.getInstrument(s.pair),
          wallet.equityUsdt,
          wallet.availableUsdt,
          false,
          livePrice
        );
        execLogs.push(msg);
        if (msg.startsWith('🚀') || msg.startsWith('🧪')) {
          hasRealAction = true;
          activeCount++;
        }
      }
    }
  }

  for (const r of rejectedOrBlocked) {
    const reason =
      r.stopConditionReason || r.riskValidation.vetoReasons[0] || 'Belum memenuhi syarat MTF/SMC';
    console.log(`⏳ [${r.status}] ${r.pair} (${r.direction}, Skor ${r.confidenceScore}) -> ${reason}`);
  }

  for (const log of execLogs) console.log(log);

  // 5. Tulis GitHub Step Summary
  writeGitHubStepSummary({
    modeData,
    screenedSymbols,
    cooldowns: coinCooldowns,
    wallet,
    perf,
    openPositions,
    actionable,
    rejectedOrBlocked,
    execLogs,
    coinTierMap,
    totalEntryReadyCount,
  });

  // 6. Anti-Spam Google Sheets: hanya kirim saat ada aksi nyata
  if (hasRealAction) {
    await sendToGoogleSheets({
      tanggal: new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Makassar' }) + ' WITA',
      mode_data: modeData,
      saldo_usdt: Number(wallet.equityUsdt.toFixed(2)),
      surplus_usdt: Number(perf.surplusUsdt.toFixed(2)),
      win_rate_pct: Number(perf.winRatePct.toFixed(1)),
      menang_kalah: `${perf.wins}W/${perf.losses}L`,
      aksi: execLogs.filter((l) => !l.startsWith('📌')).join(' | '),
      sinyal_layak: actionable.length,
      daftar_sinyal: actionable.map((s) => ({
        pair: s.pair,
        dir: s.direction,
        status: s.status,
        skor: s.confidenceScore,
        entry: s.entryPrice,
        sl: s.stopLoss,
        tp1: s.takeProfit1,
        tp2: s.takeProfit2,
        netRRR: s.netRiskRewardRatio,
      })),
    });
  } else {
    console.log('ℹ️ [SHEETS SKIP] Tidak ada aksi eksekusi baru pada siklus ini (Anti-Spam).');
  }
}

main().catch((err) => {
  console.error('❌ Fatal Error:', err);
  process.exit(1);
});
