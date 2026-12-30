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
# BACKTEST KOMPARASI TREN BESAR: 1H vs 4H (TANPA BREAKEVEN LOCK)
# ==============================================================================
# Menarik langsung candle native 1H (interval="60"), 4H (interval="240"), dan
# 1D (interval="D") dari API publik Bybit (Zero Look-Ahead, pure Python stdlib).
#
# Perubahan Utama:
#   1. Breakeven Lock DIHILANGKAN sepenuhnya (pure SL vs TP vs Time-Stop/ForceFlat)
#      agar pemenang (Avg Win) tidak terpotong premature stop-out oleh wick kripto.
#   2. Tarik data native 1H, 4H, dan 1D langsung dari Bybit (+warmup 90 hari
#      untuk 1D/4H agar EMA 50/125 dan MSNR Closing Pivot historis akurat).
#   3. Membandingkan langsung performa eksekusi 1H (filter HTF 4H) vs 4H (filter
#      HTF 1D) dalam satu tabel dengan 4 metode validasi identik backtest_apex.py:
#        1. OOS vs IS      : Paruh 1 OOS vs Paruh 2 IS vs Full
#        2. Walk-Forward   : Per 30 Hari
#        3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#        4. Monte Carlo    : 2.000x (Order Shuffle DD95/DD>=50% + Bootstrap)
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
    # --- EKSEKUSI 1H (FILTER TREN 4H) ---
    {"id": "S1_1H",  "label": "S1 [1H] ICT KZ + Sweep + OrderFlow (HTF 4H)",  "universe": "crypto", "lev": LEVERAGE},
    {"id": "S1_4H",  "label": "S1 [4H] ICT Sesi + Sweep + OrderFlow (HTF 1D)","universe": "crypto", "lev": LEVERAGE},
    {"id": "S2_1H",  "label": "S2 [1H] Alchemist MSNR x ICT x CRT (HTF 4H)",  "universe": "crypto", "lev": LEVERAGE},
    {"id": "S2_4H",  "label": "S2 [4H] Alchemist MSNR x ICT x CRT (HTF 1D)",  "universe": "crypto", "lev": LEVERAGE},
    {"id": "S3_1H",  "label": "S3 [1H] OrderFlow 3-Lapis LVN+Delta (HTF 4H)", "universe": "crypto", "lev": LEVERAGE},
    {"id": "S3_4H",  "label": "S3 [4H] OrderFlow 3-Lapis LVN+Delta (HTF 1D)", "universe": "crypto", "lev": LEVERAGE},
    {"id": "S4_1H",  "label": "S4 [1H] 3 EMA (8/21/125) Pullback (HTF 4H)",   "universe": "crypto", "lev": LEVERAGE},
    {"id": "S4_4H",  "label": "S4 [4H] 3 EMA (8/21/125) Pullback (HTF 1D)",   "universe": "crypto", "lev": LEVERAGE},
    {"id": "S5A_1H", "label": "S5A [1H] US Open Breakout (Kripto 5x, HTF 4H)","universe": "crypto", "lev": LEVERAGE},
    {"id": "S5B_1H", "label": "S5B [1H] US Open Breakout (Saham AS 1x, 4H)",  "universe": "stock",  "lev": 1},
    {"id": "S5B_4H", "label": "S5B [4H] Swing Saham AS Hari Bursa (1x, 1D)",  "universe": "stock",  "lev": 1},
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


def in_session_filter(ts_ms, tf_mode, include_london_close=False):
    """Filter Kill Zone untuk 1H; filter sesi aktif London/NY (08/12/16 UTC) untuk 4H."""
    if tf_mode == "4H":
        dt_u = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        return dt_u.hour in (4, 8, 12, 16)
    ny_dt = to_ny_dt(ts_ms)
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
# BYBIT PUBLIC API CLIENT (TARIK NATIVE 1H, 4H, DAN 1D)
# ==============================================================================

def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexHTFCompareBacktest/3.0"}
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


def fetch_kline_native(symbol, interval_str, bar_ms, start_ms, end_ms, warmup_days=60, category="linear"):
    """Fetch candle native Bybit ('60'=1H, '240'=4H, 'D'=1D) dengan warmup memadai."""
    warmup_ms = start_ms - warmup_days * 86_400_000
    all_rows = {}
    cur_end = end_ms
    max_reqs = max(3, int((end_ms - warmup_ms) / (1000 * bar_ms)) + 3)
    for _ in range(max_reqs):
        res = api_get("/v5/market/kline", {
            "category": category,
            "symbol": symbol,
            "interval": interval_str,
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
        cur_end = oldest_ts - bar_ms
        time.sleep(0.025)
    if len(all_rows) < 60:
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
# INDIKATOR & PEMETAAN HTF NATIVE (ZERO LOOK-AHEAD)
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


def align_htf_closed_to_ltf(ltf_t, htf_kl, htf_bar_ms):
    """
    Petakan data HTF native (4H atau 1D) ke setiap bar LTF (1H atau 4H) secara
    ZERO LOOK-AHEAD: hanya memakai bar HTF yang sudah TUTUP penuh sebelum bar LTF.
    """
    n = len(ltf_t)
    ht_t, ht_h, ht_l, ht_c = htf_kl["t"], htf_kl["h"], htf_kl["l"], htf_kl["c"]
    m = len(ht_t)

    e20 = calc_ema(ht_c, 20)
    e50 = calc_ema(ht_c, 50)
    adx = calc_adx(ht_h, ht_l, ht_c, 14)

    # MSNR Closing Pivots (A/V formation pada penutupan tubuh candle HTF)
    piv_hi = [None] * m
    piv_lo = [None] * m
    last_hi = last_lo = None
    for j in range(m):
        if j >= 2:
            c0, c1, c2 = ht_c[j - 2], ht_c[j - 1], ht_c[j]
            if c1 > c0 and c1 > c2:
                last_hi = c1
            if c1 < c0 and c1 < c2:
                last_lo = c1
        piv_hi[j] = last_hi
        piv_lo[j] = last_lo

    trend_map = [0] * n
    adx_map = [0.0] * n
    msnr_hi_map = [None] * n
    msnr_lo_map = [None] * n

    j = -1
    for i in range(n):
        ti = ltf_t[i]
        while (j + 1) < m and (ht_t[j + 1] + htf_bar_ms) <= ti:
            j += 1
        if j >= 0:
            if e50[j] is not None and e20[j] is not None and adx[j] is not None:
                adx_map[i] = adx[j]
                if adx[j] >= 18.0:
                    if ht_c[j] > e50[j] and e20[j] > e50[j]:
                        trend_map[i] = 1
                    elif ht_c[j] < e50[j] and e20[j] < e50[j]:
                        trend_map[i] = -1
            msnr_hi_map[i] = piv_hi[j]
            msnr_lo_map[i] = piv_lo[j]

    return trend_map, adx_map, msnr_hi_map, msnr_lo_map


def is_lvn_zone(h, l, c, v, idx, lookback=36, bins=10):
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
# SIMULATOR 1 TRADE — TANPA BREAKEVEN LOCK (PURE SL vs TP vs TIME-STOP)
# ==============================================================================

def simulate_trade_outcome(
    kl, i_sig, direction, sl_mult, rr_ratio, max_hold,
    min_sl_pct=0.010, force_flat_ny_hm=None, force_flat_friday=False
):
    """
    Entry pada Open bar berikutnya (i_sig + 1). TANPA Breakeven Lock!
    SL dan TP tetap murni hingga salah satu tersentuh, Time-Stop, atau Force Flat.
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

    exit_px, fee_use, exit_idx = None, FEE_TAKER_PCT + SLIPPAGE_TAKER, min(len(t) - 1, i_entry + max_hold - 1)
    max_end = min(len(t), i_entry + max_hold)

    for k in range(i_entry, max_end):
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_px, fee_use, exit_idx = sl_px, FEE_TAKER_PCT + SLIPPAGE_TAKER, k
            break
        if hit_tp:
            exit_px, fee_use, exit_idx = tp_px, FEE_MAKER_PCT, k
            break

        if force_flat_ny_hm is not None:
            ny_k = to_ny_dt(t[k])
            if (ny_k.hour, ny_k.minute) >= force_flat_ny_hm:
                exit_px, fee_use, exit_idx = c[k], FEE_TAKER_PCT + SLIPPAGE_TAKER, k
                break

        if force_flat_friday:
            ny_k = to_ny_dt(t[k])
            if ny_k.weekday() == 4 and ny_k.hour >= 14:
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
# EKSTRAKTOR SINYAL NATIVE 1H & 4H (DENGAN FILTER HTF 4H / 1D)
# ==============================================================================

def extract_signals_tf(sym, kl, htf_kl, htf_bar_ms, tf_mode, strat_ids, eval_start_ms):
    """
    tf_mode = '1H' (htf = 4H native) atau '4H' (htf = 1D native).
    """
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    n = len(t)
    kl["ema8"] = calc_ema(c, 8)
    kl["ema21"] = calc_ema(c, 21)
    kl["ema125"] = calc_ema(c, 125)
    kl["atr14"] = calc_atr(h, l, c, 14)
    kl["adx14"] = calc_adx(h, l, c, 14)

    htf_trend, htf_adx, msnr_hi, msnr_lo = align_htf_closed_to_ltf(t, htf_kl, htf_bar_ms)

    delta_proxy = [0.0] * n
    for i in range(n):
        rng = h[i] - l[i]
        bp = ((c[i] - l[i]) / rng) if rng > 1e-12 else 0.5
        delta_proxy[i] = v[i] * (2.0 * bp - 1.0)

    out_events = {sid: [] for sid in strat_ids}
    cooldown = {sid: 0 for sid in strat_ids}

    s1_id = f"S1_{tf_mode}"
    s2_id = f"S2_{tf_mode}"
    s3_id = f"S3_{tf_mode}"
    s4_id = f"S4_{tf_mode}"

    # Parameter proporsional per TF (1H vs 4H)
    max_hold = 48 if tf_mode == "1H" else 30    # 1H: 48 jam (2 hari) | 4H: 120 jam (5 hari)
    cd_bars = 4 if tf_mode == "1H" else 2
    min_sl = 0.010 if tf_mode == "1H" else 0.015

    # State ORB 1H untuk S5A_1H / S5B_1H
    orb_date = None
    orb_hi = orb_lo = None
    orb_traded = False

    start_i = 130 if n > 140 else 40
    for i in range(start_i, n - 2):
        if t[i] < eval_start_ms:
            continue
        atr = kl["atr14"][i]
        adx = kl["adx14"][i]
        e8, e21, e125 = kl["ema8"][i], kl["ema21"][i], kl["ema125"][i]
        if atr is None or adx is None or e125 is None:
            continue

        tr_htf = htf_trend[i]
        vol_avg = sum(v[i - 20:i]) / 20.0
        vol_ratio = (v[i] / vol_avg) if vol_avg > 1e-12 else 0.0
        rng_i = max(h[i] - l[i], 1e-12)
        buy_press = (c[i] - l[i]) / rng_i

        # ------------------------------------------------------------------
        # S1: ICT KillZone/Sesi + Liquidity Sweep + Order Flow searah HTF
        # ------------------------------------------------------------------
        if s1_id in out_events and i >= cooldown[s1_id] and in_session_filter(t[i], tf_mode) and tr_htf != 0:
            prev_lo = min(l[i - 10:i])
            prev_hi = max(h[i - 10:i])
            sig = None
            if tr_htf == 1 and l[i] < prev_lo and c[i] > prev_lo and buy_press >= 0.60 and vol_ratio >= 1.25:
                if is_lvn_zone(h, l, c, v, i):
                    sig = "LONG"
            elif tr_htf == -1 and h[i] > prev_hi and c[i] < prev_hi and buy_press <= 0.40 and vol_ratio >= 1.25:
                if is_lvn_zone(h, l, c, v, i):
                    sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=1.8, rr_ratio=2.2, max_hold=max_hold, min_sl_pct=min_sl)
                if tr:
                    tr["sym"] = sym; tr["score"] = vol_ratio
                    out_events[s1_id].append(tr)
                    cooldown[s1_id] = i + cd_bars

        # ------------------------------------------------------------------
        # S2: Alchemist (MSNR HTF Pivot + Sweep + Engulfing Strong OB)
        # ------------------------------------------------------------------
        if s2_id in out_events and i >= cooldown[s2_id] and in_session_filter(t[i], tf_mode) and tr_htf != 0:
            sig = None
            body_cur = abs(c[i] - o[i])
            body_prev = abs(c[i - 1] - o[i - 1])
            bull_engulf = (c[i] > o[i]) and (c[i - 1] < o[i - 1]) and (body_cur > body_prev * 1.05)
            bear_engulf = (c[i] < o[i]) and (c[i - 1] > o[i - 1]) and (body_cur > body_prev * 1.05)
            if tr_htf == 1 and msnr_lo[i] is not None:
                near_msnr = abs(l[i] - msnr_lo[i]) <= 1.8 * atr
                sweep_lo = l[i] < min(l[i - 5:i])
                if near_msnr and sweep_lo and bull_engulf:
                    sig = "LONG"
            elif tr_htf == -1 and msnr_hi[i] is not None:
                near_msnr = abs(h[i] - msnr_hi[i]) <= 1.8 * atr
                sweep_hi = h[i] > max(h[i - 5:i])
                if near_msnr and sweep_hi and bear_engulf:
                    sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=1.8, rr_ratio=2.5, max_hold=max_hold, min_sl_pct=min_sl)
                if tr:
                    tr["sym"] = sym; tr["score"] = body_cur / max(atr, 1e-12)
                    out_events[s2_id].append(tr)
                    cooldown[s2_id] = i + cd_bars

        # ------------------------------------------------------------------
        # S3: Order Flow 3-Lapis (LVN + Delta Outlier + FVG) searah HTF
        # ------------------------------------------------------------------
        if s3_id in out_events and i >= cooldown[s3_id] and in_session_filter(t[i], tf_mode, include_london_close=True) and tr_htf != 0:
            d_win = delta_proxy[i - 20:i]
            d_mean = sum(d_win) / 20.0
            d_var = sum((x - d_mean) ** 2 for x in d_win) / 20.0
            d_std = math.sqrt(d_var) if d_var > 0 else 0.0
            z_delta = ((delta_proxy[i] - d_mean) / d_std) if d_std > 1e-12 else 0.0

            bull_fvg = l[i] > h[i - 2] and c[i] > o[i]
            bear_fvg = h[i] < l[i - 2] and c[i] < o[i]
            sig = None
            if tr_htf == 1 and z_delta >= 1.7 and bull_fvg and is_lvn_zone(h, l, c, v, i):
                sig = "LONG"
            elif tr_htf == -1 and z_delta <= -1.7 and bear_fvg and is_lvn_zone(h, l, c, v, i):
                sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=1.8, rr_ratio=2.2, max_hold=max_hold, min_sl_pct=min_sl)
                if tr:
                    tr["sym"] = sym; tr["score"] = abs(z_delta)
                    out_events[s3_id].append(tr)
                    cooldown[s3_id] = i + cd_bars

        # ------------------------------------------------------------------
        # S4: 3 EMA (8/21/125) Pullback + ADX Guard searah HTF
        # ------------------------------------------------------------------
        if s4_id in out_events and i >= cooldown[s4_id] and in_session_filter(t[i], tf_mode) and tr_htf != 0 and adx >= 20.0:
            sig = None
            if tr_htf == 1 and c[i] > e125 and e8 > e21 > e125:
                if l[i] <= e21 * 1.003 and c[i] > e8 and c[i] > o[i]:
                    sig = "LONG"
            elif tr_htf == -1 and c[i] < e125 and e8 < e21 < e125:
                if h[i] >= e21 * 0.997 and c[i] < e8 and c[i] < o[i]:
                    sig = "SHORT"
            if sig:
                tr = simulate_trade_outcome(kl, i, sig, sl_mult=1.8, rr_ratio=2.0, max_hold=max_hold, min_sl_pct=min_sl)
                if tr:
                    tr["sym"] = sym; tr["score"] = adx
                    out_events[s4_id].append(tr)
                    cooldown[s4_id] = i + cd_bars

        # ------------------------------------------------------------------
        # S5A_1H / S5B_1H: US Market Open 1H Breakout (Force Flat 15:00 ET)
        # ------------------------------------------------------------------
        s5_1h_key = "S5B_1H" if "S5B_1H" in out_events else ("S5A_1H" if "S5A_1H" in out_events else None)
        if tf_mode == "1H" and s5_1h_key is not None:
            ny_dt = to_ny_dt(t[i])
            if is_us_equity_day(ny_dt):
                d_str = ny_dt.strftime("%Y-%m-%d")
                if d_str != orb_date:
                    orb_date = d_str
                    orb_hi = orb_lo = None
                    orb_traded = False
                if ny_dt.hour == 9:
                    orb_hi, orb_lo = h[i], l[i]
                elif 10 <= ny_dt.hour <= 13 and (not orb_traded) and orb_hi is not None and i >= cooldown[s5_1h_key]:
                    sig = None
                    if tr_htf == 1 and c[i] > orb_hi and vol_ratio >= 1.2 and buy_press >= 0.58:
                        sig = "LONG"
                    elif tr_htf == -1 and s5_1h_key == "S5A_1H" and c[i] < orb_lo and vol_ratio >= 1.2 and buy_press <= 0.42:
                        sig = "SHORT"
                    if sig:
                        tr = simulate_trade_outcome(
                            kl, i, sig, sl_mult=1.6, rr_ratio=2.2, max_hold=8,
                            min_sl_pct=0.008, force_flat_ny_hm=(15, 0)
                        )
                        if tr:
                            tr["sym"] = sym; tr["score"] = vol_ratio
                            out_events[s5_1h_key].append(tr)
                            orb_traded = True
                            cooldown[s5_1h_key] = i + 4

        # ------------------------------------------------------------------
        # S5B_4H: Swing Koin Saham AS 4H (Hari Bursa Aktif, Force Flat Jumat)
        # ------------------------------------------------------------------
        if tf_mode == "4H" and "S5B_4H" in out_events and i >= cooldown["S5B_4H"]:
            ny_dt = to_ny_dt(t[i])
            if is_us_equity_day(ny_dt) and ny_dt.weekday() < 4 and 8 <= ny_dt.hour <= 16:
                if tr_htf == 1 and c[i] > e21 and l[i] <= e21 * 1.005 and c[i] > o[i] and buy_press >= 0.55:
                    tr = simulate_trade_outcome(
                        kl, i, "LONG", sl_mult=1.8, rr_ratio=2.2, max_hold=18,
                        min_sl_pct=0.012, force_flat_friday=True
                    )
                    if tr:
                        tr["sym"] = sym; tr["score"] = vol_ratio
                        out_events["S5B_4H"].append(tr)
                        cooldown["S5B_4H"] = i + 3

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

            sl_pct = max(ev["sl_dist"] / ev["entry"], 0.006)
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
# MODE SELF-TEST OFFLINE (NATIVE 1H, 4H, 1D — TANPA BREAKEVEN)
# ==============================================================================

def _gen_synthetic_series(start_ms, bar_ms, n_bars, seed=7, base_px=100.0):
    rng = random.Random(seed)
    t, o, h, l, c, v = [], [], [], [], [], []
    px = base_px
    drift = 0.0
    scale = math.sqrt(bar_ms / 3_600_000.0)
    for i in range(n_bars):
        ts = start_ms + i * bar_ms
        if i % max(20, int(120 / scale)) == 0:
            drift = rng.uniform(-0.0012, 0.0015) * scale
        step = drift + rng.gauss(0, 0.0075 * scale)
        op = px
        cl = max(1.0, op * (1.0 + step))
        hi = max(op, cl) * (1.0 + abs(rng.gauss(0, 0.005 * scale)))
        lo = min(op, cl) * (1.0 - abs(rng.gauss(0, 0.005 * scale)))
        vol = rng.uniform(200, 500) * (2.2 if abs(step) > 0.012 * scale else 1.0)
        t.append(ts); o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(vol)
        px = cl
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def _agg_bars(kl, bucket_ms):
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    out_t, out_o, out_h, out_l, out_c, out_v = [], [], [], [], [], []
    cur_b = None
    bo = bh = bl = bc = bv = None
    for i in range(len(t)):
        b = (t[i] // bucket_ms) * bucket_ms
        if cur_b is not None and b != cur_b:
            out_t.append(cur_b); out_o.append(bo); out_h.append(bh)
            out_l.append(bl); out_c.append(bc); out_v.append(bv)
            cur_b = b; bo = o[i]; bh = h[i]; bl = l[i]; bc = c[i]; bv = v[i]
        elif cur_b is None:
            cur_b = b; bo = o[i]; bh = h[i]; bl = l[i]; bc = c[i]; bv = v[i]
        else:
            if h[i] > bh: bh = h[i]
            if l[i] < bl: bl = l[i]
            bc = c[i]; bv += v[i]
    if cur_b is not None:
        out_t.append(cur_b); out_o.append(bo); out_h.append(bh)
        out_l.append(bl); out_c.append(bc); out_v.append(bv)
    return {"t": out_t, "o": out_o, "h": out_h, "l": out_l, "c": out_c, "v": out_v}


def run_self_test():
    print("🧪 SELF-TEST OFFLINE KOMPARASI 1H vs 4H (TANPA BREAKEVEN • 180 HARI)...")
    end_ms = int(datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    days = 180
    start_ms = end_ms - days * 86_400_000
    warmup_ms = start_ms - 90 * 86_400_000
    n_1h = (days + 90) * 24

    all_events = {s["id"]: [] for s in STRATEGIES}
    specs = {}

    for idx, sym in enumerate(["BTCUSDT", "ETHUSDT", "SOLUSDT"]):
        specs[sym] = {"min_qty": 0.001, "min_notional": 5.0, "max_lev": 25}
        kl_1h = _gen_synthetic_series(warmup_ms, 3_600_000, n_1h, seed=300 + idx, base_px=100.0 * (idx + 1))
        kl_4h = _agg_bars(kl_1h, 14_400_000)
        kl_1d = _agg_bars(kl_4h, 86_400_000)

        ev1 = extract_signals_tf(sym, kl_1h, kl_4h, 14_400_000, "1H", ["S1_1H", "S2_1H", "S3_1H", "S4_1H", "S5A_1H"], start_ms)
        ev4 = extract_signals_tf(sym, kl_4h, kl_1d, 86_400_000, "4H", ["S1_4H", "S2_4H", "S3_4H", "S4_4H"], start_ms)
        for k, vals in {**ev1, **ev4}.items():
            all_events[k].extend(vals)

    for idx, sym in enumerate(["NVDAXUSDT", "TSLAXUSDT"]):
        specs[sym] = {"min_qty": 0.001, "min_notional": 5.0, "max_lev": 1}
        kl_1h = _gen_synthetic_series(warmup_ms, 3_600_000, n_1h, seed=400 + idx, base_px=150.0)
        kl_4h = _agg_bars(kl_1h, 14_400_000)
        kl_1d = _agg_bars(kl_4h, 86_400_000)

        ev1 = extract_signals_tf(sym, kl_1h, kl_4h, 14_400_000, "1H", ["S5B_1H"], start_ms)
        ev4 = extract_signals_tf(sym, kl_4h, kl_1d, 86_400_000, "4H", ["S5B_4H"], start_ms)
        all_events["S5B_1H"].extend(ev1["S5B_1H"])
        all_events["S5B_4H"].extend(ev4["S5B_4H"])

    print("| Strategi (1H vs 4H • No BE) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H | MC 2000x |")
    print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for st in STRATEGIES:
        print(evaluate_4_tests(st, all_events[st["id"]], specs, start_ms, end_ms))
    print("✅ SELF-TEST 1H vs 4H SELESAI TANPA ERROR.")


# ==============================================================================
# MAIN RUNNER (GITHUB ACTIONS)
# ==============================================================================

def main():
    if "--self-test" in sys.argv:
        run_self_test()
        return

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    print(f"🔎 BACKTEST KOMPARASI NATIVE 1H vs 4H (NO BREAKEVEN • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")

    specs = fetch_specs(CRYPTO_SYMS, category="linear")
    stock_map = discover_stock_tokens()
    if stock_map:
        print(f"  🏦 Koin Saham AS terdeteksi di Bybit: {list(stock_map.keys())}")
        for cat in ("spot", "linear"):
            c_syms = [s for s, c in stock_map.items() if c == cat]
            if c_syms:
                specs.update(fetch_specs(c_syms, category=cat))
    else:
        print("  ℹ️ Tidak ada koin saham AS (*XUSDT/*ONUSDT) aktif di endpoint Bybit saat ini.")

    all_events = {s["id"]: [] for s in STRATEGIES}

    for idx, sym in enumerate(CRYPTO_SYMS, 1):
        print(f"  ⬇️ Fetch Native 1H + 4H + 1D [{idx}/{len(CRYPTO_SYMS)}] {sym}...")
        kl_1h = fetch_kline_native(sym, "60",  3_600_000,  start_ms, end_ms, warmup_days=30, category="linear")
        kl_4h = fetch_kline_native(sym, "240", 14_400_000, start_ms, end_ms, warmup_days=60, category="linear")
        kl_1d = fetch_kline_native(sym, "D",   86_400_000, start_ms, end_ms, warmup_days=120, category="linear")
        if kl_1h and kl_4h:
            ev1 = extract_signals_tf(sym, kl_1h, kl_4h, 14_400_000, "1H", ["S1_1H", "S2_1H", "S3_1H", "S4_1H", "S5A_1H"], start_ms)
            for k, vals in ev1.items():
                all_events[k].extend(vals)
        if kl_4h and kl_1d:
            ev4 = extract_signals_tf(sym, kl_4h, kl_1d, 86_400_000, "4H", ["S1_4H", "S2_4H", "S3_4H", "S4_4H"], start_ms)
            for k, vals in ev4.items():
                all_events[k].extend(vals)

    for sym, cat in stock_map.items():
        print(f"  ⬇️ Fetch Native 1H + 4H + 1D Koin Saham AS {sym} ({cat})...")
        kl_1h = fetch_kline_native(sym, "60",  3_600_000,  start_ms, end_ms, warmup_days=30, category=cat)
        kl_4h = fetch_kline_native(sym, "240", 14_400_000, start_ms, end_ms, warmup_days=60, category=cat)
        kl_1d = fetch_kline_native(sym, "D",   86_400_000, start_ms, end_ms, warmup_days=120, category=cat)
        if kl_1h and kl_4h:
            ev1 = extract_signals_tf(sym, kl_1h, kl_4h, 14_400_000, "1H", ["S5B_1H"], start_ms)
            all_events["S5B_1H"].extend(ev1["S5B_1H"])
        if kl_4h and kl_1d:
            ev4 = extract_signals_tf(sym, kl_4h, kl_1d, 86_400_000, "4H", ["S5B_4H"], start_ms)
            all_events["S5B_4H"].extend(ev4["S5B_4H"])

    lines = [
        f"## 🔎 HASIL BACKTEST KOMPARASI NATIVE 1H vs 4H (TANPA BREAKEVEN • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Risk/Trade:** `{RISK_PCT*100:.1f}%` | **Daily Cap:** `-{DAILY_LOSS_CAP_PCT*100:.1f}%` | **Breakeven Lock:** `OFF`",
        f"- **Koin Kripto ({len(CRYPTO_SYMS)}):** `{', '.join(CRYPTO_SYMS)}` | **Koin Saham AS ({len(stock_map)}):** `{', '.join(stock_map.keys()) if stock_map else 'Tidak tersedia'}`",
        "",
        "| Strategi (Native 1H vs 4H • No BE) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for st in STRATEGIES:
        if st["universe"] == "stock" and not stock_map:
            lines.append(f"| **{st['label']}** | `N/A` | `N/A` | `Ticker belum tersedia` | 0 | - | - | - | - | - |")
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
