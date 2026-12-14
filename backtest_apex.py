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
# - Modal Awal   : \$14.50 | Full Slot: 2 Slot -> 3 Slot @ \$30.00 | Lev 10x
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
