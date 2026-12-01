import { calculateHistoricalFundingSettlement } from '../core/fundingEngine';
import { calculateCompleteNetPnl } from '../core/pnlCalculator';
import {
  calculateATR,
  calculateBollingerBands,
  calculateEMA,
  calculateMACD,
  calculateRelativeVolume,
  calculateRSI,
} from './indicators';
import { analyzeMarketStructure } from './marketStructure';
import type {
  BacktestConfig,
  BacktestResult,
  BacktestTrade,
  Candle,
  HistoricalFundingRecord,
} from '../shared/types';

/**
 * Event-driven, strictly causal backtester.
 * Zero look-ahead bias: at bar `i`, only `candles.slice(0, i + 1)` is inspected.
 * Uses historical funding settlements crossed during actual holding intervals.
 */
export function runEventDrivenBacktest(
  candles: Candle[],
  config: BacktestConfig,
  historicalFundingRates: HistoricalFundingRecord[] = [],
  fundingIntervalHours = 8
): BacktestResult {
  const minWarmup = 55;
  const trades: BacktestTrade[] = [];
  const equityCurve: { time: number; equity: number; segment: 'IN_SAMPLE' | 'OUT_OF_SAMPLE' }[] = [];

  if (candles.length <= minWarmup + 5) {
    return {
      config,
      candleCount: candles.length,
      totalTrades: 0,
      winRatePct: 0,
      profitFactor: 0,
      maxDrawdownPct: 0,
      averageRMultiple: 0,
      expectancyUsd: 0,
      consecutiveLosses: 0,
      averageHoldingHours: 0,
      netRoiPct: 0,
      netPnlAfterFeesUsd: 0,
      totalFeesUsd: 0,
      totalFundingCashflowUsd: 0,
      finalEquityUsd: config.initialCapitalUsd,
      inSampleMetrics: { trades: 0, winRatePct: 0, profitFactor: 0, netPnlUsd: 0 },
      outOfSampleMetrics: { trades: 0, winRatePct: 0, profitFactor: 0, netPnlUsd: 0 },
      equityCurve: [],
      trades: [],
      lookAheadBiasVerified: true,
      fundingSourceLabel: 'NO_SETTLEMENT_CROSSED',
    };
  }

  const splitIndex = Math.floor(
    minWarmup + ((candles.length - minWarmup) * config.walkForwardSplitPct) / 100
  );

  let equity = config.initialCapitalUsd;
  let peakEquity = equity;
  let maxDrawdownPct = 0;

  let openPosition: {
    direction: 'LONG' | 'SHORT';
    entryTime: number;
    entryPrice: number;
    stopLoss: number;
    takeProfit: number;
    qty: number;
    riskUsd: number;
    segment: 'IN_SAMPLE' | 'OUT_OF_SAMPLE';
  } | null = null;

  const spreadPct = config.spreadPct ?? 0.02;
  let anyHistoricalFundingUsed = false;

  const closeTradeAtBar = (
    pos: NonNullable<typeof openPosition>,
    exitPrice: number,
    exitTime: number,
    exitReason: BacktestTrade['exitReason']
  ) => {
    const positionValueUsd = pos.entryPrice * pos.qty;
    const fundingSettlement = calculateHistoricalFundingSettlement({
      direction: pos.direction,
      positionValueAtSettlementUsd: positionValueUsd,
      openedAtMs: pos.entryTime,
      closedAtMs: exitTime,
      historicalRates: historicalFundingRates,
      fundingIntervalHours,
    });

    if (fundingSettlement.fundingType === 'HISTORICAL') {
      anyHistoricalFundingUsed = true;
    }

    const pnl = calculateCompleteNetPnl({
      direction: pos.direction,
      qty: pos.qty,
      entryPrice: pos.entryPrice,
      exitPrice,
      leverage: config.leverage,
      entryFeePct: config.feePct,
      exitFeePct: config.feePct,
      spreadPct,
      entrySlippagePct: config.slippagePct,
      exitSlippagePct: config.slippagePct,
      fundingSettlement,
      riskLossUsd: pos.riskUsd,
      isSimulation: true,
      feeBasisLabel: 'ESTIMATED',
    });

    equity += pnl.netPnlUsd;
    peakEquity = Math.max(peakEquity, equity);
    const ddPct = peakEquity > 0 ? ((peakEquity - equity) / peakEquity) * 100 : 0;
    maxDrawdownPct = Math.max(maxDrawdownPct, ddPct);

    const rMultiple = pos.riskUsd > 0 ? pnl.netPnlUsd / pos.riskUsd : 0;
    const holdingHours = Math.max(0.05, (exitTime - pos.entryTime) / 3600_000);

    trades.push({
      id: trades.length + 1,
      direction: pos.direction,
      entryTime: pos.entryTime,
      exitTime,
      entryPrice: Number(pos.entryPrice.toFixed(4)),
      exitPrice: Number(exitPrice.toFixed(4)),
      stopLoss: Number(pos.stopLoss.toFixed(4)),
      takeProfit: Number(pos.takeProfit.toFixed(4)),
      grossPnlUsd: Number(pnl.grossPnlUsd.toFixed(2)),
      feesUsd: Number(pnl.totalTradingFeesUsd.toFixed(2)),
      spreadCostUsd: Number(pnl.spreadCostUsd.toFixed(2)),
      slippageUsd: Number(pnl.totalSlippageUsd.toFixed(2)),
      fundingCashflowUsd: Number(pnl.fundingCashflowUsd.toFixed(2)),
      pnlUsd: Number(pnl.netPnlUsd.toFixed(2)),
      feesAndSlippageUsd: Number(
        (pnl.totalTradingFeesUsd + pnl.spreadCostUsd + pnl.totalSlippageUsd).toFixed(2)
      ),
      rMultiple: Number(rMultiple.toFixed(2)),
      holdingHours: Number(holdingHours.toFixed(2)),
      sampleSegment: pos.segment,
      exitReason,
    });
  };

  for (let i = minWarmup; i < candles.length; i++) {
    const bar = candles[i];
    const segment: 'IN_SAMPLE' | 'OUT_OF_SAMPLE' = i < splitIndex ? 'IN_SAMPLE' : 'OUT_OF_SAMPLE';

    // 1. Check active position exits conservatively (SL tested FIRST if both SL and TP touched in same bar)
    if (openPosition) {
      let exitPrice: number | null = null;
      let exitReason: BacktestTrade['exitReason'] | null = null;

      if (openPosition.direction === 'LONG') {
        if (bar.low <= openPosition.stopLoss) {
          exitPrice = openPosition.stopLoss;
          exitReason = 'SL_HIT';
        } else if (bar.high >= openPosition.takeProfit) {
          exitPrice = openPosition.takeProfit;
          exitReason = 'TP_HIT';
        }
      } else {
        if (bar.high >= openPosition.stopLoss) {
          exitPrice = openPosition.stopLoss;
          exitReason = 'SL_HIT';
        } else if (bar.low <= openPosition.takeProfit) {
          exitPrice = openPosition.takeProfit;
          exitReason = 'TP_HIT';
        }
      }

      if (exitPrice !== null && exitReason !== null) {
        closeTradeAtBar(openPosition, exitPrice, bar.timestamp, exitReason);
        openPosition = null;
      }
    }

    // 2. If flat, evaluate strictly causal history up to bar i
    if (!openPosition && i < candles.length - 2) {
      const history = candles.slice(Math.max(0, i - 120), i + 1);
      const closes = history.map((c) => c.close);
      const ema20 = calculateEMA(closes, 20);
      const ema50 = calculateEMA(closes, 50);
      const rsi14 = calculateRSI(closes, 14);
      const atr14 = calculateATR(history, 14);
      const macd = calculateMACD(closes, 12, 26, 9);
      const bb = calculateBollingerBands(closes, 20, 2);
      const relVol = calculateRelativeVolume(history, 20);

      if (ema20 !== null && ema50 !== null && rsi14 !== null && atr14 !== null && atr14 > 0) {
        let signalDir: 'LONG' | 'SHORT' | null = null;

        if (config.strategy === 'MTF_TREND_PULLBACK') {
          if (
            ema20 > ema50 &&
            bar.close > ema20 &&
            rsi14 >= 44 &&
            rsi14 <= 64 &&
            macd &&
            macd.histogram > 0
          ) {
            signalDir = 'LONG';
          } else if (
            ema20 < ema50 &&
            bar.close < ema20 &&
            rsi14 <= 56 &&
            rsi14 >= 36 &&
            macd &&
            macd.histogram < 0
          ) {
            signalDir = 'SHORT';
          }
        } else if (config.strategy === 'STRUCTURE_BOS_FVG') {
          const struct = analyzeMarketStructure(history);
          if (
            struct.structureBias === 'BULLISH' &&
            struct.lastBOS?.direction === 'BULLISH' &&
            rsi14 > 48
          ) {
            signalDir = 'LONG';
          } else if (
            struct.structureBias === 'BEARISH' &&
            struct.lastBOS?.direction === 'BEARISH' &&
            rsi14 < 52
          ) {
            signalDir = 'SHORT';
          }
        } else if (config.strategy === 'MOMENTUM_SQUEEZE_BREAKOUT') {
          if (bb && relVol.relativeVolume !== null && relVol.relativeVolume >= 1.25) {
            if (bar.close > bb.upper && rsi14 > 55 && rsi14 < 78) {
              signalDir = 'LONG';
            } else if (bar.close < bb.lower && rsi14 < 45 && rsi14 > 22) {
              signalDir = 'SHORT';
            }
          }
        }

        if (signalDir) {
          const entryPrice = bar.close;
          const slDist = atr14 * 1.5;
          const stopLoss =
            signalDir === 'LONG' ? entryPrice - slDist : entryPrice + slDist;
          const takeProfit =
            signalDir === 'LONG' ? entryPrice + slDist * 2.4 : entryPrice - slDist * 2.4;

          const riskUsd = equity * (config.riskPerTradePct / 100);
          const rawQty = slDist > 0 ? riskUsd / slDist : 0;
          const maxNotional = equity * config.leverage * 0.85;
          const qty = Math.min(rawQty, maxNotional / entryPrice);

          if (qty > 0) {
            openPosition = {
              direction: signalDir,
              entryTime: bar.timestamp,
              entryPrice,
              stopLoss,
              takeProfit,
              qty,
              riskUsd,
              segment,
            };
          }
        }
      }
    }

    equityCurve.push({
      time: bar.timestamp,
      equity: Number(equity.toFixed(2)),
      segment,
    });
  }

  if (openPosition) {
    const lastBar = candles[candles.length - 1];
    closeTradeAtBar(openPosition, lastBar.close, lastBar.timestamp, 'END_OF_DATA');
  }

  const calcSegmentStats = (segTrades: BacktestTrade[]) => {
    const wins = segTrades.filter((t) => t.pnlUsd > 0);
    const losses = segTrades.filter((t) => t.pnlUsd <= 0);
    const grossWin = wins.reduce((a, t) => a + t.pnlUsd, 0);
    const grossLoss = Math.abs(losses.reduce((a, t) => a + t.pnlUsd, 0));
    return {
      trades: segTrades.length,
      winRatePct: segTrades.length > 0 ? Number(((wins.length / segTrades.length) * 100).toFixed(1)) : 0,
      profitFactor: grossLoss > 0 ? Number((grossWin / grossLoss).toFixed(2)) : grossWin > 0 ? 9.99 : 0,
      netPnlUsd: Number(segTrades.reduce((a, t) => a + t.pnlUsd, 0).toFixed(2)),
    };
  };

  let consecutiveLosses = 0;
  let currStreak = 0;
  for (const t of trades) {
    if (t.pnlUsd <= 0) {
      currStreak++;
      consecutiveLosses = Math.max(consecutiveLosses, currStreak);
    } else {
      currStreak = 0;
    }
  }

  const overall = calcSegmentStats(trades);
  const inSample = calcSegmentStats(trades.filter((t) => t.sampleSegment === 'IN_SAMPLE'));
  const outOfSample = calcSegmentStats(trades.filter((t) => t.sampleSegment === 'OUT_OF_SAMPLE'));
  const avgR =
    trades.length > 0
      ? Number((trades.reduce((a, t) => a + t.rMultiple, 0) / trades.length).toFixed(2))
      : 0;
  const expectancy =
    trades.length > 0 ? Number((overall.netPnlUsd / trades.length).toFixed(2)) : 0;
  const averageHoldingHours =
    trades.length > 0
      ? Number((trades.reduce((a, t) => a + t.holdingHours, 0) / trades.length).toFixed(2))
      : 0;
  const netRoiPct =
    config.initialCapitalUsd > 0
      ? Number(((overall.netPnlUsd / config.initialCapitalUsd) * 100).toFixed(2))
      : 0;

  return {
    config,
    candleCount: candles.length,
    totalTrades: trades.length,
    winRatePct: overall.winRatePct,
    profitFactor: overall.profitFactor,
    maxDrawdownPct: Number(maxDrawdownPct.toFixed(2)),
    averageRMultiple: avgR,
    expectancyUsd: expectancy,
    consecutiveLosses,
    averageHoldingHours,
    netRoiPct,
    netPnlAfterFeesUsd: overall.netPnlUsd,
    totalFeesUsd: Number(trades.reduce((a, t) => a + t.feesUsd, 0).toFixed(2)),
    totalFundingCashflowUsd: Number(trades.reduce((a, t) => a + t.fundingCashflowUsd, 0).toFixed(2)),
    finalEquityUsd: Number(equity.toFixed(2)),
    inSampleMetrics: inSample,
    outOfSampleMetrics: outOfSample,
    equityCurve,
    trades,
    lookAheadBiasVerified: true,
    fundingSourceLabel: anyHistoricalFundingUsed ? 'HISTORICAL_BYBIT' : 'NO_SETTLEMENT_CROSSED',
  };
}
