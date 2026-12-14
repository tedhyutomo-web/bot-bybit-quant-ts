import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# BACKTEST TAHAP 2: APEX V5 vs 7 PETUGAS CUACA PASAR vs 7 GERBANG VOTING 2 ARAH
# ==============================================================================
# - Pool Koin    : Top 7 (NEAR, ETH, SUI, XRP, BNB, LINK, AVAX) + BTC Filter
# - Modal Awal   : $14.50 | Full Slot: 2 Slot -> 3 Slot @ $30.00 | Lev 10x
# - Auto DD Brake: >= 15% DD -> 0.5x Risk | Zero Look-Ahead (Closed 1H & 4H)
# - Roster 7 Otak: BB_1H, ST_1H, ST_4H, EMA_PB_4H, RSI_1H, RSI_4H, ZSCORE_4H
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
MAX_DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS_7 = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
FETCH_COINS = sorted(set(COINS_7 + ["BTCUSDT"]))

INITIAL_CAPITAL = 14.50
SLOT_3_THRESHOLD = 30.0
MIN_ORDER_USD = 5.0
LEVERAGE = 10

STRATEGIES_7 = [
    ("BB_1H",     "2-Layer BB (1H — Mean Reversion)"),
    ("ST_1H",     "Supertrend 1H Aligned 4H (Trend Menengah)"),
    ("ST_4H",     "Supertrend 4H Makro (Trend Besar)"),
    ("EMA_PB_4H", "EMA Trend Pullback (4H — Koreksi Tren)"),
    ("RSI_1H",    "RSI Reclaim Confirmation (1H — Pembalikan)"),
    ("RSI_4H",    "RSI Reclaim Confirmation (4H — Ayunan)"),
    ("ZSCORE_4H", "Z-Score Swing Reversion (4H — Defensif)"),
]

# ==============================================================================
# 1. FETCH DATA BYBIT V5 VIA RELAY
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexStage2Test/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h

def fetch_klines_range(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(20):
        qs = urllib.parse.urlencode({
            "category": "linear", "symbol": symbol,
            "interval": str(interval_min), "limit": 1000, "end": cur_end
        })
        url = f"{BYBIT_BASE}/v5/market/kline?{qs}"
        raw = None
        for attempt in range(3):
            req = urllib.request.Request(url, headers=_headers(), method="GET")
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode())
                    if data.get("retCode") == 0:
                        raw = data.get("result", {}).get("list", [])
                        break
            except Exception as e:
                if attempt == 2:
                    print(f"⚠️ Gagal fetch {symbol} {interval_min}m: {e}")
                time.sleep(0.4 * (attempt + 1))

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
# 3. EVALUATOR 7 PETUGAS (SKENARIO 1) & 7 GERBANG VOTING 2 ARAH (SKENARIO 2)
# ==============================================================================
def eval_officer_readiness(strat_id, d1, d4, i1, i4, is_new_4h, btc_crash, btc_pump, cur_dd):
    """
    Skenario 1: Mengecek apakah petugas punya sinyal valid sesuai strateginya,
    lalu menghitung skor kesiapan kuantitatif berdasarkan cuaca pasar (chop/trend/DD).
    """
    c1, atr1, e200_1, rsi1 = d1["c"][i1], d1["atr"][i1], d1["ema200"][i1], d1["rsi"][i1]
    c4, atr4, e200_4, rsi4 = d4["c"][i4], d4["atr"][i4], d4["ema200"][i4], d4["rsi"][i4]
    if any(x is None for x in (atr1, e200_1, atr4, e200_4)):
        return None

    mbull, mbear = (c4 > e200_4), (c4 < e200_4)
    q1, q4 = d1["quant"][i1], d4["quant"][i4]
    chop1, chop4 = d1["chop"][i1], d4["chop"][i4]
    adx1, adx4 = d1["adx"][i1], d4["adx"][i4]

    d, sl_dist, tp_rr, score = None, None, None, 0.0

    if strat_id == "BB_1H":
        mid, std = d1["mid_bb"][i1], d1["std_bb"][i1]
        if mid is not None and std is not None and std > 1e-12:
            up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
            if (not btc_crash) and c1 > e200_1 and c1 < lo2 and rsi1 < 32.0:
                d = "LONG"
            elif (not btc_pump) and c1 < e200_1 and c1 > up2 and rsi1 > 68.0:
                d = "SHORT"
            if d:
                sl_dist = max(atr1 * 3.0, c1 * 0.015)
                z_ext = abs(c1 - mid) / std
                score = (q1 + z_ext * 12.0) * (1.35 if chop1 >= 52.0 else 0.95)

    elif strat_id == "ST_1H":
        stv = d1["st_val"][i1]
        if stv is not None:
            if d1["st_dir"][i1] == 1 and d1["st_dir"][i1 - 1] == -1 and c1 > e200_1 and mbull:
                d = "LONG"
            elif d1["st_dir"][i1] == -1 and d1["st_dir"][i1 - 1] == 1 and c1 < e200_1 and mbear:
                d = "SHORT"
            if d:
                sl_dist = max(abs(c1 - stv), atr1 * 1.5, c1 * 0.01)
                score = (q1 * 1.25 + adx1 * 0.6) * (1.35 if (chop1 < 50.0 and adx1 >= 20.0) else 0.90)

    elif strat_id == "ST_4H" and is_new_4h:
        stv4 = d4["st_val"][i4]
        if stv4 is not None:
            if d4["st_dir"][i4] == 1 and d4["st_dir"][i4 - 1] == -1 and mbull:
                d = "LONG"
            elif d4["st_dir"][i4] == -1 and d4["st_dir"][i4 - 1] == 1 and mbear:
                d = "SHORT"
            if d:
                sl_dist = max(abs(c1 - stv4), atr4 * 1.5, c1 * 0.01)
                score = (q4 * 1.35 + adx4 * 0.7) * (1.35 if (chop4 < 50.0 and adx4 >= 20.0) else 0.95)

    elif strat_id == "EMA_PB_4H" and is_new_4h:
        e20_4, e50_4 = d4["ema20"][i4], d4["ema50"][i4]
        if e20_4 is not None and e50_4 is not None and adx4 > 22.0:
            if e20_4 > e50_4 > e200_4 and d4["l"][i4] <= e20_4 and c4 > e20_4 and c4 > d4["o"][i4]:
                d = "LONG"
            elif e20_4 < e50_4 < e200_4 and d4["h"][i4] >= e20_4 and c4 < e20_4 and c4 < d4["o"][i4]:
                d = "SHORT"
            if d:
                sl_dist, tp_rr = max(atr4 * 2.0, c1 * 0.012), 2.5
                score = (q4 * 1.20 + adx4 * 0.8) * (1.25 if chop4 < 52.0 else 0.90)

    elif strat_id == "RSI_1H":
        rsi1_p = d1["rsi"][i1 - 1]
        if (not btc_crash) and rsi1_p < 35.0 and rsi1 >= 35.0 and c1 > e200_1:
            d = "LONG"
        elif (not btc_pump) and rsi1_p > 65.0 and rsi1 <= 65.0 and c1 < e200_1:
            d = "SHORT"
        if d:
            sl_dist, tp_rr = max(atr1 * 2.5, c1 * 0.015), 2.0
            score = (q1 + abs(50.0 - rsi1_p) * 0.9) * (0.85 if cur_dd >= 0.12 else 1.0)

    elif strat_id == "RSI_4H" and is_new_4h:
        rsi4_p = d4["rsi"][i4 - 1]
        if (not btc_crash) and rsi4_p < 35.0 and rsi4 >= 35.0 and mbull:
            d = "LONG"
        elif (not btc_pump) and rsi4_p > 65.0 and rsi4 <= 65.0 and mbear:
            d = "SHORT"
        if d:
            sl_dist, tp_rr = max(atr4 * 2.5, c1 * 0.015), 2.0
            score = (q4 + abs(50.0 - rsi4_p) * 1.0) * (0.85 if cur_dd >= 0.12 else 1.0)

    elif strat_id == "ZSCORE_4H" and is_new_4h:
        z4, m50 = d4["z50"][i4], d4["mean50"][i4]
        if z4 is not None and m50 is not None:
            if (not btc_crash) and z4 < -2.0 and mbull and c1 < m50:
                d = "LONG"
            elif (not btc_pump) and z4 > 2.0 and mbear and c1 > m50:
                d = "SHORT"
            if d:
                sl_dist = max(atr4 * 3.0, c1 * 0.015)
                # Spesialis defensif: makin siap saat pasar choppy atau akun sedang DD
                dd_boost = 1.45 if cur_dd >= 0.10 else 1.05
                chop_boost = 1.30 if chop4 >= 50.0 else 0.95
                score = (q4 + abs(z4) * 15.0) * dd_boost * chop_boost

    if not d:
        return None
    return {"strat": strat_id, "d": d, "px": c1, "sl_dist": sl_dist, "tp_rr": tp_rr, "score": score}


def eval_gate_2way(strat_id, d1, d4, i1, i4, is_new_4h, btc_crash, btc_pump):
    """
    Skenario 2: Setiap gerbang menganalisa 2 arah (LONG & SHORT) lalu memberikan
    suara arah + nilai kuantitatif + aturan TP/SL-nya jika terpilih sebagai gerbang terbaik.
    """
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

# ==============================================================================
# 4. ENGINE SIMULATOR UTAMA (BENCHMARK APEX V5 vs SKENARIO 1 vs SKENARIO 2)
# ==============================================================================
def run_stage2_sim(data_map, specs, start_ms, sim_mode="APEX_V5"):
    all_ts = sorted({ts for s in COINS_7 if s in data_map for ts in data_map[s]["1H"]["t"] if ts >= start_ms})
    btc_1h = data_map["BTCUSDT"]["1H"] if "BTCUSDT" in data_map else None

    eq, peak, max_dd = INITIAL_CAPITAL, INITIAL_CAPITAL, 0.0
    max_sl, cur_sl = 0, 0
    slot3_triggered = False
    open_pos = {}
    trades_log = []
    strat_stats = {sid: {"n": 0, "tp": 0, "pnl": 0.0} for sid, _ in STRATEGIES_7}

    def _open_trade(sym, strat_id, d, px, sl_dist, tp_rr, dd_mult, total_slots):
        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        risk_pct = 0.08 if strat_id == "BB_1H" else 0.03
        margin_per_slot = (eq / float(total_slots)) * 0.95
        coin_min_notional = max(sp["min_notional"], sp["min_qty"] * px)
        max_notional = margin_per_slot * float(eff_lev)
        if max_notional < coin_min_notional:
            return False

        liq_dist = px * (0.85 / float(eff_lev))
        eff_sl = min(sl_dist, liq_dist)
        target_notional = (eq * risk_pct * dd_mult) / max(eff_sl / px, 0.005)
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

    def _record_close(strat_id, pnl_usd):
        nonlocal eq, peak, max_dd, max_sl, cur_sl
        eq = max(0.01, eq + pnl_usd)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0
        if dd > max_dd:
            max_dd = dd
        status = "TP" if pnl_usd > 0 else "SL"
        if status == "SL":
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
        else:
            cur_sl = 0
        trades_log.append({"strat": strat_id, "status": status, "pnl_usd": pnl_usd})
        strat_stats[strat_id]["n"] += 1
        strat_stats[strat_id]["pnl"] += pnl_usd
        if status == "TP":
            strat_stats[strat_id]["tp"] += 1

    for ts in all_ts:
        # 1. KELOLA SEMUA POSISI TERBUKA SESUAI MESIN PEMBUKANYA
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
                    _record_close(sid, max(-(active_notional / pos["lev"]), pnl_usd))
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
                _record_close(sid, max(-(pos["notional"] / pos["lev"]), pnl_usd))
                del open_pos[sym]

        # 2. KAPASITAS SLOT DINAMIS (2 -> 3 @ $30) & AUTO DD BRAKE (15%)
        total_slots = 3 if eq >= SLOT_3_THRESHOLD else 2
        if total_slots == 3:
            slot3_triggered = True
        if len(open_pos) >= total_slots or eq < 2.0:
            continue

        cur_dd = (peak - eq) / peak if peak > 0 else 0.0
        dd_mult = 0.5 if cur_dd >= 0.15 else 1.0

        btc_crash, btc_pump = False, False
        if btc_1h:
            bi = btc_1h["t_idx"].get(ts)
            if bi is not None and bi >= 4:
                chg = (btc_1h["c"][bi] - btc_1h["c"][bi - 4]) / btc_1h["c"][bi - 4]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

        # ----------------------------------------------------------------------
        # MODE 0: BENCHMARK APEX DEDICATED V5 (1 BB + 1 ST-1H -> 2 BB + 1 ST @ $30)
        # ----------------------------------------------------------------------
        if sim_mode == "APEX_V5":
            m1_open = sum(1 for p in open_pos.values() if p["strat"] == "BB_1H")
            m2_open = sum(1 for p in open_pos.values() if p["strat"] == "ST_1H")
            m1_max = 2 if eq >= SLOT_3_THRESHOLD else 1
            m2_max = 1

            if m1_open < m1_max:
                cands = []
                for sym in COINS_7:
                    if sym in open_pos or sym not in data_map:
                        continue
                    d1, d4 = data_map[sym]["1H"], data_map[sym]["4H"]
                    i1 = d1["t_idx"].get(ts)
                    if i1 is None or i1 < 205:
                        continue
                    i4 = bisect.bisect_right(d4["t"], ts - 10_800_000) - 1
                    if i4 < 205:
                        continue
                    res = eval_officer_readiness("BB_1H", d1, d4, i1, i4, False, btc_crash, btc_pump, cur_dd)
                    if res:
                        cands.append((d1["quant"][i1], sym, res))
                cands.sort(key=lambda x: -x[0])
                for _, sym, r in cands:
                    if m1_open >= m1_max:
                        break
                    if _open_trade(sym, "BB_1H", r["d"], r["px"], r["sl_dist"], r["tp_rr"], dd_mult, total_slots):
                        m1_open += 1

            if m2_open < m2_max:
                cands = []
                for sym in COINS_7:
                    if sym in open_pos or sym not in data_map:
                        continue
                    d1, d4 = data_map[sym]["1H"], data_map[sym]["4H"]
                    i1 = d1["t_idx"].get(ts)
                    if i1 is None or i1 < 205:
                        continue
                    i4 = bisect.bisect_right(d4["t"], ts - 10_800_000) - 1
                    if i4 < 205:
                        continue
                    res = eval_officer_readiness("ST_1H", d1, d4, i1, i4, False, btc_crash, btc_pump, cur_dd)
                    if res:
                        cands.append((d1["quant"][i1], sym, res))
                cands.sort(key=lambda x: -x[0])
                for _, sym, r in cands:
                    if m2_open >= m2_max:
                        break
                    if _open_trade(sym, "ST_1H", r["d"], r["px"], r["sl_dist"], r["tp_rr"], dd_mult, total_slots):
                        m2_open += 1

        # ----------------------------------------------------------------------
        # MODE 1: SKENARIO 1 — 7 PETUGAS SIAP KERJA BERDASARKAN CUACA PASAR
        # ----------------------------------------------------------------------
        elif sim_mode == "SCENARIO_1":
            best_dispatches = []
            for sym in COINS_7:
                if sym in open_pos or sym not in data_map:
                    continue
                d1, d4 = data_map[sym]["1H"], data_map[sym]["4H"]
                i1 = d1["t_idx"].get(ts)
                if i1 is None or i1 < 205:
                    continue
                i4 = bisect.bisect_right(d4["t"], ts - 10_800_000) - 1
                if i4 < 205:
                    continue
                is_new_4h = (d4["t"][i4] == ts - 10_800_000)

                best_off = None
                for sid, _ in STRATEGIES_7:
                    res = eval_officer_readiness(sid, d1, d4, i1, i4, is_new_4h, btc_crash, btc_pump, cur_dd)
                    if res and (best_off is None or res["score"] > best_off["score"]):
                        best_off = res
                if best_off:
                    best_dispatches.append((best_off["score"], sym, best_off))

            best_dispatches.sort(key=lambda x: -x[0])
            for _, sym, r in best_dispatches:
                if len(open_pos) >= total_slots:
                    break
                _open_trade(sym, r["strat"], r["d"], r["px"], r["sl_dist"], r["tp_rr"], dd_mult, total_slots)

        # ----------------------------------------------------------------------
        # MODE 2: SKENARIO 2 — 7 GERBANG VOTING 2 ARAH + BEST GATE TP/SL
        # ----------------------------------------------------------------------
        elif sim_mode == "SCENARIO_2":
            voted_cands = []
            for sym in COINS_7:
                if sym in open_pos or sym not in data_map:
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

                # Syarat konsensus arah: unggul suara, minimal 3 gerbang sepakat, & ada min 1 trigger aktif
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
                    # Gerbang dengan nilai kuantitatif tertinggi di arah pemenang menentukan TP/SL
                    win_v.sort(key=lambda x: -x["score"])
                    best_gate = win_v[0]
                    total_conviction = sum(x["score"] for x in win_v)
                    voted_cands.append((total_conviction, sym, d1["c"][i1], best_gate))

            voted_cands.sort(key=lambda x: -x[0])
            for _, sym, c_px, bg in voted_cands:
                if len(open_pos) >= total_slots:
                    break
                _open_trade(sym, bg["strat"], bg["d"], c_px, bg["sl_dist"], bg["tp_rr"], dd_mult, total_slots)

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else 0.0
    growth = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0
    return {
        "tot": tot, "wr": wr, "pf": pf, "max_sl": max_sl, "max_dd": max_dd,
        "eq": eq, "growth": growth, "s3": "YA" if slot3_triggered else "TIDAK",
        "strat_stats": strat_stats,
    }

# ==============================================================================
# 5. EKSEKUSI & CETAK LAPORAN KE GITHUB SUMMARY
# ==============================================================================
def main():
    end_ms = int(time.time() * 1000)
    max_start_ms = end_ms - MAX_DAYS * 24 * 3_600_000
    print(f"🏁 DUEL TAHAP 2: APEX V5 vs 7 PETUGAS vs 7 GERBANG (Top 7 | ${INITIAL_CAPITAL:.2f} | 10x)...")

    specs = fetch_instrument_specs()
    data_map = {}
    for sym in FETCH_COINS:
        print(f"  ⬇️ Mengambil data {sym} (4H & 1H)...")
        k4 = fetch_klines_range(sym, 240, max_start_ms - 220 * 14_400_000, end_ms)
        k1 = fetch_klines_range(sym, 60, max_start_ms - 220 * 3_600_000, end_ms)
        if k4 and k1:
            data_map[sym] = {"1H": precompute_tf(k1), "4H": precompute_tf(k4)}

    if not data_map:
        raise SystemExit("❌ Gagal mengambil data Bybit. Cek BYBIT_API_BASE & RELAY_SECRET.")

    scenarios = [
        ("APEX_V5",    "0. Benchmark: APEX DEDICATED V5 (Bot Live Saat Ini)"),
        ("SCENARIO_1", "1. Skenario 1: 7 Petugas Siap Kerja Berdasarkan Cuaca Pasar"),
        ("SCENARIO_2", "2. Skenario 2: 7 Gerbang Voting 2 Arah + Best Gate TP/SL"),
    ]
    horizons = [d for d in [90, 180, 270, 360] if d <= MAX_DAYS]

    lines = [f"## 🏆 DUEL TAHAP 2: APEX V5 vs 7 PETUGAS vs 7 GERBANG (Top 7 | Full 2 -> 3 Slot @ `$30` | `10x`)"]
    final_stats = {}

    for mode, title in scenarios:
        lines.append(f"\n### {title}")
        lines.append("| Periode | Total Trade | Slot3 | WR | PF | Max SL | Max DD | Saldo Akhir | Growth |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for d in horizons:
            s_ms = end_ms - d * 24 * 3_600_000
            r = run_stage2_sim(data_map, specs, s_ms, sim_mode=mode)
            lines.append(
                f"| **{d} Hari** | {r['tot']} | {r['s3']} | **{r['wr']:.1f}%** | **{r['pf']:.2f}** | "
                f"{r['max_sl']}x | **-{r['max_dd']:.1f}%** | **${r['eq']:.2f}** | **{r['growth']:+.1f}%** |"
            )
            if d == horizons[-1]:
                final_stats[mode] = r["strat_stats"]

    lines.append(f"\n### 📋 Kontribusi Masing-Masing dari 7 Strategi ({horizons[-1]} Hari)")
    lines.append("| Strategi | Skenario 1: Petugas (Trd / WR / Net PnL) | Skenario 2: Gerbang Penentu TP/SL (Trd / WR / Net PnL) |")
    lines.append("| :--- | :---: | :---: |")
    for sid, label in STRATEGIES_7:
        s1 = final_stats.get("SCENARIO_1", {}).get(sid, {"n": 0, "tp": 0, "pnl": 0.0})
        s2 = final_stats.get("SCENARIO_2", {}).get(sid, {"n": 0, "tp": 0, "pnl": 0.0})
        wr1 = (s1["tp"] / s1["n"] * 100.0) if s1["n"] > 0 else 0.0
        wr2 = (s2["tp"] / s2["n"] * 100.0) if s2["n"] > 0 else 0.0
        lines.append(
            f"| **{label}** | `{s1['n']}x` ({wr1:.1f}% / `${s1['pnl']:+.2f}`) | `{s2['n']}x` ({wr2:.1f}% / `${s2['pnl']:+.2f}`) |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
