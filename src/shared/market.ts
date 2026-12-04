export type Timeframe = '1' | '3' | '5' | '15' | '60' | '240';

export type MarketType = 'USDT_PERP' | 'USDC_PERP';

export type DataMode = 'LIVE' | 'DEMO';

export type SignalDirection = 'LONG' | 'SHORT' | 'NEUTRAL';

export type ScannerTag =
  | 'ABNORMAL_VOLUME'
  | 'OI_SURGE'
  | 'EXTREME_FUNDING'
  | 'HIGH_VOLATILITY'
  | 'ORDERBOOK_IMBALANCE'
  | 'BREAKOUT'
  | 'BREAKDOWN'
  | 'SHORT_SQUEEZE_RISK'
  | 'LONG_SQUEEZE_RISK';

export interface Candle {
  timestamp: number; // ms UTC (open time)
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  turnover: number;
}

export interface CandleIntegrityReport {
  timeframe: Timeframe;
  valid: boolean;
  totalReceived: number;
  confirmedCount: number;
  formingCandle: Candle | null;
  confirmedCandles: Candle[];
  duplicateCount: number;
  missingCandlesCount: number;
  outOfOrderCount: number;
  invalidOhlcvCount: number;
  stale: boolean;
  dataAgeMs: number;
  issues: string[];
}

export interface InstrumentSpec {
  symbol: string;
  baseCoin: string;
  quoteCoin: string;
  category: 'linear' | 'inverse';
  marketType: MarketType;
  isPriority: boolean;
  tickSize: number;
  qtyStep: number;
  minOrderQty: number;
  maxLeverage: number;
  fundingIntervalHours: number;
  status: 'Trading' | 'Unavailable';
}

export interface OrderBookLevel {
  price: number;
  size: number;
}

export interface DomWallLevel {
  price: number;
  size: number;
  notionalUsd: number;
  distancePct: number;
  strengthRatio: number;
}

export interface DomMboMetrics {
  top5ImbalanceScore: number; // -100 to +100
  deepBookImbalanceScore: number; // -100 to +100
  mboPressureScore: number; // -100 to +100 weighted urgency + wall skew
  dominantWallBias: 'BID_WALL' | 'ASK_WALL' | 'BALANCED';
  bidWalls: DomWallLevel[];
  askWalls: DomWallLevel[];
  liquidityConcentrationPct: number;
  absorptionLikely: boolean;
  summary: string;
}

export interface OrderBookSnapshot {
  symbol: string;
  timestamp: number;
  bids: OrderBookLevel[];
  asks: OrderBookLevel[];
  bestBid: number;
  bestAsk: number;
  spreadPct: number;
  imbalanceRatio: number;
  imbalanceScore: number; // -100 to +100
  domMbo?: DomMboMetrics;
}

export type FundingValidationStatus = 'VALID' | 'STALE' | 'FUNDING_UNAVAILABLE';
export type FundingType = 'HISTORICAL' | 'CURRENT' | 'PROJECTED_ESTIMATED';

export interface HistoricalFundingRecord {
  symbol: string;
  fundingRate: number;
  fundingRateTimestamp: number;
}

export interface FundingRateData {
  symbol: string;
  category: 'linear' | 'inverse';
  actualFundingRate: number | null;
  fundingIntervalHours: number;
  nextFundingTimestamp: number | null;
  receivedTimestamp: number;
  freshnessMs: number;
  dataSource: 'BYBIT_V5_LIVE' | 'BYBIT_V5_DEMO' | 'UNAVAILABLE';
  validationStatus: FundingValidationStatus;
  fundingType: FundingType;
  historicalRates: HistoricalFundingRecord[];
  errorMessage?: string;
}

export interface FundingSettlementSummary {
  direction: SignalDirection;
  fundingType: FundingType | 'SETTLED_ZERO' | 'FUNDING_UNAVAILABLE';
  settlementsCrossed: number;
  settlementTimestamps: number[];
  signedCashflowUsd: number; // positive = income, negative = expense
  fundingCostUsd: number; // positive = expense, negative = income
  isEstimated: boolean;
  label: string;
}

export interface DerivativesMetrics {
  openInterest: number;
  openInterestChangePct24h: number;
  fundingRate: number | null;
  fundingIntervalHours: number;
  nextFundingTime: number | null;
  fundingStatus: FundingValidationStatus;
  fundingData: FundingRateData;
  longShortRatio: number | null;
  estimatedLiquidationBias: 'SHORT_SQUEEZE' | 'LONG_SQUEEZE' | 'BALANCED' | null;
  currentVolume: number | null;
  averageVolume: number | null;
  relativeVolume: number | null;
  volumeSpikeDetected: boolean;
}

export interface MarketTicker {
  symbol: string;
  category: 'linear' | 'inverse';
  marketType: MarketType;
  isPriority: boolean;
  lastPrice: number;
  markPrice: number;
  indexPrice: number;
  priceChange24hPct: number;
  high24h: number;
  low24h: number;
  volume24h: number;
  turnover24h: number;
  bid1Price: number;
  ask1Price: number;
  spreadPct: number;
  fundingRate: number | null;
  nextFundingTime: number | null;
  openInterest: number;
  openInterestValue: number;
  timestamp: number;
  dataMode: DataMode;
}

export interface OrderflowMetrics {
  latestBarDelta: number;
  cvd20: number;
  cvdTrend: 'BULLISH' | 'BEARISH' | 'NEUTRAL';
  buyingPressurePct: number;
  valueAreaPosition: 'ABOVE_VAH' | 'IN_VALUE_AREA' | 'BELOW_VAL' | 'UNKNOWN';
  pocDistancePct: number | null;
}

export interface VolumeProfileBin {
  price: number;
  volume: number;
  isHvn: boolean;
  isLvn: boolean;
}

export interface HvnProfileMetrics {
  hvnLevels: number[];
  lvnLevels: number[];
  nearestHvn: number | null;
  nearestLvn: number | null;
  hvnDistancePct: number | null;
  priceInHvnZone: boolean;
  priceInLvnPocket: boolean;
  bins: VolumeProfileBin[];
}

export interface HeavyAbsorptionSignal {
  detected: boolean;
  direction: 'BULLISH' | 'BEARISH' | 'NONE';
  strength: number; // 0-100
  relVolume: number;
  wickRejectionRatio: number;
  effortVsResultScore: number;
  atKeyLevel: boolean;
  reason: string;
}

export interface TechnicalIndicators {
  ema9: number | null;
  ema20: number | null;
  ema50: number | null;
  ema100: number | null;
  ema200: number | null;
  ema20SlopePct?: number | null;
  rsi14: number | null;
  macd: {
    line: number;
    signal: number;
    histogram: number;
  } | null;
  adx14: number | null;
  atr14: number | null;
  atrPct: number | null;
  bollinger: {
    upper: number;
    middle: number;
    lower: number;
    bandwidthPct: number;
  } | null;
  vwap: number | null;
  stochRsi: {
    k: number;
    d: number;
  } | null;
  volumeProfile: {
    poc: number;
    vah: number;
    val: number;
  } | null;
  hvnProfile?: HvnProfileMetrics | null;
  heavyAbsorption?: HeavyAbsorptionSignal | null;
  orderflow?: OrderflowMetrics | null;
}

export interface MarketStructure {
  swingSequence: ('HH' | 'HL' | 'LH' | 'LL')[];
  trendDirection: 'BULLISH' | 'BEARISH' | 'SIDEWAYS';
  structureBias: 'BULLISH' | 'BEARISH' | 'RANGING';
  swingHigh: number | null;
  swingLow: number | null;
  lastBOS: {
    direction: 'BULLISH' | 'BEARISH';
    price: number;
    timestamp: number;
  } | null;
  lastCHoCH: {
    direction: 'BULLISH' | 'BEARISH';
    price: number;
    timestamp: number;
  } | null;
  breakoutDetected: boolean;
  breakdownDetected: boolean;
  retestDetected: boolean;
  orderBlocks: {
    type: 'BULLISH' | 'BEARISH';
    high: number;
    low: number;
    timestamp: number;
  }[];
  fairValueGaps: {
    type: 'BULLISH' | 'BEARISH';
    top: number;
    bottom: number;
    timestamp: number;
  }[];
  liquiditySweep: {
    type: 'BUY_SIDE_SWEEP' | 'SELL_SIDE_SWEEP';
    level: number;
    timestamp: number;
  } | null;
  supportLevels: number[];
  resistanceLevels: number[];
  fibonacci: {
    swingHigh: number;
    swingLow: number;
    level382: number;
    level500: number;
    level618: number;
    level786: number;
  } | null;
}

export interface MarketScannerItem {
  symbol: string;
  marketType: MarketType;
  isPriority: boolean;
  lastPrice: number;
  priceChange24hPct: number;
  turnover24h: number;
  spreadPct: number;
  atrPct: number | null;
  fundingRate: number | null;
  fundingStatus: FundingValidationStatus;
  openInterestChangePct24h: number;
  relativeVolume: number | null;
  orderBookImbalanceScore: number;
  opportunityScore: number | null; // null if INSUFFICIENT_DATA
  suggestedDirection: SignalDirection;
  tags: ScannerTag[];
  liquidityGrade: 'HIGH' | 'MEDIUM' | 'LOW';
  dataValid: boolean;
  dataMode: DataMode;
  timestamp: number;
}
