import { setupNonUsBybitProxy } from './src/bot/proxyFinder';
import { analyzeMultiTimeframe, generateTradingSignal } from './src/core/scalperV2Engine';
import { rankSignals } from './src/core/signalRanker';
import { DEFAULT_RISK_CONFIG } from './src/engines/riskEngine';
import { bybitClient } from './src/server/bybitClient';
import type { Candle, Timeframe, TradingSignal } from './src/shared/types';

// Daftar koin prioritas (bebas disesuaikan)
const TARGET_SYMBOLS = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT', 'SUIUSDT'];
const TIMEFRAMES: Timeframe[] = ['240', '60', '15', '5', '1'];

async function sendToGoogleSheets(payload: Record<string, unknown>) {
  const webhook = process.env.GOOGLE_SHEETS_WEBHOOK_URL?.trim();
  if (!webhook) {
    console.log('ℹ️ GOOGLE_SHEETS_WEBHOOK_URL belum diisi, skip kirim ke Sheets.');
    return;
  }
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
  console.log('🚀 Memulai Patroli Bybit Quant Bot (TS)...');

  // 1. Atur jalur koneksi (Prioritas: Relay Vercel Singapura -> Fallback: Proxy Publik)
  const bybitBase = process.env.BYBIT_API_BASE?.trim();
  const relaySecret = process.env.RELAY_SECRET?.trim();

  if (bybitBase) {
    console.log('✅ Menggunakan jalur Relay Vercel Singapura:', bybitBase);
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

  // 2. Tarik data instrumen & ticker dari Bybit
  await bybitClient.refreshInstruments();
  // Cek diagnosa koneksi langsung ke Relay
  const testRes = await fetch(`${bybitBase}/v5/market/time`).catch((e) => e);
  if (testRes instanceof Response) {
    console.log('🔎 Tes Relay HTTP:', testRes.status, (await testRes.text()).slice(0, 150));
  } else {
    console.log('🔎 Tes Relay Error:', testRes);
  }
  console.log('🔎 Health BybitClient:', JSON.stringify(bybitClient.getHealth().bybitRest));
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
      riskConfig: DEFAULT_RISK_CONFIG,
      currentOpenPositions: 0,
      todayRealizedLossPct: 0,
    });

    signals.push(signal);
  }

  const { actionable, rejectedOrBlocked } = rankSignals(signals);

  console.log(`\n📊 Hasil Scan (${signals[0]?.dataMode ?? 'UNKNOWN'} MODE):`);
  console.log(`- Sinyal Layak (Actionable): ${actionable.length}`);
  console.log(`- Ditolak / Menunggu: ${rejectedOrBlocked.length}`);

  for (const s of actionable) {
    console.log(
      `✅ [${s.status}] ${s.pair} ${s.direction} | Skor: ${s.confidenceScore}/100 (${s.signalQualityGrade}) | ` +
        `Entry: ${s.entryPrice} | SL: ${s.stopLoss} | TP1: ${s.takeProfit1} | TP2: ${s.takeProfit2} | Net RRR: 1:${s.netRiskRewardRatio}`
    );
  }

  // 3. Kirim ringkasan ke Google Sheets
  await sendToGoogleSheets({
    tanggal: new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Jakarta' }),
    mode_data: signals[0]?.dataMode ?? 'UNKNOWN',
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
