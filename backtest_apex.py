import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# AUDIT KEBENARAN F3 COMBO: 15m OPTIMIS vs 15m KETAT vs 1m PRESISI (HAKIM NYATA)
# ==============================================================================
# Tujuan Skrip:
#   Membuktikan secara matematis & transparan dampak "Same-Bar TP" vs "No Same-Bar TP"
#   pada 6 koin asli f3_combo.py dengan hakim terakhir berupa data candle 1 menit (1m).
#
# 3 Mode Eksekusi pada Sinyal 100% Identik (f3_combo.py):
#   1. 15m Optimis (Same-Bar TP)    : Gaya uji lama — TP boleh kena di candle 15m
#                                     yang sama saat L1/L2/L3 baru terisi.
#   2. 15m Ketat (No Same-Bar TP)   : Batas bawah pesimis — TP dilarang kena di candle
#                                     15m yang sama saat L1/L2/L3 baru terisi.
#   3. 1m Presisi (Dunia Nyata)     : Sinyal tetap 15m/1H/4H, tetapi jalannya harga
#                                     L1 -> L2 -> L3 -> TP / SL diputar ulang MENIT DEMI
#                                     MENIT menggunakan data candle 1m asli Bybit.
#
# Kompatibel 100% dengan stack GitHub Actions (BYBIT_API_BASE, RELAY_SECRET,
# GITHUB_STEP_SUMMARY) dan pure Python stdlib tanpa library eksternal.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = float(os.getenv("INITIAL_CAPITAL_USDT", "60.0"))
AUTO_WD_STEP = float(os.getenv("WD_STEP_USDT", "10.0"))
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "2"))
DAILY_LOSS_LIMIT = -0.04
MAX_HOLD_15M_BARS = 32          # 8 jam = 32 bar 15m = 480 bar 1m
MAX_HOLD_1M_BARS = 480
L1_EXPIRE_15M_BARS = 2          # 30 menit = 2 bar 15m = 30 bar 1m
L1_EXPIRE_1M_BARS = 30
MIN_ORDER_USD = 5.0
TARGET_LEVERAGE = int(os.getenv("LEVERAGE_F3", "100"))

# Parameter Persis f3_combo.py
ADX_4H_VETO = 30.0
RSI_LONG_MAX = 38.0
RSI_SHORT_MIN = 62.0
L1_OFFSET_ATR = 0.12
STEP_L2_PCT = 0.008
STEP_L3_PCT = 0.016
SL_BELOW_L3_PCT = 0.015
TP_L1_ONLY_PCT = 0.012
TP_AVG_PCT = 0.0065

BASE_6_COINS = [
    "ETHUSDT", "BTCUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT",
]

STRESS_PROFILES = {
    "S1": {
        "maker_fee": 0.0004, "maker_slip": 0.0002,   # total 0.06% RT
        "taker_fee": 0.0011, "taker_slip": 0.0006,   # total 0.17% RT
        "fund_8h": 0.0001,                           # 0.01% / 8H
    },
    "S2": {
        "maker_fee": 0.0004, "maker_slip": 0.0005,   # total 0.09% RT
        "taker_fee": 0.0011, "taker_slip": 0.0015,   # total 0.26% RT
        "fund_8h": 0.0003,                           # 0.03% / 8H
    },
}


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_day_key(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def is_f3_session(ts_ms):
    """Senin-Jumat 07:00-16:00 UTC (identik f3_combo.py)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


def round_step_ceil_float(val, step):
    if step <= 0:
        return val
    return math.ceil((val - 1e-12) / step) * step


def calc_base_qty(px, sp):
    return max(sp["min_qty"], round_step_ceil_float(sp["min_notional"] / max(px, 1e-9), sp["qty_step"]))


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _headers():
    h = {"Accept": "application/json", "User-Agent": "F3Audit1mTruth/1.0"}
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


def fetch_specs(symbols):
    res = api_get("/v5/market/instruments-info", {"category": "linear", "limit": 1000})
    specs = {}
    sym_set = set(symbols)
    for item in res.get("list", []):
        sym = item.get("symbol")
        if sym in sym_set and item.get("status") == "Trading":
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            specs[sym] = {
                "qty_step": float(lot.get("qtyStep", 0.01) or 0.01),
                "min_qty": float(lot.get("minOrderQty", 0.01) or 0.01),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_kline_range(symbol, interval_str, start_ms, end_ms, max_pages=25):
    all_rows = {}
    cur_end = end_ms
    for _ in range(max_pages):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": interval_str, "limit": 1000, "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if ts >= start_ms:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms or len(raw) < 200:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    if not all_rows:
        return None
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows],
        "o": [x[1] for x in rows],
        "h": [x[2] for x in rows],
        "l": [x[3] for x in rows],
        "c": [x[4] for x in rows],
    }


def fetch_1m_windows_for_coin(symbol, windows):
    """
    Mengambil data candle 1 menit HANYA untuk jendela waktu sinyal aktif.
    Jendela yang berdekatan digabung (maks 960 menit per blok = 1x API call).
    Mengembalikan dict {ts_ms: (o, h, l, c)}.
    """
    if not windows:
        return {}, 0
    windows = sorted(windows, key=lambda x: x[0])
    max_span_ms = 960 * 60_000  # 960 menit (< 1000 limit Bybit)

    merged = []
    cur_s, cur_e = windows[0]
    for s, e in windows[1:]:
        if s <= cur_e + 60_000 and (max(cur_e, e) - cur_s) <= max_span_ms:
            cur_e = max(cur_e, e)
        else:
            merged.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    merged.append((cur_s, cur_e))

    candles_1m = {}
    api_calls = 0
    for s_ms, e_ms in merged:
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "1", "limit": 1000, "start": s_ms, "end": e_ms,
        })
        api_calls += 1
        for r in res.get("list", []):
            ts = int(r[0])
            candles_1m[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
        time.sleep(0.025)
    return candles_1m, api_calls


def ema_series(vals, period):
    n = len(vals)
    if n < period:
        return [None] * n
    k = 2.0 / (period + 1.0)
    out = [None] * (period - 1)
    ema = sum(vals[:period]) / float(period)
    out.append(ema)
    for v in vals[period:]:
        ema = v * k + ema * (1.0 - k)
        out.append(ema)
    return out


def calc_adx14_series(h, l, c, period=14):
    n = len(c)
    adx = [None] * n
    if n < period * 2 + 1:
        return adx
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0

    tr_s = sum(tr[1:period + 1])
    pdm_s = sum(pdm[1:period + 1])
    mdm_s = sum(mdm[1:period + 1])
    dx = [0.0] * n
    for i in range(period, n):
        if i > period:
            tr_s = tr_s - (tr_s / period) + tr[i]
            pdm_s = pdm_s - (pdm_s / period) + pdm[i]
            mdm_s = mdm_s - (mdm_s / period) + mdm[i]
        pdi = (100.0 * pdm_s / tr_s) if tr_s > 1e-12 else 0.0
        mdi = (100.0 * mdm_s / tr_s) if tr_s > 1e-12 else 0.0
        den = pdi + mdi
        dx[i] = (100.0 * abs(pdi - mdi) / den) if den > 1e-12 else 0.0

    cur_adx = sum(dx[period:period * 2]) / float(period)
    adx[period * 2 - 1] = cur_adx
    for i in range(period * 2, n):
        cur_adx = (cur_adx * (period - 1) + dx[i]) / float(period)
        adx[i] = cur_adx
    return adx


def calc_rsi14_series(c, period=14):
    n = len(c)
    rsi = [None] * n
    if n <= period:
        return rsi
    gains = [max(c[i] - c[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(c[i - 1] - c[i], 0.0) for i in range(1, period + 1)]
    ag = sum(gains) / float(period)
    al = sum(losses) / float(period)
    rsi[period] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    for i in range(period + 1, n):
        d = c[i] - c[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / float(period)
        al = (al * (period - 1) + max(-d, 0.0)) / float(period)
        rsi[i] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    return rsi


def calc_atr14_series(h, l, c, period=14):
    n = len(c)
    atr = [None] * n
    if n <= period:
        return atr
    trs = [h[0] - l[0]]
    for i in range(1, n):
        trs.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    cur = sum(trs[1:period + 1]) / float(period)
    atr[period] = cur
    for i in range(period + 1, n):
        cur = (cur * (period - 1) + trs[i]) / float(period)
        atr[i] = cur
    return atr


def build_1h_bias_lookup(kl_1h):
    t, c = kl_1h["t"], kl_1h["c"]
    e20 = ema_series(c, 20)
    e50 = ema_series(c, 50)
    out = []
    for i in range(len(t)):
        if e20[i] is None or e50[i] is None:
            continue
        bias = 0
        if c[i] > e20[i] and e20[i] > e50[i]:
            bias = 1
        elif c[i] < e20[i] and e20[i] < e50[i]:
            bias = -1
        out.append((t[i] + 3_600_000, bias))
    return out


def build_4h_adx_lookup(kl_4h):
    t, h, l, c = kl_4h["t"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    adx = calc_adx14_series(h, l, c, 14)
    out = []
    for i in range(len(t)):
        if adx[i] is None:
            continue
        out.append((t[i] + 4 * 3_600_000, adx[i]))
    return out


def calc_trade_cost(reason, hold_minutes, stress_key):
    sp = STRESS_PROFILES[stress_key]
    fund = sp["fund_8h"] * (max(1.0, float(hold_minutes)) / 480.0)
    if reason == "TP":
        return sp["maker_fee"] + sp["maker_slip"] + fund
    return sp["taker_fee"] + sp["taker_slip"] + fund


def simulate_15m(kl, i_sig, is_long, atr_val, allow_same_bar_tp):
    """
    Simulasi pada candle 15m:
      - allow_same_bar_tp=True  -> Mode 15m Optimis (Gaya Uji Lama)
      - allow_same_bar_tp=False -> Mode 15m Ketat (No Same-Bar TP)
    """
    t, h, l, c = kl["t"], kl["h"], kl["l"], kl["c"]
    i_start = i_sig + 1
    if i_start >= len(t):
        return None

    c15 = c[i_sig]
    l1_px = (c15 - L1_OFFSET_ATR * atr_val) if is_long else (c15 + L1_OFFSET_ATR * atr_val)
    if is_long:
        l2_px = l1_px * (1.0 - STEP_L2_PCT)
        l3_px = l1_px * (1.0 - STEP_L3_PCT)
        sl_px = l3_px * (1.0 - SL_BELOW_L3_PCT)
    else:
        l2_px = l1_px * (1.0 + STEP_L2_PCT)
        l3_px = l1_px * (1.0 + STEP_L3_PCT)
        sl_px = l3_px * (1.0 + SL_BELOW_L3_PCT)

    entry_bar = None
    for k in range(i_start, min(len(t), i_start + L1_EXPIRE_15M_BARS)):
        if (is_long and l[k] <= l1_px) or ((not is_long) and h[k] >= l1_px):
            entry_bar = k
            break
    if entry_bar is None:
        return None

    filled_units = 1.0
    cost_sum = 1.0 * l1_px
    l2_done = False
    l3_done = False

    max_end = min(len(t), entry_bar + MAX_HOLD_15M_BARS)
    for k in range(entry_bar, max_end):
        filled_this_bar = (k == entry_bar)

        if not l2_done:
            if (is_long and l[k] <= l2_px) or ((not is_long) and h[k] >= l2_px):
                l2_done = True
                filled_units += 2.0
                cost_sum += 2.0 * l2_px
                filled_this_bar = True
        if not l3_done:
            if (is_long and l[k] <= l3_px) or ((not is_long) and h[k] >= l3_px):
                l3_done = True
                filled_units += 3.0
                cost_sum += 3.0 * l3_px
                filled_this_bar = True

        avg_entry = cost_sum / filled_units
        tp_pct = TP_L1_ONLY_PCT if (not l2_done and not l3_done) else TP_AVG_PCT
        tp_px = avg_entry * (1.0 + tp_pct) if is_long else avg_entry * (1.0 - tp_pct)

        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        if hit_sl:
            gross = ((sl_px - avg_entry) / avg_entry) if is_long else ((avg_entry - sl_px) / avg_entry)
            return {
                "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
                "pnl_pct": gross, "hold_min": max(15, (k - entry_bar + 1) * 15),
                "entry_ts": t[entry_bar], "exit_ts": t[k], "reason": "SL",
                "same_bar_tp": False,
            }

        if allow_same_bar_tp or (not filled_this_bar):
            hit_tp = (h[k] >= tp_px) if is_long else (l[k] <= tp_px)
            if hit_tp:
                gross = ((tp_px - avg_entry) / avg_entry) if is_long else ((avg_entry - tp_px) / avg_entry)
                return {
                    "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
                    "pnl_pct": gross, "hold_min": max(15, (k - entry_bar + 1) * 15),
                    "entry_ts": t[entry_bar], "exit_ts": t[k], "reason": "TP",
                    "same_bar_tp": filled_this_bar,
                }

    close_px = c[max_end - 1]
    avg_entry = cost_sum / filled_units
    gross = ((close_px - avg_entry) / avg_entry) if is_long else ((avg_entry - close_px) / avg_entry)
    return {
        "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
        "pnl_pct": gross, "hold_min": max(15, (max_end - entry_bar) * 15),
        "entry_ts": t[entry_bar], "exit_ts": t[max_end - 1], "reason": "TIME",
        "same_bar_tp": False,
    }


def simulate_1m_truth(candles_1m, sig_close_ts, c15, is_long, atr_val):
    """
    Hakim Dunia Nyata: Memutar ulang eksekusi L1 -> L2 -> L3 -> TP / SL
    menit demi menit menggunakan data candle 1 menit asli Bybit.
    Di dalam 1 menit yang sama dengan fill layer, TP ditahan ke menit m+1
    (resolusi 1 menit, sehingga bias 15 menit hilang total).
    """
    l1_px = (c15 - L1_OFFSET_ATR * atr_val) if is_long else (c15 + L1_OFFSET_ATR * atr_val)
    if is_long:
        l2_px = l1_px * (1.0 - STEP_L2_PCT)
        l3_px = l1_px * (1.0 - STEP_L3_PCT)
        sl_px = l3_px * (1.0 - SL_BELOW_L3_PCT)
    else:
        l2_px = l1_px * (1.0 + STEP_L2_PCT)
        l3_px = l1_px * (1.0 + STEP_L3_PCT)
        sl_px = l3_px * (1.0 + SL_BELOW_L3_PCT)

    # 1. Cari pengisian L1 dalam 30 menit pertama setelah candle 15m sinyal tutup
    entry_ts = None
    for m in range(L1_EXPIRE_1M_BARS):
        ts = sig_close_ts + m * 60_000
        bar = candles_1m.get(ts)
        if not bar:
            continue
        _, hi, lo, _ = bar
        if (is_long and lo <= l1_px) or ((not is_long) and hi >= l1_px):
            entry_ts = ts
            break
    if entry_ts is None:
        return None

    filled_units = 1.0
    cost_sum = 1.0 * l1_px
    l2_done = False
    l3_done = False
    last_close = l1_px
    last_ts = entry_ts

    # 2. Replay menit demi menit hingga maksimal 480 menit (8 jam)
    for m in range(MAX_HOLD_1M_BARS):
        ts = entry_ts + m * 60_000
        bar = candles_1m.get(ts)
        if not bar:
            continue
        _, hi, lo, cl = bar
        last_close = cl
        last_ts = ts
        filled_this_min = (m == 0)

        if not l2_done:
            if (is_long and lo <= l2_px) or ((not is_long) and hi >= l2_px):
                l2_done = True
                filled_units += 2.0
                cost_sum += 2.0 * l2_px
                filled_this_min = True
        if not l3_done:
            if (is_long and lo <= l3_px) or ((not is_long) and hi >= l3_px):
                l3_done = True
                filled_units += 3.0
                cost_sum += 3.0 * l3_px
                filled_this_min = True

        avg_entry = cost_sum / filled_units
        tp_pct = TP_L1_ONLY_PCT if (not l2_done and not l3_done) else TP_AVG_PCT
        tp_px = avg_entry * (1.0 + tp_pct) if is_long else avg_entry * (1.0 - tp_pct)

        # Konservatif: cek SL lebih dulu di setiap menit
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            gross = ((sl_px - avg_entry) / avg_entry) if is_long else ((avg_entry - sl_px) / avg_entry)
            return {
                "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
                "pnl_pct": gross, "hold_min": max(1, m + 1),
                "entry_ts": entry_ts, "exit_ts": ts, "reason": "SL",
            }

        # TP baru boleh kena di menit setelah menit pengisian layer
        if not filled_this_min:
            hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
            if hit_tp:
                gross = ((tp_px - avg_entry) / avg_entry) if is_long else ((avg_entry - tp_px) / avg_entry)
                return {
                    "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
                    "pnl_pct": gross, "hold_min": max(1, m + 1),
                    "entry_ts": entry_ts, "exit_ts": ts, "reason": "TP",
                }

    avg_entry = cost_sum / filled_units
    gross = ((last_close - avg_entry) / avg_entry) if is_long else ((avg_entry - last_close) / avg_entry)
    return {
        "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
        "pnl_pct": gross, "hold_min": max(1, int((last_ts - entry_ts) // 60_000) + 1),
        "entry_ts": entry_ts, "exit_ts": last_ts, "reason": "TIME",
    }


def detect_raw_signals(sym, kl_15, bias_1h_lk, adx_4h_lk, start_ms):
    """Mendeteksi seluruh kandidat sinyal 15m/1H/4H persis f3_combo.py."""
    t, h, l, c = kl_15["t"], kl_15["h"], kl_15["l"], kl_15["c"]
    n = len(t)
    if n < 60 or not bias_1h_lk or not adx_4h_lk:
        return []

    rsi = calc_rsi14_series(c, 14)
    atr = calc_atr14_series(h, l, c, 14)
    signals = []
    i1, n1 = 0, len(bias_1h_lk)
    i4, n4 = 0, len(adx_4h_lk)

    for i in range(25, n - 2):
        ts_close = t[i] + 900_000
        if ts_close < start_ms:
            continue
        if not is_f3_session(ts_close):
            continue
        if rsi[i] is None or atr[i] is None or atr[i] <= 1e-12:
            continue

        while (i1 + 1 < n1) and (bias_1h_lk[i1 + 1][0] <= ts_close):
            i1 += 1
        while (i4 + 1 < n4) and (adx_4h_lk[i4 + 1][0] <= ts_close):
            i4 += 1
        if bias_1h_lk[i1][0] > ts_close or adx_4h_lk[i4][0] > ts_close:
            continue

        bias_1h = bias_1h_lk[i1][1]
        adx_4h = adx_4h_lk[i4][1]
        if adx_4h > ADX_4H_VETO:
            continue

        is_long = (rsi[i] <= RSI_LONG_MAX) and (bias_1h >= 0)
        is_short = (rsi[i] >= RSI_SHORT_MIN) and (bias_1h <= 0)
        if not (is_long or is_short):
            continue

        signals.append({
            "sym": sym,
            "i_sig": i,
            "ts_close": ts_close,
            "c15": c[i],
            "atr": atr[i],
            "is_long": is_long,
            "score": (RSI_LONG_MAX - rsi[i]) if is_long else (rsi[i] - RSI_SHORT_MIN),
        })
    return signals


def build_mode_events_with_cooldown(signals, kl_15, candles_1m, mode):
    """Membangun daftar event per koin dengan aturan cooldown non-overlapping."""
    events = []
    cooldown_until_ts = 0
    for sig in signals:
        if sig["ts_close"] < cooldown_until_ts:
            continue
        if mode == "OPT_15M":
            sim = simulate_15m(kl_15, sig["i_sig"], sig["is_long"], sig["atr"], allow_same_bar_tp=True)
        elif mode == "STRICT_15M":
            sim = simulate_15m(kl_15, sig["i_sig"], sig["is_long"], sig["atr"], allow_same_bar_tp=False)
        else:
            sim = simulate_1m_truth(candles_1m, sig["ts_close"], sig["c15"], sig["is_long"], sig["atr"])
        if sim:
            sim["sym"] = sig["sym"]
            sim["dir"] = "LONG" if sig["is_long"] else "SHORT"
            sim["score"] = sig["score"]
            events.append(sim)
            cooldown_until_ts = sim["exit_ts"] + 900_000
    return events


def run_portfolio_sim(events, specs, start_ms, end_ms, stress_key):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    wd_total = 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    filtered = [
        (ev["entry_ts"], -ev["score"], ev)
        for ev in events
        if start_ms <= ev["entry_ts"] <= end_ms
    ]
    filtered.sort(key=lambda x: (x[0], x[1]))

    active_exits = []
    day_start_eq = {}
    day_locked = set()

    for entry_ts, _, ev in filtered:
        if eq < 15.0:
            break

        active_exits = [(ex_t, s) for ex_t, s in active_exits if ex_t > entry_ts]
        active_syms = {s for _, s in active_exits}
        sym = ev["sym"]
        if sym in active_syms or len(active_exits) >= MAX_SLOTS:
            continue

        day_k = utc_day_key(entry_ts)
        if day_k not in day_start_eq:
            day_start_eq[day_k] = eq
        if day_k in day_locked:
            continue
        if (eq - day_start_eq[day_k]) / max(day_start_eq[day_k], 0.01) <= DAILY_LOSS_LIMIT:
            day_locked.add(day_k)
            continue

        sp = specs.get(sym)
        if not sp:
            continue
        base_qty = calc_base_qty(ev["l1_px"], sp)
        eff_lev = min(TARGET_LEVERAGE, sp["max_lev"])
        if ((base_qty * 6.0 * ev["l1_px"]) / float(eff_lev)) > eq * 0.85:
            continue

        total_notional = (base_qty * ev["units"]) * ev["entry"]
        cost_pct = calc_trade_cost(ev["reason"], ev["hold_min"], stress_key)
        pnl_usd = (total_notional * ev["pnl_pct"]) - (total_notional * cost_pct)

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)

        while eq >= INIT_CAP + AUTO_WD_STEP:
            eq -= AUTO_WD_STEP
            wd_total += AUTO_WD_STEP

        total_wealth = eq + wd_total
        peak = max(peak, total_wealth)
        max_dd = max(max_dd, (peak - total_wealth) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        active_exits.append((ev["exit_ts"], sym))

        if pnl_usd > 0:
            cur_sl = 0
        else:
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    total_wealth = eq + wd_total
    growth = (total_wealth - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": total_wealth,
        "wd": wd_total, "growth": growth, "ret_fracs": ret_fracs,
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


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    fetch_4h_start = start_ms - 25 * 86_400_000
    fetch_1h_start = start_ms - 10 * 86_400_000
    fetch_15m_start = start_ms - 2 * 86_400_000

    pages_4h = max(3, math.ceil((SCAN_DAYS + 30) * 6 / 1000.0) + 1)
    pages_1h = max(6, math.ceil((SCAN_DAYS + 15) * 24 / 1000.0) + 1)
    pages_15m = max(22, math.ceil((SCAN_DAYS + 5) * 96 / 1000.0) + 2)

    print(f"🔬 AUDIT KEBENARAN F3 COMBO (15m OPTIMIS vs 15m KETAT vs 1m PRESISI • {SCAN_DAYS} HARI)...")
    specs = fetch_specs(BASE_6_COINS)
    active_coins = [s for s in BASE_6_COINS if s in specs]
    print(f"  ✅ Koin aktif: {len(active_coins)}/6 ({', '.join(active_coins)})")

    events_by_mode = {"OPT_15M": [], "STRICT_15M": [], "TRUTH_1M": []}

    # Statistik Forensik Same-Bar TP (dibandingkan langsung per sinyal)
    forensic = {
        "total_opt_trades": 0,
        "same_bar_tp_count": 0,
        "sbtp_really_tp_1m": 0,
        "sbtp_became_sl_1m": 0,
        "sbtp_became_time_1m": 0,
        "sbtp_unfilled_1m": 0,
        "sbtp_opt_pnl_usd": 0.0,
        "sbtp_real_pnl_usd": 0.0,
        "total_1m_calls": 0,
    }

    for idx, sym in enumerate(active_coins, 1):
        print(f"  📡 [{idx}/{len(active_coins)}] {sym}: Fetch 4H / 1H / 15m...")
        kl_4h = fetch_kline_range(sym, "240", fetch_4h_start, end_ms, max_pages=pages_4h)
        kl_1h = fetch_kline_range(sym, "60", fetch_1h_start, end_ms, max_pages=pages_1h)
        kl_15 = fetch_kline_range(sym, "15", fetch_15m_start, end_ms, max_pages=pages_15m)
        if not kl_4h or not kl_1h or not kl_15:
            continue

        adx_4h_lk = build_4h_adx_lookup(kl_4h)
        bias_1h_lk = build_1h_bias_lookup(kl_1h)
        raw_sigs = detect_raw_signals(sym, kl_15, bias_1h_lk, adx_4h_lk, start_ms)

        # Kumpulkan jendela 1m yang dibutuhkan untuk seluruh kandidat sinyal koin ini
        windows = [
            (s["ts_close"], min(end_ms, s["ts_close"] + (L1_EXPIRE_1M_BARS + MAX_HOLD_1M_BARS + 5) * 60_000))
            for s in raw_sigs
        ]
        candles_1m, calls_1m = fetch_1m_windows_for_coin(sym, windows)
        forensic["total_1m_calls"] += calls_1m
        print(f"      ↳ {len(raw_sigs)} kandidat sinyal | {len(candles_1m)} candle 1m ({calls_1m} API call)")

        # Audit forensik per sinyal (khusus trade yang tidak tumpang tindih di OPT_15M)
        sp = specs[sym]
        cd_ts = 0
        for sig in raw_sigs:
            if sig["ts_close"] < cd_ts:
                continue
            sim_opt = simulate_15m(kl_15, sig["i_sig"], sig["is_long"], sig["atr"], allow_same_bar_tp=True)
            if not sim_opt:
                continue
            cd_ts = sim_opt["exit_ts"] + 900_000
            forensic["total_opt_trades"] += 1

            if sim_opt["same_bar_tp"]:
                forensic["same_bar_tp_count"] += 1
                bq = calc_base_qty(sim_opt["l1_px"], sp)
                notional_opt = (bq * sim_opt["units"]) * sim_opt["entry"]
                cost_opt = calc_trade_cost(sim_opt["reason"], sim_opt["hold_min"], "S1")
                forensic["sbtp_opt_pnl_usd"] += (notional_opt * sim_opt["pnl_pct"]) - (notional_opt * cost_opt)

                sim_1m = simulate_1m_truth(candles_1m, sig["ts_close"], sig["c15"], sig["is_long"], sig["atr"])
                if not sim_1m:
                    forensic["sbtp_unfilled_1m"] += 1
                else:
                    notional_1m = (bq * sim_1m["units"]) * sim_1m["entry"]
                    cost_1m = calc_trade_cost(sim_1m["reason"], sim_1m["hold_min"], "S1")
                    forensic["sbtp_real_pnl_usd"] += (notional_1m * sim_1m["pnl_pct"]) - (notional_1m * cost_1m)
                    if sim_1m["reason"] == "TP":
                        forensic["sbtp_really_tp_1m"] += 1
                    elif sim_1m["reason"] == "SL":
                        forensic["sbtp_became_sl_1m"] += 1
                    else:
                        forensic["sbtp_became_time_1m"] += 1

        for mode in ("OPT_15M", "STRICT_15M", "TRUTH_1M"):
            events_by_mode[mode].extend(build_mode_events_with_cooldown(raw_sigs, kl_15, candles_1m, mode))

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    scenarios = [
        ("A1. 15m Optimis (Same-Bar TP • Gaya Uji Lama | S1)", "OPT_15M",    "S1"),
        ("A2. 15m Ketat (No Same-Bar TP • Pesimis | S1)",      "STRICT_15M", "S1"),
        ("A3. 1m Presisi (HAKIM DUNIA NYATA | S1)",            "TRUTH_1M",   "S1"),
        ("A4. 15m Optimis (Same-Bar TP • Gaya Uji Lama | S2)", "OPT_15M",    "S2"),
        ("A5. 15m Ketat (No Same-Bar TP • Pesimis | S2)",      "STRICT_15M", "S2"),
        ("A6. 1m Presisi (HAKIM DUNIA NYATA | S2)",            "TRUTH_1M",   "S2"),
    ]

    lines = [
        f"## 🔬 AUDIT KEBENARAN `f3_combo.py`: 15m OPTIMIS vs 15m KETAT vs 1m PRESISI ({SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Koin:** `6 Koin Asli F3` | **Slot:** `{MAX_SLOTS}` | **Modal Awal:** `${INIT_CAP:.2f}` | **Auto-WD:** `${AUTO_WD_STEP:.0f}`",
        f"- **Sinyal Identik:** Veto ADX 4H `>{ADX_4H_VETO:.0f}`, Bias 1H `EMA20/50`, RSI 15m `<=38/>=62`, L1 `-0.12 ATR`, L2 `0.8%`, L3 `1.6%`, TP `+1.2%/+0.65%`, Hard SL `-1.5%` luar L3, Time-Exit `8J`.",
        f"- **Total API Call Data 1 Menit:** `{forensic['total_1m_calls']}` panggilan (on-demand khusus jendela trade).",
        "",
        "| Mode Audit F3 COMBO (6 Koin Asli • 2 Slot) | Paruh 1 OOS | Paruh 2 IS | Full (Total / Growth / WD) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for label, mode_key, stress_key in scenarios:
        evs = events_by_mode[mode_key]
        r1 = run_portfolio_sim(evs, specs, start_ms, mid_ms, stress_key)
        r2 = run_portfolio_sim(evs, specs, mid_ms, end_ms, stress_key)
        rf = run_portfolio_sim(evs, specs, start_ms, end_ms, stress_key)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_portfolio_sim(evs, specs, qs, qe, stress_key)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_portfolio_sim(evs, specs, rs, re, stress_key)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{label}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}% / WD ${rf['wd']:.0f})** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    sbtp_n = forensic["same_bar_tp_count"]
    tot_opt = max(1, forensic["total_opt_trades"])
    pct_sbtp = sbtp_n / float(tot_opt) * 100.0
    denom = max(1, sbtp_n)
    pct_real_tp = forensic["sbtp_really_tp_1m"] / float(denom) * 100.0
    pct_fake_sl = forensic["sbtp_became_sl_1m"] / float(denom) * 100.0
    pct_fake_time = forensic["sbtp_became_time_1m"] / float(denom) * 100.0

    lines.extend([
        "",
        "### 🕵️ BONGKAR KASUS *SAME-BAR TP* (BUKTI DATA 1 MENIT)",
        "| Metrik Forensik (Standalone 6 Koin • Biaya S1) | Hasil | Keterangan |",
        "| :--- | :---: | :--- |",
        f"| Total Trade di Mode 15m Optimis | `{forensic['total_opt_trades']}` | Seluruh sinyal non-tumpang tindih 6 koin |",
        f"| Menang via **Same-Bar TP** (di candle pengisian L1/L2/L3) | **`{sbtp_n}`** (`{pct_sbtp:.1f}%`) | Kasus yang dicurigai bias di candle 15m |",
        f"| ↳ Dicek 1m: **BENAR-BENAR TP** (Kemenangan Asli) | `{forensic['sbtp_really_tp_1m']}` (`{pct_real_tp:.1f}%`) | Harga memang sempat memantul ke TP |",
        f"| ↳ Dicek 1m: **TERNYATA KENA SL** (Kemenangan Palsu!) | **`{forensic['sbtp_became_sl_1m']}`** (`{pct_fake_sl:.1f}%`) | Aslinya harga jatuh lurus menembus SL |",
        f"| ↳ Dicek 1m: **BERUBAH JADI TIME-EXIT 8 JAM** | `{forensic['sbtp_became_time_1m']}` (`{pct_fake_time:.1f}%`) | Harga tidak memantul cepat, nyangkut sampai 8 jam |",
        f"| ↳ Dicek 1m: Tidak terisi / data 1m kosong | `{forensic['sbtp_unfilled_1m']}` | Selisih tick tipis atau gap data |",
        f"| Total PnL Kasus Same-Bar TP: **Ilusi 15m vs Realita 1m** | **`${forensic['sbtp_opt_pnl_usd']:+.2f}`** vs **`${forensic['sbtp_real_pnl_usd']:+.2f}`** | Selisih bias = `${forensic['sbtp_real_pnl_usd'] - forensic['sbtp_opt_pnl_usd']:+.2f}` |",
    ])

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
