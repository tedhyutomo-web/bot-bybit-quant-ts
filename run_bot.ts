import {
  getOpenOrders,
  getOpenPositions,
  getPerformanceStats,
  getUsdtBalance,
  LIVE_EXECUTION_ENABLED,
  manageActivePositions,
  placeLimitMakerEntry,
} from './src/bot/bybitExecutor';
import { setupNonUsBybitProxy } from './src/bot/proxyFinder';
import { analyzeMultiTimeframe, generateTradingSignal } from './src/core/scalperV2Engine';
import { rankSignals } from './src/core/signalRanker';
import { DEFAULT_RISK_CONFIG } from './src/engines/riskEngine';
import { bybitClient } from './src/server/bybitClient';
import type { Candle, Timeframe, TradingSignal } from './src/shared/types';

const TARGET_SYMBOLS = ['XRPUSDT', 'SUIUSDT', 'LINKUSDT', 'AVAXUSDT', 'NEARUSDT'];
const TIMEFRAMES: Timeframe[] = ['240', '60', '15', '5', '1'];
const INITIAL_CAPITAL_USDT = 11.7; // Modal awal sebagai patokan hitung surplus
const MIN_EXECUTION_SCORE = 80;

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

  // 2. Cek saldo riil, performa (surplus & win rate), posisi, dan order aktif di Bybit
  const [wallet, openPositions, openOrders] = await Promise.all([
    getUsdtBalance(INITIAL_CAPITAL_USDT),
    getOpenPositions(),
    getOpenOrders(),
  ]);
  const perf = await getPerformanceStats(INITIAL_CAPITAL_USDT, wallet.equityUsdt);

  console.log(
    `💰 Saldo Bybit: $${wallet.equityUsdt.toFixed(2)} (Tersedia: $${wallet.availableUsdt.toFixed(2)}) | ` +
      `Surplus: ${perf.surplusUsdt >= 0 ? '+' : ''}$${perf.surplusUsdt.toFixed(2)} (${perf.surplusPct >= 0 ? '+' : ''}${perf.surplusPct.toFixed(2)}%)`
  );
  console.log(
    `🏆 Performa (50 Trade Terakhir): ${perf.wins} Menang / ${perf.losses} Kalah | ` +
      `Win Rate: ${perf.winRatePct.toFixed(1)}% | Realized PnL: ${perf.realizedPnlUsdt >= 0 ? '+' : ''}$${perf.realizedPnlUsdt.toFixed(2)}`
  );

  // Sinkronkan modal ke riskConfig secara otomatis
  const BOT_RISK_CONFIG = {
    ...DEFAULT_RISK_CONFIG,
    capitalIdr: Math.round(wallet.equityUsdt * 16_200),
    idrPerUsd: 16_200,
    maxConcurrentPositions: 2,
  };

  await bybitClient.refreshInstruments();
  
  const execLogs: string[] = [];
  if (openPositions.length > 0) {
    const manageLogs = await manageActivePositions(openPositions, (sym) =>
      bybitClient.getInstrument(sym)
    );
    execLogs.push(...manageLogs);
  }

  // 3. Tarik data pasar & analisa MTF
  const tickers = await bybitClient.getTickers();
  const signals: TradingSignal[] = [];

  for (const symbol of TARGET_SYMBOLS) {
    const ticker = tickers.find((t) => t.symbol === symbol);
    if (!ticker) continue;

    const candlesByTf = {} as Record<Timeframe, Candle[]>;
    let dataMode = ticker.dataMode;

    for (const tf of TIMEFRAMES) {
      const res = await bybitClient.getCandles(symbol, tf, 160);
      candlesByTf[tf] = res.candles;
      if (res.dataMode === 'DEMO') dataMode = 'DEMO';
    }

    const orderBook = await bybitClient.getOrderBook(symbol);
    const derivatives = await bybitClient.getDerivativesMetrics(symbol, ticker, candlesByTf['15']);
    const mtf = analyzeMultiTimeframe(symbol, candlesByTf, derivatives, orderBook, dataMode);

    const signal = generateTradingSignal({
      ticker,
      instrument: bybitClient.getInstrument(symbol),
      mtf,
      riskConfig: BOT_RISK_CONFIG,
      currentOpenPositions: openPositions.length,
      todayRealizedLossPct: 0,
    });

    signals.push(signal);
  }

  const { actionable, rejectedOrBlocked } = rankSignals(signals);
  const modeData = signals[0]?.dataMode ?? 'UNKNOWN';

  console.log(`\n📊 Hasil Scan (${modeData} MODE) | Posisi Aktif: ${openPositions.length} | Order Antre: ${openOrders.length}`);
  console.log(`- Sinyal Layak: ${actionable.length} | Ditolak/Menunggu: ${rejectedOrBlocked.length}`);

  // 4. Eksekusi sinyal terbaik (hanya data LIVE, status ENTRY_READY, dan skor >= 80)
  let activeCount = openPositions.length + openOrders.filter((o) => !o.reduceOnly).length;

  for (const s of actionable) {
    const isScoreQualified = s.confidenceScore >= MIN_EXECUTION_SCORE;
    console.log(
      `${isScoreQualified ? '✅' : '⏭️'} [${s.status}] ${s.pair} ${s.direction} | Skor: ${s.confidenceScore}/100 (${s.signalQualityGrade}) | ` +
        `Entry: ${s.entryPrice} | SL: ${s.stopLoss} | TP1: ${s.takeProfit1} | Net RRR: 1:${s.netRiskRewardRatio}` +
        `${isScoreQualified ? '' : ` | Lewat (Skor < ${MIN_EXECUTION_SCORE})`}`
    );

    const alreadyInPair =
      openPositions.some((p) => p.symbol === s.pair) ||
      openOrders.some((o) => o.symbol === s.pair && !o.reduceOnly);

    if (
      modeData === 'LIVE' &&
      s.status === 'ENTRY_READY' &&
      isScoreQualified &&
      !alreadyInPair &&
      activeCount < BOT_RISK_CONFIG.maxConcurrentPositions
    ) {
    const msg = await placeLimitMakerEntry(
      s,
      bybitClient.getInstrument(s.pair),
      wallet.equityUsdt,
      wallet.availableUsdt
    );
      execLogs.push(msg);
      activeCount++;
    }
  }

  for (const r of rejectedOrBlocked) {
    const reason =
      r.stopConditionReason || r.riskValidation.vetoReasons[0] || 'Belum memenuhi syarat MTF/SMC';
    console.log(`⏳ [${r.status}] ${r.pair} (${r.direction}, Skor ${r.confidenceScore}) -> ${reason}`);
  }

  for (const log of execLogs) console.log(log);

  // 5. Kirim laporan ke Google Sheets (termasuk saldo, surplus, dan win rate)
  await sendToGoogleSheets({
    tanggal: new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Jakarta' }),
    mode_data: modeData,
    saldo_usdt: Number(wallet.equityUsdt.toFixed(2)),
    surplus_usdt: Number(perf.surplusUsdt.toFixed(2)),
    win_rate_pct: Number(perf.winRatePct.toFixed(1)),
    menang_kalah: `${perf.wins}W/${perf.losses}L`,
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
}

main().catch((err) => {
  console.error('❌ Fatal Error:', err);
  process.exit(1);
});
