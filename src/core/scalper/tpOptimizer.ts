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

  const effectiveAtr = Math.max(atr, price * 0.0038);
  const entryZoneHalf = effectiveAtr * 0.28;
  const entryPrice = tickRound(price);
  const entryZoneMin = tickRound(price - entryZoneHalf);
  const entryZoneMax = tickRound(price + entryZoneHalf);

  let stopLoss: number;
  if (direction === 'LONG') {
    const structSupport = structure15m.supportLevels[0];
    const atrStop = price - Math.max(effectiveAtr * 1.5, price * 0.0055);
    stopLoss = tickRound(
      structSupport &&
        structSupport < price &&
        price - structSupport < effectiveAtr * 2.8 &&
        price - structSupport >= price * 0.0055
        ? Math.min(atrStop, structSupport - effectiveAtr * 0.2)
        : atrStop
    );
  } else {
    const structResist = structure15m.resistanceLevels[0];
    const atrStop = price + Math.max(effectiveAtr * 1.5, price * 0.0055);
    stopLoss = tickRound(
      structResist &&
        structResist > price &&
        structResist - price < effectiveAtr * 2.8 &&
        structResist - price >= price * 0.0055
        ? Math.max(atrStop, structResist + effectiveAtr * 0.2)
        : atrStop
    );
  }

  const slDist = Math.abs(entryPrice - stopLoss);
  const nomTp1Dist = slDist * 1.95;
  const nomTp2Dist = slDist * 3.25;
  const nomTp3Dist = slDist * 4.5;

  let tp1Target = direction === 'LONG' ? entryPrice + nomTp1Dist : entryPrice - nomTp1Dist;
  let tp2Target = direction === 'LONG' ? entryPrice + nomTp2Dist : entryPrice - nomTp2Dist;
  let tp3Target = direction === 'LONG' ? entryPrice + nomTp3Dist : entryPrice - nomTp3Dist;
  let nearestObstacleDistance: number | null = null;

  // Jarak minimal pergerakan harga agar TP1 tetap menghasilkan Net PnL positif setelah biaya
  const fundingRateAbsPct = Math.abs(fundingRate ?? ticker.fundingRate ?? 0) * 100;
  const minPositiveNetMove =
    entryPrice *
    ((riskConfig.takerFeePct * 2 + Math.max(0.02, ticker.spreadPct) * 2 + fundingRateAbsPct + 0.05) /
      100);

  // S/R-Aware TP Optimization: front-run S/R kuat 15M pada TP1 maupun TP2 dengan menjaga net profit positif & hierarki TP1 < TP2 < TP3
  // Abaikan micro-swing noise (< max(0.95*ATR, 0.72*SL)) agar struktur kecil tidak memicu false veto
  const minStructuralObstacleDist = Math.max(effectiveAtr * 0.55, slDist * 0.50);
  if (direction === 'LONG') {
    const obstacles = [...structure15m.resistanceLevels]
      .filter((r) => Number.isFinite(r) && r > entryPrice + minStructuralObstacleDist)
      .sort((a, b) => a - b);
    const obs1 = obstacles[0];
    if (obs1 !== undefined) {
      nearestObstacleDistance = obs1 - entryPrice;
      if (obs1 <= tp1Target + effectiveAtr * 0.1) {
        const frontRunTp1 = obs1 - effectiveAtr * 0.15;
        if (frontRunTp1 > entryPrice + minPositiveNetMove) {
          tp1Target = frontRunTp1;
        }
        const obs2 = obstacles.find((r) => r > obs1 + effectiveAtr * 0.35);
        if (obs2 !== undefined && obs2 <= tp2Target + effectiveAtr * 0.1) {
          const frontRunTp2 = obs2 - effectiveAtr * 0.15;
          if (frontRunTp2 > tp1Target + effectiveAtr * 0.25) {
            tp2Target = frontRunTp2;
            tp3Target = Math.max(obs2 + effectiveAtr * 0.8, tp3Target);
          }
        }
        tp2Target = Math.max(tp2Target, tp1Target + Math.max(effectiveAtr * 0.4, slDist * 0.6));
        tp3Target = Math.max(tp3Target, tp2Target + Math.max(effectiveAtr * 0.6, slDist * 0.8));
      } else if (obs1 <= tp2Target + effectiveAtr * 0.1) {
        const frontRunTp2 = obs1 - effectiveAtr * 0.15;
        const minGapTp1ToTp2 = Math.max(safeTickSize * 2, effectiveAtr * 0.25, slDist * 0.35);
        if (frontRunTp2 > entryPrice + minPositiveNetMove + minGapTp1ToTp2) {
          tp2Target = frontRunTp2;
          const adjTp2Dist = tp2Target - entryPrice;
          tp1Target = Math.min(
            tp2Target - minGapTp1ToTp2,
            Math.max(entryPrice + minPositiveNetMove, Math.min(tp1Target, entryPrice + adjTp2Dist * 0.6))
          );
          tp3Target = Math.max(obs1 + effectiveAtr * 0.8, tp3Target);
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
        const frontRunTp1 = obs1 + effectiveAtr * 0.15;
        if (frontRunTp1 < entryPrice - minPositiveNetMove) {
          tp1Target = frontRunTp1;
        }
        const obs2 = obstacles.find((s) => s < obs1 - effectiveAtr * 0.35);
        if (obs2 !== undefined && obs2 >= tp2Target - effectiveAtr * 0.1) {
          const frontRunTp2 = obs2 + effectiveAtr * 0.15;
          if (frontRunTp2 < tp1Target - effectiveAtr * 0.25) {
            tp2Target = frontRunTp2;
            tp3Target = Math.min(obs2 - effectiveAtr * 0.8, tp3Target);
          }
        }
        tp2Target = Math.min(tp2Target, tp1Target - Math.max(effectiveAtr * 0.4, slDist * 0.6));
        tp3Target = Math.min(tp3Target, tp2Target - Math.max(effectiveAtr * 0.6, slDist * 0.8));
      } else if (obs1 >= tp2Target - effectiveAtr * 0.1) {
        const frontRunTp2 = obs1 + effectiveAtr * 0.15;
        const minGapTp1ToTp2 = Math.max(safeTickSize * 2, effectiveAtr * 0.25, slDist * 0.35);
        if (frontRunTp2 < entryPrice - minPositiveNetMove - minGapTp1ToTp2) {
          tp2Target = frontRunTp2;
          const adjTp2Dist = entryPrice - tp2Target;
          tp1Target = Math.max(
            tp2Target + minGapTp1ToTp2,
            Math.min(entryPrice - minPositiveNetMove, Math.max(tp1Target, entryPrice - adjTp2Dist * 0.6))
          );
          tp3Target = Math.min(obs1 - effectiveAtr * 0.8, tp3Target);
        }
      }
    }
  }

  const takeProfit1 = tickRound(tp1Target);
  let takeProfit2 = tickRound(tp2Target);
  let takeProfit3 = tickRound(tp3Target);

  if (direction === 'LONG') {
    if (takeProfit2 <= takeProfit1) {
      takeProfit2 = tickRound(takeProfit1 + Math.max(safeTickSize * 2, slDist * 0.5));
    }
    if (takeProfit3 <= takeProfit2) {
      takeProfit3 = tickRound(takeProfit2 + Math.max(safeTickSize * 2, slDist * 0.75));
    }
  } else {
    if (takeProfit2 >= takeProfit1) {
      takeProfit2 = tickRound(takeProfit1 - Math.max(safeTickSize * 2, slDist * 0.5));
    }
    if (takeProfit3 >= takeProfit2) {
      takeProfit3 = tickRound(takeProfit2 - Math.max(safeTickSize * 2, slDist * 0.75));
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
