import type {
  InstrumentSpec,
  MarketStructure,
  MarketTicker,
  RiskConfig,
} from '../../shared/types';
import { safeTickRound } from './constants';

export interface SignalTargetsResult {
  entryPrice: number;
  entryZoneMin: number;
  entryZoneMax: number;
  stopLoss: number;
  takeProfit1: number;
  takeProfit2: number;
  takeProfit3: number;
  nearestObstacleDistance: number | null;
}

export function computeSignalPricesAndTargets(params: {
  direction: 'LONG' | 'SHORT';
  ticker: MarketTicker;
  atr: number;
  structure15m: MarketStructure;
  fundingRate: number | null;
  instrument: InstrumentSpec;
  riskConfig: RiskConfig;
}): SignalTargetsResult {
  const {
    direction,
    ticker,
    atr,
    structure15m,
    fundingRate,
    instrument,
    riskConfig,
  } = params;

  const price = ticker.lastPrice;
  const safeTickSize =
    Number.isFinite(instrument.tickSize) && instrument.tickSize > 0 ? instrument.tickSize : 0.01;
  const tickRound = (val: number) => safeTickRound(val, safeTickSize);

  // Kalibrasi Scalping: batas bawah & batas atas ATR agar tidak melar saat crash
  const minSlDist = price * 0.0045; // SL minimal 0.45% (aman dari noise 5m & fee)
  const maxSlDist = price * 0.0095; // SL maksimal 0.95% (Hard Cap anti-ledakan ATR)
  const effectiveAtr = Math.min(Math.max(atr, price * 0.0030), price * 0.0080);

  const entryZoneHalf = effectiveAtr * 0.22;
  const entryPrice = tickRound(price);
  const entryZoneMin = tickRound(price - entryZoneHalf);
  const entryZoneMax = tickRound(price + entryZoneHalf);

  const rawAtrStopDist = Math.min(maxSlDist, Math.max(minSlDist, effectiveAtr * 1.15));

  let stopLoss: number;
  if (direction === 'LONG') {
    const structSupport = structure15m.supportLevels[0];
    const atrStop = price - rawAtrStopDist;
    const structStop =
      structSupport &&
      structSupport < price &&
      price - structSupport >= minSlDist &&
      price - structSupport <= maxSlDist
        ? structSupport - effectiveAtr * 0.15
        : atrStop;

    // Pastikan SL tetap terkunci di dalam rentang [minSlDist, maxSlDist]
    const clampedSl = Math.max(price - maxSlDist, Math.min(price - minSlDist, Math.min(atrStop, structStop)));
    stopLoss = tickRound(clampedSl);
  } else {
    const structResist = structure15m.resistanceLevels[0];
    const atrStop = price + rawAtrStopDist;
    const structStop =
      structResist &&
      structResist > price &&
      structResist - price >= minSlDist &&
      structResist - price <= maxSlDist
        ? structResist + effectiveAtr * 0.15
        : atrStop;

    const clampedSl = Math.min(price + maxSlDist, Math.max(price + minSlDist, Math.max(atrStop, structStop)));
    stopLoss = tickRound(clampedSl);
  }

  // Skala TP Active Scalping (TP1 realistis 0.65% - 1.38%)
  const slDist = Math.abs(entryPrice - stopLoss);
  const nomTp1Dist = slDist * 1.45;
  const nomTp2Dist = slDist * 2.20;
  const nomTp3Dist = slDist * 3.00;

  let tp1Target = direction === 'LONG' ? entryPrice + nomTp1Dist : entryPrice - nomTp1Dist;
  let tp2Target = direction === 'LONG' ? entryPrice + nomTp2Dist : entryPrice - nomTp2Dist;
  let tp3Target = direction === 'LONG' ? entryPrice + nomTp3Dist : entryPrice - nomTp3Dist;
  let nearestObstacleDistance: number | null = null;

  const fundingRateAbsPct = Math.abs(fundingRate ?? ticker.fundingRate ?? 0) * 100;
  const minPositiveNetMove =
    entryPrice *
    ((riskConfig.takerFeePct * 2 + Math.max(0.02, ticker.spreadPct) * 2 + fundingRateAbsPct + 0.08) /
      100);

  // S/R-Aware TP Optimization (lebih sensitif terhadap S/R terdekat untuk scalping)
  const minStructuralObstacleDist = Math.max(effectiveAtr * 0.65, slDist * 0.65);

  if (direction === 'LONG') {
    const obstacles = [...structure15m.resistanceLevels]
      .filter((r) => Number.isFinite(r) && r > entryPrice + minStructuralObstacleDist)
      .sort((a, b) => a - b);
    const obs1 = obstacles[0];
    if (obs1 !== undefined) {
      nearestObstacleDistance = obs1 - entryPrice;
      if (obs1 <= tp1Target + effectiveAtr * 0.1) {
        const frontRunTp1 = obs1 - effectiveAtr * 0.12;
        if (frontRunTp1 > entryPrice + minPositiveNetMove) {
          tp1Target = frontRunTp1;
        }
        const obs2 = obstacles.find((r) => r > obs1 + effectiveAtr * 0.3);
        if (obs2 !== undefined && obs2 <= tp2Target + effectiveAtr * 0.1) {
          const frontRunTp2 = obs2 - effectiveAtr * 0.12;
          if (frontRunTp2 > tp1Target + effectiveAtr * 0.2) {
            tp2Target = frontRunTp2;
            tp3Target = Math.max(obs2 + effectiveAtr * 0.6, tp3Target);
          }
        }
        tp2Target = Math.max(tp2Target, tp1Target + Math.max(effectiveAtr * 0.35, slDist * 0.5));
        tp3Target = Math.max(tp3Target, tp2Target + Math.max(effectiveAtr * 0.5, slDist * 0.65));
      } else if (obs1 <= tp2Target + effectiveAtr * 0.1) {
        const frontRunTp2 = obs1 - effectiveAtr * 0.12;
        const minGapTp1ToTp2 = Math.max(safeTickSize * 2, effectiveAtr * 0.2, slDist * 0.3);
        if (frontRunTp2 > entryPrice + minPositiveNetMove + minGapTp1ToTp2) {
          tp2Target = frontRunTp2;
          const adjTp2Dist = tp2Target - entryPrice;
          tp1Target = Math.min(
            tp2Target - minGapTp1ToTp2,
            Math.max(entryPrice + minPositiveNetMove, Math.min(tp1Target, entryPrice + adjTp2Dist * 0.65))
          );
          tp3Target = Math.max(obs1 + effectiveAtr * 0.6, tp3Target);
        }
      }
    }
  } else {
    const obstacles = [...structure15m.supportLevels]
      .filter((s) => Number.isFinite(s) && s < entryPrice - minStructuralObstacleDist)
      .sort((a, b) => b - a);
    const obs1 = obstacles[0];
    if (obs1 !== undefined) {
      nearestObstacleDistance = entryPrice - obs1;
      if (obs1 >= tp1Target - effectiveAtr * 0.1) {
        const frontRunTp1 = obs1 + effectiveAtr * 0.12;
        if (frontRunTp1 < entryPrice - minPositiveNetMove) {
          tp1Target = frontRunTp1;
        }
        const obs2 = obstacles.find((s) => s < obs1 - effectiveAtr * 0.3);
        if (obs2 !== undefined && obs2 >= tp2Target - effectiveAtr * 0.1) {
          const frontRunTp2 = obs2 + effectiveAtr * 0.12;
          if (frontRunTp2 < tp1Target - effectiveAtr * 0.2) {
            tp2Target = frontRunTp2;
            tp3Target = Math.min(obs2 - effectiveAtr * 0.6, tp3Target);
          }
        }
        tp2Target = Math.min(tp2Target, tp1Target - Math.max(effectiveAtr * 0.35, slDist * 0.5));
        tp3Target = Math.min(tp3Target, tp2Target - Math.max(effectiveAtr * 0.5, slDist * 0.65));
      } else if (obs1 >= tp2Target - effectiveAtr * 0.1) {
        const frontRunTp2 = obs1 + effectiveAtr * 0.12;
        const minGapTp1ToTp2 = Math.max(safeTickSize * 2, effectiveAtr * 0.2, slDist * 0.3);
        if (frontRunTp2 < entryPrice - minPositiveNetMove - minGapTp1ToTp2) {
          tp2Target = frontRunTp2;
          const adjTp2Dist = entryPrice - tp2Target;
          tp1Target = Math.max(
            tp2Target + minGapTp1ToTp2,
            Math.min(entryPrice - minPositiveNetMove, Math.max(tp1Target, entryPrice - adjTp2Dist * 0.65))
          );
          tp3Target = Math.min(obs1 - effectiveAtr * 0.6, tp3Target);
        }
      }
    }
  }

  const takeProfit1 = tickRound(tp1Target);
  let takeProfit2 = tickRound(tp2Target);
  let takeProfit3 = tickRound(tp3Target);

  if (direction === 'LONG') {
    if (takeProfit2 <= takeProfit1) {
      takeProfit2 = tickRound(takeProfit1 + Math.max(safeTickSize * 2, slDist * 0.45));
    }
    if (takeProfit3 <= takeProfit2) {
      takeProfit3 = tickRound(takeProfit2 + Math.max(safeTickSize * 2, slDist * 0.6));
    }
  } else {
    if (takeProfit2 >= takeProfit1) {
      takeProfit2 = tickRound(takeProfit1 - Math.max(safeTickSize * 2, slDist * 0.45));
    }
    if (takeProfit3 >= takeProfit2) {
      takeProfit3 = tickRound(takeProfit2 - Math.max(safeTickSize * 2, slDist * 0.6));
    }
  }

  return {
    entryPrice,
    entryZoneMin,
    entryZoneMax,
    stopLoss,
    takeProfit1,
    takeProfit2,
    takeProfit3,
    nearestObstacleDistance,
  };
}
