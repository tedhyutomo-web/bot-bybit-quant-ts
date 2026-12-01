import type { Candle, MarketStructure } from '../shared/types';

interface SwingPoint {
  index: number;
  price: number;
  timestamp: number;
  type: 'HIGH' | 'LOW';
}

export interface MarketStructureOptions {
  swingLeftRight?: number;
  obDisplacementMultiplier?: number;
  retestTolerancePct?: number;
}

export function detectSwingPoints(candles: Candle[], leftRight = 3): SwingPoint[] {
  const swings: SwingPoint[] = [];
  if (candles.length < leftRight * 2 + 1) return swings;

  for (let i = leftRight; i < candles.length - leftRight; i++) {
    const curr = candles[i];
    let isHigh = true;
    let isLow = true;

    for (let j = i - leftRight; j <= i + leftRight; j++) {
      if (j === i) continue;
      if (j < i) {
        if (candles[j].high >= curr.high) isHigh = false;
        if (candles[j].low <= curr.low) isLow = false;
      } else {
        if (candles[j].high > curr.high) isHigh = false;
        if (candles[j].low < curr.low) isLow = false;
      }
    }

    if (isHigh) {
      swings.push({ index: i, price: curr.high, timestamp: curr.timestamp, type: 'HIGH' });
    } else if (isLow) {
      swings.push({ index: i, price: curr.low, timestamp: curr.timestamp, type: 'LOW' });
    }
  }
  return swings;
}

export function analyzeMarketStructure(
  candles: Candle[],
  options: MarketStructureOptions = {}
): MarketStructure {
  const swingLeftRight = options.swingLeftRight ?? 3;
  const obDisplacementMult = options.obDisplacementMultiplier ?? 2.2;
  const retestTolerancePct = options.retestTolerancePct ?? 0.35;

  if (candles.length < 25) {
    return {
      swingSequence: [],
      trendDirection: 'SIDEWAYS',
      structureBias: 'RANGING',
      swingHigh: null,
      swingLow: null,
      lastBOS: null,
      lastCHoCH: null,
      breakoutDetected: false,
      breakdownDetected: false,
      retestDetected: false,
      orderBlocks: [],
      fairValueGaps: [],
      liquiditySweep: null,
      supportLevels: [],
      resistanceLevels: [],
      fibonacci: null,
    };
  }

  const swings = detectSwingPoints(candles, swingLeftRight);
  const highs = swings.filter((s) => s.type === 'HIGH');
  const lows = swings.filter((s) => s.type === 'LOW');

  const swingSequence: ('HH' | 'HL' | 'LH' | 'LL')[] = [];
  let lastHighPrice: number | null = null;
  let lastLowPrice: number | null = null;

  for (const s of swings) {
    if (s.type === 'HIGH') {
      if (lastHighPrice !== null) {
        swingSequence.push(s.price > lastHighPrice ? 'HH' : 'LH');
      }
      lastHighPrice = s.price;
    } else {
      if (lastLowPrice !== null) {
        swingSequence.push(s.price > lastLowPrice ? 'HL' : 'LL');
      }
      lastLowPrice = s.price;
    }
  }

  const recentSeq = swingSequence.slice(-4);
  const bullCount = recentSeq.filter((x) => x === 'HH' || x === 'HL').length;
  const bearCount = recentSeq.filter((x) => x === 'LH' || x === 'LL').length;
  let structureBias: 'BULLISH' | 'BEARISH' | 'RANGING' = 'RANGING';
  if (bullCount >= 3 || (bullCount >= 2 && bearCount === 0)) structureBias = 'BULLISH';
  else if (bearCount >= 3 || (bearCount >= 2 && bullCount === 0)) structureBias = 'BEARISH';

  const trendDirection: MarketStructure['trendDirection'] =
    structureBias === 'BULLISH' ? 'BULLISH' : structureBias === 'BEARISH' ? 'BEARISH' : 'SIDEWAYS';

  let lastBOS: MarketStructure['lastBOS'] = null;
  let lastCHoCH: MarketStructure['lastCHoCH'] = null;

  const recentHigh = highs.length > 0 ? highs[highs.length - 1] : null;
  const prevHigh = highs.length > 1 ? highs[highs.length - 2] : null;
  const recentLow = lows.length > 0 ? lows[lows.length - 1] : null;
  const prevLow = lows.length > 1 ? lows[lows.length - 2] : null;

  const latestCandle = candles[candles.length - 1];
  const recentWindow = candles.slice(-15);

  let breakoutDetected = false;
  let breakdownDetected = false;
  let retestDetected = false;

  if (prevHigh) {
    const breakUp = recentWindow.find((c) => c.close > prevHigh.price);
    if (breakUp) {
      breakoutDetected = true;
      if (structureBias === 'BEARISH') {
        lastCHoCH = { direction: 'BULLISH', price: prevHigh.price, timestamp: breakUp.timestamp };
      } else {
        lastBOS = { direction: 'BULLISH', price: prevHigh.price, timestamp: breakUp.timestamp };
      }
      // Check deterministic retest: after breakout close, a later candle wicked near broken resistance
      const breakIdx = recentWindow.indexOf(breakUp);
      const afterBreak = recentWindow.slice(breakIdx + 1);
      if (
        afterBreak.some(
          (c) =>
            c.low <= prevHigh.price * (1 + retestTolerancePct / 100) &&
            c.close >= prevHigh.price * (1 - retestTolerancePct / 200)
        )
      ) {
        retestDetected = true;
      }
    }
  }

  if (prevLow) {
    const breakDown = recentWindow.find((c) => c.close < prevLow.price);
    if (breakDown) {
      breakdownDetected = true;
      if (structureBias === 'BULLISH') {
        lastCHoCH = { direction: 'BEARISH', price: prevLow.price, timestamp: breakDown.timestamp };
      } else {
        lastBOS = { direction: 'BEARISH', price: prevLow.price, timestamp: breakDown.timestamp };
      }
      const breakIdx = recentWindow.indexOf(breakDown);
      const afterBreak = recentWindow.slice(breakIdx + 1);
      if (
        afterBreak.some(
          (c) =>
            c.high >= prevLow.price * (1 - retestTolerancePct / 100) &&
            c.close <= prevLow.price * (1 + retestTolerancePct / 200)
        )
      ) {
        retestDetected = true;
      }
    }
  }

  // Fair Value Gaps (FVG) in last 30 candles
  const fairValueGaps: MarketStructure['fairValueGaps'] = [];
  const fvgStart = Math.max(2, candles.length - 30);
  for (let i = fvgStart; i < candles.length; i++) {
    const c1 = candles[i - 2];
    const c3 = candles[i];
    if (c3.low > c1.high) {
      fairValueGaps.push({
        type: 'BULLISH',
        bottom: c1.high,
        top: c3.low,
        timestamp: c3.timestamp,
      });
    }
    if (c3.high < c1.low) {
      fairValueGaps.push({
        type: 'BEARISH',
        top: c1.low,
        bottom: c3.high,
        timestamp: c3.timestamp,
      });
    }
  }

  // Order Blocks (last opposing candle before explicit configurable displacement)
  const orderBlocks: MarketStructure['orderBlocks'] = [];
  for (let i = Math.max(1, candles.length - 35); i < candles.length - 2; i++) {
    const curr = candles[i];
    const next1 = candles[i + 1];
    const next2 = candles[i + 2];
    const currBody = Math.abs(curr.close - curr.open);
    const dispBody = Math.abs(next1.close - next1.open) + Math.abs(next2.close - next2.open);

    if (curr.close < curr.open && next1.close > next1.open && dispBody > currBody * obDisplacementMult) {
      orderBlocks.push({
        type: 'BULLISH',
        high: curr.high,
        low: curr.low,
        timestamp: curr.timestamp,
      });
    } else if (curr.close > curr.open && next1.close < next1.open && dispBody > currBody * obDisplacementMult) {
      orderBlocks.push({
        type: 'BEARISH',
        high: curr.high,
        low: curr.low,
        timestamp: curr.timestamp,
      });
    }
  }

  // Liquidity Sweep
  let liquiditySweep: MarketStructure['liquiditySweep'] = null;
  if (recentHigh && latestCandle.high > recentHigh.price && latestCandle.close < recentHigh.price) {
    liquiditySweep = {
      type: 'BUY_SIDE_SWEEP',
      level: recentHigh.price,
      timestamp: latestCandle.timestamp,
    };
  } else if (recentLow && latestCandle.low < recentLow.price && latestCandle.close > recentLow.price) {
    liquiditySweep = {
      type: 'SELL_SIDE_SWEEP',
      level: recentLow.price,
      timestamp: latestCandle.timestamp,
    };
  }

  // Support (< latest close) and Resistance (> latest close)
  const closePrice = latestCandle.close;
  const candidateSupports = [
    ...lows.map((l) => l.price),
    ...highs.filter((h) => h.price < closePrice).map((h) => h.price),
  ].filter((p) => p < closePrice);
  const candidateResistances = [
    ...highs.map((h) => h.price),
    ...lows.filter((l) => l.price > closePrice).map((l) => l.price),
  ].filter((p) => p > closePrice);

  const supportLevels = Array.from(
    new Set(candidateSupports.map((p) => Number(p.toFixed(4))))
  )
    .sort((a, b) => b - a)
    .slice(0, 4);

  const resistanceLevels = Array.from(
    new Set(candidateResistances.map((p) => Number(p.toFixed(4))))
  )
    .sort((a, b) => a - b)
    .slice(0, 4);

  const recentCandles = candles.slice(-60);
  const swingHigh = Math.max(...recentCandles.map((c) => c.high));
  const swingLow = Math.min(...recentCandles.map((c) => c.low));
  const diff = swingHigh - swingLow;

  const fibonacci =
    diff > 0
      ? {
          swingHigh,
          swingLow,
          level382:
            structureBias === 'BEARISH'
              ? swingLow + diff * 0.382
              : swingHigh - diff * 0.382,
          level500:
            structureBias === 'BEARISH'
              ? swingLow + diff * 0.5
              : swingHigh - diff * 0.5,
          level618:
            structureBias === 'BEARISH'
              ? swingLow + diff * 0.618
              : swingHigh - diff * 0.618,
          level786:
            structureBias === 'BEARISH'
              ? swingLow + diff * 0.786
              : swingHigh - diff * 0.786,
        }
      : null;

  return {
    swingSequence: swingSequence.slice(-8),
    trendDirection,
    structureBias,
    swingHigh: Number.isFinite(swingHigh) ? swingHigh : null,
    swingLow: Number.isFinite(swingLow) ? swingLow : null,
    lastBOS,
    lastCHoCH,
    breakoutDetected,
    breakdownDetected,
    retestDetected,
    orderBlocks: orderBlocks.slice(-3),
    fairValueGaps: fairValueGaps.slice(-4),
    liquiditySweep,
    supportLevels,
    resistanceLevels,
    fibonacci,
  };
}
