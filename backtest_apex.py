import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

# ==============================================================================
# BACKTEST MICRO-TREND IMPULSE v2 ("BULL-BULL / BEAR-BEAR") — BYBIT PERPETUALS
# ==============================================================================
# Upgrade v2 berdasarkan evaluasi empiris v1 (Zero External Dependencies):
#   1. Naikkan TF eksekusi 5m -> 15m untuk memangkas noise wick & fee burn.
#   2. Perketat Regime Anti-Chop: 4H Macro + 1H Strong Trend (ADX>=26, CHOP<=40)
#      + BTC 4H/1H Confluence agar fase sideways/chop otomatis di-skip.
#   3. Fokus 100% di jam likuiditas tinggi (Eropa 07:00-10:00 UTC & AS 12:30-16:30 UTC).
#   4. Lebarkan SL ke 1.4x-1.5x ATR 15m (min 0.6%) & ganti Time-Stop agresif
#      dengan Breakeven (+1.0R) atau Scale-Out 60/40.
#   5. Adu langsung Market Entry vs Limit Entry (Maker 0.04% RT) & Mode High-WR 2W-1L.
#
# 4 Varian yang Diadu (Modal $100 | Lev 5x | Risk 4% | Daily Cap 3 Trd / 2W / 2L):
#   V1. 15m Session Market    : Market Entry | RRR 1.8 | SL 1.4x ATR | BE +1.0R
#   V2. 15m Session Limit     : Limit Retest | RRR 1.8 | SL 1.4x ATR | BE +1.0R
#   V3. 15m High-WR 2W-1L     : Limit Retest | RRR 1.15| SL 1.5x ATR | No BE
#   V4. 15m Scale-Out 60/40   : Limit Retest | 60% TP1 1.0R + 40% TP2 2.2R (BE)
#
# 4 Metode Validasi Penuh (Default 180 Hari):
#   1. OOS vs IS    : Paruh 1 OOS (90H) vs Paruh 2 IS (90H) vs Full 180H
#   2. Walk-Forward : Per 30 Hari (6 Bulan)
#   3. Rolling 12x  : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo  : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "15"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
TZ_OFFSET_HOURS = int(os.getenv("TZ_OFFSET_HOURS", "8"))  # Default WITA (UTC+8)

INIT_CAP = 100.00
RISK_PCT = float(os.getenv("RISK_PCT", "0.04"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MAX_SLOTS_100 = 2
MIN_ORDER_USD = 5.0

# Biaya Realistis Bybit Non-VIP (Maker 0.020%/sisi, Taker 0.055%/sisi)
FEE_MAKER_SIDE = 0.00020
FEE_TAKER_SIDE = 0.00055

# Aturan Circuit Breaker Harian (WITA)
MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "3"))
STOP_AFTER_CONSEC_WINS = int(os.getenv("STOP_AFTER_CONSEC_WINS", "2"))
STOP_AFTER_CONSEC_LOSSES = int(os.getenv("STOP_AFTER_CONSEC_LOSSES", "2"))

STRATEGIES = [
    {
        "id": "V1",
        "label": "V1. 15m Market (RRR 1.8 | BE 1R)",
        "entry_type": "MARKET",
        "rrr": 1.8,
        "sl_atr_mult": 1.4,
        "sl_min_pct": 0.006,
        "sl_max_pct": 0.018,
        "rvol_min": 1.35,
        "be_trigger_r": 1.0,
        "scale_out": False,
        "max_hold_bars": 24,  # 24 x 15m = 6 jam
        "limit_ttl_bars": 2,
    },
    {
        "id": "V2",
        "label": "V2. 15m Limit-Maker (RRR 1.8 | BE 1R)",
        "entry_type": "LIMIT",
        "rrr": 1.8,
        "sl_atr_mult": 1.4,
        "sl_min_pct": 0.006,
        "sl_max_pct": 0.018,
        "rvol_min": 1.35,
        "be_trigger_r": 1.0,
        "scale_out": False,
        "max_hold_bars": 24,
        "limit_ttl_bars": 2,
    },
    {
        "id": "V3",
        "label": "V3. 15m High-WR 2W-1L (Limit | RRR 1.15)",
        "entry_type": "LIMIT",
        "rrr": 1.15,
        "sl_atr_mult": 1.5,
        "sl_min_pct": 0.006,
        "sl_max_pct": 0.020,
        "rvol_min": 1.35,
        "be_trigger_r": None,  # Tanpa BE agar tidak terpotong sebelum TP 1.15R
        "scale_out": False,
        "max_hold_bars": 24,
        "limit_ttl_bars": 2,
    },
    {
        "id": "V4",
        "label": "V4. 15m Scale-Out 60/40 (1.0R / 2.2R)",
        "entry_type": "LIMIT",
        "rrr": 2.2,
        "tp1_r": 1.0,
        "tp1_weight": 0.60,
        "sl_atr_mult": 1.4,
        "sl_min_pct": 0.006,
        "sl_max_pct": 0.018,
        "rvol_min": 1.35,
        "be_trigger_r": 1.0,
        "scale_out": True,
        "max_hold_bars": 28,
        "limit_ttl_bars": 2,
    },
]

EXCLUDE_SYMS = {"USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT"}


# ------------------------------------------------------------------------------
# UTILITAS WAKTU, STATISTIK & API BYBIT
# ------------------------------------------------------------------------------

def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def local_day_key(ts_ms):
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=tz).strftime("%Y-%m-%d")


def is_liquid_session_utc(ts_ms):
    """Jam likuiditas tinggi: Eropa (07:00-10:00 UTC) & AS (12:30-16:30 UTC)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    mins = dt.hour * 60 + dt.minute
    eu_open = (7 * 60 <= mins < 10 * 60)
    us_open = (12 * 60 + 30 <= mins < 16 * 60 + 30)
    return eu_open or us_open


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexMicroTrendV2/2.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def api_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    for attempt in range(3):
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                j = json.loads(resp.read().decode())
                if j.get("retCode") == 0:
                    return j.get("result", {})
        except Exception as e:
            if attempt == 2:
                print(f"⚠️ Gagal GET {path}: {e}")
            time.sleep(0.5 * (attempt + 1))
    return {}


def fetch_top_liquid_coins(top_n=15, min_turnover=20_000_000.0):
    res = api_get("/v5/market/tickers", {"category": "linear"})
    rows = []
    for it in res.get("list", []):
        sym = it.get("symbol", "")
        if (not sym.endswith("USDT")) or (sym in EXCLUDE_SYMS):
            continue
        t24 = float(it.get("turnover24h", 0.0) or 0.0)
        if t24 >= min_turnover:
            rows.append((t24, sym))
    rows.sort(key=lambda x: -x[0])
    coins = [s for _, s in rows[:top_n]]
    if "BTCUSDT" not in coins:
        coins.insert(0, "BTCUSDT")
    return coins


def fetch_specs(symbols):
    res = api_get("/v5/market/instruments-info", {"category": "linear", "limit": 1000})
    specs = {}
    sym_set = set(symbols)
    for item in res.get("list", []):
        sym = item.get("symbol")
        if sym in sym_set:
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            specs[sym] = {
                "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_klines_range(symbol, interval, start_ms, end_ms):
    """Fetch OHLCV kline secara paginasi mundur dari end_ms ke start_ms."""
    all_rows = {}
    cur_end = end_ms
    for _ in range(40):
        res = api_get("/v5/market/kline", {
            "category": "linear",
            "symbol": symbol,
            "interval": str(interval),
            "limit": 1000,
            "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if start_ms <= ts <= end_ms:
                all_rows[ts] = (
                    ts,
                    float(r[1]),
                    float(r[2]),
                    float(r[3]),
                    float(r[4]),
                    float(r[5]),
                )
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms or len(raw) < 2:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    ordered = sorted(all_rows.values(), key=lambda x: x[0])
    if not ordered:
        return None
    return {
        "t": [x[0] for x in ordered],
        "o": [x[1] for x in ordered],
        "h": [x[2] for x in ordered],
        "l": [x[3] for x in ordered],
        "c": [x[4] for x in ordered],
        "v": [x[5] for x in ordered],
    }


# ------------------------------------------------------------------------------
# INDIKATOR TEKNIKAL MURNI (ZERO EXTERNAL LIBS)
# ------------------------------------------------------------------------------

def calc_ema_series(values, period):
    n = len(values)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / float(period)
    out[period - 1] = ema
    for i in range(period, n):
        ema = values[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_atr_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    atr = sum(trs[1:period + 1]) / float(period)
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / float(period)
        out[i] = atr
    return out


def calc_adx_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n < period * 2 + 2:
        return out

    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))

    tr_s = sum(tr[1:period + 1])
    p_s = sum(pdm[1:period + 1])
    m_s = sum(mdm[1:period + 1])
    dx_vals = []

    for i in range(period, n):
        if i > period:
            tr_s = tr_s - (tr_s / period) + tr[i]
            p_s = p_s - (p_s / period) + pdm[i]
            m_s = m_s - (m_s / period) + mdm[i]
        if tr_s <= 1e-12:
            dx = 0.0
        else:
            pdi = 100.0 * (p_s / tr_s)
            mdi = 100.0 * (m_s / tr_s)
            denom = pdi + mdi
            dx = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
        dx_vals.append((i, dx))

    if len(dx_vals) < period:
        return out
    adx = sum(x[1] for x in dx_vals[:period]) / float(period)
    out[dx_vals[period - 1][0]] = adx
    for idx_k in range(period, len(dx_vals)):
        bar_i, dx = dx_vals[idx_k]
        adx = (adx * (period - 1) + dx) / float(period)
        out[bar_i] = adx
    return out


def calc_chop_series(h, l, c, period=14):
    """Choppiness Index: < 38.2 tren kuat, > 61.8 sideways/chop."""
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    log_p = math.log10(float(period))
    for i in range(period, n):
        sum_tr = sum(trs[i - period + 1:i + 1])
        hh = max(h[i - period + 1:i + 1])
        ll = min(l[i - period + 1:i + 1])
        rng = hh - ll
        if rng <= 1e-12 or sum_tr <= 1e-12:
            out[i] = 50.0
        else:
            out[i] = 100.0 * math.log10(sum_tr / rng) / log_p
    return out


def calc_session_vwap_series(t, h, l, c, v):
    n = len(c)
    out = [None] * n
    cum_pv, cum_v = 0.0, 0.0
    cur_day = None
    for i in range(n):
        day = t[i] // 86_400_000
        if day != cur_day:
            cur_day = day
            cum_pv, cum_v = 0.0, 0.0
        tp = (h[i] + l[i] + c[i]) / 3.0
        vol = max(0.0, v[i])
        cum_pv += tp * vol
        cum_v += vol
        out[i] = (cum_pv / cum_v) if cum_v > 1e-12 else tp
    return out


def calc_squeeze_flags(h, l, c, period=20, bb_mult=2.0, kc_mult=1.5):
    n = len(c)
    out = [False] * n
    atr = calc_atr_series(h, l, c, period=period)
    for i in range(period, n):
        if atr[i] is None:
            continue
        win = c[i - period + 1:i + 1]
        mean = sum(win) / float(period)
        var = sum((x - mean) ** 2 for x in win) / float(period)
        std = math.sqrt(max(0.0, var))
        out[i] = (bb_mult * std) < (kc_mult * atr[i])
    return out


def calc_rvol_series(v, period=20):
    n = len(v)
    out = [0.0] * n
    for i in range(period, n):
        avg_v = sum(v[i - period:i]) / float(period)
        out[i] = (v[i] / avg_v) if avg_v > 1e-12 else 0.0
    return out


# ------------------------------------------------------------------------------
# REGIME 4H + 1H ANTI-CHOP (ZERO LOOK-AHEAD)
# ------------------------------------------------------------------------------

def build_4h_macro_map(kl_4h):
    """Arah makro 4H berbasis EMA21 vs EMA50 (aktif setelah candle 4H tutup)."""
    t, c = kl_4h["t"], kl_4h["c"]
    ema21 = calc_ema_series(c, 21)
    ema50 = calc_ema_series(c, 50)
    out = []
    for i in range(50, len(t)):
        if ema21[i] is None or ema50[i] is None:
            continue
        reg = "NEUTRAL"
        if c[i] > ema21[i] > ema50[i]:
            reg = "BULL"
        elif c[i] < ema21[i] < ema50[i]:
            reg = "BEAR"
        out.append((t[i] + 14_400_000, reg, 1.0))
    return out


def build_1h_regime_map(kl_1h):
    """Regime 1H ketat anti-chop: ADX >= 26 (menanjak) & CHOP <= 40."""
    t, h, l, c = kl_1h["t"], kl_1h["h"], kl_1h["l"], kl_1h["c"]
    ema9 = calc_ema_series(c, 9)
    ema21 = calc_ema_series(c, 21)
    ema50 = calc_ema_series(c, 50)
    adx = calc_adx_series(h, l, c, 14)
    chop = calc_chop_series(h, l, c, 14)

    regimes = []
    for i in range(55, len(t)):
        if None in (ema9[i], ema21[i], ema50[i], adx[i], chop[i]):
            continue
        adx_rising = (adx[i - 1] is not None) and (adx[i] >= adx[i - 1] - 0.5)
        strong_trend = (adx[i] >= 26.0) and adx_rising and (chop[i] <= 40.0)
        bull_stack = (c[i] > ema9[i] > ema21[i] > ema50[i])
        bear_stack = (c[i] < ema9[i] < ema21[i] < ema50[i])

        reg = "NEUTRAL"
        score = 0.0
        if strong_trend and bull_stack:
            reg = "BULL"
            score = adx[i] + max(0.0, 50.0 - chop[i])
        elif strong_trend and bear_stack:
            reg = "BEAR"
            score = adx[i] + max(0.0, 50.0 - chop[i])
        regimes.append((t[i] + 3_600_000, reg, score))
    return regimes


def lookup_regime_at(regimes, ts_ms, ptr_hint=0):
    n = len(regimes)
    p = ptr_hint
    while p + 1 < n and regimes[p + 1][0] <= ts_ms:
        p += 1
    if p < n and regimes[p][0] <= ts_ms:
        return regimes[p][1], regimes[p][2], p
    return "NEUTRAL", 0.0, p


# ------------------------------------------------------------------------------
# SCANNER SINYAL 15M + SIMULATOR ENTRY (MARKET / LIMIT) & EXIT (BE / SCALE-OUT)
# ------------------------------------------------------------------------------

def scan_coin_signals_15m(sym, kl_15m, reg_1h, reg_4h, btc_1h, btc_4h, cfg):
    t, o, h, l, c, v = (
        kl_15m["t"], kl_15m["o"], kl_15m["h"], kl_15m["l"], kl_15m["c"], kl_15m["v"]
    )
    n = len(t)
    if n < 80:
        return []

    ema9 = calc_ema_series(c, 9)
    ema21 = calc_ema_series(c, 21)
    ema50 = calc_ema_series(c, 50)
    atr14 = calc_atr_series(h, l, c, 14)
    vwap = calc_session_vwap_series(t, h, l, c, v)
    rvol = calc_rvol_series(v, 20)
    sqz = calc_squeeze_flags(h, l, c, 20)

    signals = []
    p_c1, p_c4, p_b1, p_b4 = 0, 0, 0, 0
    cooldown_until_idx = 0

    for i in range(55, n - 3):
        if i < cooldown_until_idx:
            continue
        if None in (ema9[i], ema21[i], ema50[i], atr14[i], vwap[i]):
            continue
        if not is_liquid_session_utc(t[i]):
            continue

        rc1, score_c, p_c1 = lookup_regime_at(reg_1h, t[i], p_c1)
        rc4, _, p_c4 = lookup_regime_at(reg_4h, t[i], p_c4)
        rb1, _, p_b1 = lookup_regime_at(btc_1h, t[i], p_b1)
        rb4, _, p_b4 = lookup_regime_at(btc_4h, t[i], p_b4)

        # Wajib selaras 4 lapisan: Koin 1H == Koin 4H == BTC 1H == BTC 4H
        if rc1 == "NEUTRAL" or not (rc1 == rc4 == rb1 == rb4):
            continue

        if rvol[i] < cfg["rvol_min"]:
            continue

        is_long = (rc1 == "BULL")
        body = abs(c[i] - o[i])
        rng = max(1e-12, h[i] - l[i])
        body_ratio = body / rng
        close_pos_bull = (c[i] - l[i]) / rng
        close_pos_bear = (h[i] - c[i]) / rng

        # Trigger 1: Pullback dangkal ke EMA9/21 + VWAP + penolakan kuat
        if is_long:
            stack_ok = (ema9[i] > ema21[i] > ema50[i]) and (c[i] > vwap[i])
            touched = (l[i] <= ema9[i] * 1.0015 or l[i - 1] <= ema9[i - 1] * 1.0015) and (l[i] > ema50[i])
            trig_pb = stack_ok and touched and (c[i] > o[i]) and (c[i] > ema9[i]) and (close_pos_bull >= 0.60)
        else:
            stack_ok = (ema9[i] < ema21[i] < ema50[i]) and (c[i] < vwap[i])
            touched = (h[i] >= ema9[i] * 0.9985 or h[i - 1] >= ema9[i - 1] * 0.9985) and (h[i] < ema50[i])
            trig_pb = stack_ok and touched and (c[i] < o[i]) and (c[i] < ema9[i]) and (close_pos_bear >= 0.60)

        # Trigger 2: Volatility Squeeze Breakout (kompresi >= 3 bar -> tembus 6-bar hi/lo)
        trig_sqz = False
        if sum(1 for k in range(i - 4, i) if sqz[k]) >= 3:
            prev_hi = max(h[i - 6:i])
            prev_lo = min(l[i - 6:i])
            if is_long:
                trig_sqz = (c[i] > vwap[i]) and (c[i] > prev_hi) and (c[i] > o[i]) and (body_ratio >= 0.50)
            else:
                trig_sqz = (c[i] < vwap[i]) and (c[i] < prev_lo) and (c[i] < o[i]) and (body_ratio >= 0.50)

        if not (trig_pb or trig_sqz):
            continue

        atr = atr14[i]
        if atr <= 1e-12:
            continue

        # Penentuan Entry (Market vs Limit Retest PostOnly)
        if cfg["entry_type"] == "MARKET":
            i_entry = i + 1
            entry = o[i_entry]
            entry_fee = FEE_TAKER_SIDE
        else:
            # Limit order dipasang di midpoint candle pemicu (wajib di bawah open bar berikut untuk Long)
            mid_px = (o[i] + c[i]) * 0.5
            open_next = o[i + 1]
            if is_long:
                limit_px = min(mid_px, open_next * 0.9994)
            else:
                limit_px = max(mid_px, open_next * 1.0006)

            i_entry = None
            max_wait = min(n - 1, i + 1 + cfg["limit_ttl_bars"])
            for w in range(i + 1, max_wait):
                filled = (l[w] <= limit_px) if is_long else (h[w] >= limit_px)
                if filled:
                    i_entry = w
                    break
            if i_entry is None:
                continue  # Limit order tidak terisi dalam TTL -> skip (no chasing)
            entry = limit_px
            entry_fee = FEE_MAKER_SIDE

        if entry <= 0:
            continue

        sl_dist = max(cfg["sl_atr_mult"] * atr, entry * cfg["sl_min_pct"])
        if (sl_dist / entry) > cfg["sl_max_pct"]:
            continue

        tp_dist = sl_dist * cfg["rrr"]
        sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
        tp_px = (entry + tp_dist) if is_long else (entry - tp_dist)
        be_px = (entry * 1.0012) if is_long else (entry * 0.9988)

        # Simulasi Exit (mendukung Breakeven & Scale-Out 60/40)
        be_active = False
        tp1_hit = False
        tp1_w = cfg.get("tp1_weight", 0.60) if cfg["scale_out"] else 0.0
        tp1_r = cfg.get("tp1_r", 1.0)
        tp1_px = (entry + sl_dist * tp1_r) if is_long else (entry - sl_dist * tp1_r)

        realized_pnl_pct = 0.0
        realized_fee_pct = 0.0
        rem_w = 1.0
        exit_idx = i_entry
        exit_reason = "MAX_HOLD"

        max_end = min(n, i_entry + cfg["max_hold_bars"])
        for k in range(i_entry, max_end):
            is_fill_bar_limit = (cfg["entry_type"] == "LIMIT" and k == i_entry)
            cur_sl = be_px if be_active else sl_px

            # Konservatif: selalu cek SL terlebih dahulu
            hit_sl = (l[k] <= cur_sl) if is_long else (h[k] >= cur_sl)
            if hit_sl:
                leg_pnl = ((cur_sl - entry) / entry) if is_long else ((entry - cur_sl) / entry)
                realized_pnl_pct += rem_w * leg_pnl
                realized_fee_pct += rem_w * (entry_fee + FEE_TAKER_SIDE)
                rem_w = 0.0
                exit_idx = k
                exit_reason = "BE" if be_active else "SL"
                break

            # Pada candle fill limit, jangan asumsikan TP/BE tercapai sebelum pullback selesai
            if is_fill_bar_limit:
                continue

            # Cek TP1 untuk mode Scale-Out 60/40
            if cfg["scale_out"] and not tp1_hit:
                hit_tp1 = (h[k] >= tp1_px) if is_long else (l[k] <= tp1_px)
                if hit_tp1:
                    leg1_pnl = ((tp1_px - entry) / entry) if is_long else ((entry - tp1_px) / entry)
                    realized_pnl_pct += tp1_w * leg1_pnl
                    realized_fee_pct += tp1_w * (entry_fee + FEE_MAKER_SIDE)
                    rem_w -= tp1_w
                    tp1_hit = True
                    be_active = True

            # Cek TP penuh / TP2
            hit_tp = (h[k] >= tp_px) if is_long else (l[k] <= tp_px)
            if hit_tp:
                leg_pnl = ((tp_px - entry) / entry) if is_long else ((entry - tp_px) / entry)
                realized_pnl_pct += rem_w * leg_pnl
                realized_fee_pct += rem_w * (entry_fee + FEE_MAKER_SIDE)
                rem_w = 0.0
                exit_idx = k
                exit_reason = "TP"
                break

            # Aktifkan Breakeven untuk candle berikutnya jika target BE tersentuh
            if (not be_active) and (cfg["be_trigger_r"] is not None):
                fav_move = (h[k] - entry) if is_long else (entry - l[k])
                if fav_move >= sl_dist * cfg["be_trigger_r"]:
                    be_active = True

        if rem_w > 1e-9:
            exit_idx = max_end - 1
            exit_px = c[exit_idx]
            leg_pnl = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
            realized_pnl_pct += rem_w * leg_pnl
            realized_fee_pct += rem_w * (entry_fee + FEE_TAKER_SIDE)
            exit_reason = "TP1+HOLD" if tp1_hit else "MAX_HOLD"

        signals.append({
            "entry_ts": t[i_entry],
            "exit_ts": t[exit_idx],
            "sym": sym,
            "dir": "LONG" if is_long else "SHORT",
            "entry": entry,
            "sl_dist": sl_dist,
            "pnl_pct": realized_pnl_pct,
            "fee": realized_fee_pct,
            "reason": exit_reason,
            "score": score_c + rvol[i] * 5.0,
        })
        cooldown_until_idx = exit_idx + 2

    return signals


# ------------------------------------------------------------------------------
# SIMULATOR PORTOFOLIO DENGAN DAILY CIRCUIT BREAKER (WITA)
# ------------------------------------------------------------------------------

def run_sim_portfolio(all_signals, specs, start_ms, end_ms):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []
    exit_counts = {"TP": 0, "SL": 0, "BE": 0, "OTHER": 0}

    cands = [s for s in all_signals if start_ms <= s["entry_ts"] <= end_ms]
    cands.sort(key=lambda x: (x["entry_ts"], -x["score"]))

    active_exits = []
    day_state = {}

    for ev in cands:
        if eq < 2.0:
            break
        ts = ev["entry_ts"]
        day_k = local_day_key(ts)
        ds = day_state.setdefault(day_k, {"count": 0, "c_win": 0, "c_loss": 0, "pnl": 0.0})

        if ds["count"] >= MAX_TRADES_PER_DAY:
            continue
        if ds["c_win"] >= STOP_AFTER_CONSEC_WINS:
            continue
        if ds["c_loss"] >= STOP_AFTER_CONSEC_LOSSES:
            continue

        active_exits = [x for x in active_exits if x[0] > ts]
        if any(x[1] == ev["sym"] for x in active_exits):
            continue

        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, MAX_SLOTS_100
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, 1
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if len(active_exits) >= allow_slots:
            continue

        sp = specs.get(ev["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        max_not = (eq / float(MAX_SLOTS_100)) * 0.95 * float(eff_lev)
        coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
        if max_not < coin_min:
            continue

        sl_frac = max(ev["sl_dist"] / ev["entry"], 0.003)
        notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / sl_frac, max_not))
        used_margin = notional / float(eff_lev)
        pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))

        active_exits.append((ev["exit_ts"], ev["sym"]))
        r_key = ev["reason"] if ev["reason"] in ("TP", "SL", "BE") else "OTHER"
        exit_counts[r_key] += 1

        ds["count"] += 1
        ds["pnl"] += pnl_usd
        if pnl_usd > 0:
            cur_sl = 0
            ds["c_win"] += 1
            ds["c_loss"] = 0
        else:
            cur_sl += 1
            ds["c_loss"] += 1
            ds["c_win"] = 0
            if cur_sl > max_sl:
                max_sl = cur_sl

        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    days_active = [d for d in day_state.values() if d["count"] > 0]
    green_days = sum(1 for d in days_active if d["pnl"] > 0)
    green_day_pct = (green_days / len(days_active) * 100.0) if days_active else 0.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot,
        "trd_wk": tot / weeks_span,
        "wr": wr,
        "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl,
        "max_dd": max_dd,
        "eq": eq,
        "growth": growth,
        "green_days": green_days,
        "active_days": len(days_active),
        "green_day_pct": green_day_pct,
        "exit_counts": exit_counts,
        "ret_fracs": ret_fracs,
    }


def run_mc_full(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0, "bt_med": 0.0}
    rng = random.Random(seed)
    n = len(ret_fracs)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = INIT_CAP, INIT_CAP, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            dd = (pk - eq) / pk * 100.0
            if dd > mdd:
                mdd = dd
        sh_dds.append(mdd)
    sh_dds.sort()

    k_half = max(1, n // 2)
    bt_gs = []
    for _ in range(n_runs):
        seq = rng.choices(ret_fracs, k=k_half)
        eq = INIT_CAP
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
        bt_gs.append((eq - INIT_CAP) / INIT_CAP * 100.0)
    bt_gs.sort()

    return {
        "sh_dd95": percentile(sh_dds, 95),
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
        "bt_prob": sum(1 for g in bt_gs if g > 0) / float(n_runs) * 100.0,
        "bt_p5": percentile(bt_gs, 5),
        "bt_med": percentile(bt_gs, 50),
    }


# ------------------------------------------------------------------------------
# MAIN RUNNER
# ------------------------------------------------------------------------------

def main():
    end_ms = int(time.time() * 1000)
    day_ms = 86_400_000
    start_ms = end_ms - SCAN_DAYS * day_ms
    warmup_4h_ms = start_ms - 15 * day_ms
    warmup_1h_ms = start_ms - 5 * day_ms

    print(
        f"🚀 BACKTEST MICRO-TREND v2 (TF 15m + 4H/1H ANTI-CHOP • TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI)..."
    )

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=20_000_000.0)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $20M, termasuk BTCUSDT).")
    specs = fetch_specs(coins)

    print("  📡 Mengambil data 4H & 1H BTCUSDT (filter konfluensi makro)...")
    btc_4h = fetch_klines_range("BTCUSDT", "240", warmup_4h_ms, end_ms)
    btc_1h = fetch_klines_range("BTCUSDT", "60", warmup_1h_ms, end_ms)
    if not btc_4h or not btc_1h:
        print("❌ Gagal mengambil data 4H/1H BTCUSDT.")
        return
    btc_reg_4h = build_4h_macro_map(btc_4h)
    btc_reg_1h = build_1h_regime_map(btc_1h)

    signals_by_strat = {s["id"]: [] for s in STRATEGIES}
    for idx, sym in enumerate(coins, 1):
        print(f"  ⬇️ Unduh & Scan [{idx}/{len(coins)}] {sym}...")
        kl_4h = btc_4h if sym == "BTCUSDT" else fetch_klines_range(sym, "240", warmup_4h_ms, end_ms)
        kl_1h = btc_1h if sym == "BTCUSDT" else fetch_klines_range(sym, "60", warmup_1h_ms, end_ms)
        kl_15m = fetch_klines_range(sym, "15", start_ms - 2 * day_ms, end_ms)
        if not kl_4h or not kl_1h or not kl_15m:
            continue
        reg_4h = btc_reg_4h if sym == "BTCUSDT" else build_4h_macro_map(kl_4h)
        reg_1h = btc_reg_1h if sym == "BTCUSDT" else build_1h_regime_map(kl_1h)
        for cfg in STRATEGIES:
            sigs = scan_coin_signals_15m(sym, kl_15m, reg_1h, reg_4h, btc_reg_1h, btc_reg_4h, cfg)
            signals_by_strat[cfg["id"]].extend(sigs)

    mid_ms = start_ms + (end_ms - start_ms) // 2
    roll_days = min(60, max(20, SCAN_DAYS // 3))

    lines = [
        f"## ⚡ HASIL BACKTEST MICRO-TREND v2 — TF 15m ANTI-CHOP (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        (
            f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | "
            f"**Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `{RISK_PCT*100:.0f}%` | "
            f"**Daily Cap:** Max `{MAX_TRADES_PER_DAY}` Trd / Stop `{STOP_AFTER_CONSEC_WINS}W` atau `{STOP_AFTER_CONSEC_LOSSES}L` (UTC+{TZ_OFFSET_HOURS})"
        ),
        (
            "- **Filter Inti v2:** `4H + 1H` searah `BTC` (`ADX>=26`, `CHOP<=40`) | Khusus Sesi Eropa & AS | "
            "Maker `0.020%`/sisi, Taker `0.055%`/sisi"
        ),
        "",
        "| Varian Strategi v2 (15m Session) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Green Days | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | Exit (TP/SL/BE) | WF 30H | Roll 12x (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for cfg in STRATEGIES:
        sid = cfg["id"]
        sigs = signals_by_strat[sid]

        r1 = run_sim_portfolio(sigs, specs, start_ms, mid_ms)
        r2 = run_sim_portfolio(sigs, specs, mid_ms, end_ms)
        rf = run_sim_portfolio(sigs, specs, start_ms, end_ms)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_portfolio(sigs, specs, qs, qe)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - roll_days * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + roll_days * day_ms)
            rr = run_sim_portfolio(sigs, specs, rs, re)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        ec = rf["exit_counts"]

        lines.append(
            f"| **{cfg['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.1f}/mgg`) | "
            f"`{rf['green_days']}/{rf['active_days']}` (`{rf['green_day_pct']:.0f}%`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{ec['TP']}/{ec['SL']}/{ec['BE']}` | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
