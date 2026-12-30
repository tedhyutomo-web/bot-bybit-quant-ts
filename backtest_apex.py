import os
import sys
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

# ==============================================================================
# BACKTEST MULTI-STRATEGI BIG TREND (4H -> 1H -> 15m) — BOT GITHUB + GAS 5 MENIT
# ==============================================================================
# Upgrade dari versi 5m (yang tergerus fee & noise) ke arsitektur Multi-Timeframe:
#   - 4H Macro Trend   : EMA 20 vs EMA 50 + ADX(14) >= 18 (Anti lawan tren besar!)
#   - 1H Structure     : EMA 21 vs EMA 50 + MSNR Closing Pivot (A/V) + ADX(14)
#   - 15m Execution    : Eksekusi sinyal pada close candle 15m (Zero Look-Ahead)
#                        + Breakeven Lock (+0.15R saat profit menyentuh +1.0R)
#
# Catatan Bot Produksi GAS 5 Menit:
#   Bot tetap dipanggil setiap 5 menit via GAS/GitHub Actions; entry baru hanya
#   dievaluasi saat candle 15m baru tutup (:00/:15/:30/:45), sedangkan pemanggilan
#   5 menit di antaranya bertugas menjaga Virtual OCO, Breakeven Lock, & Force Flat.
#
# 6 Strategi yang Diadu (Modal $100 | Risk 2% | Daily Loss Cap 3% | Max 3 Slot):
#   S1.  ICT KillZone + Sweep + OrderFlow (4H/1H/15m)
#   S2.  Alchemist MSNR x ICT x CRT (4H/1H/15m)
#   S3.  OrderFlow 3-Lapis LVN + Delta + FVG (4H/1H/15m)
#   S4.  3 EMA (8/21/125) Trend Pullback + KZ + ADX (4H/1H/15m)
#   S5A. US Open ORB-30m + 4H/1H Trend (Kripto 5x, Force Flat 15:45 ET)
#   S5B. US Open ORB-30m + 4H/1H Trend (Koin Saham AS 1x, Force Flat 15:45 ET)
#
# 4 Metode Validasi Penuh (sama persis dengan backtest_apex.py):
#   1. OOS vs IS      : Paruh 1 OOS (90H) vs Paruh 2 IS (90H) vs Full 180H
#   2. Walk-Forward   : Per 30 Hari (6 Bulan)
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle DD95/DD>=50% + Bootstrap Prob/P5/Med)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

DEFAULT_CRYPTO_SYMS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT",
    "DOGEUSDT", "SUIUSDT", "AVAXUSDT", "LINKUSDT", "ADAUSDT",
]
CUSTOM_SYMS = [s.strip().upper() for s in os.getenv("SCAN_SYMBOLS", "").split(",") if s.strip()]
CRYPTO_SYMS = CUSTOM_SYMS if CUSTOM_SYMS else DEFAULT_CRYPTO_SYMS

STOCK_TOKEN_CANDIDATES = [
    "NVDAXUSDT", "TSLAXUSDT", "AAPLXUSDT", "MSTRXUSDT", "COINXUSDT",
    "CRCLXUSDT", "GOOGLXUSDT", "AMZNXUSDT", "METAXUSDT", "MSFTONUSDT",
]

INIT_CAP = float(os.getenv("INIT_CAP", "100.00"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.02"))
DAILY_LOSS_CAP_PCT = float(os.getenv("DAILY_LOSS_CAP_PCT", "0.03"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MAX_SLOTS_100 = int(os.getenv("MAX_SLOTS_100", "3"))
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (TP PostOnly)
FEE_TAKER_PCT = 0.0011   # 0.11% round-trip (SL / Time-Stop)
SLIPPAGE_TAKER = 0.0003  # 0.03% buffer slippage realistis saat SL/Time-Stop

NYSE_HOLIDAYS = {
    "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26",
    "2025-06-19", "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
    "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
}

STRATEGIES = [
    {"id": "S1",  "label": "S1. ICT KZ + Sweep + OrderFlow (4H/1H/15m)", "universe": "crypto", "lev": LEVERAGE},
    {"id": "S2",  "label": "S2. Alchemist MSNR x ICT x CRT (4H/1H/15m)", "universe": "crypto", "lev": LEVERAGE},
    {"id": "S3",  "label": "S3. OrderFlow 3-Lapis LVN+Delta (4H/1H/15m)","universe": "crypto", "lev": LEVERAGE},
    {"id": "S4",  "label": "S4. 3 EMA (8/21/125) Pullback (4H/1H/15m)",  "universe": "crypto", "lev": LEVERAGE},
    {"id": "S5A", "label": "S5A. US Open ORB-30m + 4H/1H (Kripto 5x)",   "universe": "crypto", "lev": LEVERAGE},
    {"id": "S5B", "label": "S5B. US Open ORB-30m + 4H/1H (Saham AS 1x)", "universe": "stock",  "lev": 1},
]


# ==============================================================================
# UTILITAS WAKTU (AUTO EST/DST NEW YORK <-> UTC <-> WITA) & STATISTIK
# ==============================================================================

def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def is_us_dst(dt_utc):
    y = dt_utc.year
    mar1 = datetime(y, 3, 1, tzinfo=timezone.utc)
    dst_start = mar1 + timedelta(days=(6 - mar1.weekday()) % 7 + 7, hours=7)
    nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
    dst_end = nov1 + timedelta(days=(6 - nov1.weekday()) % 7, hours=6)
    return dst_start <= dt_utc < dst_end


def to_ny_dt(ts_ms):
    dt_utc = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    offset = -4 if is_us_dst(dt_utc) else -5
    return dt_utc + timedelta(hours=offset)


def in_killzone(ny_dt, include_london_close=False):
    h = ny_dt.hour
    if 2 <= h < 5:
        return True
    if 7 <= h < 10:
        return True
    if include_london_close and (10 <= h < 12):
        return True
    return False


def is_us_equity_day(ny_dt):
    if ny_dt.weekday() >= 5:
        return False
    return ny_dt.strftime("%Y-%m-%d") not in NYSE_HOLIDAYS


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


# ==============================================================================
# BYBIT PUBLIC API CLIENT (ZERO DEPENDENCY, FETCH 15m ULTRA-CEPAT)
# ==============================================================================

def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexBigTrendBacktest/2.0"}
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


def fetch_specs(symbols, category="linear"):
    res = api_get("/v5/market/instruments-info", {"category": category, "limit": 1000})
    specs = {}
    sym_set = set(symbols)
    for item in res.get("list", []):
        sym = item.get("symbol")
        if sym in sym_set:
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            specs[sym] = {
                "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
                "min_notional": float(lot.get("minNotionalValue", lot.get("minOrderAmt", MIN_ORDER_USD)) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 1 if category == "spot" else 25) or (1 if category == "spot" else 25))),
                "category": category,
            }
    return specs


def discover_stock_tokens():
    found = {}
    for cat in ("spot", "linear"):
        res = api_get("/v5/market/tickers", {"category": cat})
        for it in res.get("list", []):
            sym = it.get("symbol", "")
            if sym in STOCK_TOKEN_CANDIDATES and sym not in found:
                t24 = float(it.get("turnover24h", 0.0) or 0.0)
                if t24 > 0:
                    found[sym] = cat
    return found


def fetch_kline_15m(symbol, start_ms, end_ms, category="linear"):
    """Fetch riwayat candle 15m (900_000 ms/bar) dengan ekstra warmup 15 hari untuk EMA50 4H."""
    warmup_ms = start_ms - 15 * 86_400_000
    all_rows = {}
    cur_end = end_ms
    max_reqs = max(5, int((end_ms - warmup_ms) / (1000 * 900_000)) + 3)
    for _ in range(max_reqs):
        res = api_get("/v5/market/kline", {
            "category": category,
            "symbol": symbol,
            "interval": "15",
            "limit": 1000,
            "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if warmup_ms <= ts <= end_ms:
                all_rows[ts] = (
                    float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                )
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= warmup_ms:
            break
        cur_end = oldest_ts - 900_000
        time.sleep(0.025)
    if len(all_rows) < 400:
        return None
    s_ts = sorted(all_rows.keys())
    return {
        "t": s_ts,
        "o": [all_rows[x][0] for x in s_ts],
        "h": [all_rows[x][1] for x in s_ts],
        "l": [all_rows[x][2] for x in s_ts],
        "c": [all_rows[x][3] for x in s_ts],
        "v": [all_rows[x][4] for x in s_ts],
    }


# ==============================================================================
# INDIKATOR MULTI-TIMEFRAME (15m, 1H, 4H) — ZERO LOOK-AHEAD
# ==============================================================================

def calc_ema(vals, period):
    n = len(vals)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(vals[:period]) / float(period)
    out[period - 1] = ema
    for i in range(period, n):
        ema = vals[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_atr(h, l, c, period=14):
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


def calc_adx(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period * 2:
        return out
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0

    atr = sum(tr[1:period + 1])
    p_sm = sum(pdm[1:period + 1])
    m_sm = sum(mdm[1:period + 1])
    dx_list = []
    for i in range(period + 1, n):
        atr = atr - (atr / period) + tr[i]
        p_sm = p_sm - (p_sm / period) + pdm[i]
        m_sm = m_sm - (m_sm / period) + mdm[i]
        pdi = (100.0 * p_sm / atr) if atr > 1e-12 else 0.0
        mdi = (100.0 * m_sm / atr) if atr > 1e-12 else 0.0
        denom = pdi + mdi
        dx = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
        dx_list.append(dx)
        if len(dx_list) == period:
            out[i] = sum(dx_list) / float(period)
        elif len(dx_list) > period:
            out[i] = (out[i - 1] * (period - 1) + dx) / float(period)
    return out


def resample_htf_closed(kl, bucket_ms):
    """
    Resample 15m -> 1H (3_600_000) atau 4H (14_400_000) secara ZERO LOOK-AHEAD.
    Mengembalikan OHLCV HTF dan array `prev_htf_idx[i]` yang menunjuk tepat ke
    indeks bar HTF TERAKHIR YANG SUDAH TUTUP sebelum bar 15m ke-i.
    """
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    n = len(t)
    ht_t, ht_o, ht_h, ht_l, ht_c, ht_v = [], [], [], [], [], []
    prev_htf_idx = [-1] * n

    cur_b = None
    bo = bh = bl = bc = bv = None
    for i in range(n):
        b = t[i] // bucket_ms
        if cur_b is not None and b != cur_b:
            ht_t.append(cur_b * bucket_ms)
            ht_o.append(bo)
            ht_h.append(bh)
            ht_l.append(bl)
            ht_c.append(bc)
            ht_v.append(bv)
            bo = o[i]; bh = h[i]; bl = l[i]; bc = c[i]; bv = v[i]
            cur_b = b
        elif cur_b is None:
            cur_b = b
            bo = o[i]; bh = h[i]; bl = l[i]; bc = c[i]; bv = v[i]
        else:
            if h[i] > bh: bh = h[i]
            if l[i] < bl: bl = l[i]
            bc = c[i]
            bv += v[i]
        prev_htf_idx[i] = len(ht_c) - 1

    htf = {"t": ht_t, "o": ht_o, "h": ht_h, "l": ht_l, "c": ht_c, "v": ht_v}
    return htf, prev_htf_idx


def build_mtf_context(kl):
    """
    Bangun konteks tren besar 4H + struktur 1H secara Zero Look-Ahead:
      - trend_4h[i] : +1 (Bullish: Close > EMA50 & EMA20 > EMA50 & ADX>=18), -1 (Bearish), 0 (Chop)
      - trend_1h[i] : +1 (Close > EMA50 & EMA21 > EMA50), -1 (Bearish), 0 (Netral)
      - adx_1h[i]   : ADX(14) 1H terakhir yang sudah tutup
      - msnr_hi/lo  : Level MSNR Closing Pivot (formasi A/V) pada 1H & 4H
    """
    n = len(kl["t"])
    h1, idx_1h = resample_htf_closed(kl, 3_600_000)
    h4, idx_4h = resample_htf_closed(kl, 14_400_000)

    h4_e20 = calc_ema(h4["c"], 20)
    h4_e50 = calc_ema(h4["c"], 50)
    h4_adx = calc_adx(h4["h"], h4["l"], h4["c"], 14)

    h1_e21 = calc_ema(h1["c"], 21)
    h1_e50 = calc_ema(h1["c"], 50)
    h1_adx = calc_adx(h1["h"], h1["l"], h1["c"], 14)

    # MSNR 1H Closing Pivots (A/V formation)
    h1_piv_hi = [None] * len(h1["c"])
    h1_piv_lo = [None] * len(h1["c"])
    last_hi = last_lo = None
    for j in range(len(h1["c"])):
        if j >= 2:
            c0, c1, c2 = h1["c"][j - 2], h1["c"][j - 1], h1["c"][j]
            if c1 > c0 and c1 > c2:
                last_hi = c1
            if c1 < c0 and c1 < c2:
                last_lo = c1
        h1_piv_hi[j] = last_hi
        h1_piv_lo[j] = last_lo

    trend_4h = [0] * n
    trend_1h = [0] * n
    adx_1h_map = [0.0] * n
    msnr_hi_map = [None] * n
    msnr_lo_map = [None] * n

    for i in range(n):
        j4 = idx_4h[i]
        if j4 >= 0 and h4_e50[j4] is not None and h4_adx[j4] is not None:
            if h4_adx[j4] >= 18.0:
                if h4["c"][j4] > h4_e50[j4] and h4_e20[j4] > h4_e50[j4]:
                    trend_4h[i] = 1
                elif h4["c"][j4] < h4_e50[j4] and h4_e20[j4] < h4_e50[j4]:
                    trend_4h[i] = -1

        j1 = idx_1h[i]
        if j1 >= 0:
            if h1_e50[j1] is not None and h1_e21[j1] is not None:
                if h1["c"][j1] > h1_e50[j1] and h1_e21[j1] > h1_e50[j1]:
                    trend_1h[i] = 1
                elif h1["c"][j1] < h1_e50[j1] and h1_e21[j1] < h1_e50[j1]:
                    trend_1h[i] = -1
            if h1_adx[j1] is not None:
                adx_1h_map[i] = h1_adx[j1]
            msnr_hi_map[i] = h1_piv_hi[j1]
            msnr_lo_map[i] = h1_piv_lo[j1]

    return trend_4h, trend_1h, adx_1h_map, msnr_hi_map, msnr_lo_map


def is_lvn_zone(h, l, c, v, idx, lookback=48, bins=10):
    if idx < lookback:
        return False
    lo_w = min(l[idx - lookback:idx])
    hi_w = max(h[idx - lookback:idx])
    rng = hi_w - lo_w
    if rng <= 1e-12:
        return False
    hist = [0.0] * bins
    for k in range(idx - lookback, idx):
        b = min(bins - 1, max(0, int(((c[k] - lo_w) / rng) * bins)))
        hist[b] += v[k]
    avg_bin = sum(hist) / float(bins)
    cur_b = min(bins - 1, max(0, int(((c[idx] - lo_w) / rng) * bins)))
    return avg_bin > 0 and hist[cur_b] < 0.70 * avg_bin


# ==============================================================================
# SIMULATOR 1 TRADE (DENGAN BREAKEVEN LOCK +1.0R -> +0.15R)
# ==============================================================================

def simulate_trade_outcome(
    kl, i_sig, direction, sl_mult, rr_ratio, max_hold,
    min_sl_pct=0.008, use_be_lock=True, force_flat_ny_hm=None
):
    """
    Entry pada Open bar 15m berikutnya (i_sig + 1).
    Breakeven Lock: saat harga menyentuh +1.0R, SL digeser ke +0.15R (mengunci biaya fee).
    """
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    i_entry = i_sig + 1
    if i_entry >= len(t):
        return None
    atr = kl["atr14"][i_sig]
    if atr is None or atr <= 1e-12:
        return None

    entry = o[i_entry]
    sl_dist = max(sl_mult * atr, entry * min_sl_pct)
    tp_dist = sl_dist * rr_ratio
    is_long = (direction == "LONG")

    sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
    tp_px = (entry + tp_dist) if is_long else (entry - tp_dist)
    be_trigger = (entry + sl_dist) if is_long else (entry - sl_dist)
    be_sl_px = (entry + sl_dist * 0.15) if is_long else (entry - sl_dist * 0.15)
    be_armed = False

    exit_px, fee_use, exit_idx = None, FEE_TAKER_PCT + SLIPPAGE_TAKER, min(len(t) - 1, i_entry + max_hold - 1)
    max_end = min(len(t), i_entry + max_hold)

    for k in range(i_entry, max_end):
        # Cek SL konservatif lebih dulu
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_px, fee_use, exit_idx = sl_px, FEE_TAKER_PCT + SLIPPAGE_TAKER, k
            break
        if hit_tp:
            exit_px, fee_use, exit_idx = tp_px, FEE_MAKER_PCT, k
            break

        # Aktifkan Breakeven Lock untuk bar berikutnya setelah +1.0R tercapai
        if use_be_lock and (not be_armed):
            if (is_long and h[k] >= be_trigger) or ((not is_long) and l[k] <= be_trigger):
                be_armed = True
                sl_px = be_sl_px

        if force_flat_ny_hm is not None:
            ny_k = to_ny_dt(t[k])
            if (ny_k.hour, ny_k.minute) >= force_flat_ny_hm:
                exit_px, fee_use, exit_idx = c[k], FEE_TAKER_PCT + SLIPPAGE_TAKER, k
                break

    if exit_px is None:
        exit_px = c[max_end - 1]
        exit_idx = max_end - 1

    pnl_pct = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
    return {
        "ts_entry": t[i_entry],
        "ts_exit": t[exit_idx],
        "dir": direction,
        "entry": entry,
        "sl_dist": sl_dist,
        "pnl_pct": pnl_pct,
        "fee": fee_use,
    }


# ==============================================================================
# EKSTRAKTOR SINYAL BIG TREND (4H -> 1H -> 15m)
# ==============================================================================

def extract_signals_for_symbol(sym, kl, strat_ids, eval_start_ms):
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    n = len(t)
    kl["ema8"] = calc_ema(c, 8)
    kl["ema21"] = calc_ema(c, 21)
    kl["ema125"] = calc_ema(c, 125)
    kl["atr14"] = calc_atr(h, l, c, 14)

    trend_4h, trend_1h, adx_1h, msnr_hi, msnr_lo = build_mtf_context(kl)

    delta_proxy = [0.0] * n
    for i in range(n):
        rng = h[i] - l[i]
        bp = ((c[i] - l[i]) / rng) if rng > 1e-12 else 0.5
        delta_proxy[i] = v[i] * (2.0 * bp - 1.0)

    out_events = {sid: [] for sid in strat_ids}
    cooldown = {sid: 0 for sid in strat_ids}

    orb_date = None
    orb_hi, orb_lo, orb_bars, orb_traded_today = None, None, 0, False

    for i in range(130, n - 2):
        if t[i] < eval_start_ms:
            continue
        atr = kl["atr14"][i]
        e8, e21, e125 = kl["ema8"][i], kl["ema21"][i], kl["ema125"][i]
        if atr is None or e125 is None:
            continue

        tr4 = trend_4h[i]
        tr1 = trend_1h[i]
        a1 = adx_1h[i]

        ny_dt = to_ny_dt(t[i])
        vol_avg = sum(v[i - 20:i]) / 20.0
        vol_ratio = (v[i] / vol_avg) if vol_avg > 1e-12 else 0.0
        rng_i = max(h[i] - l[i], 1e-12)
        buy_press = (c[i] - l[i]) / rng_i

        # ------------------------------------------------------------------
        # S1: ICT Kill Zone + Sweep + Order Flow searah Tren Besar 4H & 1H
        # ------------------------------------------------------------------
        if "S1" in out_events and i >= cooldown["S1"] and in_killzone(ny_dt) and tr4 != 0 and tr4 == tr1:
            prev_lo = min(l[i - 12:i])
            prev_hi = max(h[i - 12:i])
            sig = None
            if tr4 == 1 and l[i] < prev_lo and c[i] > prev_lo and buy_press >= 0.62 and vol_ratio >= 1.3:
                if is_lvn_zone(h, l, c, v, i):
                    sig = "LONG"
            elif tr4 == -1 and h[i] > prev_hi and c[i] < prev_hi and buy_press <= 0.38 and vol_ratio >= 1.3:
                if is_lvn_zone(h, l, c, v, i):
                    sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=2.0, rr_ratio=2.2, max_hold=64, min_sl_pct=0.008)
                if tr:
                    tr["sym"] = sym
                    tr["score"] = vol_ratio
                    out_events["S1"].append(tr)
                    cooldown["S1"] = i + 8

        # ------------------------------------------------------------------
        # S2: Alchemist (MSNR 1H Pivot + Sweep + Engulfing) searah 4H
        # ------------------------------------------------------------------
        if "S2" in out_events and i >= cooldown["S2"] and in_killzone(ny_dt) and tr4 != 0:
            sig = None
            body_cur = abs(c[i] - o[i])
            body_prev = abs(c[i - 1] - o[i - 1])
            bull_engulf = (c[i] > o[i]) and (c[i - 1] < o[i - 1]) and (body_cur > body_prev * 1.05)
            bear_engulf = (c[i] < o[i]) and (c[i - 1] > o[i - 1]) and (body_cur > body_prev * 1.05)
            if tr4 == 1 and msnr_lo[i] is not None:
                near_msnr = abs(l[i] - msnr_lo[i]) <= 1.8 * atr
                sweep_lo = l[i] < min(l[i - 6:i])
                if near_msnr and sweep_lo and bull_engulf:
                    sig = "LONG"
            elif tr4 == -1 and msnr_hi[i] is not None:
                near_msnr = abs(h[i] - msnr_hi[i]) <= 1.8 * atr
                sweep_hi = h[i] > max(h[i - 6:i])
                if near_msnr and sweep_hi and bear_engulf:
                    sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=2.0, rr_ratio=2.5, max_hold=72, min_sl_pct=0.008)
                if tr:
                    tr["sym"] = sym
                    tr["score"] = body_cur / max(atr, 1e-12)
                    out_events["S2"].append(tr)
                    cooldown["S2"] = i + 8

        # ------------------------------------------------------------------
        # S3: Order Flow 3-Lapis (LVN + Delta Outlier + FVG) searah 4H
        # ------------------------------------------------------------------
        if "S3" in out_events and i >= cooldown["S3"] and in_killzone(ny_dt, include_london_close=True) and tr4 != 0:
            d_win = delta_proxy[i - 20:i]
            d_mean = sum(d_win) / 20.0
            d_var = sum((x - d_mean) ** 2 for x in d_win) / 20.0
            d_std = math.sqrt(d_var) if d_var > 0 else 0.0
            z_delta = ((delta_proxy[i] - d_mean) / d_std) if d_std > 1e-12 else 0.0

            bull_fvg = l[i] > h[i - 2] and c[i] > o[i]
            bear_fvg = h[i] < l[i - 2] and c[i] < o[i]
            sig = None
            if tr4 == 1 and z_delta >= 1.8 and bull_fvg and is_lvn_zone(h, l, c, v, i):
                sig = "LONG"
            elif tr4 == -1 and z_delta <= -1.8 and bear_fvg and is_lvn_zone(h, l, c, v, i):
                sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=1.8, rr_ratio=2.2, max_hold=64, min_sl_pct=0.008)
                if tr:
                    tr["sym"] = sym
                    tr["score"] = abs(z_delta)
                    out_events["S3"].append(tr)
                    cooldown["S3"] = i + 8

        # ------------------------------------------------------------------
        # S4: 3 EMA (8/21/125) Pullback searah Tren Besar 4H + 1H + ADX 1H
        # ------------------------------------------------------------------
        if "S4" in out_events and i >= cooldown["S4"] and in_killzone(ny_dt) and tr4 != 0 and tr4 == tr1 and a1 >= 20.0:
            sig = None
            if tr4 == 1 and c[i] > e125 and e8 > e21 > e125:
                if l[i] <= e21 * 1.002 and c[i] > e8 and c[i] > o[i]:
                    sig = "LONG"
            elif tr4 == -1 and c[i] < e125 and e8 < e21 < e125:
                if h[i] >= e21 * 0.998 and c[i] < e8 and c[i] < o[i]:
                    sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=2.0, rr_ratio=2.0, max_hold=64, min_sl_pct=0.008)
                if tr:
                    tr["sym"] = sym
                    tr["score"] = a1
                    out_events["S4"].append(tr)
                    cooldown["S4"] = i + 8

        # ------------------------------------------------------------------
        # S5A / S5B: US Market Open ORB-30m searah Tren Besar 4H & 1H
        # ------------------------------------------------------------------
        s5_key = "S5B" if "S5B" in out_events else ("S5A" if "S5A" in out_events else None)
        if s5_key is not None and is_us_equity_day(ny_dt):
            d_str = ny_dt.strftime("%Y-%m-%d")
            hm = (ny_dt.hour, ny_dt.minute)
            if d_str != orb_date:
                orb_date = d_str
                orb_hi, orb_lo, orb_bars, orb_traded_today = None, None, 0, False

            # Opening Range 30 menit pertama: bar 15m pukul 09:30 & 09:45 ET
            if hm in ((9, 30), (9, 45)):
                orb_hi = h[i] if orb_hi is None else max(orb_hi, h[i])
                orb_lo = l[i] if orb_lo is None else min(orb_lo, l[i])
                orb_bars += 1
            elif (10, 0) <= hm <= (13, 0) and (not orb_traded_today) and orb_bars >= 2 and i >= cooldown[s5_key]:
                sig = None
                # Wajib searah tren besar 4H (atau minimal 1H jika 4H netral pada saham spot)
                bias = tr4 if tr4 != 0 else tr1
                if bias == 1 and c[i] > orb_hi and vol_ratio >= 1.3 and buy_press >= 0.58:
                    sig = "LONG"
                elif bias == -1 and s5_key == "S5A" and c[i] < orb_lo and vol_ratio >= 1.3 and buy_press <= 0.42:
                    # S5B (Spot 1x saham AS) fokus LONG searah tren naik; S5A (Futures) boleh LONG/SHORT
                    sig = "SHORT"
                if sig:
                    tr = simulate_trade_outcome(
                        kl, i, sig, sl_mult=1.8, rr_ratio=2.2, max_hold=24,
                        min_sl_pct=0.006, use_be_lock=True, force_flat_ny_hm=(15, 45)
                    )
                    if tr:
                        tr["sym"] = sym
                        tr["score"] = vol_ratio
                        out_events[s5_key].append(tr)
                        orb_traded_today = True
                        cooldown[s5_key] = i + 12

    return out_events


# ==============================================================================
# ENGINE SIMULASI PORTOFOLIO & 4 METODE VALIDASI (IDENTIK DENGAN BACKTEST_APEX)
# ==============================================================================

def run_sim_events(events_list, specs, start_ms, end_ms, eff_leverage=LEVERAGE):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    by_ts = {}
    for ev in events_list:
        ts = ev["ts_entry"]
        if start_ms <= ts <= end_ms:
            by_ts.setdefault(ts, []).append(ev)

    active_until = []
    daily_pnl = {}

    for ts in sorted(by_ts.keys()):
        if eq < 2.0:
            break
        active_until = [(tx, s) for (tx, s) in active_until if tx > ts]

        day_key = fmt_date(ts)
        day_start_eq = daily_pnl.setdefault(day_key, {"start": eq, "pnl": 0.0})["start"]
        if daily_pnl[day_key]["pnl"] <= -day_start_eq * DAILY_LOSS_CAP_PCT:
            continue

        cands = sorted(by_ts[ts], key=lambda x: -x.get("score", 0.0))
        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (2 if eq >= 40.0 else 1)
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        free_slots = max(0, allow_slots - len(active_until))
        if free_slots == 0:
            continue

        open_syms = {s for _, s in active_until}
        eq_snap = eq
        taken = 0
        for ev in cands:
            if taken >= free_slots:
                break
            sym = ev["sym"]
            if sym in open_syms:
                continue
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": eff_leverage})
            lev_use = min(eff_leverage, sp["max_lev"])
            max_not = (eq_snap / float(base_slots)) * 0.95 * float(lev_use)
            coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
            if max_not < coin_min:
                continue

            sl_pct = max(ev["sl_dist"] / ev["entry"], 0.005)
            notional = max(coin_min, min((eq_snap * RISK_PCT * risk_mult) / sl_pct, max_not))
            used_margin = notional / float(lev_use)
            pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            ret_fracs.append(max(-0.95, pnl_usd / eq_before))
            daily_pnl[day_key]["pnl"] += pnl_usd

            if pnl_usd > 0:
                cur_sl = 0
            else:
                cur_sl += 1
                if cur_sl > max_sl:
                    max_sl = cur_sl
            trades_log.append(pnl_usd)
            active_until.append((ev["ts_exit"], sym))
            open_syms.add(sym)
            taken += 1

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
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


def evaluate_4_tests(strat, events_list, specs, start_ms, end_ms):
    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2
    lev = strat["lev"]

    r1 = run_sim_events(events_list, specs, start_ms, mid_ms, lev)
    r2 = run_sim_events(events_list, specs, mid_ms, end_ms, lev)
    rf = run_sim_events(events_list, specs, start_ms, end_ms, lev)

    n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
    wf_pos = 0
    for m in range(n_m):
        qs = start_ms + m * 30 * day_ms
        qe = min(end_ms, qs + 30 * day_ms)
        if run_sim_events(events_list, specs, qs, qe, lev)["growth"] > 0:
            wf_pos += 1

    span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        re = min(end_ms, rs + 60 * day_ms)
        rr = run_sim_events(events_list, specs, rs, re, lev)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_gs.sort()
    r_pos = sum(1 for g in r_gs if g > 0)
    r_med = percentile(r_gs, 50)
    r_wdd = max(r_dds) if r_dds else 0.0

    mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)

    return (
        f"| **{strat['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
        f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
        f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
        f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
        f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
        f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
    )


# ==============================================================================
# MODE SELF-TEST OFFLINE (15m + 1H + 4H)
# ==============================================================================

def _generate_synthetic_kl_15m(start_ms, n_bars, seed=7, base_px=100.0):
    rng = random.Random(seed)
    t, o, h, l, c, v = [], [], [], [], [], []
    px = base_px
    drift = 0.0
    for i in range(n_bars):
        ts = start_ms + i * 900_000
        if i % 320 == 0:
            drift = rng.uniform(-0.0005, 0.0006)
        vol_mult = 1.0
        ny_dt = to_ny_dt(ts)
        if in_killzone(ny_dt) or (is_us_equity_day(ny_dt) and 9 <= ny_dt.hour <= 13):
            vol_mult = 1.6
        step = drift + rng.gauss(0, 0.0038 * vol_mult)
        op = px
        cl = max(1.0, op * (1.0 + step))
        wick_up = abs(rng.gauss(0, 0.0030 * vol_mult))
        wick_dn = abs(rng.gauss(0, 0.0030 * vol_mult))
        hi = max(op, cl) * (1.0 + wick_up)
        lo = min(op, cl) * (1.0 - wick_dn)
        vol = rng.uniform(100, 220) * (vol_mult ** 1.3) * (2.0 if abs(step) > 0.006 else 1.0)
        t.append(ts); o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(vol)
        px = cl
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def run_self_test():
    print("🧪 SELF-TEST OFFLINE BIG TREND (4H -> 1H -> 15m • 120 HARI + WARMUP)...")
    end_ms = int(datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    days = 120
    start_ms = end_ms - days * 86_400_000
    warmup_ms = start_ms - 15 * 86_400_000
    n_bars = (days + 15) * 96

    all_events = {s["id"]: [] for s in STRATEGIES}
    specs = {}
    for idx, sym in enumerate(["BTCUSDT", "ETHUSDT", "SOLUSDT"]):
        specs[sym] = {"min_qty": 0.001, "min_notional": 5.0, "max_lev": 25}
        kl = _generate_synthetic_kl_15m(warmup_ms, n_bars, seed=100 + idx, base_px=100.0 * (idx + 1))
        ev_map = extract_signals_for_symbol(sym, kl, ["S1", "S2", "S3", "S4", "S5A"], start_ms)
        for k, vals in ev_map.items():
            all_events[k].extend(vals)

    for idx, sym in enumerate(["NVDAXUSDT", "TSLAXUSDT"]):
        specs[sym] = {"min_qty": 0.001, "min_notional": 5.0, "max_lev": 1}
        kl = _generate_synthetic_kl_15m(warmup_ms, n_bars, seed=200 + idx, base_px=150.0)
        ev_map = extract_signals_for_symbol(sym, kl, ["S5B"], start_ms)
        all_events["S5B"].extend(ev_map["S5B"])

    print("| Strategi (4H/1H/15m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H | MC 2000x |")
    print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for st in STRATEGIES:
        print(evaluate_4_tests(st, all_events[st["id"]], specs, start_ms, end_ms))
    print("✅ SELF-TEST BIG TREND SELESAI TANPA ERROR.")


# ==============================================================================
# MAIN RUNNER (GITHUB ACTIONS)
# ==============================================================================

def main():
    if "--self-test" in sys.argv:
        run_self_test()
        return

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    print(f"🔎 BACKTEST BIG TREND (4H -> 1H -> 15m • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")

    specs = fetch_specs(CRYPTO_SYMS, category="linear")
    stock_map = discover_stock_tokens()
    if stock_map:
        print(f"  🏦 Koin Saham AS terdeteksi di Bybit: {list(stock_map.keys())}")
        for cat in ("spot", "linear"):
            c_syms = [s for s, c in stock_map.items() if c == cat]
            if c_syms:
                specs.update(fetch_specs(c_syms, category=cat))
    else:
        print("  ℹ️ Tidak ada koin saham AS (*XUSDT/*ONUSDT) aktif di endpoint Bybit saat ini; S5B akan dilewati.")

    all_events = {s["id"]: [] for s in STRATEGIES}

    for idx, sym in enumerate(CRYPTO_SYMS, 1):
        print(f"  ⬇️ Fetch 15m [{idx}/{len(CRYPTO_SYMS)}] {sym} ({SCAN_DAYS}H + 15H warmup)...")
        kl = fetch_kline_15m(sym, start_ms, end_ms, category="linear")
        if not kl:
            print(f"    ⚠️ Data {sym} tidak cukup, dilewati.")
            continue
        ev_map = extract_signals_for_symbol(sym, kl, ["S1", "S2", "S3", "S4", "S5A"], start_ms)
        for k, vals in ev_map.items():
            all_events[k].extend(vals)

    for sym, cat in stock_map.items():
        print(f"  ⬇️ Fetch 15m Koin Saham AS {sym} ({cat})...")
        kl = fetch_kline_15m(sym, start_ms, end_ms, category=cat)
        if not kl:
            continue
        ev_map = extract_signals_for_symbol(sym, kl, ["S5B"], start_ms)
        all_events["S5B"].extend(ev_map["S5B"])

    lines = [
        f"## 🔎 HASIL BACKTEST BIG TREND (4H -> 1H -> 15m • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Risk/Trade:** `{RISK_PCT*100:.1f}%` | **Daily Cap:** `-{DAILY_LOSS_CAP_PCT*100:.1f}%` | **BE Lock:** `+1.0R -> +0.15R`",
        f"- **Koin Kripto ({len(CRYPTO_SYMS)}):** `{', '.join(CRYPTO_SYMS)}` | **Koin Saham AS ({len(stock_map)}):** `{', '.join(stock_map.keys()) if stock_map else 'Tidak tersedia'}`",
        "",
        "| Strategi (4H Macro + 1H Struct + 15m Exec) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for st in STRATEGIES:
        if st["id"] == "S5B" and not stock_map:
            lines.append(f"| **{st['label']}** | `N/A` | `N/A` | `Ticker belum tersedia di API` | 0 | - | - | - | - | - |")
            continue
        lines.append(evaluate_4_tests(st, all_events[st["id"]], specs, start_ms, end_ms))

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
