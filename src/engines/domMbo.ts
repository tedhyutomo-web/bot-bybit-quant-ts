import type { DomMboMetrics, DomWallLevel, OrderBookLevel } from '../shared/types';

function computeBandImbalance(
  bids: OrderBookLevel[],
  asks: OrderBookLevel[],
  levels: number
): number {
  const bidSlice = bids.slice(0, levels);
  const askSlice = asks.slice(0, levels);
  const bidNotional = bidSlice.reduce((sum, l) => sum + l.price * l.size, 0);
  const askNotional = askSlice.reduce((sum, l) => sum + l.price * l.size, 0);
  const total = bidNotional + askNotional;
  if (total <= 0) return 0;
  return Number((((bidNotional - askNotional) / total) * 100).toFixed(1));
}

function detectLiquidityWalls(
  levels: OrderBookLevel[],
  midPrice: number,
  side: 'BID' | 'ASK'
): DomWallLevel[] {
  if (levels.length === 0 || midPrice <= 0) return [];
  const notionals = levels
    .map((l) => l.price * l.size)
    .filter((n) => Number.isFinite(n) && n > 0)
    .sort((a, b) => a - b);

  if (notionals.length === 0) return [];
  const median = notionals[Math.floor(notionals.length / 2)];
  const avg = notionals.reduce((a, b) => a + b, 0) / notionals.length;
  const baseline = Math.max(median, avg * 0.85, 1);

  const walls: DomWallLevel[] = [];
  for (const level of levels) {
    const notionalUsd = level.price * level.size;
    if (!Number.isFinite(notionalUsd) || notionalUsd <= 0) continue;
    const strengthRatio = notionalUsd / baseline;
    if (strengthRatio >= 2.0) {
      const distancePct =
        side === 'BID'
          ? ((midPrice - level.price) / midPrice) * 100
          : ((level.price - midPrice) / midPrice) * 100;
      if (distancePct >= 0 && distancePct <= 2.5) {
        walls.push({
          price: level.price,
          size: level.size,
          notionalUsd: Math.round(notionalUsd),
          distancePct: Number(distancePct.toFixed(3)),
          strengthRatio: Number(strengthRatio.toFixed(2)),
        });
      }
    }
  }

  return walls
    .sort((a, b) => b.notionalUsd - a.notionalUsd)
    .slice(0, 3);
}

export function analyzeDomMbo(
  bids: OrderBookLevel[],
  asks: OrderBookLevel[],
  midPrice: number
): DomMboMetrics {
  const validBids = bids.filter((b) => Number.isFinite(b.price) && b.price > 0 && Number.isFinite(b.size) && b.size > 0);
  const validAsks = asks.filter((a) => Number.isFinite(a.price) && a.price > 0 && Number.isFinite(a.size) && a.size > 0);

  const top5ImbalanceScore = computeBandImbalance(validBids, validAsks, 5);
  const deepBookImbalanceScore = computeBandImbalance(validBids, validAsks, 50);

  const bidWalls = detectLiquidityWalls(validBids.slice(0, 35), midPrice, 'BID');
  const askWalls = detectLiquidityWalls(validAsks.slice(0, 35), midPrice, 'ASK');

  const topBidWall = bidWalls[0]?.notionalUsd ?? 0;
  const topAskWall = askWalls[0]?.notionalUsd ?? 0;
  const wallTotal = topBidWall + topAskWall;
  const wallSkew = wallTotal > 0 ? ((topBidWall - topAskWall) / wallTotal) * 100 : 0;

  // Weighted MBO/DOM pressure combines immediate touch urgency (50%), deep depth (30%), and resting walls (20%)
  const mboPressureScore = Number(
    Math.max(
      -100,
      Math.min(100, top5ImbalanceScore * 0.5 + deepBookImbalanceScore * 0.3 + wallSkew * 0.2)
    ).toFixed(1)
  );

  let dominantWallBias: DomMboMetrics['dominantWallBias'] = 'BALANCED';
  if (topBidWall > topAskWall * 1.35 && bidWalls.length > 0) {
    dominantWallBias = 'BID_WALL';
  } else if (topAskWall > topBidWall * 1.35 && askWalls.length > 0) {
    dominantWallBias = 'ASK_WALL';
  }

  const top5Notional =
    validBids.slice(0, 5).reduce((s, l) => s + l.price * l.size, 0) +
    validAsks.slice(0, 5).reduce((s, l) => s + l.price * l.size, 0);
  const fullNotional =
    validBids.slice(0, 50).reduce((s, l) => s + l.price * l.size, 0) +
    validAsks.slice(0, 50).reduce((s, l) => s + l.price * l.size, 0);
  const liquidityConcentrationPct =
    fullNotional > 0 ? Number(((top5Notional / fullNotional) * 100).toFixed(1)) : 0;

  // Absorption is likely when deep resting wall sits close to touch (<= 0.35% away)
  const nearBidWall = bidWalls.some((w) => w.distancePct <= 0.35 && w.strengthRatio >= 2.2);
  const nearAskWall = askWalls.some((w) => w.distancePct <= 0.35 && w.strengthRatio >= 2.2);
  const absorptionLikely = nearBidWall || nearAskWall;

  const summary =
    dominantWallBias === 'BID_WALL'
      ? `Bid Wall dominan @ ${bidWalls[0]?.price ?? '—'} (${bidWalls[0]?.strengthRatio ?? 0}x) · Top5 ${top5ImbalanceScore > 0 ? '+' : ''}${top5ImbalanceScore}% · Deep ${deepBookImbalanceScore > 0 ? '+' : ''}${deepBookImbalanceScore}%`
      : dominantWallBias === 'ASK_WALL'
        ? `Ask Wall dominan @ ${askWalls[0]?.price ?? '—'} (${askWalls[0]?.strengthRatio ?? 0}x) · Top5 ${top5ImbalanceScore > 0 ? '+' : ''}${top5ImbalanceScore}% · Deep ${deepBookImbalanceScore > 0 ? '+' : ''}${deepBookImbalanceScore}%`
        : `DOM Seimbang · Top5 ${top5ImbalanceScore > 0 ? '+' : ''}${top5ImbalanceScore}% · Deep ${deepBookImbalanceScore > 0 ? '+' : ''}${deepBookImbalanceScore}%`;

  return {
    top5ImbalanceScore,
    deepBookImbalanceScore,
    mboPressureScore,
    dominantWallBias,
    bidWalls,
    askWalls,
    liquidityConcentrationPct,
    absorptionLikely,
    summary,
  };
}
