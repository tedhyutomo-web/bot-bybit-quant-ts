import test from 'node:test';
import assert from 'node:assert/strict';
import {
  calculateEMA,
  calculateRSI,
  computeAllTechnicalIndicators,
} from './indicators';
import { analyzeMarketStructure } from './marketStructure';
import { DEFAULT_RISK_CONFIG, evaluateTradeRisk } from './riskEngine';
import {
  DEFAULT_COPY_TRADER_FILTERS,
  evaluateCopyTraderPosition,
  evaluateMasterTrader,
} from './copyTraderEngine';
import {
  analyzeMultiTimeframe,
  generateTradingSignal,
} from './signalEngine';
import { runEventDrivenBacktest } from './backtestEngine';
import type {
  Candle,
  DerivativesMetrics,
  FundingRateData,
  InstrumentSpec,
  MarketTicker,
  OrderBookSnapshot,
  Timeframe,
} from '../shared/types';

function makeTrendingCandles(
  count: number,
  startPrice: number,
  stepPerBar: number,
  tfMs = 15 * 60 * 1000,
  nowEndMs = Date.now()
): Candle[] {
  const latestClosedOpen = Math.floor((nowEndMs - tfMs) / tfMs) * tfMs;
  const baseTs = latestClosedOpen - (count - 1) * tfMs;
  const candles: Candle[] = [];
  let price = startPrice;

  for (let i = 0; i < count; i++) {
    const wave = Math.sin(i * 0.55) * Math.abs(stepPerBar) * 3.8;
    const open = price;
    const close = Math.max(1, price + stepPerBar + wave);
    const high = Math.max(open, close) + Math.abs(stepPerBar) * 1.8 + 0.5;
    const low = Math.min(open, close) - Math.abs(stepPerBar) * 1.6 - 0.4;
    const volume = 1200 + (i % 7 === 0 ? 1800 : i * 12);
    candles.push({
      timestamp: baseTs + i * tfMs,
      open,
      high,
      low,
      close,
      volume,
      turnover: volume * close,
    });
    price = close;
  }
  return candles;
}

function makeFundingData(
  symbol: string,
  actualFundingRate: number | null,
  nowMs = Date.now()
): FundingRateData {
  return {
    symbol,
    category: 'linear',
    actualFundingRate,
    fundingIntervalHours: 8,
    nextFundingTimestamp: nowMs + 3600_000,
    receivedTimestamp: nowMs,
    freshnessMs: 0,
    dataSource: actualFundingRate === null ? 'UNAVAILABLE' : 'BYBIT_V5_DEMO',
    validationStatus: actualFundingRate === null ? 'FUNDING_UNAVAILABLE' : 'VALID',
    fundingType: 'PROJECTED_ESTIMATED',
    historicalRates: [],
  };
}

test('Indikator mengembalikan null jika candle kurang dan akurat saat data mencukupi', () => {
  const shortCloses = [100, 102, 101];
  assert.equal(calculateEMA(shortCloses, 9), null);
  assert.equal(calculateRSI(shortCloses, 14), null);

  const candles = makeTrendingCandles(220, 60000, 35);
  const ind = computeAllTechnicalIndicators(candles);
  assert.ok(ind.ema9 !== null && ind.ema20 !== null && ind.ema200 !== null);
  assert.ok(ind.ema9 > ind.ema200, 'Tren naik harus menghasilkan EMA9 > EMA200');
  assert.ok(ind.rsi14 !== null && ind.rsi14 > 50 && ind.rsi14 <= 100);
  assert.ok(ind.macd !== null);
  assert.ok(ind.adx14 !== null);
  assert.ok(ind.atr14 !== null && ind.atr14 > 0);
  assert.ok(ind.bollinger !== null && ind.bollinger.upper > ind.bollinger.lower);
  assert.ok(ind.vwap !== null);
  assert.ok(ind.stochRsi !== null);
  assert.ok(ind.volumeProfile !== null);
});

test('Market Structure mendeteksi swing sequence, polaritas S/R, dan level Fibonacci', () => {
  const candles = makeTrendingCandles(100, 2600, 4.5);
  const struct = analyzeMarketStructure(candles);
  const latestClose = candles[candles.length - 1].close;
  assert.ok(struct.swingSequence.length > 0);
  assert.ok(struct.supportLevels.every((s) => s < latestClose));
  assert.ok(struct.resistanceLevels.every((r) => r > latestClose));
  assert.ok(struct.fibonacci !== null);
  assert.ok(struct.fibonacci.swingHigh > struct.fibonacci.swingLow);
});

test('Risk Engine menghitung ukuran posisi Rp10jt dan menegakkan veto ketat termasuk Net R:R setelah biaya', () => {
  const btcSpec: InstrumentSpec = {
    symbol: 'BTCUSDT',
    baseCoin: 'BTC',
    quoteCoin: 'USDT',
    category: 'linear',
    marketType: 'USDT_PERP',
    isPriority: true,
    tickSize: 0.1,
    qtyStep: 0.001,
    minOrderQty: 0.001,
    maxLeverage: 100,
    fundingIntervalHours: 8,
    status: 'Trading',
  };

  const fundingData = makeFundingData('BTCUSDT', 0.0001);

  const valid = evaluateTradeRisk({
    direction: 'LONG',
    entryPrice: 90000,
    stopLoss: 88500,
    takeProfit1: 92000,
    takeProfit2: 94200,
    takeProfit3: 96500,
    spreadPct: 0.02,
    turnover24h: 250_000_000,
    fundingData,
    estimatedHoldingHours: 6,
    instrument: btcSpec,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    config: DEFAULT_RISK_CONFIG,
  });

  assert.equal(valid.approved, true);
  assert.ok(valid.positionQty >= btcSpec.minOrderQty);
  assert.ok(valid.netRiskReward >= 2.0);
  assert.ok(valid.liquidationPrice < 88500);
  assert.ok(valid.pnlAtTp2.totalTradingFeesUsd > 0);

  const badRR = evaluateTradeRisk({
    direction: 'LONG',
    entryPrice: 90000,
    stopLoss: 88500,
    takeProfit1: 90800,
    takeProfit2: 91200,
    takeProfit3: 92000,
    spreadPct: 0.02,
    turnover24h: 250_000_000,
    fundingData,
    estimatedHoldingHours: 6,
    instrument: btcSpec,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    config: DEFAULT_RISK_CONFIG,
  });

  assert.equal(badRR.approved, false);
  assert.ok(badRR.vetoReasons.some((r) => r.includes('Net Risk/Reward')));

  const dailyVeto = evaluateTradeRisk({
    direction: 'LONG',
    entryPrice: 90000,
    stopLoss: 88500,
    takeProfit1: 92000,
    takeProfit2: 94200,
    takeProfit3: 96500,
    spreadPct: 0.02,
    turnover24h: 250_000_000,
    fundingData,
    estimatedHoldingHours: 6,
    instrument: btcSpec,
    currentOpenPositions: 0,
    todayRealizedLossPct: 2.1,
    config: DEFAULT_RISK_CONFIG,
  });

  assert.equal(dailyVeto.approved, false);
  assert.ok(dailyVeto.vetoReasons.some((r) => r.includes('Batas kerugian harian')));

  const fundingReqVeto = evaluateTradeRisk({
    direction: 'LONG',
    entryPrice: 90000,
    stopLoss: 88500,
    takeProfit1: 92000,
    takeProfit2: 94200,
    takeProfit3: 96500,
    spreadPct: 0.02,
    turnover24h: 250_000_000,
    fundingData: makeFundingData('BTCUSDT', null),
    estimatedHoldingHours: 6,
    instrument: btcSpec,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    config: { ...DEFAULT_RISK_CONFIG, requireFundingData: true },
  });
  assert.equal(fundingReqVeto.approved, false);
  assert.ok(fundingReqVeto.vetoReasons.some((r) => r.includes('FUNDING_UNAVAILABLE')));
});

test('Copy Trader Engine memberi penalti drawdown berisiko tinggi dan menolak late entry', () => {
  const disciplined = evaluateMasterTrader(
    {
      traderId: 'MT-01',
      name: 'AlphaQuant_SG',
      adapterSource: 'ADAPTER_DEMO',
      trackRecordDays: 240,
      totalRoiPct: 145,
      realizedPnlUsd: 48200,
      unrealizedPnlUsd: 1200,
      winRatePct: 62.5,
      totalTrades: 310,
      avgProfitUsd: 420,
      avgLossUsd: 210,
      profitFactor: 2.35,
      maxDrawdownPct: 9.4,
      avgHoldingHours: 7.5,
      riskRewardRatio: 2.1,
      activePositionsCount: 2,
      monthlyConsistencyScore: 88,
      liquidationCount: 0,
      avgLeverage: 5,
      topInstruments: ['BTCUSDT', 'ETHUSDT', 'XAUUSDT'],
    },
    DEFAULT_COPY_TRADER_FILTERS
  );

  const reckless = evaluateMasterTrader(
    {
      traderId: 'MT-99',
      name: 'Degen100x',
      adapterSource: 'ADAPTER_DEMO',
      trackRecordDays: 45,
      totalRoiPct: 890,
      realizedPnlUsd: 95000,
      unrealizedPnlUsd: -14000,
      winRatePct: 41,
      totalTrades: 65,
      avgProfitUsd: 1200,
      avgLossUsd: 1100,
      profitFactor: 1.15,
      maxDrawdownPct: 48.2,
      avgHoldingHours: 2.0,
      riskRewardRatio: 1.05,
      activePositionsCount: 6,
      monthlyConsistencyScore: 22,
      liquidationCount: 4,
      avgLeverage: 35,
      topInstruments: ['SOLUSDT'],
    },
    DEFAULT_COPY_TRADER_FILTERS
  );

  assert.equal(disciplined.passesInitialFilter, true);
  assert.equal(reckless.passesInitialFilter, false);
  assert.ok(disciplined.qualityScore > reckless.qualityScore + 30);
  assert.ok(reckless.drawdownPenaltyApplied > 30);

  const followPos = evaluateCopyTraderPosition({
    id: 'CP-1',
    trader: disciplined,
    symbol: 'BTCUSDT',
    direction: 'LONG',
    traderEntryPrice: 90000,
    currentMarketPrice: 90150,
    leverage: 5,
    openedAt: Date.now() - 600_000,
    atr: 500,
    nearestSupport: 89100,
    nearestResistance: 92500,
  });
  assert.equal(followPos.action, 'FOLLOW_SIGNAL');

  const latePos = evaluateCopyTraderPosition({
    id: 'CP-2',
    trader: disciplined,
    symbol: 'BTCUSDT',
    direction: 'LONG',
    traderEntryPrice: 90000,
    currentMarketPrice: 92600,
    leverage: 5,
    openedAt: Date.now() - 3600_000,
    atr: 500,
    nearestSupport: 89100,
    nearestResistance: 93200,
  });
  assert.equal(latePos.action, 'TOO_LATE_TO_ENTER');

  const missingDataPos = evaluateCopyTraderPosition({
    id: 'CP-3',
    trader: disciplined,
    symbol: 'BTCUSDT',
    direction: 'LONG',
    traderEntryPrice: 90000,
    currentMarketPrice: 0,
    leverage: 5,
    openedAt: Date.now() - 600_000,
    atr: 0,
    nearestSupport: 89100,
    nearestResistance: 92500,
  });
  assert.equal(missingDataPos.action, 'DATA_UNAVAILABLE');
});

test('Signal Engine menegakkan INSUFFICIENT_DATA, mendeteksi konflik 4H/1H, dan berjalan murni kuantitatif', () => {
  const now = Date.now();
  const btcSpec: InstrumentSpec = {
    symbol: 'BTCUSDT',
    baseCoin: 'BTC',
    quoteCoin: 'USDT',
    category: 'linear',
    marketType: 'USDT_PERP',
    isPriority: true,
    tickSize: 0.1,
    qtyStep: 0.001,
    minOrderQty: 0.001,
    maxLeverage: 100,
    fundingIntervalHours: 8,
    status: 'Trading',
  };

  const ticker: MarketTicker = {
    symbol: 'BTCUSDT',
    category: 'linear',
    marketType: 'USDT_PERP',
    isPriority: true,
    lastPrice: 68500,
    markPrice: 68502,
    indexPrice: 68499,
    priceChange24hPct: 2.1,
    high24h: 69000,
    low24h: 66800,
    volume24h: 45000,
    turnover24h: 3_000_000_000,
    bid1Price: 68499.5,
    ask1Price: 68500.5,
    spreadPct: 0.0015,
    fundingRate: 0.0001,
    nextFundingTime: now + 3600_000,
    openInterest: 65000,
    openInterestValue: 4_400_000_000,
    timestamp: now,
    dataMode: 'DEMO',
  };

  const orderBook: OrderBookSnapshot = {
    symbol: 'BTCUSDT',
    timestamp: now,
    bids: [{ price: 68499.5, size: 12 }],
    asks: [{ price: 68500.5, size: 7 }],
    bestBid: 68499.5,
    bestAsk: 68500.5,
    spreadPct: 0.0015,
    imbalanceRatio: 1.71,
    imbalanceScore: 26.3,
  };

  const derivatives: DerivativesMetrics = {
    openInterest: 65000,
    openInterestChangePct24h: 3.8,
    fundingRate: 0.0001,
    fundingIntervalHours: 8,
    nextFundingTime: now + 3600_000,
    fundingStatus: 'VALID',
    fundingData: makeFundingData('BTCUSDT', 0.0001, now),
    longShortRatio: 1.25,
    estimatedLiquidationBias: 'SHORT_SQUEEZE',
    currentVolume: 1850,
    averageVolume: 1200,
    relativeVolume: 1.54,
    volumeSpikeDetected: true,
  };

  const emptyCandles: Record<Timeframe, Candle[]> = {
    '1': [],
    '5': [],
    '15': [],
    '60': [],
    '240': [],
  };

  const insufficientMtf = analyzeMultiTimeframe('BTCUSDT', emptyCandles, derivatives, orderBook, 'DEMO', now);
  const insufficientSig = generateTradingSignal({
    ticker,
    instrument: btcSpec,
    mtf: insufficientMtf,
    riskConfig: DEFAULT_RISK_CONFIG,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    nowMs: now,
  });
  assert.equal(insufficientSig.status, 'INSUFFICIENT_DATA');
  assert.equal(insufficientSig.direction, 'NEUTRAL');

  // Seluruh TF bullish kuat dan sinkron
  const bullCandles: Record<Timeframe, Candle[]> = {
    '1': makeTrendingCandles(120, 67800, 5.8, 60_000, now),
    '5': makeTrendingCandles(120, 67200, 10.8, 300_000, now),
    '15': makeTrendingCandles(120, 66200, 19.2, 900_000, now),
    '60': makeTrendingCandles(120, 64000, 37.5, 3_600_000, now),
    '240': makeTrendingCandles(120, 60000, 70.8, 14_400_000, now),
  };

  const bullMtf = analyzeMultiTimeframe('BTCUSDT', bullCandles, derivatives, orderBook, 'DEMO', now);
  const latestClose = bullCandles['15'][bullCandles['15'].length - 1].close;
  const alignedTicker = { ...ticker, lastPrice: latestClose };

  const alignedSig = generateTradingSignal({
    ticker: alignedTicker,
    instrument: btcSpec,
    mtf: bullMtf,
    riskConfig: DEFAULT_RISK_CONFIG,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    nowMs: now,
  });
  assert.equal(alignedSig.direction, 'LONG');
  assert.ok(alignedSig.signalCreatedAtWib.endsWith('WIB'));
  assert.ok(
    ['ENTRY_READY', 'WAITING_ENTRY'].includes(alignedSig.status),
    `Status tidak terduga ${alignedSig.status}: ${alignedSig.stopConditionReason}`
  );

  // Konflik: 4H bearish kuat melawan 1H bullish kuat -> CONFLICTING_SIGNAL
  const conflictCandles: Record<Timeframe, Candle[]> = {
    ...bullCandles,
    '240': makeTrendingCandles(120, 75000, -70.8, 14_400_000, now),
  };
  const conflictMtf = analyzeMultiTimeframe('BTCUSDT', conflictCandles, derivatives, orderBook, 'DEMO', now);
  assert.equal(conflictMtf.hasConflict, true);
  const conflictSig = generateTradingSignal({
    ticker: alignedTicker,
    instrument: btcSpec,
    mtf: conflictMtf,
    riskConfig: DEFAULT_RISK_CONFIG,
    currentOpenPositions: 0,
    todayRealizedLossPct: 0,
    nowMs: now,
  });
  assert.equal(conflictSig.status, 'CONFLICTING_SIGNAL');
  assert.equal(conflictSig.confluenceStatus, 'CONFLICT');
});

test('Backtest Engine mengeksekusi secara kausal dengan fee masuk+keluar, spread, slippage, & settlement funding historis', () => {
  const candles = makeTrendingCandles(240, 2650, 3.2, 900_000);
  const historicalFunding = candles
    .filter((_, idx) => idx % 32 === 0)
    .map((c) => ({
      symbol: 'XAUUSDT',
      fundingRate: 0.00012,
      fundingRateTimestamp: c.timestamp,
    }));

  const res = runEventDrivenBacktest(
    candles,
    {
      symbol: 'XAUUSDT',
      timeframe: '15',
      strategy: 'MTF_TREND_PULLBACK',
      initialCapitalUsd: 1000,
      riskPerTradePct: 1,
      leverage: 5,
      feePct: 0.055,
      slippagePct: 0.03,
      spreadPct: 0.02,
      walkForwardSplitPct: 70,
    },
    historicalFunding,
    8
  );

  assert.equal(res.lookAheadBiasVerified, true);
  assert.equal(res.candleCount, 240);
  assert.ok(res.equityCurve.length > 100);
  assert.ok(res.trades.every((t) => t.entryTime < t.exitTime));
  assert.ok(res.trades.every((t) => t.feesAndSlippageUsd > 0));
  assert.ok(res.totalFeesUsd >= 0);
});
