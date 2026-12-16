import os
import time
import math
import json
import bisect
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# UJI KUANTITATIF KOMPREHENSIF — 4 METODE UJI STANDAR APEX V6 (720 HARI / 2 THN)
# ==============================================================================
# 4 Metode Pengujian Wajib untuk Setiap Skenario:
#   1. Out-of-Sample (Tahun 1 OOS vs Tahun 2 IS vs Full 2 Tahun Non-Stop)
#   2. Walk-Forward Per Kuartal (7-8 Blok x 90 Hari — Reset Modal $14.50)
#   3. Rolling Start-Date Test (12 Titik Start Bulanan x 360 Hari: Pos/Med/WorstDD)
#   4. Monte Carlo 2.000x (Order-Shuffle DD/SL + Bootstrap 1 Thn Prob Profit)
#
# 3 Grup Pengujian (Modal Riil $14.50 | Lev 10x | APEX V6 Asli All-Time Peak):
#   - UJI A (T0..T6): Kalibrasi Gerbang Detektor TP (BB Exhaustion & Chandelier + Partial 2.5R)
#   - UJI B (S0..S3): Validasi Tangga 5 Slot dari Modal Riil $14.50
#   - UJI C (P0..P4): 4 Varian Manajemen Profit & Trailing SL (st_val, Stepped R-Lock,
#                     Partial TP 50% Ekstrem, & BTC Counter-Shock Tightener)
# + Evaluasi Otomatis 4 Kriteria Lulus (Anti Jebakan Path-Dependency)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TOTAL_DAYS = max(720, int(os.getenv("STRESS_DAYS", "720")))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

COINS_7 = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
FETCH_COINS = sorted(set(COINS_7 + ["BTCUSDT"]))

INIT_CAP = 14.50
MIN_ORDER_USD = 5.0
LEVERAGE = 10

STRATEGIES_7 = [
    ("BB_1H",     "2-Layer BB (1H)"),
    ("ST_1H",     "Supertrend 1H Aligned 4H"),
    ("ST_4H",     "Supertrend 4H Makro"),
    ("EMA_PB_4H", "EMA Trend Pullback (4H)"),
    ("RSI_1H",    "RSI Reclaim (1H)"),
    ("RSI_4H",    "RSI Reclaim (4H)"),
    ("ZSCORE_4H", "Z-Score Reversion (4H)"),
]

SLOT_DEFAULT = {"s3": 30.0, "s4": 50.0, "s5": 1e9}

# --- UJI A: Kalibrasi Gerbang Detektor TP (T0..T6) ---
SCENARIOS_A = [
    {"id": "T0", "label": "T0. Baseline: ST(10, 3.0) Flip Standar",                "exit_mode": "BASE",       "gate_r": 99.0, "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "T1", "label": "T1. BB Exhaustion + RSI Hook (>= +3.0R)",               "exit_mode": "BB_EXHAUST", "gate_r": 3.0,  "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "T2", "label": "T2. BB Exhaustion + RSI Hook (>= +3.5R)",               "exit_mode": "BB_EXHAUST", "gate_r": 3.5,  "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "T3", "label": "T3. BB Exhaustion + RSI Hook (>= +4.0R)",               "exit_mode": "BB_EXHAUST", "gate_r": 4.0,  "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "T4", "label": "T4. Chandelier 1.8xATR14 (>= +3.0R)",                   "exit_mode": "CHANDELIER", "gate_r": 3.0,  "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "T5", "label": "T5. Chandelier 1.8xATR14 (>= +3.5R)",                   "exit_mode": "CHANDELIER", "gate_r": 3.5,  "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "T6", "label": "T6. Partial Exit 50% BB+RSI (>= +2.5R) + 50% ST",       "exit_mode": "BB_EXHAUST", "gate_r": 2.5,  "partial_rev": True,  "mgmt": "NONE",        "slots": SLOT_DEFAULT},
]

# --- UJI B: Validasi Tangga 5 Slot dari Modal Riil $14.50 (S0..S3) ---
SCENARIOS_B = [
    {"id": "S0", "label": "S0. 2->3@$30->4@$50 (Hard Cap 4 — Baseline)",           "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "NONE", "slots": {"s3": 30.0, "s4": 50.0, "s5": 1e9}},
    {"id": "S1", "label": "S1. 2->3@$30->4@$50->5@$75 (Adaptasi A4)",              "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "NONE", "slots": {"s3": 30.0, "s4": 50.0, "s5": 75.0}},
    {"id": "S2", "label": "S2. 2->3@$30->4@$50->5@$100 (Adaptasi A5)",             "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "NONE", "slots": {"s3": 30.0, "s4": 50.0, "s5": 100.0}},
    {"id": "S3", "label": "S3. 2->3@$25->4@$45->5@$75 (Percepatan Mikro)",         "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "NONE", "slots": {"s3": 25.0, "s4": 45.0, "s5": 75.0}},
]

# --- UJI C: 4 Varian Manajemen Profit / Trailing SL pada ST-1H & ST-4H (P0..P4) ---
SCENARIOS_C = [
    {"id": "P0", "label": "P0. Baseline: SL Statis + ST(10, 3.0) Flip",            "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "NONE",        "slots": SLOT_DEFAULT},
    {"id": "P1", "label": "P1. Dynamic Supertrend Trailing SL (st_val -> Bybit)",  "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "TRAIL_ST",    "slots": SLOT_DEFAULT},
    {"id": "P2", "label": "P2. Stepped R-Lock (2R->BE+Fee | 3R->1.25R | 4R->2.25R)","exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "STEPPED_R", "slots": SLOT_DEFAULT},
    {"id": "P3", "label": "P3. Partial TP 50% (+3R / BB2.5) + Sisa SL BE",         "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "PARTIAL_3R",  "slots": SLOT_DEFAULT},
    {"id": "P4", "label": "P4. Partial TP 50% (+3R/BB2.5) + BTC Counter-Shock",    "exit_mode": "BASE", "gate_r": 99.0, "partial_rev": False, "mgmt": "PARTIAL_BTC", "slots": SLOT_DEFAULT},
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


# ==============================================================================
# 1. FETCH DATA BYBIT V5 VIA RELAY (720 HARI + WARMUP)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexCalib4Method/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def fetch_klines_range(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    max_pages = 30 if interval_min == 60 else 10
    for _ in range(max_pages):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "interval": str(interval_min), "limit": 1000, "end": cur_end
        })
        url = f"{BYBIT_BASE}/v5/market/kline?{qs}"
        raw = None
        for attempt in range(3):
            req = urllib.request.Request(url, headers=_headers(), method="GET")
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("retCode") == 0:
                        raw = data.get("result", {}).get("list", [])
                        break
            except Exception as e:
                if attempt == 2:
                    print(f"⚠️ Gagal fetch {symbol} {interval_min}m: {e}")
                time.sleep(0.5 * (attempt + 1))

        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - step_ms
        time.sleep(0.05)

    sorted_rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(sorted_rows) < 220:
        return None
    return {
        "t": [x[0] for x in sorted_rows],
        "o": [x[1] for x in sorted_rows],
        "h": [x[2] for x in sorted_rows],
        "l": [x[3] for x in sorted_rows],
        "c": [x[4] for x in sorted_rows],
    }


def fetch_instrument_specs():
    specs = {}
    url = f"{BYBIT_BASE}/v5/market/instruments-info?category=linear"
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
            for item in data.get("result", {}).get("list", []):
                sym = item.get("symbol")
                if sym in FETCH_COINS:
                    lot = item.get("lotSizeFilter", {})
                    lev = item.get("leverageFilter", {})
                    specs[sym] = {
                        "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
                        "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                        "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
                    }
    except Exception as e:
        print(f"⚠️ Gagal fetch specs: {e}")
    return specs


# ==============================================================================
# 2. INDIKATOR KUANTITATIF (1H & 4H)
# ==============================================================================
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


def wilder_rma(vals, period):
    n = len(vals)
    if n < period:
        return [None] * n
    out = [None] * (period - 1)
    rma = sum(vals[:period]) / float(period)
    out.append(rma)
    for v in vals[period:]:
        rma = ((rma * (period - 1)) + v) / float(period)
        out.append(rma)
    return out


def atr_series(h, l, c, period=14):
    if not c:
        return []
    tr = [h[0] - l[0]]
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    return wilder_rma(tr, period)


def rsi_series(c, period=14):
    n = len(c)
    out = [50.0] * n
    if n <= period:
        return out
    gains, losses = [0.0], [0.0]
    for i in range(1, n):
        d = c[i] - c[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag, al = wilder_rma(gains[1:], period), wilder_rma(losses[1:], period)
    for i in range(len(ag)):
        if ag[i] is None or al[i] is None:
            continue
        out[i + 1] = (100.0 if ag[i] > 0 else 50.0) if al[i] <= 1e-12 else 100.0 - (100.0 / (1.0 + ag[i] / al[i]))
    return out


def adx_series(h, l, c, period=14):
    n = len(c)
    adx_o = [0.0] * n
    if n < period * 2 + 2:
        return adx_o
    tr_s, pdm_s, mdm_s = [], [], []
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr, sm_p, sm_m = wilder_rma(tr_s, period), wilder_rma(pdm_s, period), wilder_rma(mdm_s, period)
    dx_vals, dx_idx = [], []
    for i, (tv, pv, mv) in enumerate(zip(sm_tr, sm_p, sm_m)):
        if tv is None or tv <= 1e-12:
            continue
        pdi, mdi = 100.0 * pv / tv, 100.0 * mv / tv
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
        dx_idx.append(i + 1)
    adx_s = wilder_rma(dx_vals, period)
    for idx, val in zip(dx_idx, adx_s):
        if val is not None:
            adx_o[idx] = val
    return adx_o


def chop_series(h, l, c, period=14):
    n = len(c)
    out = [50.0] * n
    log_p = math.log10(period)
    for i in range(period, n):
        tr_sum = sum(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])) for k in range(i - period + 1, i + 1))
        rng = max(h[i - period + 1:i + 1]) - min(l[i - period + 1:i + 1])
        out[i] = 100.0 if (rng <= 1e-12 or tr_sum <= 0) else (100.0 * math.log10(tr_sum / rng) / log_p)
    return out


def er_series(c, period=10):
    n = len(c)
    out = [0.0] * n
    for i in range(period, n):
        direction = abs(c[i] - c[i - period])
        vol = sum(abs(c[k] - c[k - 1]) for k in range(i - period + 1, i + 1))
        out[i] = (direction / vol) if vol > 1e-12 else 0.0
    return out


def supertrend_series(h, l, c, period=10, mult=3.0):
    n = len(c)
    atr = atr_series(h, l, c, period)
    st_dir, st_val = [0] * n, [None] * n
    upper, lower = [0.0] * n, [0.0] * n
    for i in range(period, n):
        if atr[i] is None:
            continue
        hl2 = (h[i] + l[i]) / 2.0
        bu, bl = hl2 + mult * atr[i], hl2 - mult * atr[i]
        if i == period or st_val[i - 1] is None:
            upper[i], lower[i] = bu, bl
            st_dir[i] = 1 if c[i] >= hl2 else -1
            st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
            continue
        upper[i] = bu if (bu < upper[i - 1] or c[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = bl if (bl > lower[i - 1] or c[i - 1] < lower[i - 1]) else lower[i - 1]
        st_dir[i] = (-1 if c[i] < lower[i] else 1) if st_dir[i - 1] == 1 else (1 if c[i] > upper[i] else -1)
        st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
    return st_dir, st_val


def precompute_tf(kl):
    o, h, l, c, t = kl["o"], kl["h"], kl["l"], kl["c"], kl["t"]
    n = len(c)
    ema20 = ema_series(c, 20)
    ema50 = ema_series(c, 50)
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    adx = adx_series(h, l, c, 14)
    chop = chop_series(h, l, c, 14)
    er = er_series(c, 10)
    st_dir, st_val = supertrend_series(h, l, c, 10, 3.0)

    mid_bb, std_bb, quant = [None] * n, [None] * n, [0.0] * n
    mean50, z50 = [None] * n, [None] * n

    for i in range(19, n):
        win20 = c[i - 19:i + 1]
        m = sum(win20) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win20) / 20.0)
        quant[i] = (adx[i] * er[i]) / max(chop[i], 1.0) * 100.0
        if i >= 49:
            win50 = c[i - 49:i + 1]
            m50 = sum(win50) / 50.0
            s50 = math.sqrt(sum((x - m50) ** 2 for x in win50) / 50.0)
            mean50[i] = m50
            z50[i] = ((c[i] - m50) / s50) if s50 > 1e-12 else 0.0

    return {
        "t": t, "o": o, "h": h, "l": l, "c": c,
        "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "ema20": ema20, "ema50": ema50, "ema200": ema200,
        "rsi": rsi, "atr": atr, "adx": adx, "chop": chop, "quant": quant,
        "mid_bb": mid_bb, "std_bb": std_bb,
        "st_dir": st_dir, "st_val": st_val,
        "mean50": mean50, "z50": z50,
    }


# ==============================================================================
# 3. EVALUATOR 7 GERBANG VOTING (APEX V6) + PRECOMPUTE BTC SHOCK
# ==============================================================================
def eval_gate_2way(strat_id, d1, d4, i1, i4, is_new_4h, btc_crash, btc_pump):
    c1, atr1, e200_1, rsi1 = d1["c"][i1], d1["atr"][i1], d1["ema200"][i1], d1["rsi"][i1]
    c4, atr4, e200_4, rsi4 = d4["c"][i4], d4["atr"][i4], d4["ema200"][i4], d4["rsi"][i4]
    if any(x is None for x in (atr1, e200_1, atr4, e200_4)):
        return None

    mbull, mbear = (c4 > e200_4), (c4 < e200_4)
    q1, q4 = d1["quant"][i1], d4["quant"][i4]
    adx1, adx4 = d1["adx"][i1], d4["adx"][i4]

    long_s, short_s = 0.0, 0.0
    trig_l, trig_s = False, False
    sl_l = sl_s = max(atr1 * 2.5, c1 * 0.015)
    tp_rr = None

    if strat_id == "BB_1H":
        mid, std = d1["mid_bb"][i1], d1["std_bb"][i1]
        if mid is not None and std is not None and std > 1e-12:
            sl_l = sl_s = max(atr1 * 3.0, c1 * 0.015)
            z = (c1 - mid) / std
            if (not btc_crash) and c1 > e200_1 and c1 < mid and z < -1.0:
                long_s = q1 + abs(z) * 14.0 + max(0.0, 45.0 - rsi1) * 0.8
                trig_l = (z < -2.0 and rsi1 < 32.0)
            if (not btc_pump) and c1 < e200_1 and c1 > mid and z > 1.0:
                short_s = q1 + abs(z) * 14.0 + max(0.0, rsi1 - 55.0) * 0.8
                trig_s = (z > 2.0 and rsi1 > 68.0)

    elif strat_id == "ST_1H":
        stv = d1["st_val"][i1]
        if stv is not None:
            sl_l = sl_s = max(abs(c1 - stv), atr1 * 1.5, c1 * 0.01)
            if d1["st_dir"][i1] == 1 and c1 > e200_1 and mbull:
                trig_l = (d1["st_dir"][i1 - 1] == -1)
                long_s = q1 * 1.2 + adx1 * 0.5 + (25.0 if trig_l else 6.0)
            if d1["st_dir"][i1] == -1 and c1 < e200_1 and mbear:
                trig_s = (d1["st_dir"][i1 - 1] == 1)
                short_s = q1 * 1.2 + adx1 * 0.5 + (25.0 if trig_s else 6.0)

    elif strat_id == "ST_4H":
        stv4 = d4["st_val"][i4]
        if stv4 is not None:
            sl_l = sl_s = max(abs(c1 - stv4), atr4 * 1.5, c1 * 0.01)
            if d4["st_dir"][i4] == 1 and mbull:
                trig_l = (is_new_4h and d4["st_dir"][i4 - 1] == -1)
                long_s = q4 * 1.3 + adx4 * 0.6 + (28.0 if trig_l else 8.0)
            if d4["st_dir"][i4] == -1 and mbear:
                trig_s = (is_new_4h and d4["st_dir"][i4 - 1] == 1)
                short_s = q4 * 1.3 + adx4 * 0.6 + (28.0 if trig_s else 8.0)

    elif strat_id == "EMA_PB_4H":
        e20_4, e50_4 = d4["ema20"][i4], d4["ema50"][i4]
        if e20_4 is not None and e50_4 is not None and adx4 > 18.0:
            sl_l = sl_s = max(atr4 * 2.0, c1 * 0.012)
            tp_rr = 2.5
            if e20_4 > e50_4 > e200_4:
                trig_l = (is_new_4h and adx4 > 22.0 and d4["l"][i4] <= e20_4 and c4 > e20_4 and c4 > d4["o"][i4])
                dist_bonus = 15.0 if abs(c1 - e20_4) <= atr4 else 5.0
                long_s = q4 * 1.15 + adx4 * 0.6 + dist_bonus + (20.0 if trig_l else 0.0)
            if e20_4 < e50_4 < e200_4:
                trig_s = (is_new_4h and adx4 > 22.0 and d4["h"][i4] >= e20_4 and c4 < e20_4 and c4 < d4["o"][i4])
                dist_bonus = 15.0 if abs(c1 - e20_4) <= atr4 else 5.0
                short_s = q4 * 1.15 + adx4 * 0.6 + dist_bonus + (20.0 if trig_s else 0.0)

    elif strat_id == "RSI_1H":
        rsi1_p = d1["rsi"][i1 - 1]
        sl_l = sl_s = max(atr1 * 2.5, c1 * 0.015)
        tp_rr = 2.0
        if (not btc_crash) and c1 > e200_1 and rsi1 <= 45.0 and rsi1 >= rsi1_p:
            trig_l = (rsi1_p < 35.0 and rsi1 >= 35.0)
            long_s = q1 + (48.0 - rsi1) * 0.8 + (20.0 if trig_l else 0.0)
        if (not btc_pump) and c1 < e200_1 and rsi1 >= 55.0 and rsi1 <= rsi1_p:
            trig_s = (rsi1_p > 65.0 and rsi1 <= 65.0)
            short_s = q1 + (rsi1 - 52.0) * 0.8 + (20.0 if trig_s else 0.0)

    elif strat_id == "RSI_4H":
        rsi4_p = d4["rsi"][i4 - 1]
        sl_l = sl_s = max(atr4 * 2.5, c1 * 0.015)
        tp_rr = 2.0
        if (not btc_crash) and mbull and rsi4 <= 46.0 and rsi4 >= rsi4_p:
            trig_l = (is_new_4h and rsi4_p < 35.0 and rsi4 >= 35.0)
            long_s = q4 + (48.0 - rsi4) * 0.9 + (22.0 if trig_l else 0.0)
        if (not btc_pump) and mbear and rsi4 >= 54.0 and rsi4 <= rsi4_p:
            trig_s = (is_new_4h and rsi4_p > 65.0 and rsi4 <= 65.0)
            short_s = q4 + (rsi4 - 52.0) * 0.9 + (22.0 if trig_s else 0.0)

    elif strat_id == "ZSCORE_4H":
        z4, m50 = d4["z50"][i4], d4["mean50"][i4]
        if z4 is not None and m50 is not None:
            sl_l = sl_s = max(atr4 * 3.0, c1 * 0.015)
            if (not btc_crash) and mbull and c1 < m50 and z4 < -1.0:
                trig_l = (is_new_4h and z4 < -2.0)
                long_s = q4 + abs(z4) * 14.0 + (22.0 if trig_l else 0.0)
            if (not btc_pump) and mbear and c1 > m50 and z4 > 1.0:
                trig_s = (is_new_4h and z4 > 2.0)
                short_s = q4 + abs(z4) * 14.0 + (22.0 if trig_s else 0.0)

    if long_s > short_s and long_s >= 18.0:
        return {"strat": strat_id, "d": "LONG", "score": long_s, "sl_dist": sl_l, "tp_rr": tp_rr, "trigger": trig_l}
    if short_s > long_s and short_s >= 18.0:
        return {"strat": strat_id, "d": "SHORT", "score": short_s, "sl_dist": sl_s, "tp_rr": tp_rr, "trigger": trig_s}
    return None


def precompute_signals(data_map, all_ts_full):
    btc_1h = data_map["BTCUSDT"]["1H"] if "BTCUSDT" in data_map else None
    pre_s2, btc_flags = {}, {}

    for ts in all_ts_full:
        btc_crash, btc_pump = False, False
        if btc_1h:
            bi = btc_1h["t_idx"].get(ts)
            if bi is not None and bi >= 4:
                chg = (btc_1h["c"][bi] - btc_1h["c"][bi - 4]) / btc_1h["c"][bi - 4]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)
        btc_flags[ts] = (btc_crash, btc_pump)

        s2_list = []
        for sym in COINS_7:
            if sym not in data_map:
                continue
            d1, d4 = data_map[sym]["1H"], data_map[sym]["4H"]
            i1 = d1["t_idx"].get(ts)
            if i1 is None or i1 < 205:
                continue
            i4 = bisect.bisect_right(d4["t"], ts - 10_800_000) - 1
            if i4 < 205:
                continue
            is_new_4h = (d4["t"][i4] == ts - 10_800_000)

            long_v, short_v = [], []
            for sid, _ in STRATEGIES_7:
                v = eval_gate_2way(sid, d1, d4, i1, i4, is_new_4h, btc_crash, btc_pump)
                if not v:
                    continue
                if v["d"] == "LONG":
                    long_v.append(v)
                else:
                    short_v.append(v)

            win_v = None
            sum_l = sum(x["score"] for x in long_v)
            sum_s = sum(x["score"] for x in short_v)
            if len(long_v) >= 3 and (len(long_v) > len(short_v) or (len(long_v) == len(short_v) and sum_l > sum_s)):
                if any(x["trigger"] for x in long_v):
                    win_v = long_v
            elif len(short_v) >= 3 and (len(short_v) > len(long_v) or (len(short_v) == len(long_v) and sum_s > sum_l)):
                if any(x["trigger"] for x in short_v):
                    win_v = short_v

            if win_v:
                win_v.sort(key=lambda x: -x["score"])
                best_gate = win_v[0]
                s2_list.append((sum(x["score"] for x in win_v), sym, d1["c"][i1], best_gate))

        if s2_list:
            s2_list.sort(key=lambda x: -x[0])
            pre_s2[ts] = s2_list

    return pre_s2, btc_flags


# ==============================================================================
# 4. ENGINE SIMULATOR APEX V6 (ZERO LOOK-AHEAD — MENDUKUNG UJI A, B, & C)
# ==============================================================================
def calc_slots(eq, scfg):
    if eq >= scfg["s5"]:
        return 5
    if eq >= scfg["s4"]:
        return 4
    if eq >= scfg["s3"]:
        return 3
    return 2


def check_reversal_exit(exit_mode, gate_r, pos, d1, i1):
    if exit_mode == "BASE" or pos["peak_r"] < gate_r:
        return False
    is_long = pos["d"] == "LONG"
    o, c = d1["o"][i1], d1["c"][i1]

    if exit_mode == "CHANDELIER":
        atr1 = d1["atr"][i1]
        if atr1 is None:
            return False
        return (c <= pos["max_fav"] - 1.8 * atr1) if is_long else (c >= pos["max_fav"] + 1.8 * atr1)

    if exit_mode == "BB_EXHAUST":
        mid, std = d1["mid_bb"][i1], d1["std_bb"][i1]
        if mid is None or std is None or not pos["touched_bb"] or i1 < 1:
            return False
        up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
        r_now, r_prev = d1["rsi"][i1], d1["rsi"][i1 - 1]
        if is_long:
            return (c < o) and (c < up2) and (r_now < r_prev) and (r_prev > 65.0 or (r_prev - r_now) >= 4.0)
        return (c > o) and (c > lo2) and (r_now > r_prev) and (r_prev < 35.0 or (r_now - r_prev) >= 4.0)

    return False


def run_sim_v6(data_map, specs, pre_s2, btc_flags, all_ts_full, start_ms, end_ms, cfg):
    lo_i = bisect.bisect_left(all_ts_full, start_ms)
    hi_i = bisect.bisect_right(all_ts_full, end_ms)
    window_ts = all_ts_full[lo_i:hi_i]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    max_slot_reached = 2
    cooldown_until_ts = 0
    streak_half_risk = False
    open_pos = {}
    trades_log = []
    ret_fracs = []
    st_givebacks = []
    st_hits = 0

    exit_mode = cfg["exit_mode"]
    gate_r = cfg["gate_r"]
    partial_rev = cfg["partial_rev"]
    mgmt = cfg["mgmt"]
    slot_cfg = cfg["slots"]

    def _update_eq(delta_usd):
        nonlocal eq, peak, max_dd
        eq = max(0.01, eq + delta_usd)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

    def _open_trade(sym, strat_id, d, px, sl_dist, tp_rr, risk_mult, margin_slot_div):
        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        risk_pct = 0.08 if strat_id == "BB_1H" else 0.03
        margin_per_slot = (eq / float(margin_slot_div)) * 0.95
        coin_min_notional = max(sp["min_notional"], sp["min_qty"] * px)
        max_notional = margin_per_slot * float(eff_lev)
        if max_notional < coin_min_notional:
            return False

        liq_dist = px * (0.85 / float(eff_lev))
        eff_sl = min(sl_dist, liq_dist)
        target_notional = (eq * risk_pct * risk_mult) / max(eff_sl / px, 0.005)
        notional = max(coin_min_notional, min(target_notional, max_notional))
        sl_px = (px - eff_sl) if d == "LONG" else (px + eff_sl)
        tp_px = None
        if tp_rr is not None:
            tp_px = (px + eff_sl * tp_rr) if d == "LONG" else (px - eff_sl * tp_rr)

        open_pos[sym] = {
            "strat": strat_id, "d": d, "e1": px, "avg": px,
            "sl": sl_px, "tp": tp_px, "r_dist": max(eff_sl, 1e-9),
            "max_fav": px, "peak_r": 0.0, "touched_bb": False,
            "layers": 1, "notional": notional, "min_notional": coin_min_notional,
            "lev": eff_lev, "partial_done": False, "partial_pnl": 0.0,
            "eq_open": max(0.01, eq), "used_special": False,
        }
        return True

    def _record_final_close(pos, exit_px, rem_pnl, cur_ts):
        nonlocal max_sl, cur_sl, cooldown_until_ts, streak_half_risk, st_hits
        _update_eq(rem_pnl)
        tot_pnl = pos["partial_pnl"] + rem_pnl
        ret_fracs.append(max(-0.95, tot_pnl / pos["eq_open"]))

        status = "TP" if tot_pnl > 0 else "SL"
        if status == "SL":
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
            if cur_sl >= 3:
                cooldown_until_ts = max(cooldown_until_ts, cur_ts + 6 * 3_600_000)
                streak_half_risk = True
        else:
            cur_sl = 0
            streak_half_risk = False

        if pos["strat"] in ("ST_1H", "ST_4H"):
            if pos["used_special"]:
                st_hits += 1
            if pos["peak_r"] >= 1.0:
                is_long = pos["d"] == "LONG"
                pk_pct = ((pos["max_fav"] - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - pos["max_fav"]) / pos["e1"])
                rl_pct = ((exit_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - exit_px) / pos["e1"])
                if pk_pct > 1e-9:
                    gb = max(0.0, min(150.0, (pk_pct - rl_pct) / pk_pct * 100.0))
                    st_givebacks.append(gb)

        trades_log.append({"status": status, "pnl_usd": tot_pnl})

    for ts in window_ts:
        btc_crash, btc_pump = btc_flags.get(ts, (False, False))

        # 1. KELOLA POSISI TERBUKA (ZERO LOOK-AHEAD: SL DICEK DULU SEBELUM UPDATE SL BARU)
        for sym in list(open_pos.keys()):
            d1 = data_map[sym]["1H"]
            d4 = data_map[sym]["4H"]
            i1 = d1["t_idx"].get(ts)
            if i1 is None:
                continue
            i4 = bisect.bisect_right(d4["t"], ts - 10_800_000) - 1
            if i4 < 0:
                continue
            is_new_4h = (d4["t"][i4] == ts - 10_800_000)

            pos = open_pos[sym]
            sid = pos["strat"]
            h, l, c = d1["h"][i1], d1["l"][i1], d1["c"][i1]
            is_long = pos["d"] == "LONG"

            if sid == "BB_1H":
                mid, std = d1["mid_bb"][i1], d1["std_bb"][i1]
                if mid is None or std is None:
                    continue
                up3, lo3 = mid + 3.0 * std, mid - 3.0 * std
                if pos["layers"] == 1:
                    if is_long and l <= lo3 and lo3 > pos["sl"]:
                        pos["avg"], pos["layers"] = (pos["e1"] + lo3) / 2.0, 2
                    elif (not is_long) and h >= up3 and up3 < pos["sl"]:
                        pos["avg"], pos["layers"] = (pos["e1"] + up3) / 2.0, 2
                hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
                hit_tp = (h >= mid) if is_long else (l <= mid)
                if hit_sl or hit_tp:
                    exit_px = pos["sl"] if hit_sl else mid
                    size_mult = 0.5 if pos["layers"] == 1 else 1.0
                    active_notional = pos["notional"] * size_mult
                    pnl_pct = ((exit_px - pos["avg"]) / pos["avg"]) if is_long else ((pos["avg"] - exit_px) / pos["avg"])
                    entry_fee = 0.00055 if pos["layers"] == 1 else 0.000375
                    exit_fee = 0.00055 if hit_sl else 0.0002
                    pnl_usd = active_notional * (pnl_pct - entry_fee - exit_fee)
                    _record_final_close(pos, exit_px, max(-(active_notional / pos["lev"]), pnl_usd), ts)
                    del open_pos[sym]
                continue

            # A. Cek Hard SL yang sudah aktif dari penutupan candle sebelumnya
            hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
            if hit_sl:
                pnl_pct = ((pos["sl"] - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - pos["sl"]) / pos["e1"])
                pnl_usd = pos["notional"] * (pnl_pct - 0.00055 - 0.00055)
                _record_final_close(pos, pos["sl"], max(-(pos["notional"] / pos["lev"]), pnl_usd), ts)
                del open_pos[sym]
                continue

            # B. Untuk gerbang tren ST_1H / ST_4H -> update tracking puncak & evaluasi exit/manajemen
            if sid in ("ST_1H", "ST_4H"):
                if is_long and h > pos["max_fav"]:
                    pos["max_fav"] = h
                elif (not is_long) and l < pos["max_fav"]:
                    pos["max_fav"] = l
                fav_dist = (pos["max_fav"] - pos["e1"]) if is_long else (pos["e1"] - pos["max_fav"])
                cur_r = fav_dist / pos["r_dist"]
                if cur_r > pos["peak_r"]:
                    pos["peak_r"] = cur_r

                mid, std = d1["mid_bb"][i1], d1["std_bb"][i1]
                if mid is not None and std is not None:
                    if is_long and h >= (mid + 2.0 * std):
                        pos["touched_bb"] = True
                    elif (not is_long) and l <= (mid - 2.0 * std):
                        pos["touched_bb"] = True

                # UJI C — P3 / P4: Partial TP 50% di +3.0R atau Sentuh Outer BB 2.5 -> Sisa SL ke Breakeven
                if mgmt in ("PARTIAL_3R", "PARTIAL_BTC") and (not pos["partial_done"]):
                    hit_3r = pos["peak_r"] >= 3.0
                    hit_bb25 = False
                    bb25_px = None
                    if mid is not None and std is not None:
                        if is_long and h >= (mid + 2.5 * std):
                            hit_bb25, bb25_px = True, (mid + 2.5 * std)
                        elif (not is_long) and l <= (mid - 2.5 * std):
                            hit_bb25, bb25_px = True, (mid - 2.5 * std)
                    if (hit_3r or hit_bb25) and (pos["notional"] * 0.5 >= pos["min_notional"]):
                        if hit_3r:
                            p_px = (pos["e1"] + 3.0 * pos["r_dist"]) if is_long else (pos["e1"] - 3.0 * pos["r_dist"])
                        else:
                            p_px = bb25_px
                        half_n = pos["notional"] * 0.5
                        pnl_pct = ((p_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - p_px) / pos["e1"])
                        half_pnl = half_n * (pnl_pct - 0.00055 - 0.0002)
                        _update_eq(half_pnl)
                        pos["partial_pnl"] += half_pnl
                        pos["notional"] -= half_n
                        pos["partial_done"] = True
                        pos["used_special"] = True
                        be_px = (pos["e1"] + 0.15 * pos["r_dist"]) if is_long else (pos["e1"] - 0.15 * pos["r_dist"])
                        if is_long and be_px > pos["sl"] and be_px < c:
                            pos["sl"] = be_px
                        elif (not is_long) and be_px < pos["sl"] and be_px > c:
                            pos["sl"] = be_px

                # UJI A — Detektor Pembalikan (Full Exit T1..T5 atau Partial Exit 50% T6)
                exit_px = None
                if check_reversal_exit(exit_mode, gate_r, pos, d1, i1):
                    if partial_rev:
                        if (not pos["partial_done"]) and (pos["notional"] * 0.5 >= pos["min_notional"]):
                            half_n = pos["notional"] * 0.5
                            pnl_pct = ((c - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - c) / pos["e1"])
                            half_pnl = half_n * (pnl_pct - 0.00055 - 0.00055)
                            _update_eq(half_pnl)
                            pos["partial_pnl"] += half_pnl
                            pos["notional"] -= half_n
                            pos["partial_done"] = True
                            pos["used_special"] = True
                    else:
                        exit_px = c
                        pos["used_special"] = True

                # Standard Supertrend Flip Exit
                if exit_px is None:
                    if sid == "ST_1H":
                        if (is_long and d1["st_dir"][i1] == -1) or ((not is_long) and d1["st_dir"][i1] == 1):
                            exit_px = c
                    elif sid == "ST_4H":
                        if is_new_4h and ((is_long and d4["st_dir"][i4] == -1) or ((not is_long) and d4["st_dir"][i4] == 1)):
                            exit_px = c

                if exit_px is not None:
                    pnl_pct = ((exit_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - exit_px) / pos["e1"])
                    pnl_usd = pos["notional"] * (pnl_pct - 0.00055 - 0.00055)
                    _record_final_close(pos, exit_px, max(-(pos["notional"] / pos["lev"]), pnl_usd), ts)
                    del open_pos[sym]
                    continue

                # UJI C — Update Trailing / Stepped / BTC Tightener SL di penutupan candle (untuk candle berikutnya)
                if mgmt == "TRAIL_ST":
                    stv = d1["st_val"][i1] if sid == "ST_1H" else (d4["st_val"][i4] if is_new_4h else None)
                    if stv is not None:
                        if is_long and stv > pos["sl"] and stv < c:
                            pos["sl"] = stv
                            pos["used_special"] = True
                        elif (not is_long) and stv < pos["sl"] and stv > c:
                            pos["sl"] = stv
                            pos["used_special"] = True

                elif mgmt == "STEPPED_R":
                    lock_r = None
                    if pos["peak_r"] >= 4.0:
                        lock_r = 2.25
                    elif pos["peak_r"] >= 3.0:
                        lock_r = 1.25
                    elif pos["peak_r"] >= 2.0:
                        lock_r = 0.15
                    if lock_r is not None:
                        cand_sl = (pos["e1"] + lock_r * pos["r_dist"]) if is_long else (pos["e1"] - lock_r * pos["r_dist"])
                        if is_long and cand_sl > pos["sl"] and cand_sl < c:
                            pos["sl"] = cand_sl
                            pos["used_special"] = True
                        elif (not is_long) and cand_sl < pos["sl"] and cand_sl > c:
                            pos["sl"] = cand_sl
                            pos["used_special"] = True

                elif mgmt == "PARTIAL_BTC":
                    close_r = ((c - pos["e1"]) if is_long else (pos["e1"] - c)) / pos["r_dist"]
                    atr1 = d1["atr"][i1]
                    if close_r >= 1.0 and atr1 is not None:
                        if is_long and btc_crash:
                            be_px = pos["e1"] + 0.15 * pos["r_dist"]
                            cand_sl = max(be_px, c - 1.5 * atr1)
                            if cand_sl > pos["sl"] and cand_sl < c:
                                pos["sl"] = cand_sl
                                pos["used_special"] = True
                        elif (not is_long) and btc_pump:
                            be_px = pos["e1"] - 0.15 * pos["r_dist"]
                            cand_sl = min(be_px, c + 1.5 * atr1)
                            if cand_sl < pos["sl"] and cand_sl > c:
                                pos["sl"] = cand_sl
                                pos["used_special"] = True
                continue

            # C. Gerbang Non-ST (EMA_PB_4H, RSI_1H, RSI_4H, ZSCORE_4H)
            exit_px, exit_fee = None, 0.0002
            if sid in ("EMA_PB_4H", "RSI_1H", "RSI_4H"):
                if pos["tp"] is not None and ((is_long and h >= pos["tp"]) or ((not is_long) and l <= pos["tp"])):
                    exit_px = pos["tp"]
            elif sid == "ZSCORE_4H":
                m50 = d4["mean50"][i4]
                if m50 is not None and ((is_long and h >= m50) or ((not is_long) and l <= m50)):
                    exit_px = m50

            if exit_px is not None:
                pnl_pct = ((exit_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - exit_px) / pos["e1"])
                pnl_usd = pos["notional"] * (pnl_pct - 0.00055 - exit_fee)
                _record_final_close(pos, exit_px, max(-(pos["notional"] / pos["lev"]), pnl_usd), ts)
                del open_pos[sym]

        # 2. KAPASITAS SLOT & TIERED DD BRAKE ASLI (ALL-TIME PEAK) + STREAK BRAKE 6H
        base_slots = calc_slots(eq, slot_cfg)
        if base_slots > max_slot_reached:
            max_slot_reached = base_slots
        if eq < 2.0:
            continue

        cur_dd = (peak - eq) / peak if peak > 0 else 0.0
        allowed_slots = base_slots
        risk_mult = 1.0
        if cur_dd >= 0.20:
            risk_mult, allowed_slots = 0.35, 1
        elif cur_dd >= 0.15:
            risk_mult, allowed_slots = 0.50, 1
        elif cur_dd >= 0.10:
            risk_mult = 0.70

        if ts < cooldown_until_ts:
            continue
        if streak_half_risk:
            risk_mult = min(risk_mult, 0.50)

        if len(open_pos) >= allowed_slots:
            continue

        # 3. EKSEKUSI SINYAL 7-GATE
        for _, sym, c_px, bg in pre_s2.get(ts, ()):
            if sym in open_pos:
                continue
            if len(open_pos) >= allowed_slots:
                break
            _open_trade(sym, bg["strat"], bg["d"], c_px, bg["sl_dist"], bg["tp_rr"], risk_mult, base_slots)

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    avg_gb = (sum(st_givebacks) / len(st_givebacks)) if st_givebacks else 0.0

    return {
        "tot": tot, "wr": wr, "pf": pf, "max_sl": max_sl, "max_dd": max_dd,
        "eq": eq, "growth": growth, "max_slot": max_slot_reached,
        "avg_gb": avg_gb, "st_hits": st_hits, "ret_fracs": ret_fracs,
    }


# ==============================================================================
# 5. MONTE CARLO (2.000x ORDER SHUFFLE & 2.000x BOOTSTRAP 1 TAHUN)
# ==============================================================================
def run_monte_carlo(ret_fracs, n_runs=2000, mode="SHUFFLE", sample_len=None, seed=42):
    if not ret_fracs:
        return {"prob_profit": 0.0, "g_p50": 0.0, "g_p5": 0.0, "dd_p95": 0.0, "sl_p95": 0.0, "prob_dd50": 0.0}
    rng = random.Random(seed)
    n_len = sample_len if (sample_len is not None and sample_len > 0) else len(ret_fracs)
    growths, dds, sls = [], [], []
    base = list(ret_fracs)

    for _ in range(n_runs):
        seq = list(base) if mode == "SHUFFLE" else rng.choices(base, k=n_len)
        if mode == "SHUFFLE":
            rng.shuffle(seq)
        eq, peak, max_dd, cur_sl, max_sl = INIT_CAP, INIT_CAP, 0.0, 0, 0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > peak:
                peak = eq
            dd = (peak - eq) / peak * 100.0
            if dd > max_dd:
                max_dd = dd
            if r < 0:
                cur_sl += 1
                if cur_sl > max_sl:
                    max_sl = cur_sl
            else:
                cur_sl = 0
        growths.append((eq - INIT_CAP) / INIT_CAP * 100.0)
        dds.append(max_dd)
        sls.append(max_sl)

    growths.sort()
    dds.sort()
    sls.sort()
    return {
        "prob_profit": sum(1 for g in growths if g > 0.0) / float(n_runs) * 100.0,
        "g_p5": percentile(growths, 5),
        "g_p50": percentile(growths, 50),
        "dd_p95": percentile(dds, 95),
        "sl_p95": percentile(sls, 95),
        "prob_dd50": sum(1 for d in dds if d >= 50.0) / float(n_runs) * 100.0,
    }


# ==============================================================================
# 6. EVALUATOR 4 METODE + 4 KRITERIA LULUS OTOMATIS
# ==============================================================================
def evaluate_scenario_4methods(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, actual_end_ms, cfg):
    day_ms = 86_400_000
    mid_ms = actual_end_ms - 360 * day_ms
    actual_days = int((actual_end_ms - actual_start_ms) // day_ms)

    # Metode 1: OOS (Tahun 1) vs IS (Tahun 2) vs Full 2 Tahun
    ry1 = run_sim_v6(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, mid_ms, cfg)
    ry2 = run_sim_v6(data_map, specs, pre_s2, btc_flags, all_ts_full, mid_ms, actual_end_ms, cfg)
    r2y = run_sim_v6(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, actual_end_ms, cfg)

    # Metode 2: Walk-Forward Per Kuartal (Blok 90 Hari, reset modal $14.50)
    n_q = max(1, actual_days // 90)
    q_base = actual_end_ms - n_q * 90 * day_ms
    q_growths = []
    for q in range(n_q):
        qs = q_base + q * 90 * day_ms
        qe = qs + 90 * day_ms
        rq = run_sim_v6(data_map, specs, pre_s2, btc_flags, all_ts_full, qs, qe, cfg)
        q_growths.append(rq["growth"])
    wf_pos = sum(1 for g in q_growths if g > 0)
    wf_avg = sum(q_growths) / float(len(q_growths))
    wf_min = min(q_growths)

    # Metode 3: Rolling Start-Date 12 Bulan (12 titik start x 360 Hari)
    r_list = []
    for k in range(12):
        w_end = actual_end_ms - (11 - k) * 30 * day_ms
        w_start = w_end - 360 * day_ms
        if w_start < actual_start_ms:
            continue
        r_list.append(run_sim_v6(data_map, specs, pre_s2, btc_flags, all_ts_full, w_start, w_end, cfg))
    r_gs = sorted(x["growth"] for x in r_list)
    r_pos = sum(1 for g in r_gs if g > 0)
    r_med = percentile(r_gs, 50)
    r_min = r_gs[0] if r_gs else 0.0
    r_wdd = max(x["max_dd"] for x in r_list) if r_list else 0.0

    # Metode 4: Monte Carlo 2.000x (Order-Shuffle 2Thn & Bootstrap 1Thn)
    mc_shuf = run_monte_carlo(r2y["ret_fracs"], n_runs=MC_RUNS, mode="SHUFFLE", seed=42)
    mc_boot = run_monte_carlo(r2y["ret_fracs"], n_runs=MC_RUNS, mode="BOOTSTRAP",
                              sample_len=max(1, len(r2y["ret_fracs"]) // 2), seed=101)

    return {
        "y1": ry1, "y2": ry2, "f2": r2y,
        "wf_pos": wf_pos, "wf_n": n_q, "wf_avg": wf_avg, "wf_min": wf_min,
        "r_pos": r_pos, "r_n": len(r_list), "r_med": r_med, "r_min": r_min, "r_wdd": r_wdd,
        "mc_shuf": mc_shuf, "mc_boot": mc_boot,
    }


def check_4_criteria(res, base_res, group_name):
    """Cek 4 kriteria lulus ketat sesuai syarat Anti Jebakan Path-Dependency."""
    if res is base_res:
        return "BASE"
    c1_oos = res["y1"]["growth"] >= (85.0 if group_name == "A" else base_res["y1"]["growth"] - 0.01)
    c2_is  = res["y2"]["growth"] >= base_res["y2"]["growth"] * 0.85
    c3_dd  = (res["f2"]["max_dd"] <= base_res["f2"]["max_dd"] + 1.5) and (res["r_wdd"] <= base_res["r_wdd"] + 1.5)
    c4_rol = (res["r_pos"] >= base_res["r_pos"]) and (res["r_med"] >= base_res["r_med"] - 0.1)

    passed = sum([c1_oos, c2_is, c3_dd, c4_rol])
    if passed == 4:
        return "LULUS 4/4 ✅"
    fails = []
    if not c1_oos: fails.append("OOS")
    if not c2_is:  fails.append("IS")
    if not c3_dd:  fails.append("DD")
    if not c4_rol: fails.append("ROLL")
    return f"GAGAL {passed}/4 ({','.join(fails)})"


def format_group_tables(title, scenarios, results_map, base_id, group_name):
    base_res = results_map[base_id]
    out = [
        f"### {title}",
        "| Skenario | Trd / WR / PF | Giveback / Hit | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Max DD | Walk-Forward (Hijau / Avg) | Rolling 12Bln (Pos / Med / WorstDD) | Status 4 Kriteria |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for sc in scenarios:
        r = results_map[sc["id"]]
        f2 = r["f2"]
        verdict = check_4_criteria(r, base_res, group_name)
        out.append(
            f"| **{sc['label']}** | {f2['tot']} / {f2['wr']:.1f}% / **{f2['pf']:.2f}** | "
            f"`{f2['avg_gb']:.1f}%` / `{f2['st_hits']}x` | "
            f"{r['y1']['growth']:+.1f}% | {r['y2']['growth']:+.1f}% | "
            f"**${f2['eq']:.2f} ({f2['growth']:+.1f}%)** | -{f2['max_dd']:.1f}% | "
            f"`{r['wf_pos']}/{r['wf_n']}` (`{r['wf_avg']:+.1f}%`) | "
            f"`{r['r_pos']}/{r['r_n']}` / **{r['r_med']:+.1f}%** / `-{r['r_wdd']:.1f}%` | **{verdict}** |"
        )

    out.append(f"\n#### Metode 4 — Monte Carlo `{MC_RUNS:,}x` ({title.split('—')[0].strip()})")
    out.append("| Skenario | Shuffle DD P95 | Shuffle SL P95 | Boot 1Thn Prob Profit | Boot 1Thn P5 (Worst 5%) | Boot 1Thn Median (P50) | Boot DD P95 | Prob DD>=50% |")
    out.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for sc in scenarios:
        r = results_map[sc["id"]]
        ms, mb = r["mc_shuf"], r["mc_boot"]
        out.append(
            f"| **{sc['id']}** | -{ms['dd_p95']:.1f}% | {ms['sl_p95']:.0f}x | "
            f"**{mb['prob_profit']:.1f}%** | {mb['g_p5']:+.1f}% | **{mb['g_p50']:+.1f}%** | "
            f"-{mb['dd_p95']:.1f}% | {mb['prob_dd50']:.1f}% |"
        )
    return out


# ==============================================================================
# 7. MAIN EXECUTION
# ==============================================================================
def main():
    end_ms = int(time.time() * 1000)
    full_start_ms = end_ms - TOTAL_DAYS * 86_400_000
    print(f"🏁 UJI 4 METODE LENGKAP (UJI A + UJI B + UJI C | Modal ${INIT_CAP:.2f} | {TOTAL_DAYS} Hari | MC {MC_RUNS}x)...")

    specs = fetch_instrument_specs()
    data_map = {}
    for sym in FETCH_COINS:
        print(f"  ⬇️ Mengambil data {sym} (4H & 1H)...")
        k4 = fetch_klines_range(sym, 240, full_start_ms - 230 * 14_400_000, end_ms)
        k1 = fetch_klines_range(sym, 60, full_start_ms - 230 * 3_600_000, end_ms)
        if k4 and k1:
            data_map[sym] = {"1H": precompute_tf(k1), "4H": precompute_tf(k4)}

    if not data_map:
        raise SystemExit("❌ Gagal mengambil data Bybit. Cek BYBIT_API_BASE & RELAY_SECRET.")

    all_ts_full = sorted({ts for s in COINS_7 if s in data_map for ts in data_map[s]["1H"]["t"] if ts >= full_start_ms})
    actual_start_ms, actual_end_ms = all_ts_full[0], all_ts_full[-1]
    actual_days = int((actual_end_ms - actual_start_ms) // 86_400_000)

    print(f"⚙️ Precompute sinyal 7-Gate ({len(all_ts_full)} jam | {fmt_date(actual_start_ms)}..{fmt_date(actual_end_ms)})...")
    pre_s2, btc_flags = precompute_signals(data_map, all_ts_full)

    # Evaluasi baseline T0 sekali, lalu pakai ulang untuk S0 & P0 (100% identik)
    print("🔬 Menjalankan 4 metode uji untuk Baseline (T0/S0/P0)...")
    res_base = evaluate_scenario_4methods(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, actual_end_ms, SCENARIOS_A[0])

    res_a = {"T0": res_base}
    for sc in SCENARIOS_A[1:]:
        print(f"  ▶️ Uji A — {sc['id']}...")
        res_a[sc["id"]] = evaluate_scenario_4methods(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, actual_end_ms, sc)

    res_b = {"S0": res_base}
    for sc in SCENARIOS_B[1:]:
        print(f"  ▶️ Uji B — {sc['id']}...")
        res_b[sc["id"]] = evaluate_scenario_4methods(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, actual_end_ms, sc)

    res_c = {"P0": res_base}
    for sc in SCENARIOS_C[1:]:
        print(f"  ▶️ Uji C — {sc['id']}...")
        res_c[sc["id"]] = evaluate_scenario_4methods(data_map, specs, pre_s2, btc_flags, all_ts_full, actual_start_ms, actual_end_ms, sc)

    lines = [
        "## 🧪 VALIDASI FINAL 4 METODE: KALIBRASI TP (UJI A) + TANGGA 5 SLOT (UJI B) + TRAILING/PROFIT LOCK (UJI C)",
        f"- **Rentang Data:** `{fmt_date(actual_start_ms)}` s/d `{fmt_date(actual_end_ms)}` (`{actual_days}` Hari) | **Modal Riil:** `${INIT_CAP:.2f}` | **Lev:** `10x` | **Mesin:** `APEX V6 Asli`",
        "- **4 Metode Uji:** `1) Thn 1 OOS vs Thn 2 IS vs 2Thn` | `2) Walk-Forward Kuartalan (90H)` | `3) Rolling Start 12 Bln (360H)` | `4) Monte Carlo 2.000x`",
        "- **4 Kriteria Lulus:** `OOS >= Base` + `IS >= 85% Base` + `MaxDD & WorstDD <= Base+1.5%` + `Rolling Pos & Med >= Base`",
        "",
        "---",
    ]
    lines += format_group_tables("1. UJI A — Kalibrasi Gerbang Detektor TP (T0..T6)", SCENARIOS_A, res_a, "T0", "A")
    lines += ["", "---"]
    lines += format_group_tables("2. UJI B — Validasi Tangga 5 Slot dari Modal Riil $14.50 (S0..S3)", SCENARIOS_B, res_b, "S0", "B")
    lines += ["", "---"]
    lines += format_group_tables("3. UJI C — 4 Varian Manajemen Profit & Trailing SL (P0..P4)", SCENARIOS_C, res_c, "P0", "C")

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
