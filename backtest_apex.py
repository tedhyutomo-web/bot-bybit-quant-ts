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
# UJI KUANTITATIF GANDA:
#   1) PERBAIKAN HIGH-WATER MARK (HWM) TRAP PADA APEX V6 (720 HARI / 2 TAHUN)
#   2) SIMULASI PORTOFOLIO 2-MESIN (DIRECTIONAL APEX V6 + NON-DIRECTIONAL FUNDING)
# ==============================================================================
# - Pool Koin    : Top 7 (NEAR, ETH, SUI, XRP, BNB, LINK, AVAX) + BTC Filter
# - Modal Uji V6 : $14.50 | Lev 10x | Slot: 2 -> 3 @ $30 -> 4 @ $50
# - Rentang Data : 720 Hari (2 Tahun: Tahun 1 OOS + Tahun 2 IS + 12 Rolling Start)
# - Mesin 2      : Spot-Futures Cash & Carry (Funding Rate Real Bybit BTC+ETH)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TOTAL_DAYS = max(720, int(os.getenv("STRESS_DAYS", "720")))

COINS_7 = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
FETCH_COINS = sorted(set(COINS_7 + ["BTCUSDT"]))
FUNDING_COINS = ["BTCUSDT", "ETHUSDT"]

INITIAL_CAPITAL = 14.50
SLOT_3_THRESHOLD = 30.0
SLOT_4_THRESHOLD = 50.0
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

HWM_VARIANTS = [
    {"id": "HWM_ASLI",  "label": "1. APEX V6 Asli (All-Time Peak — Baseline)",      "peak_mode": "ALL_TIME", "roll_days": 0,  "unlock_tp": 0},
    {"id": "ROLL_90D",  "label": "2. V6 + Rolling Peak 90 Hari (Auto-Decay)",       "peak_mode": "ROLLING",  "roll_days": 90, "unlock_tp": 0},
    {"id": "ROLL_60D",  "label": "3. V6 + Rolling Peak 60 Hari (Cepat Pulih)",      "peak_mode": "ROLLING",  "roll_days": 60, "unlock_tp": 0},
    {"id": "TP_UNLOCK", "label": "4. V6 + All-Time Peak + Recovery Unlock (2x TP)", "peak_mode": "ALL_TIME", "roll_days": 0,  "unlock_tp": 2},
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
# 1. FETCH DATA BYBIT V5 (KLINES 2 TAHUN + FUNDING RATE HISTORIS 2 TAHUN)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexHwmPortfolioTest/1.0"}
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


def fetch_funding_history(symbol, start_ms, end_ms):
    """Mengambil riwayat Funding Rate 8-jam aktual dari Bybit V5."""
    all_rows = {}
    cur_end = end_ms
    for _ in range(16):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end
        })
        url = f"{BYBIT_BASE}/v5/market/funding/history?{qs}"
        raw = None
        for attempt in range(2):
            req = urllib.request.Request(url, headers=_headers(), method="GET")
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("retCode") == 0:
                        raw = data.get("result", {}).get("list", [])
                        break
            except Exception:
                time.sleep(0.3)
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            fr = float(r["fundingRate"])
            all_rows[ts] = fr
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.05)
    return {k: v for k, v in all_rows.items() if start_ms <= k <= end_ms}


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
# 3. EVALUATOR 7 GERBANG VOTING (DUEL A) & PRECOMPUTE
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


def precompute_s2_signals(data_map, all_ts_full):
    btc_1h = data_map["BTCUSDT"]["1H"] if "BTCUSDT" in data_map else None
    pre_s2 = {}
    for ts in all_ts_full:
        btc_crash, btc_pump = False, False
        if btc_1h:
            bi = btc_1h["t_idx"].get(ts)
            if bi is not None and bi >= 4:
                chg = (btc_1h["c"][bi] - btc_1h["c"][bi - 4]) / btc_1h["c"][bi - 4]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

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
    return pre_s2


# ==============================================================================
# 4. SIMULATOR APEX V6 DENGAN VARIASI HWM PEAK & EQUITY CURVE HARIAN
# ==============================================================================
def calc_base_slots(eq):
    if eq >= SLOT_4_THRESHOLD:
        return 4
    if eq >= SLOT_3_THRESHOLD:
        return 3
    return 2


def run_v6_hwm(data_map, specs, pre_s2, all_ts_full, start_ms, end_ms, vcfg):
    lo_i = bisect.bisect_left(all_ts_full, start_ms)
    hi_i = bisect.bisect_right(all_ts_full, end_ms)
    window_ts = all_ts_full[lo_i:hi_i]

    eq = INITIAL_CAPITAL
    all_time_peak = INITIAL_CAPITAL
    max_dd = 0.0
    max_sl, cur_sl, cur_tp = 0, 0, 0
    max_slot_reached = 2
    cooldown_until_ts = 0
    streak_half_risk = False
    recovery_unlocked = False
    brake_hours = 0
    open_pos = {}
    trades_log = []

    roll_ms = vcfg["roll_days"] * 86_400_000
    eq_hist = [(start_ms, INITIAL_CAPITAL)]
    daily_curve = {}

    def _get_ref_peak(cur_ts):
        if vcfg["peak_mode"] == "ALL_TIME":
            return all_time_peak
        cutoff = cur_ts - roll_ms
        while len(eq_hist) > 1 and eq_hist[0][0] < cutoff:
            eq_hist.pop(0)
        return max(eq, max(x[1] for x in eq_hist))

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
            "sl": sl_px, "tp": tp_px, "layers": 1, "notional": notional, "lev": eff_lev
        }
        return True

    def _record_close(pnl_usd, cur_ts):
        nonlocal eq, all_time_peak, max_dd, max_sl, cur_sl, cur_tp
        nonlocal cooldown_until_ts, streak_half_risk, recovery_unlocked
        eq = max(0.01, eq + pnl_usd)
        eq_hist.append((cur_ts, eq))
        if eq > all_time_peak:
            all_time_peak = eq
            recovery_unlocked = False
        dd_true = (all_time_peak - eq) / all_time_peak * 100.0
        if dd_true > max_dd:
            max_dd = dd_true

        status = "TP" if pnl_usd > 0 else "SL"
        if status == "SL":
            cur_sl += 1
            cur_tp = 0
            recovery_unlocked = False
            if cur_sl > max_sl:
                max_sl = cur_sl
            if cur_sl >= 3:
                cooldown_until_ts = max(cooldown_until_ts, cur_ts + 6 * 3_600_000)
                streak_half_risk = True
        else:
            cur_sl = 0
            cur_tp += 1
            streak_half_risk = False
            if vcfg["unlock_tp"] > 0 and cur_tp >= vcfg["unlock_tp"]:
                recovery_unlocked = True
        trades_log.append({"status": status, "pnl_usd": pnl_usd})

    last_day = None
    for ts in window_ts:
        day_key = ts // 86_400_000
        if day_key != last_day:
            daily_curve[day_key] = eq
            eq_hist.append((ts, eq))
            last_day = day_key

        # 1. KELOLA POSISI TERBUKA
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
                    _record_close(max(-(active_notional / pos["lev"]), pnl_usd), ts)
                    del open_pos[sym]
                continue

            hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
            exit_px, exit_fee = None, 0.00055

            if hit_sl:
                exit_px = pos["sl"]
            elif sid == "ST_1H":
                if (is_long and d1["st_dir"][i1] == -1) or ((not is_long) and d1["st_dir"][i1] == 1):
                    exit_px = c
            elif sid == "ST_4H":
                if is_new_4h and ((is_long and d4["st_dir"][i4] == -1) or ((not is_long) and d4["st_dir"][i4] == 1)):
                    exit_px = c
            elif sid in ("EMA_PB_4H", "RSI_1H", "RSI_4H"):
                if pos["tp"] is not None and ((is_long and h >= pos["tp"]) or ((not is_long) and l <= pos["tp"])):
                    exit_px, exit_fee = pos["tp"], 0.0002
            elif sid == "ZSCORE_4H":
                m50 = d4["mean50"][i4]
                if m50 is not None and ((is_long and h >= m50) or ((not is_long) and l <= m50)):
                    exit_px, exit_fee = m50, 0.0002

            if exit_px is not None:
                pnl_pct = ((exit_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - exit_px) / pos["e1"])
                pnl_usd = pos["notional"] * (pnl_pct - 0.00055 - exit_fee)
                _record_close(max(-(pos["notional"] / pos["lev"]), pnl_usd), ts)
                del open_pos[sym]

        # 2. KAPASITAS SLOT & TIERED DD BRAKE
        base_slots = calc_base_slots(eq)
        if base_slots > max_slot_reached:
            max_slot_reached = base_slots
        if eq < 2.0:
            continue

        ref_peak = _get_ref_peak(ts)
        ref_dd = (ref_peak - eq) / ref_peak if ref_peak > 0 else 0.0
        allowed_slots = base_slots
        risk_mult = 1.0

        if ref_dd >= 0.20:
            if recovery_unlocked:
                risk_mult, allowed_slots = 0.65, min(base_slots, 2)
            else:
                risk_mult, allowed_slots = 0.35, 1
            brake_hours += 1
        elif ref_dd >= 0.15:
            if recovery_unlocked:
                risk_mult, allowed_slots = 0.75, base_slots
            else:
                risk_mult, allowed_slots = 0.50, 1
            brake_hours += 1
        elif ref_dd >= 0.10:
            risk_mult = 0.85 if recovery_unlocked else 0.70
            brake_hours += 1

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

    if window_ts:
        daily_curve[window_ts[-1] // 86_400_000] = eq

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0
    brake_pct = (brake_hours / max(1, len(window_ts))) * 100.0
    return {
        "tot": tot, "wr": wr, "pf": pf, "max_sl": max_sl, "max_dd": max_dd,
        "eq": eq, "growth": growth, "max_slot": max_slot_reached,
        "brake_pct": brake_pct, "daily_curve": daily_curve,
    }


# ==============================================================================
# 5. SIMULATOR MESIN 2: NON-DIRECTIONAL FUNDING ARBITRAGE (CASH & CARRY)
# ==============================================================================
def build_nondir_daily_curve(day_keys, funding_maps):
    """
    Simulasi Delta-Neutral Cash & Carry (67% Spot + 33% Short Futures 2x -> 100% Terlindung Nilai).
    - Smart Switch: jika rata-rata funding 3 hari berbalik negatif, otomatis keluar ke USDT cash.
    - Fallback ke estimasi konservatif +0.0085%/8H (~9.3% APR gross) bila endpoint funding diblokir relay.
    """
    active_syms = [s for s, m in funding_maps.items() if len(m) >= 500]
    eq = 1.0
    in_hedge = False
    curve = {}
    day_funding = {}

    if active_syms:
        per_day_vals = {}
        for sym in active_syms:
            for ts, fr in funding_maps[sym].items():
                dk = ts // 86_400_000
                per_day_vals.setdefault(dk, []).append(fr)
        for dk, vals in per_day_vals.items():
            day_funding[dk] = sum(vals) / float(len(active_syms))
        source_note = f"Data Funding Rate Aktual Bybit ({' + '.join(active_syms)})"
    else:
        for dk in day_keys:
            day_funding[dk] = 0.000085 * 3.0
        source_note = "Estimasi Konservatif Baseline (0.0085%/8H | ~9.3% APR)"

    recent_3d = []
    hedge_ratio = 0.67
    switch_fee = 0.0014 * hedge_ratio

    for dk in day_keys:
        df = day_funding.get(dk, 0.0)
        recent_3d.append(df)
        if len(recent_3d) > 3:
            recent_3d.pop(0)
        avg_3d = sum(recent_3d) / len(recent_3d)

        if (not in_hedge) and avg_3d > 0.00010:
            in_hedge = True
            eq *= (1.0 - switch_fee)
        elif in_hedge and avg_3d < -0.00005:
            in_hedge = False
            eq *= (1.0 - switch_fee)

        if in_hedge:
            eq *= (1.0 + df * hedge_ratio)
        curve[dk] = eq

    return curve, source_note


def sim_portfolio_2engine(day_keys, dir_curve, nondir_curve, w_dir, rebal_days=90):
    w_non = 1.0 - w_dir
    cap_dir = 1.0 * w_dir
    cap_non = 1.0 * w_non
    peak = 1.0
    max_dd = 0.0

    prev_dk = day_keys[0]
    daily_tot = {prev_dk: 1.0}
    days_since_rebal = 0

    for dk in day_keys[1:]:
        r_dir = (dir_curve[dk] / dir_curve[prev_dk]) - 1.0 if dir_curve[prev_dk] > 0 else 0.0
        r_non = (nondir_curve[dk] / nondir_curve[prev_dk]) - 1.0 if nondir_curve[prev_dk] > 0 else 0.0
        if w_dir > 0.0:
            cap_dir = max(0.0001, cap_dir * (1.0 + r_dir))
        if w_non > 0.0:
            cap_non = max(0.0001, cap_non * (1.0 + r_non))
        tot = cap_dir + cap_non

        days_since_rebal += 1
        if rebal_days > 0 and days_since_rebal >= rebal_days and 0.0 < w_dir < 1.0:
            cap_dir = tot * w_dir
            cap_non = tot * w_non
            days_since_rebal = 0

        if tot > peak:
            peak = tot
        dd = (peak - tot) / peak * 100.0
        if dd > max_dd:
            max_dd = dd
        daily_tot[dk] = tot
        prev_dk = dk

    end_val = daily_tot[day_keys[-1]]
    tot_growth = (end_val - 1.0) * 100.0
    years = max(0.5, (day_keys[-1] - day_keys[0]) / 365.0)
    cagr = ((end_val ** (1.0 / years)) - 1.0) * 100.0
    calmar = (cagr / max_dd) if max_dd > 0.1 else (cagr * 10.0)

    q_green, q_total = 0, 0
    step = 90
    for idx in range(0, len(day_keys) - step, step):
        v0 = daily_tot[day_keys[idx]]
        v1 = daily_tot[day_keys[idx + step]]
        q_total += 1
        if v1 > v0:
            q_green += 1

    safe_withdraw_rate = max(0.01, (cagr / 100.0) * 0.75)
    cap_for_10m_idr = 7500.0 / safe_withdraw_rate if cagr > 1.0 else 0.0

    return {
        "growth_2y": tot_growth, "cagr": cagr, "max_dd": max_dd,
        "calmar": calmar, "q_green": q_green, "q_total": q_total,
        "cap_10m": cap_for_10m_idr, "end_1000": 1000.0 * end_val,
    }


# ==============================================================================
# 6. EKSEKUSI & CETAK LAPORAN KUANTITATIF KE GITHUB SUMMARY
# ==============================================================================
def main():
    end_ms = int(time.time() * 1000)
    full_start_ms = end_ms - TOTAL_DAYS * 86_400_000
    print(f"🏁 UJI KUANTITATIF: PERBAIKAN HWM TRAP & PORTOFOLIO 2-MESIN ({TOTAL_DAYS} Hari)...")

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
    day_ms = 86_400_000
    mid_ms = actual_end_ms - 360 * day_ms

    print(f"⚙️ Precompute sinyal 7-Gate ({len(all_ts_full)} jam)...")
    pre_s2 = precompute_s2_signals(data_map, all_ts_full)

    print("⬇️ Mengambil data Funding Rate historis BTC & ETH untuk Mesin 2 (Non-Directional)...")
    funding_maps = {s: fetch_funding_history(s, actual_start_ms, actual_end_ms) for s in FUNDING_COINS}

    lines = [
        "## 🔬 UJI KUANTITATIF: PERBAIKAN HWM TRAP & PORTOFOLIO 2-MESIN (2 TAHUN)",
        f"- **Rentang Data:** `{fmt_date(actual_start_ms)}` s/d `{fmt_date(actual_end_ms)}` (`{actual_days}` Hari) | **Modal Uji V6:** `$14.50` | **Lev:** `10x` | **Slot:** `2 -> 3 @ $30 -> 4 @ $50`",
        "",
        "---",
        "### 1A. Perbandingan 4 Variasi HWM Brake — Full 2 Tahun Non-Stop vs Tahun 1 OOS vs Tahun 2 IS",
        "| Variasi Rem DD | Trd 2Thn | WR | PF | Waktu Direm | Max DD 2Thn | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Return/DD |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    full_results = {}
    for vcfg in HWM_VARIANTS:
        r_y1 = run_v6_hwm(data_map, specs, pre_s2, all_ts_full, actual_start_ms, mid_ms, vcfg)
        r_y2 = run_v6_hwm(data_map, specs, pre_s2, all_ts_full, mid_ms, actual_end_ms, vcfg)
        r_2y = run_v6_hwm(data_map, specs, pre_s2, all_ts_full, actual_start_ms, actual_end_ms, vcfg)
        full_results[vcfg["id"]] = r_2y
        ratio = r_2y["growth"] / max(1.0, r_2y["max_dd"])
        lines.append(
            f"| **{vcfg['label']}** | {r_2y['tot']} | {r_2y['wr']:.1f}% | **{r_2y['pf']:.2f}** | "
            f"`{r_2y['brake_pct']:.1f}%` | **-{r_2y['max_dd']:.1f}%** | {r_y1['growth']:+.1f}% | {r_y2['growth']:+.1f}% | "
            f"**${r_2y['eq']:.2f} ({r_2y['growth']:+.1f}%)** | `{ratio:.2f}x` |"
        )

    lines.append("\n### 1B. Uji Rolling Start 12 Bulan (Masing-Masing 360 Hari) untuk 4 Variasi HWM")
    lines.append("| Variasi Rem DD | Profit (x/12) | Min Start | Median Growth | Max Start | Worst DD | Worst SL |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: |")

    best_id, best_score = "HWM_ASLI", -1e9
    for vcfg in HWM_VARIANTS:
        r_list = []
        for k in range(12):
            w_end = actual_end_ms - (11 - k) * 30 * day_ms
            w_start = w_end - 360 * day_ms
            if w_start < actual_start_ms:
                continue
            r_list.append(run_v6_hwm(data_map, specs, pre_s2, all_ts_full, w_start, w_end, vcfg))
        gs = sorted(x["growth"] for x in r_list)
        pos = sum(1 for g in gs if g > 0)
        w_dd = max(x["max_dd"] for x in r_list)
        w_sl = max(x["max_sl"] for x in r_list)
        med = percentile(gs, 50)
        lines.append(
            f"| **{vcfg['label']}** | `{pos}/{len(r_list)}` | {gs[0]:+.1f}% | **{med:+.1f}%** | "
            f"{gs[-1]:+.1f}% | -{w_dd:.1f}% | {w_sl}x |"
        )
        r2 = full_results[vcfg["id"]]
        score = (r2["growth"] / max(15.0, r2["max_dd"])) + (med / 50.0)
        if score > best_score:
            best_score = score
            best_id = vcfg["id"]

    best_dir = full_results[best_id]
    day_keys = sorted(best_dir["daily_curve"].keys())
    nondir_curve, fund_note = build_nondir_daily_curve(day_keys, funding_maps)

    allocations = [
        (1.00, "100% APEX V6 / 0% Cash&Carry (Murni Agresif)"),
        (0.70, "70% APEX V6 / 30% Cash&Carry (Pertumbuhan Tinggi)"),
        (0.50, "50% APEX V6 / 50% Cash&Carry (Seimbang)"),
        (0.30, "30% APEX V6 / 70% Cash&Carry (Arus Kas / Living)"),
        (0.00, "0% APEX V6 / 100% Cash&Carry (Murni Defensif)"),
    ]

    lines.append("\n---")
    lines.append(f"### 2. Simulasi Kuantitatif Portofolio 2-Mesin (Mesin 1: `{best_id}` + Mesin 2: Cash & Carry)")
    lines.append(f"- **Sumber Mesin 2:** {fund_note} | **Rebalancing:** Tiap `90` Hari | **Contoh Modal:** `$1,000`")
    lines.append("| Alokasi Portofolio | Growth 2 Thn | CAGR/Thn | Max DD 2Thn | Calmar (CAGR/DD) | Kuartal Hijau | Saldo dari `$1,000` | Modal Est. Rp10Jt/Bln |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

    for w_dir, lbl in allocations:
        p = sim_portfolio_2engine(day_keys, best_dir["daily_curve"], nondir_curve, w_dir, rebal_days=90)
        cap_str = f"`${p['cap_10m']:,.0f}`" if p["cap_10m"] > 0 else "-"
        lines.append(
            f"| **{lbl}** | **{p['growth_2y']:+.1f}%** | **{p['cagr']:+.1f}%** | **-{p['max_dd']:.1f}%** | "
            f"`{p['calmar']:.2f}x` | `{p['q_green']}/{p['q_total']}` | **`${p['end_1000']:,.0f}`** | {cap_str} |"
        )

    lines.append("\n- *Catatan Modal Est. Rp10Jt/Bln: dihitung dari target penarikan aman `75%` CAGR setara `$7,500/tahun` (`~$625/bulan` @ Rp16.000/USD) agar pokok tetap bertumbuh melawan inflasi.*")

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
