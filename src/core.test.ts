import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { validateCandleIntegrity } from './candleIntegrity';
import {
  FundingRateCache,
  calculateHistoricalFundingSettlement,
  calculateProspectiveFundingProjection,
  computeSingleSettlementCashflow,
  getCrossedSettlementTimestamps,
  validateFundingDataFreshness,
} from './fundingEngine';
import { calculateCompleteNetPnl } from './pnlCalculator';
import {
  DEFAULT_SIGNAL_WEIGHTS,
  evaluateFinalEligibility,
  rankSignals,
  scoreQuantitativeComponents,
  validateSignalMetrics,
} from './signalRanker';
import { analyzeMultiTimeframe, generateTradingSignal } from './scalperV2Engine';
import { DEFAULT_RISK_CONFIG } from '../engines/riskEngine';
import { ClientWsManager, computeBackoffWithJitter } from '../services/wsManager';
import type {
  Candle,
  DerivativesMetrics,
  FundingRateData,
  InstrumentSpec,
  MarketTicker,
  OrderBookSnapshot,
  Timeframe,
} from '../shared/types';

function makeConfirmedCandles(
  count: number,
  tfMs: number,
  nowMs: number,
  startPrice = 60000,
  step = 25
): Candle[] {
  const latestClosedOpen = Math.floor((nowMs - tfMs) / tfMs) * tfMs;
  const firstTs = latestClosedOpen - (count - 1) * tfMs;
  const out: Candle[] = [];
  let price = startPrice;
  for (let i = 0; i < count; i++) {
    const wave = Math.sin(i * 0.4) * Math.abs(step) * 1.4;
    const open = price;
    const close = Math.max(1, price + step + wave);
    const high = Math.max(open, close) + Math.abs(step) * 1.2 + 0.5;
    const low = Math.min(open, close) - Math.abs(step) * 1.1 - 0.5;
    const volume = 1000 + i * 10;
    out.push({
      timestamp: firstTs + i * tfMs,
      open,
      high,
      low,
      close,
      volume,
      turnover: volume * close,
    });
    price = close;
  }
  return out;
}

function makeHealthyContext(nowMs: number) {
  const spec: InstrumentSpec = {
    symbol: 'ETHUSDT',
    baseCoin: 'ETH',
    quoteCoin: 'USDT',
    category: 'linear',
    marketType: 'USDT_PERP',
    isPriority: true,
    tickSize: 0.01,
    qtyStep: 0.01,
    minOrderQty: 0.01,
    maxLeverage: 50,
    fundingIntervalHours: 8,
    status: 'Trading',
  };

  const candles: Record<Timeframe, Candle[]> = {
    '1': makeConfirmedCandles(90, 60_000, nowMs, 3200, 1.2),
    '5': makeConfirmedCandles(90, 300_000, nowMs, 3150, 2.2),
    '15': makeConfirmedCandles(90, 900_000, nowMs, 3050, 4.1),
    '60': makeConfirmedCandles(90, 3_600_000, nowMs, 2900, 7.5),
    '240': makeConfirmedCandles(90, 14_400_000, nowMs, 2600, 14.0),
  };

  const lastPrice = candles['15'][candles['15'].length - 1].close;
  const ticker: MarketTicker = {
    symbol: 'ETHUSDT',
    category: 'linear',
    marketType: 'USDT_PERP',
    isPriority: true,
    lastPrice,
    markPrice: lastPrice,
    indexPrice: lastPrice,
    priceChange24hPct: 3.1,
    high24h: lastPrice * 1.02,
    low24h: lastPrice * 0.96,
    volume24h: 120_000,
    turnover24h: 400_000_000,
    bid1Price: lastPrice - 0.05,
    ask1Price: lastPrice + 0.05,
    spreadPct: 0.003,
    fundingRate: 0.0001,
    nextFundingTime: nowMs + 2 * 3600_000,
    openInterest: 95_000,
    openInterestValue: 300_000_000,
    timestamp: nowMs,
    dataMode: 'DEMO',
  };

  const orderBook: OrderBookSnapshot = {
    symbol: 'ETHUSDT',
    timestamp: nowMs,
    bids: [{ price: lastPrice - 0.05, size: 50 }],
    asks: [{ price: lastPrice + 0.05, size: 30 }],
    bestBid: lastPrice - 0.05,
    bestAsk: lastPrice + 0.05,
    spreadPct: 0.003,
    imbalanceRatio: 1.66,
    imbalanceScore: 25,
  };

  const fundingData: FundingRateData = {
    symbol: 'ETHUSDT',
    category: 'linear',
    actualFundingRate: 0.0001,
    fundingIntervalHours: 8,
    nextFundingTimestamp: nowMs + 2 * 3600_000,
    receivedTimestamp: nowMs,
    freshnessMs: 0,
    dataSource: 'BYBIT_V5_DEMO',
    validationStatus: 'VALID',
    fundingType: 'PROJECTED_ESTIMATED',
    historicalRates: [],
  };

  const derivatives: DerivativesMetrics = {
    openInterest: 95_000,
    openInterestChangePct24h: 4.5,
    fundingRate: 0.0001,
    fundingIntervalHours: 8,
    nextFundingTime: nowMs + 2 * 3600_000,
    fundingStatus: 'VALID',
    fundingData,
    longShortRatio: 1.2,
    estimatedLiquidationBias: 'SHORT_SQUEEZE',
    currentVolume: 2100,
    averageVolume: 1300,
    relativeVolume: 1.61,
    volumeSpikeDetected: true,
  };

  return { spec, candles, ticker, orderBook, derivatives };
}

test('Signal Ranker Stage 1–4: validasi ketat metrik, skoring tanpa AI, dan tidak memutasi INSUFFICIENT_DATA', () => {
  const now = 1_760_100_000_000;
  const ctx = makeHealthyContext(now);
  const mtf = analyzeMultiTimeframe('ETHUSDT', ctx.candles, ctx.derivatives, ctx.orderBook, 'DEMO', now);

  // 1. Data lengkap valid -> valid: true
  const validDiag = validateSignalMetrics({ ticker: ctx.ticker, mtf, nowMs: now });
  assert.equal(validDiag.valid, true);
  assert.equal(validDiag.missingMetrics.length, 0);
  assert.equal(validDiag.invalidMetrics.length, 0);

  // 2. Skoring 5 komponen (30/25/20/15/10) tanpa AI
  const breakdown = scoreQuantitativeComponents({ mtf, direction: 'LONG', weights: DEFAULT_SIGNAL_WEIGHTS });
  assert.ok(breakdown.weightedTotal >= 60 && breakdown.weightedTotal <= 100);
  assert.equal(evaluateFinalEligibility(92).grade, 'Excellent');
  assert.equal(evaluateFinalEligibility(55).eligibleForPublishing, false);

  // 3. RSI atau EMA hilang -> invalid
  const missingRsiMtf = structuredClone(mtf);
  missingRsiMtf.timeframes['15'].indicators.rsi14 = null;
  missingRsiMtf.timeframes['15'].indicators.ema20 = null;
  const missingDiag = validateSignalMetrics({ ticker: ctx.ticker, mtf: missingRsiMtf, nowMs: now });
  assert.equal(missingDiag.valid, false);
  assert.ok(missingDiag.missingMetrics.includes('15M.rsi14'));
  assert.ok(missingDiag.missingMetrics.includes('15M.ema20'));

  // 4. MACD NaN / ATR <= 0 -> invalidMetrics
  const badMacdAtrMtf = structuredClone(mtf);
  badMacdAtrMtf.timeframes['15'].indicators.macd = { line: Number.NaN, signal: 1, histogram: 0 };
  badMacdAtrMtf.timeframes['15'].indicators.atr14 = -5;
  const badMacdDiag = validateSignalMetrics({ ticker: ctx.ticker, mtf: badMacdAtrMtf, nowMs: now });
  assert.equal(badMacdDiag.valid, false);
  assert.ok(badMacdDiag.invalidMetrics.includes('15M.macd'));
  assert.ok(badMacdDiag.invalidMetrics.includes('15M.atr14'));

  // 5. Struktur & volume hilang (null) -> missingMetrics (bukan fallback 0/1)
  const noVolStructMtf = structuredClone(mtf);
  noVolStructMtf.timeframes['15'].structure.supportLevels = [];
  noVolStructMtf.timeframes['15'].structure.resistanceLevels = [];
  noVolStructMtf.derivatives.relativeVolume = null;
  const noVolDiag = validateSignalMetrics({ ticker: ctx.ticker, mtf: noVolStructMtf, nowMs: now });
  assert.equal(noVolDiag.valid, false);
  assert.ok(noVolDiag.missingMetrics.includes('15M.supportResistance'));
  assert.ok(noVolDiag.missingMetrics.includes('volume.relativeVolume'));

  // 6. Data ticker kedaluwarsa (stale)
  const staleDiag = validateSignalMetrics({
    ticker: { ...ctx.ticker, timestamp: now - 300_000 },
    mtf,
    nowMs: now,
  });
  assert.equal(staleDiag.valid, false);
  assert.ok(staleDiag.invalidMetrics.some((m) => m.startsWith('ticker.stale')));

  // 7. rankSignals mempertahankan pemisahan antara sinyal aktif dan yang tertolak
  const validSignal = generateTradingSignal({
    ticker: ctx.ticker,
    instrument: ctx.spec,
    mtf,
    riskConfig: DEFAULT_RISK_CONFIG,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    nowMs: now,
  });
  const insufficientSignal = generateTradingSignal({
    ticker: ctx.ticker,
    instrument: ctx.spec,
    mtf: missingRsiMtf,
    riskConfig: DEFAULT_RISK_CONFIG,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    nowMs: now,
  });
  assert.equal(insufficientSignal.status, 'INSUFFICIENT_DATA');

  const ranked = rankSignals([insufficientSignal, validSignal]);
  assert.equal(ranked.actionable.length, 1);
  assert.equal(ranked.rejectedOrBlocked.length, 1);
  assert.equal(ranked.rejectedOrBlocked[0].status, 'INSUFFICIENT_DATA');
});

test('Funding Engine: arah pembayaran (+/-), jumlah settlement dilewati, proyeksi estimasi, kedaluwarsa, & cache', async () => {
  // LONG + rate positif -> bayar funding (cashflow < 0)
  assert.ok(computeSingleSettlementCashflow('LONG', 1000, 0.0005) < 0);
  // SHORT + rate positif -> terima funding (cashflow > 0)
  assert.ok(computeSingleSettlementCashflow('SHORT', 1000, 0.0005) > 0);
  // LONG + rate negatif -> terima funding (cashflow > 0)
  assert.ok(computeSingleSettlementCashflow('LONG', 1000, -0.0005) > 0);
  // SHORT + rate negatif -> bayar funding (cashflow < 0)
  assert.ok(computeSingleSettlementCashflow('SHORT', 1000, -0.0005) < 0);

  const anchor = 1_760_000_000_000;
  // 0 settlement terlewati
  const zeroCross = getCrossedSettlementTimestamps(anchor - 1000_000, anchor - 500_000, anchor, 8);
  assert.equal(zeroCross.length, 0);
  // 2 settlement terlewati
  const twoCross = getCrossedSettlementTimestamps(anchor - 1000, anchor + 8 * 3600_000 + 1000, anchor, 8);
  assert.equal(twoCross.length, 2);

  // Historis: 0 vs multi settlement
  const zeroHist = calculateHistoricalFundingSettlement({
    direction: 'LONG',
    positionValueAtSettlementUsd: 1000,
    openedAtMs: anchor + 1000,
    closedAtMs: anchor + 3600_000,
    historicalRates: [{ symbol: 'BTCUSDT', fundingRate: 0.0002, fundingRateTimestamp: anchor }],
    fundingIntervalHours: 8,
  });
  assert.equal(zeroHist.fundingType, 'SETTLED_ZERO');
  assert.equal(zeroHist.signedCashflowUsd, 0);

  const multiHist = calculateHistoricalFundingSettlement({
    direction: 'LONG',
    positionValueAtSettlementUsd: 1000,
    openedAtMs: anchor - 1000,
    closedAtMs: anchor + 8 * 3600_000 + 1000,
    historicalRates: [
      { symbol: 'BTCUSDT', fundingRate: 0.0001, fundingRateTimestamp: anchor },
      { symbol: 'BTCUSDT', fundingRate: 0.0002, fundingRateTimestamp: anchor + 8 * 3600_000 },
    ],
    fundingIntervalHours: 8,
  });
  assert.equal(multiHist.fundingType, 'HISTORICAL');
  assert.equal(multiHist.settlementsCrossed, 2);
  assert.equal(multiHist.isEstimated, false);
  assert.ok(Math.abs(multiHist.signedCashflowUsd - -0.3) < 1e-5);

  // Proyeksi mendatang diberi label PROJECTED_ESTIMATED & isEstimated=true
  const now = anchor;
  const freshFunding: FundingRateData = {
    symbol: 'BTCUSDT',
    category: 'linear',
    actualFundingRate: 0.00015,
    fundingIntervalHours: 8,
    nextFundingTimestamp: now + 2 * 3600_000,
    receivedTimestamp: now,
    freshnessMs: 0,
    dataSource: 'BYBIT_V5_LIVE',
    validationStatus: 'VALID',
    fundingType: 'PROJECTED_ESTIMATED',
    historicalRates: [],
  };
  const proj = calculateProspectiveFundingProjection({
    direction: 'SHORT',
    positionValueUsd: 2000,
    openedAtMs: now,
    estimatedHoldingHours: 5,
    fundingData: freshFunding,
  });
  assert.equal(proj.fundingType, 'PROJECTED_ESTIMATED');
  assert.equal(proj.isEstimated, true);
  assert.equal(proj.settlementsCrossed, 1);
  assert.ok(proj.signedCashflowUsd > 0);

  // Stale -> STALE, unavailable -> FUNDING_UNAVAILABLE
  const staleCheck = validateFundingDataFreshness(
    { ...freshFunding, receivedTimestamp: now - 300_000 },
    now
  );
  assert.equal(staleCheck.validationStatus, 'STALE');

  const unavailableProj = calculateProspectiveFundingProjection({
    direction: 'LONG',
    positionValueUsd: 1000,
    openedAtMs: now,
    estimatedHoldingHours: 6,
    fundingData: { ...freshFunding, actualFundingRate: null, validationStatus: 'FUNDING_UNAVAILABLE' },
    requireFundingData: true,
  });
  assert.equal(unavailableProj.fundingType, 'FUNDING_UNAVAILABLE');

  // Cache deduplication check
  const cache = new FundingRateCache();
  let calls = 0;
  const fetcher = async () => {
    calls++;
    return { ...freshFunding, receivedTimestamp: Date.now() };
  };
  const [a, b] = await Promise.all([
    cache.getOrFetch('linear', 'BTCUSDT', fetcher),
    cache.getOrFetch('linear', 'BTCUSDT', fetcher),
  ]);
  assert.equal(calls, 1);
  assert.equal(a.symbol, 'BTCUSDT');
  assert.equal(b.symbol, 'BTCUSDT');
});

test('PnL Calculator: menghitung entry/exit fee, spread, slippage, anti-double-counting, Net ROI & Net R:R', () => {
  const zeroFunding = {
    direction: 'LONG' as const,
    fundingType: 'SETTLED_ZERO' as const,
    settlementsCrossed: 0,
    settlementTimestamps: [],
    signedCashflowUsd: 0,
    fundingCostUsd: 0,
    isEstimated: false,
    label: 'Nol',
  };

  // LONG profit dengan biaya lengkap
  const longWin = calculateCompleteNetPnl({
    direction: 'LONG',
    qty: 1,
    entryPrice: 1000,
    exitPrice: 1100,
    leverage: 5,
    entryFeePct: 0.055,
    exitFeePct: 0.055,
    spreadPct: 0.02,
    entrySlippagePct: 0.03,
    exitSlippagePct: 0.03,
    fundingSettlement: {
      ...zeroFunding,
      fundingType: 'HISTORICAL',
      settlementsCrossed: 1,
      signedCashflowUsd: -0.5,
      fundingCostUsd: 0.5,
    },
    riskLossUsd: 25,
  });
  // Gross = +100; EntryFee = 0.55; ExitFee = 0.605; Spread = 0.2; EntrySlip = 0.3; ExitSlip = 0.33; FundingCost = 0.5
  // Net = 100 - (0.55 + 0.605 + 0.2 + 0.3 + 0.33 + 0.5) = 97.515
  assert.equal(longWin.grossPnlUsd, 100);
  assert.ok(Math.abs(longWin.totalTradingFeesUsd - 1.155) < 1e-4);
  assert.ok(Math.abs(longWin.netPnlUsd - 97.515) < 1e-4);
  assert.ok(longWin.netRoiPct > 0);
  assert.ok(longWin.netRiskReward > 3.5);

  // SHORT loss
  const shortLoss = calculateCompleteNetPnl({
    direction: 'SHORT',
    qty: 2,
    entryPrice: 500,
    exitPrice: 520,
    leverage: 10,
    entryFeePct: 0.055,
    exitFeePct: 0.055,
    spreadPct: 0.02,
    entrySlippagePct: 0.02,
    exitSlippagePct: 0.02,
    fundingSettlement: { ...zeroFunding, direction: 'SHORT' },
    riskLossUsd: 40,
  });
  assert.equal(shortLoss.grossPnlUsd, -40);
  assert.ok(shortLoss.netPnlUsd < -40);
  assert.equal(shortLoss.netRiskReward, 0);

  // Anti-double-counting ketika fill price sudah memasukkan spread & slippage
  const noDoubleCount = calculateCompleteNetPnl({
    direction: 'LONG',
    qty: 1,
    entryPrice: 1000,
    exitPrice: 1100,
    leverage: 5,
    entryFeePct: 0.055,
    exitFeePct: 0.055,
    spreadPct: 0.05,
    entrySlippagePct: 0.04,
    exitSlippagePct: 0.04,
    fundingSettlement: zeroFunding,
    fillIncludesSpread: true,
    fillIncludesSlippage: true,
  });
  assert.equal(noDoubleCount.spreadCostUsd, 0);
  assert.equal(noDoubleCount.totalSlippageUsd, 0);
});

test('Candle Integrity: pisahkan bar forming, deteksi celah & candle stale, tolak <50 candle', () => {
  const now = 1_760_100_000_000;
  const tfMs = 15 * 60_000;
  const confirmed = makeConfirmedCandles(60, tfMs, now);
  // Tambahkan 1 candle yang masih berjalan (forming)
  const formingOpen = confirmed[confirmed.length - 1].timestamp + tfMs;
  const withForming: Candle[] = [
    ...confirmed,
    {
      timestamp: formingOpen,
      open: confirmed[confirmed.length - 1].close,
      high: confirmed[confirmed.length - 1].close + 5,
      low: confirmed[confirmed.length - 1].close - 5,
      close: confirmed[confirmed.length - 1].close + 1,
      volume: 200,
      turnover: 200 * confirmed[confirmed.length - 1].close,
    },
  ];

  const report = validateCandleIntegrity(withForming, '15', { nowMs: formingOpen + 60_000 });
  assert.equal(report.valid, true);
  assert.equal(report.confirmedCount, 60);
  assert.ok(report.formingCandle !== null);
  assert.equal(report.formingCandle.timestamp, formingOpen);

  // Hapus 5 bar di tengah untuk memicu deteksi gap tanpa membuat bar palsu
  const gapped = [...confirmed.slice(0, 30), ...confirmed.slice(35)];
  const gapReport = validateCandleIntegrity(gapped, '15', { nowMs: now });
  assert.equal(gapReport.valid, false);
  assert.equal(gapReport.missingCandlesCount, 5);

  // Kurang dari 50 candle
  const tooShort = validateCandleIntegrity(confirmed.slice(0, 35), '15', { nowMs: now });
  assert.equal(tooShort.valid, false);

  // Candle kedaluwarsa (stale)
  const staleCandles = makeConfirmedCandles(60, tfMs, now - 3 * 3600_000);
  const staleReport = validateCandleIntegrity(staleCandles, '15', { nowMs: now });
  assert.equal(staleReport.stale, true);
  assert.equal(staleReport.valid, false);
});

test('WebSocket Manager: backoff eksponensial + jitter & perlindungan siklus hidup klien', () => {
  const d0Min = computeBackoffWithJitter(0, undefined, () => 0);
  const d0Max = computeBackoffWithJitter(0, undefined, () => 1);
  assert.equal(d0Min, 1000);
  assert.equal(d0Max, 1250);

  const d5Max = computeBackoffWithJitter(10, undefined, () => 0);
  assert.equal(d5Max, 30_000);

  const mgr = new ClientWsManager();
  assert.equal(mgr.getState().status, 'DISCONNECTED');
  mgr.disconnect('Selesai uji');
  assert.equal(mgr.getState().status, 'DISCONNECTED');
  assert.equal(mgr.getState().connected, false);
});

test('Verifikasi Penghapusan Total Provider AI & Telegram dari package.json, .env.example, server.ts, dan src/', () => {
  const pkg = fs.readFileSync(path.resolve(process.cwd(), 'package.json'), 'utf-8');
  assert.equal(pkg.includes('@google/genai'), false, 'package.json masih mengandung @google/genai');

  const envEx = fs.readFileSync(path.resolve(process.cwd(), '.env.example'), 'utf-8');
  for (const forbidden of [
    'GEMINI_API_KEY',
    'OPENROUTER_API_KEY',
    'UNOROUTER_API_KEY',
    'DEEPSEEK_API_KEY',
    'GLM_API_KEY',
    'QWEN_API_KEY',
    'TELEGRAM_BOT_TOKEN',
    'TELEGRAM_CHAT_ID',
  ]) {
    assert.equal(envEx.includes(forbidden), false, `.env.example masih mengandung ${forbidden}`);
  }

  const serverTs = fs.readFileSync(path.resolve(process.cwd(), 'server.ts'), 'utf-8');
  assert.equal(serverTs.toLowerCase().includes('telegram'), false, 'server.ts masih mengandung referensi telegram');
  assert.equal(fs.existsSync(path.resolve(process.cwd(), 'src/server/aiEngine.ts')), false);
});
