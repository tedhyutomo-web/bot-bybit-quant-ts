import { appendFileSync } from 'fs';
import {
  cancelStaleOpenOrders,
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

const TARGET_SYMBOLS = ['XRPUSDT', 'SUIUSDT', 'LINKUSDT', 'AVAXUSDT', 'NEARUSDT'];
const TIMEFRAMES: Timeframe[] = ['240', '60', '15', '5', '1'];
const INITIAL_CAPITAL_USDT = 11.7;
const MIN_EXECUTION_SCORE = 80;
const FAST_WATCH_ROUNDS = 3; // Maks 3x60 detik (selesai aman sebelum siklus 5 menit berikutnya)
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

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

function writeGitHubStepSummary(params: {
  modeData: string;
  wallet: WalletBalance;
  perf: PerformanceStats;
  openPositions: BybitPosition[];
  actionable: TradingSignal[];
  rejectedOrBlocked: TradingSignal[];
  execLogs: string[];
}) {
  const summaryPath = process.env.GITHUB_STEP_SUMMARY?.trim();
  if (!summaryPath) return;

  const { modeData, wallet, perf, openPositions, actionable, rejectedOrBlocked, execLogs } = params;
  const waktuWib = new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Jakarta' }) + ' WIB';

  const perCoinStr =
    perf.byCoin.length > 0
      ? perf.byCoin
          .map(
            (c) =>
              `${c.symbol}: ${c.wins}W/${c.losses}L (${c.winRatePct.toFixed(0)}%, ${c.netPnlUsdt >= 0 ? '+' : ''}$${c.netPnlUsdt.toFixed(2)})`
          )
          .join(' | ')
      : 'Belum ada transaksi tertutup';

  const posLines =
    openPositions.length > 0
      ? openPositions
          .map(
            (p) =>
              `- **${p.symbol} (${p.side})**: Qty \`${p.size}\` | Entry \`${p.avgPrice}\` | Mark \`${p.markPrice}\` | PnL: \`$${p.unrealisedPnl.toFixed(2)}\` | SL \`${p.stopLoss}\` / TP \`${p.takeProfit}\``
          )
          .join('\n')
      : '- Tidak ada posisi aktif (Cash is King)';

  const radarLines = [
    ...actionable.map(
      (s) =>
        `| ${s.pair} | ${s.direction} | ${s.confidenceScore}/100 (${s.signalQualityGrade}) | ${s.status} | ${s.confidenceScore >= MIN_EXECUTION_SCORE ? '✅ LOLOS' : `⏭️ Skor < ${MIN_EXECUTION_SCORE}`} |`
    ),
    ...rejectedOrBlocked.map((r) => {
      const reason = r.stopConditionReason || r.riskValidation.vetoReasons[0] || 'Belum memenuhi syarat';
      return `| ${r.pair} | ${r.direction} | ${r.confidenceScore}/100 | ${r.status} | ❌ ${reason} |`;
    }),
  ].join('\n');

  const aksiLines = execLogs.length > 0 ? execLogs.map((l) => `- ${l}`).join('\n') : '- Tidak ada aksi eksekusi baru';

  const md = [
    `### 🤖 Ringkasan Patroli Bybit Quant Bot (${waktuWib})`,
    `- **Mode:** \`${LIVE_EXECUTION_ENABLED ? 'LIVE REAL MONEY' : 'DRY-RUN'}\` (${modeData})`,
    `- **Saldo:** \`$${wallet.equityUsdt.toFixed(2)}\` (Tersedia: \`$${wallet.availableUsdt.toFixed(2)}\`) | **Surplus:** \`${perf.surplusUsdt >= 0 ? '+' : ''}$${perf.surplusUsdt.toFixed(2)} (${perf.surplusPct >= 0 ? '+' : ''}${perf.surplusPct.toFixed(2)}%)\``,
    `- **Performa (50 Trade):** \`${perf.wins}W / ${perf.losses}L\` | **Win Rate:** \`${perf.winRatePct.toFixed(1)}%\` | **Avg Win:** \`+$${perf.avgWinUsdt.toFixed(2)}\` | **Avg Loss:** \`$${perf.avgLossUsdt.toFixed(2)}\``,
    `- **Win Rate Per Koin:** ${perCoinStr}`,
    ``,
    `#### 📌 Posisi Aktif`,
    posLines,
    ``,
    `#### 📡 Radar Diagnosa Koin`,
    `| Pair | Arah | Skor | Status | Diagnosa |`,
    `| :--- | :---: | :---: | :---: | :--- |`,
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

  // 2. Cek saldo, performa, posisi, order aktif, dan spesifikasi instrumen
  await bybitClient.refreshInstruments();
  const [wallet, openPositions, rawOpenOrders, tickers] = await Promise.all([
    getUsdtBalance(INITIAL_CAPITAL_USDT),
    getOpenPositions(),
    getOpenOrders(),
    bybitClient.getTickers(),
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

  const execLogs: string[] = [];
  let hasRealAction = false;

  // 2B. Bersihkan order antre GTC yang timeout (>= 30m) atau drift (>= 0.60%)
  const { logs: cancelLogs, cancelledIds } = await cancelStaleOpenOrders(rawOpenOrders, tickers, 30, 0.006);
  if (cancelLogs.length > 0) {
    execLogs.push(...cancelLogs);
    if (cancelledIds.size > 0) hasRealAction = true;
  }
  const openOrders = rawOpenOrders.filter((o) => !cancelledIds.has(o.orderId));

  // 2C. Kelola posisi aktif (SL+ & Trailing Stop)
  if (openPositions.length > 0) {
    const managed = await manageActivePositions(openPositions, (sym) => bybitClient.getInstrument(sym));
    execLogs.push(...managed.logs);
    if (managed.hasAction) hasRealAction = true;
  }

  const BOT_RISK_CONFIG = {
    ...DEFAULT_RISK_CONFIG,
    capitalIdr: Math.round(wallet.equityUsdt * 16_200),
    idrPerUsd: 16_200,
    maxConcurrentPositions: 2,
  };

  // 3. Analisa MTF seluruh koin target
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

  // Urutkan ulang sinyal layak dengan Relative Strength (RS) vs BTC sebagai pemecah seri
  const btcChg24h = tickers.find((t) => t.symbol === 'BTCUSDT')?.priceChange24hPct ?? 0;
  actionable.sort((a, b) => {
    if (b.confidenceScore !== a.confidenceScore) return b.confidenceScore - a.confidenceScore;
    const chgA = tickers.find((t) => t.symbol === a.pair)?.priceChange24hPct ?? 0;
    const chgB = tickers.find((t) => t.symbol === b.pair)?.priceChange24hPct ?? 0;
    const rsA = a.direction === 'LONG' ? chgA - btcChg24h : btcChg24h - chgA;
    const rsB = b.direction === 'LONG' ? chgB - btcChg24h : btcChg24h - chgB;
    return rsB - rsA;
  });
  
  const modeData = signals[0]?.dataMode ?? 'UNKNOWN';

  console.log(`\n📊 Hasil Scan (${modeData} MODE) | Posisi Aktif: ${openPositions.length} | Order Antre: ${openOrders.length}`);
  console.log(`- Sinyal Layak: ${actionable.length} | Ditolak/Menunggu: ${rejectedOrBlocked.length}`);

  // 4. Eksekusi sinyal terbaik (LIVE, ENTRY_READY, skor >= 80 + Circuit Breaker)
  if (perf.coolingOffActive) {
    const cbMsg = `🧊 [CIRCUIT BREAKER AKTIF] 3x SL beruntun — Jeda entry baru tersisa ${perf.coolingOffHoursLeft.toFixed(1)} jam.`;
    console.log(cbMsg);
    execLogs.push(cbMsg);
  } else if (perf.halfSizeActive) {
    console.log(`⚠️ [CB HALF-SIZE AKTIF] 2x SL beruntun — Ukuran posisi dipotong 50% & hanya izinkan Excellent (>= 90).`);
  }

  const effectiveMinScore = perf.halfSizeActive ? 90 : MIN_EXECUTION_SCORE;
  let activeCount = openPositions.length + openOrders.filter((o) => !o.reduceOnly).length;

  for (const s of actionable) {
    const isScoreQualified = s.confidenceScore >= effectiveMinScore;
    console.log(
      `${isScoreQualified ? '✅' : '⏭️'} [${s.status}] ${s.pair} ${s.direction} | Skor: ${s.confidenceScore}/100 (${s.signalQualityGrade}) | ` +
        `Entry: ${s.entryPrice} | SL: ${s.stopLoss} | TP1: ${s.takeProfit1} | Net RRR: 1:${s.netRiskRewardRatio}` +
        `${isScoreQualified ? '' : ` | Lewat (Skor < ${effectiveMinScore})`}`
    );

    const alreadyInPair =
      openPositions.some((p) => p.symbol === s.pair) ||
      openOrders.some((o) => o.symbol === s.pair && !o.reduceOnly);

    if (
      !perf.coolingOffActive &&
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
        wallet.availableUsdt,
        perf.halfSizeActive
      );
      execLogs.push(msg);
      hasRealAction = true;
      activeCount++;
    }
  }

  for (const r of rejectedOrBlocked) {
    const reason =
      r.stopConditionReason || r.riskValidation.vetoReasons[0] || 'Belum memenuhi syarat MTF/SMC';
    console.log(`⏳ [${r.status}] ${r.pair} (${r.direction}, Skor ${r.confidenceScore}) -> ${reason}`);
  }

  for (const log of execLogs) console.log(log);

  // 5. Tulis GitHub Step Summary (selalu aktif agar mudah dipantau dari HP)
  writeGitHubStepSummary({
    modeData,
    wallet,
    perf,
    openPositions,
    actionable,
    rejectedOrBlocked,
    execLogs,
  });

  // 6. Anti-Spam Google Sheets: hanya kirim saat ada aksi nyata (Order baru, Cancel, atau Trailing aktif)
  if (hasRealAction) {
    await sendToGoogleSheets({
      tanggal: new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Jakarta' }),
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
  // 7. FAST WATCH 60 DETIK (Hanya aktif jika ada posisi terbuka yang belum Trailing Stop)
  let watchPositions = await getOpenPositions();
  const needsWatch = () => watchPositions.some((p) => p.trailingStop === 0);

  if (needsWatch()) {
    console.log(`\n🔥 [FAST WATCH 60s AKTIF] Mengawasi ${watchPositions.length} posisi terbuka (Maks ${FAST_WATCH_ROUNDS} menit)...`);

    for (let round = 1; round <= FAST_WATCH_ROUNDS; round++) {
      await sleep(60_000);
      watchPositions = await getOpenPositions();

      if (watchPositions.length === 0) {
        console.log(`✅ [FAST WATCH #${round}] Semua posisi sudah tertutup (TP/SL). Berhenti.`);
        break;
      }

      const managed = await manageActivePositions(watchPositions, (sym) => bybitClient.getInstrument(sym));
      console.log(`⏱️ [FAST WATCH #${round}/${FAST_WATCH_ROUNDS}]`);
      for (const log of managed.logs) console.log('  ', log);

      // Jika Tingkat 1 / Tingkat 2 / Stale terpicu saat Fast Watch -> langsung lapor Google Sheets
      if (managed.hasAction) {
        const latestWallet = await getUsdtBalance(INITIAL_CAPITAL_USDT);
        const latestPerf = await getPerformanceStats(INITIAL_CAPITAL_USDT, latestWallet.equityUsdt);
        await sendToGoogleSheets({
          tanggal: new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Jakarta' }),
          mode_data: modeData,
          saldo_usdt: Number(latestWallet.equityUsdt.toFixed(2)),
          surplus_usdt: Number(latestPerf.surplusUsdt.toFixed(2)),
          win_rate_pct: Number(latestPerf.winRatePct.toFixed(1)),
          menang_kalah: `${latestPerf.wins}W/${latestPerf.losses}L`,
          aksi: managed.logs.filter((l) => !l.startsWith('📌')).join(' | '),
          sinyal_layak: 0,
          daftar_sinyal: [],
        });
      }

      // Cek ulang: jika semua posisi sudah mengaktifkan Trailing Stop, hentikan Fast Watch
      watchPositions = await getOpenPositions();
      if (!needsWatch()) {
        console.log(`🛡️ [FAST WATCH SELESAI] Trailing Stop server Bybit sudah aktif pada semua posisi.`);
        break;
      }
    }
  }
}

main().catch((err) => {
  console.error('❌ Fatal Error:', err);
  process.exit(1);
});
