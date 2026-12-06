import { appendFileSync } from 'fs';
import {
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
const STAGGER_ENTRY_COOLDOWN_MIN = 45; // Jeda minimal 45 menit antara posisi 1 & posisi 2
const TIMEFRAMES: Timeframe[] = ['240', '60', '15', '5', '3', '1'];
const INITIAL_CAPITAL_USDT = 11.7;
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

async function fetchKandangFromSheets(): Promise> {
  const result = new Map<string, { level: number; sisaHari: number }>();
  const webhook = process.env.GOOGLE_SHEETS_WEBHOOK_URL?.trim();
  if (!webhook) return result;
  try {
    const res = await fetch(webhook, { method: 'GET', signal: AbortSignal.timeout(10_000) });
    const json = (await res.json()) as {
      ok?: boolean;
      activeKandang?: Array<{ symbol: string; level: number; sisaHari: number }>;
    };
    if (json.ok && Array.isArray(json.activeKandang)) {
      for (const item of json.activeKandang) {
        result.set(item.symbol, { level: item.level, sisaHari: item.sisaHari });
      }
    }
  } catch (err) {
    console.error('⚠️ Gagal baca Kandang_Koin (lanjut tanpa blokir kandang):', err);
  }
  return result;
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
  } = params;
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
    `- **Dynamic Screener (Top ${screenedSymbols.length}):** \`${screenedSymbols.join(', ')}\``,
    `- **Cooldown Koin (Pasca-SL):** ${cooldownStr}`,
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
    const managed = await manageActivePositions(openPositions);
    execLogs.push(...managed.logs);
  }

  const BOT_RISK_CONFIG = {
  ...DEFAULT_RISK_CONFIG,
  capitalIdr: 10_000_000, // Modal referensi untuk 10-Gate Filter
  idrPerUsd: 16_200,
  riskPerTradePct: 0.75,
  maxConcurrentPositions: 2,
  maxLeverage: 10,        // Selaras dengan Gate 8 (BALANCED)
};

  // Ambil timestamp posisi/order terakhir yang masih aktif
  const activeTimestamps = [
    ...openPositions.map((p) =>
      Number((p as { updatedTime?: string | number; createdTime?: string | number }).createdTime ??
        (p as { updatedTime?: string | number }).updatedTime ?? 0)
    ),
    ...openOrders
      .filter((o) => !o.reduceOnly)
      .map((o) => Number((o as { createdTime?: string | number }).createdTime ?? 0)),
  ].filter((t) => Number.isFinite(t) && t > 0);

  const lastEntryTimestampMs = activeTimestamps.length > 0 ? Math.max(...activeTimestamps) : null;
  const entryCooldownMs = STAGGER_ENTRY_COOLDOWN_MIN * 60 * 1000;

  // 2D. Sinkronisasi & ambil daftar koin yang sedang dikandangkan (Google Sheets)
  await syncKandangToSheets(perf.byCoin);
  const kandangMap = await fetchKandangFromSheets();
  if (kandangMap.size > 0) {
    const kList = Array.from(kandangMap.entries())
      .map(([sym, info]) => `${sym} (Lv.${info.level}, sisa ${info.sisaHari}h)`)
      .join(', ');
    console.log(`🔒 Koin di Kandang (diblokir dari Screener): ${kList}`);
  }

  // 3. Dynamic Screener: kecualikan koin cooldown 8 jam + koin di Kandang
  const excludedSymbols = new Set<string>([
    ...coinCooldowns.keys(),
    ...kandangMap.keys(),
  ]);
  const screenedSymbols = await bybitClient.getScreenedSymbols(SCREENER_TOP_N, excludedSymbols);
    SCREENER_TOP_N,
    new Set(coinCooldowns.keys())
  );
  console.log(`🔎 Dynamic Screener Top ${screenedSymbols.length}: ${screenedSymbols.join(', ')}`);

  const signals: TradingSignal[] = [];
  for (const symbol of screenedSymbols) {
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
        currentOpenPositions: openPositions.length + openOrders.filter((o) => !o.reduceOnly).length,
        lastEntryTimestampMs,
        entryCooldownMs,
        todayRealizedLossPct: 0,
      })
    );
  }

  const { actionable, rejectedOrBlocked } = rankSignals(signals);
  
  const modeData = signals[0]?.dataMode ?? 'UNKNOWN';

  console.log(`\n📊 Hasil Scan (${modeData} MODE) | Posisi Aktif: ${openPositions.length} | Order Antre: ${openOrders.length}`);
  console.log(`- Sinyal Layak: ${actionable.length} | Ditolak/Menunggu: ${rejectedOrBlocked.length}`);

  // 4. Eksekusi sinyal terbaik (LIVE, ENTRY_READY, skor >= 80 + Circuit Breaker)

  const effectiveMinScore = MIN_EXECUTION_SCORE;
  let activeCount = openPositions.length + openOrders.filter((o) => !o.reduceOnly).length;
  let openedThisCycle = 0;
  let firstEntryWasExcellent = false;

  const isWithinStaggerCooldown =
    lastEntryTimestampMs !== null && Date.now() - lastEntryTimestampMs < entryCooldownMs;
  const sisaMenitCooldown = isWithinStaggerCooldown
    ? Math.ceil((entryCooldownMs - (Date.now() - lastEntryTimestampMs!)) / 60000)
    : 0;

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
      modeData === 'LIVE' &&
      s.status === 'ENTRY_READY' &&
      isScoreQualified &&
      !alreadyInPair &&
      activeCount < BOT_RISK_CONFIG.maxConcurrentPositions
    ) {
      const isExcellent = s.confidenceScore >= 90;

      // Aturan Smart Stagger Lock: dilarang double order jika keduanya Very Good (< 90)
      if (openedThisCycle > 0 && !firstEntryWasExcellent && !isExcellent) {
        execLogs.push(
          `🛡️ [SMART STAGGER] ${s.pair} (Skor ${s.confidenceScore}) ditahan: koin 1 & 2 sama-sama Very Good (< 90).`
        );
        break;
      }

      if (openedThisCycle === 0 && activeCount > 0 && isWithinStaggerCooldown && !isExcellent) {
        execLogs.push(
          `🛡️ [SMART STAGGER] ${s.pair} (Skor ${s.confidenceScore}) ditahan ${sisaMenitCooldown}m lagi (hanya Excellent ≥ 90 yang boleh bypass).`
        );
        continue;
      }

      const msg = await placeLimitMakerEntry(
        s,
        bybitClient.getInstrument(s.pair),
        wallet.equityUsdt,
        wallet.availableUsdt,
        false
      );
      execLogs.push(msg);
      if (msg.startsWith('🚀') || msg.startsWith('🧪')) {
        hasRealAction = true;
        activeCount++;
        openedThisCycle++;
        if (openedThisCycle === 1 && isExcellent) {
          firstEntryWasExcellent = true;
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
  });

  // 6. Anti-Spam Google Sheets: hanya kirim saat ada aksi nyata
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
}

main().catch((err) => {
  console.error('❌ Fatal Error:', err);
  process.exit(1);
});
