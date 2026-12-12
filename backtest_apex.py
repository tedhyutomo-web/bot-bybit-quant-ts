import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# UJI DEDICATED SLOT: 1 SLOT 2-LAYER BB + 1 SLOT BOOSTER (MODAL $14.50 | 10x)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

# Top 7 Koin Terbaik 360 Hari + BTCUSDT khusus untuk Rem Crash BTC
TOP7_COINS = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
FETCH_COINS = TOP7_COINS + ["BTCUSDT"]

INITIAL_CAPITAL = 14.50
MIN_ORDER_USD = 5.0
LEVERAGE = 10

# ==============================================================================
# FETCH DATA BYBIT V5
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexDedicatedSlot/1.0"}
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
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode())
                raw = data.get("result", {}).get("list", []) if data.get("retCode") == 0 else []
        except Exception as e:
            print(f"⚠️ Gagal fetch {symbol} {interval_min}m: {e}")
            break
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
# INDIKATOR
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
    ag = wilder_rma(gains[1:], period)
    al = wilder_rma(losses[1:], period)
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
    return st_dir, st_val, atr

def precompute_coin(k1h, k4h):
    h, l, c, t = k1h["h"], k1h["l"], k1h["c"], k1h["t"]
    n = len(c)
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    adx = adx_series(h, l, c, 14)
    chop = chop_series(h, l, c, 14)
    er = er_series(c, 10)
    st_dir, st_val, _ = supertrend_series(h, l, c, 10, 3.0)

    mid_bb, std_bb, quant = [None] * n, [None] * n, [0.0] * n
    for i in range(19, n):
        win = c[i - 19:i + 1]
        m = sum(win) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win) / 20.0)
        quant[i] = (adx[i] * er[i]) / max(chop[i], 1.0) * 100.0

    # Indikator 4H (EMA200, ATR, BB Width untuk Squeeze Breakout 4H)
    c4, h4, l4 = k4h["c"], k4h["h"], k4h["l"]
    ema200_4h = ema_series(c4, 200)
    atr_4h = atr_series(h4, l4, c4, 14)
    bb_w4 = [0.0] * len(c4)
    for i in range(20, len(c4)):
        win = c4[i - 19:i + 1]
        m = sum(win) / 20.0
        s = math.sqrt(sum((x - m) ** 2 for x in win) / 20.0)
        bb_w4[i] = (4.0 * s) / m if m > 0 else 0.0

    return {
        "k1h": k1h, "k4h": k4h,
        "t1_idx": {ts: idx for idx, ts in enumerate(t)},
        "t4_idx": {ts: idx for idx, ts in enumerate(k4h["t"])},
        "ema200": ema200, "rsi": rsi, "atr": atr, "mid": mid_bb, "std": std_bb,
        "quant": quant, "st_dir": st_dir, "st_val": st_val,
        "ema200_4h": ema200_4h, "atr_4h": atr_4h, "bb_w4": bb_w4,
    }

# ==============================================================================
# SIMULATOR DEDICATED SLOT (1 SLOT M1 + 1 SLOT BOOSTER | HYBRID ANTI-MISS)
# ==============================================================================
def run_dedicated_sim(precomp, specs, start_ms, booster_mode="NONE", risk_m1=0.08, risk_m2=0.025, dd_brake=False):
    all_ts = sorted({ts for s in TOP7_COINS if s in precomp for ts in precomp[s]["k1h"]["t"] if ts >= start_ms})
    btc_pc = precomp.get("BTCUSDT")

    eq, peak, max_dd = INITIAL_CAPITAL, INITIAL_CAPITAL, 0.0
    max_sl, cur_sl = 0, 0
    open_m1, open_m2 = {}, {}
    trades_log = []

    max_m1_slots = 2 if booster_mode == "NONE" else 1
    max_m2_slots = 0 if booster_mode == "NONE" else 1

    def _size_order(sym, entry_px, sl_dist, risk_pct, dd_mult):
        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        margin_per_slot = (eq / 2.0) * 0.95
        coin_min_notional = max(sp["min_notional"], sp["min_qty"] * entry_px)
        max_notional = margin_per_slot * float(eff_lev)
        if max_notional < coin_min_notional:
            return None
        liq_dist = entry_px * (0.85 / float(eff_lev))
        eff_sl_dist = min(sl_dist, liq_dist)
        target_notional = (eq * risk_pct * dd_mult) / max(eff_sl_dist / entry_px, 0.005)
        notional = max(coin_min_notional, min(target_notional, max_notional))
        return eff_lev, eff_sl_dist, notional

    def _record_close(engine, sym, pnl_usd):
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
        trades_log.append({"engine": engine, "sym": sym, "status": status, "pnl_usd": pnl_usd})

    for ts in all_ts:
        # 1. KAWAL POSISI MESIN 1 (2-LAYER BB)
        for sym in list(open_m1.keys()):
            pc = precomp[sym]
            i = pc["t1_idx"].get(ts)
            if i is None:
                continue
            pos = open_m1[sym]
            h, l = pc["k1h"]["h"][i], pc["k1h"]["l"][i]
            mid, std = pc["mid"][i], pc["std"][i]
            if mid is None or std is None:
                continue
            is_long = pos["d"] == "LONG"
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
                used_margin = active_notional / float(pos["lev"])
                _record_close("M1", sym, max(-used_margin, pnl_usd))
                del open_m1[sym]

        # 2. KAWAL POSISI MESIN 2 (BOOSTER)
        for sym in list(open_m2.keys()):
            pc = precomp[sym]
            i = pc["t1_idx"].get(ts)
            if i is None:
                continue
            pos = open_m2[sym]
            h, l, c = pc["k1h"]["h"][i], pc["k1h"]["l"][i], pc["k1h"]["c"][i]
            is_long = pos["d"] == "LONG"
            hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
            hit_exit = False
            if booster_mode == "ST1H":
                hit_exit = (pc["st_dir"][i] == -1) if is_long else (pc["st_dir"][i] == 1)
            elif booster_mode == "SQUEEZE4H":
                i4 = pc["t4_idx"].get(ts)
                if i4 is not None and i4 >= 12:
                    lo10, hi10 = min(pc["k4h"]["l"][i4 - 10:i4]), max(pc["k4h"]["h"][i4 - 10:i4])
                    hit_exit = (pc["k4h"]["c"][i4] < lo10) if is_long else (pc["k4h"]["c"][i4] > hi10)

            if hit_sl or hit_exit:
                exit_px = pos["sl"] if hit_sl else c
                pnl_pct = ((exit_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - exit_px) / pos["e1"])
                pnl_usd = pos["notional"] * (pnl_pct - 0.0011)  # Taker masuk & keluar (konservatif)
                used_margin = pos["notional"] / float(pos["lev"])
                _record_close("M2", sym, max(-used_margin, pnl_usd))
                del open_m2[sym]

        cur_dd = (peak - eq) / peak if peak > 0 else 0.0
        dd_mult = 0.5 if (dd_brake and cur_dd >= 0.15) else 1.0

        # 3. SCAN SINYAL MESIN 1 (JIKA SLOT M1 KOSONG)
        if len(open_m1) < max_m1_slots:
            btc_crash, btc_pump = False, False
            if btc_pc:
                bi = btc_pc["t1_idx"].get(ts)
                if bi is not None and bi >= 4:
                    chg = (btc_pc["k1h"]["c"][bi] - btc_pc["k1h"]["c"][bi - 4]) / btc_pc["k1h"]["c"][bi - 4]
                    btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

            cands_m1 = []
            for sym in TOP7_COINS:
                if sym not in precomp or sym in open_m1 or sym in open_m2:
                    continue
                pc = precomp[sym]
                i = pc["t1_idx"].get(ts)
                if i is None or i < 205:
                    continue
                ema200, atr, mid, std = pc["ema200"][i], pc["atr"][i], pc["mid"][i], pc["std"][i]
                if any(x is None for x in (ema200, atr, mid, std)):
                    continue
                c_px, rsi_v = pc["k1h"]["c"][i], pc["rsi"][i]
                up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
                d = None
                if (not btc_crash) and c_px > ema200 and c_px < lo2 and rsi_v < 32.0:
                    d = "LONG"
                elif (not btc_pump) and c_px < ema200 and c_px > up2 and rsi_v > 68.0:
                    d = "SHORT"
                if d:
                    cands_m1.append((sym, d, c_px, max(atr * 3.0, c_px * 0.015), pc["quant"][i]))

            cands_m1.sort(key=lambda x: -x[4])
            for sym, d, c_px, sl_dist, _ in cands_m1:
                if len(open_m1) >= max_m1_slots:
                    break
                sized = _size_order(sym, c_px, sl_dist, risk_m1, dd_mult)
                if not sized:
                    continue
                lev, eff_sl, notional = sized
                sl_px = (c_px - eff_sl) if d == "LONG" else (c_px + eff_sl)
                open_m1[sym] = {"d": d, "e1": c_px, "avg": c_px, "sl": sl_px, "layers": 1, "notional": notional, "lev": lev}

        # 4. SCAN SINYAL MESIN 2 / BOOSTER (JIKA SLOT M2 KOSONG)
        if len(open_m2) < max_m2_slots:
            cands_m2 = []
            for sym in TOP7_COINS:
                if sym not in precomp or sym in open_m1 or sym in open_m2:
                    continue
                pc = precomp[sym]
                i = pc["t1_idx"].get(ts)
                if i is None or i < 205:
                    continue

                if booster_mode == "ST1H":
                    if pc["ema200"][i] is None or pc["st_val"][i] is None or pc["atr"][i] is None:
                        continue
                    i4 = bisect.bisect_right(pc["k4h"]["t"], ts) - 1
                    if i4 < 200 or pc["ema200_4h"][i4] is None:
                        continue
                    c_px = pc["k1h"]["c"][i]
                    mbull = pc["k4h"]["c"][i4] > pc["ema200_4h"][i4]
                    mbear = pc["k4h"]["c"][i4] < pc["ema200_4h"][i4]
                    d = None
                    if pc["st_dir"][i] == 1 and pc["st_dir"][i - 1] == -1 and c_px > pc["ema200"][i] and mbull:
                        d = "LONG"
                    elif pc["st_dir"][i] == -1 and pc["st_dir"][i - 1] == 1 and c_px < pc["ema200"][i] and mbear:
                        d = "SHORT"
                    if d:
                        sl_dist = max(abs(c_px - pc["st_val"][i]), pc["atr"][i] * 1.5, c_px * 0.01)
                        cands_m2.append((sym, d, c_px, sl_dist, pc["quant"][i]))

                elif booster_mode == "SQUEEZE4H":
                    i4 = pc["t4_idx"].get(ts)
                    if i4 is None or i4 < 205 or pc["ema200_4h"][i4] is None or pc["atr_4h"][i4] is None:
                        continue
                    avg_w = sum(pc["bb_w4"][i4 - 50:i4]) / 50.0
                    if not any(pc["bb_w4"][k] < avg_w * 0.85 for k in range(i4 - 5, i4)):
                        continue
                    c4 = pc["k4h"]["c"][i4]
                    hi20, lo20 = max(pc["k4h"]["h"][i4 - 20:i4]), min(pc["k4h"]["l"][i4 - 20:i4])
                    d = None
                    if c4 > hi20 and c4 > pc["ema200_4h"][i4]:
                        d = "LONG"
                    elif c4 < lo20 and c4 < pc["ema200_4h"][i4]:
                        d = "SHORT"
                    if d:
                        sl_dist = max(pc["atr_4h"][i4] * 2.0, c4 * 0.012)
                        cands_m2.append((sym, d, c4, sl_dist, pc["quant"][i]))

            cands_m2.sort(key=lambda x: -x[4])
            for sym, d, c_px, sl_dist, _ in cands_m2:
                if len(open_m2) >= max_m2_slots:
                    break
                sized = _size_order(sym, c_px, sl_dist, risk_m2, dd_mult)
                if not sized:
                    continue
                lev, eff_sl, notional = sized
                sl_px = (c_px - eff_sl) if d == "LONG" else (c_px + eff_sl)
                open_m2[sym] = {"d": d, "e1": c_px, "sl": sl_px, "notional": notional, "lev": lev}

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    m1_cnt = sum(1 for x in trades_log if x["engine"] == "M1")
    m2_cnt = sum(1 for x in trades_log if x["engine"] == "M2")
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else 0.0
    per_week = tot / max(1.0, DAYS / 7.0)
    growth = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0
    est_100 = "N/A"
    if eq > INITIAL_CAPITAL and DAYS > 0:
        cagr = (eq / INITIAL_CAPITAL) ** (365.0 / DAYS) - 1.0
        if cagr > 0:
            est_100 = f"{math.log(100.0 / INITIAL_CAPITAL) / math.log(1.0 + cagr) * 12:.1f} bln"

    return {
        "per_week": per_week, "m1": m1_cnt, "m2": m2_cnt, "wr": wr, "pf": pf,
        "max_sl": max_sl, "max_dd": max_dd, "final_eq": eq, "growth": growth, "est_100": est_100,
    }

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"⚡ UJI DEDICATED SLOT: 1 SLOT 2-LAYER BB + 1 SLOT BOOSTER ({DAYS} Hari | Modal ${INITIAL_CAPITAL:.2f})...")

    specs = fetch_instrument_specs()
    precomp = {}
    for sym in FETCH_COINS:
        print(f"  ⬇️ Mengambil data {sym} (4H & 1H)...")
        k4 = fetch_klines_range(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        k1 = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        if k4 and k1:
            precomp[sym] = precompute_coin(k1, k4)

    tests = [
        ("1. Baseline: 2 Slot 2-Layer BB (Risk 8%)",                      "NONE",      0.08, 0.0,   False),
        ("2. Dedicated: 1 Slot BB (8%) + 1 Slot ST-1H Aligned (2.5%)",    "ST1H",      0.08, 0.025, False),
        ("3. Dedicated: 1 Slot BB (8%) + 1 Slot ST-1H (2.5%) + DD Brake", "ST1H",      0.08, 0.025, True),
        ("4. Dedicated: 1 Slot BB (8%) + 1 Slot Squeeze 4H (3.0%)",       "SQUEEZE4H", 0.08, 0.03,  False),
        ("5. Dedicated: 1 Slot BB (8%) + 1 Slot Squeeze 4H (3%) + Brake", "SQUEEZE4H", 0.08, 0.03,  True),
    ]

    lines = [
        f"## ⚡ UJI DEDICATED SLOT: 1 SLOT BB + 1 SLOT BOOSTER ({DAYS} Hari | Top 7 Koin | Modal ${INITIAL_CAPITAL:.2f} | 10x)",
        "",
        "| Skenario | Trd/Mgg (M1/M2) | WR | PF | Max SL | Max DD | Saldo Akhir | Growth | Est. $100 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for label, bmode, rm1, rm2, brake in tests:
        s = run_dedicated_sim(precomp, specs, start_ms, booster_mode=bmode, risk_m1=rm1, risk_m2=rm2, dd_brake=brake)
        lines.append(
            f"| **{label}** | {s['per_week']:.1f}x ({s['m1']}/{s['m2']}) | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | {s['max_sl']}x | **-{s['max_dd']:.1f}%** | **${s['final_eq']:.2f}** | **{s['growth']:+.1f}%** | {s['est_100']} |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
