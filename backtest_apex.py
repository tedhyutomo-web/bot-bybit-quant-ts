import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# BACKTEST PENYISIHAN 6 KANDIDAT STRATEGI BARU (1H & 4H) + 3 BENCHMARK
# ==============================================================================
# - Pool Koin    : Top 7 (NEAR, ETH, SUI, XRP, BNB, LINK, AVAX) + BTC Filter
# - Modal Awal   : $14.50 | Full Slot: 2 Slot -> 3 Slot @ $30.00 | Lev 10x
# - Risk / Trade : 3.0% (8.0% khusus benchmark 2-Layer BB) | Auto DD Brake 15%
# - Horizon Uji  : 90, 180, dan 360 Hari (Kriteria Lolos: 360H > 0% & PF >= 1.10)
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

# ==============================================================================
# 1. FETCH DATA BYBIT V5 VIA RELAY
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexCandidateTest/1.0"}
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

def macd_series(c, fast=12, slow=26, sig=9):
    n = len(c)
    ef = ema_series(c, fast)
    es = ema_series(c, slow)
    macd = [None] * n
    valid_vals, valid_idx = [], []
    for i in range(n):
        if ef[i] is not None and es[i] is not None:
            m = ef[i] - es[i]
            macd[i] = m
            valid_vals.append(m)
            valid_idx.append(i)
    sig_raw = ema_series(valid_vals, sig)
    signal = [None] * n
    for idx, val in zip(valid_idx, sig_raw):
        signal[idx] = val
    return macd, signal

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
    macd, macd_sig = macd_series(c, 12, 26, 9)

    mid_bb, std_bb, quant = [None] * n, [None] * n, [0.0] * n
    mean50, z50 = [None] * n, [None] * n
    hh20_prev, ll20_prev = [None] * n, [None] * n

    for i in range(19, n):
        win20 = c[i - 19:i + 1]
        m = sum(win20) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win20) / 20.0)
        quant[i] = (adx[i] * er[i]) / max(chop[i], 1.0) * 100.0
        if i >= 20:
            hh20_prev[i] = max(h[i - 20:i])
            ll20_prev[i] = min(l[i - 20:i])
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
        "rsi": rsi, "atr": atr, "adx": adx, "quant": quant,
        "mid_bb": mid_bb, "std_bb": std_bb,
        "st_dir": st_dir, "st_val": st_val,
        "macd": macd, "macd_sig": macd_sig,
        "mean50": mean50, "z50": z50,
        "hh20_prev": hh20_prev, "ll20_prev": ll20_prev,
    }

# ==============================================================================
# 3. SIMULATOR APPLE-TO-APPLE (FULL 2 SLOT -> 3 SLOT @ $30 | TOP 7 | 10X)
# ==============================================================================
def run_strategy_sim(data_map, specs, start_ms, strat_id, tf="1H"):
    all_ts = sorted({ts for s in COINS_7 if s in data_map for ts in data_map[s][tf]["t"] if ts >= start_ms})
    btc_tf = data_map["BTCUSDT"][tf] if "BTCUSDT" in data_map else None
    btc_lb = 4 if tf == "1H" else 1

    eq, peak, max_dd = INITIAL_CAPITAL, INITIAL_CAPITAL, 0.0
    max_sl, cur_sl = 0, 0
    slot3_triggered = False
    open_pos = {}
    trades_log = []

    def _size_order(sym, entry_px, sl_dist, risk_pct, dd_mult, total_slots):
        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        margin_per_slot = (eq / float(total_slots)) * 0.95
        coin_min_notional = max(sp["min_notional"], sp["min_qty"] * entry_px)
        max_notional = margin_per_slot * float(eff_lev)
        if max_notional < coin_min_notional:
            return None
        liq_dist = entry_px * (0.85 / float(eff_lev))
        eff_sl = min(sl_dist, liq_dist)
        target_notional = (eq * risk_pct * dd_mult) / max(eff_sl / entry_px, 0.005)
        notional = max(coin_min_notional, min(target_notional, max_notional))
        return eff_lev, eff_sl, notional

    def _record_close(pnl_usd):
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
        trades_log.append({"status": status, "pnl_usd": pnl_usd})

    for ts in all_ts:
        # 1. KELOLA POSISI TERBUKA
        for sym in list(open_pos.keys()):
            d = data_map[sym][tf]
            i = d["t_idx"].get(ts)
            if i is None:
                continue
            pos = open_pos[sym]
            h, l, c = d["h"][i], d["l"][i], d["c"][i]
            is_long = pos["d"] == "LONG"

            # --- A. BENCHMARK 2-LAYER BB ---
            if strat_id == "BB_2LAYER":
                mid, std = d["mid_bb"][i], d["std_bb"][i]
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
                    _record_close(max(-(active_notional / pos["lev"]), pnl_usd))
                    del open_pos[sym]
                continue

            # --- B. KELOLA SL / TP / TRAILING / DYNAMIC EXIT ---
            hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
            exit_px, exit_fee = None, 0.00055

            if hit_sl:
                exit_px = pos["sl"]
            elif strat_id == "SUPERTREND":
                if (is_long and d["st_dir"][i] == -1) or ((not is_long) and d["st_dir"][i] == 1):
                    exit_px = c
            elif strat_id in ("EMA_PULLBACK", "RSI_RECLAIM"):
                if (is_long and h >= pos["tp"]) or ((not is_long) and l <= pos["tp"]):
                    exit_px, exit_fee = pos["tp"], 0.0002
            elif strat_id == "KELTNER_BO":
                e20 = d["ema20"][i]
                if e20 is not None and ((is_long and c < e20) or ((not is_long) and c > e20)):
                    exit_px = c
            elif strat_id == "MACD_CROSS":
                m_v, s_v = d["macd"][i], d["macd_sig"][i]
                if m_v is not None and s_v is not None:
                    if (is_long and m_v < s_v) or ((not is_long) and m_v > s_v):
                        exit_px = c
            elif strat_id == "ZSCORE_REV":
                m50 = d["mean50"][i]
                if m50 is not None and ((is_long and h >= m50) or ((not is_long) and l <= m50)):
                    exit_px, exit_fee = m50, 0.0002
            elif strat_id == "ADX_ATR_BO":
                atr_v = d["atr"][i]
                if atr_v is not None:
                    if is_long:
                        pos["peak_px"] = max(pos["peak_px"], h)
                        pos["sl"] = max(pos["sl"], pos["peak_px"] - 2.5 * atr_v)
                    else:
                        pos["peak_px"] = min(pos["peak_px"], l)
                        pos["sl"] = min(pos["sl"], pos["peak_px"] + 2.5 * atr_v)

            if exit_px is not None:
                pnl_pct = ((exit_px - pos["e1"]) / pos["e1"]) if is_long else ((pos["e1"] - exit_px) / pos["e1"])
                pnl_usd = pos["notional"] * (pnl_pct - 0.00055 - exit_fee)
                _record_close(max(-(pos["notional"] / pos["lev"]), pnl_usd))
                del open_pos[sym]

        # 2. CEK KAPASITAS SLOT DINAMIS (2 SLOT -> 3 SLOT @ $30) & AUTO DD BRAKE
        max_slots = 3 if eq >= SLOT_3_THRESHOLD else 2
        if max_slots == 3:
            slot3_triggered = True
        if len(open_pos) >= max_slots or eq < 2.0:
            continue

        cur_dd = (peak - eq) / peak if peak > 0 else 0.0
        dd_mult = 0.5 if cur_dd >= 0.15 else 1.0

        btc_crash, btc_pump = False, False
        if btc_tf:
            bi = btc_tf["t_idx"].get(ts)
            if bi is not None and bi >= btc_lb:
                chg = (btc_tf["c"][bi] - btc_tf["c"][bi - btc_lb]) / btc_tf["c"][bi - btc_lb]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

        # 3. SCAN KANDIDAT SINYAL
        cands = []
        for sym in COINS_7:
            if sym not in data_map or sym in open_pos:
                continue
            d = data_map[sym][tf]
            i = d["t_idx"].get(ts)
            if i is None or i < 205:
                continue

            o_px, h_px, l_px, c_px = d["o"][i], d["h"][i], d["l"][i], d["c"][i]
            e20, e50, e200 = d["ema20"][i], d["ema50"][i], d["ema200"][i]
            atr, adx, rsi = d["atr"][i], d["adx"][i], d["rsi"][i]
            if any(x is None for x in (e20, e50, e200, atr)):
                continue

            # Filter makro 4H tertutup (khusus saat main di 1H)
            mbull, mbear = True, True
            if tf == "1H":
                d4 = data_map[sym]["4H"]
                i4 = bisect.bisect_right(d4["t"], ts - 10_800_000) - 1
                if i4 < 200 or d4["ema200"][i4] is None:
                    continue
                mbull = d4["c"][i4] > d4["ema200"][i4]
                mbear = d4["c"][i4] < d4["ema200"][i4]

            direction, sl_dist, tp_rr = None, None, None

            if strat_id == "BB_2LAYER":
                mid, std = d["mid_bb"][i], d["std_bb"][i]
                if mid is not None and std is not None:
                    up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
                    if (not btc_crash) and c_px > e200 and c_px < lo2 and rsi < 32.0:
                        direction, sl_dist = "LONG", max(atr * 3.0, c_px * 0.015)
                    elif (not btc_pump) and c_px < e200 and c_px > up2 and rsi > 68.0:
                        direction, sl_dist = "SHORT", max(atr * 3.0, c_px * 0.015)

            elif strat_id == "SUPERTREND":
                stv = d["st_val"][i]
                if stv is not None:
                    if d["st_dir"][i] == 1 and d["st_dir"][i - 1] == -1 and c_px > e200 and mbull:
                        direction, sl_dist = "LONG", max(abs(c_px - stv), atr * 1.5, c_px * 0.01)
                    elif d["st_dir"][i] == -1 and d["st_dir"][i - 1] == 1 and c_px < e200 and mbear:
                        direction, sl_dist = "SHORT", max(abs(c_px - stv), atr * 1.5, c_px * 0.01)

            elif strat_id == "EMA_PULLBACK":
                if adx > 22.0:
                    if e20 > e50 > e200 and mbull and l_px <= e20 and c_px > e20 and c_px > o_px:
                        direction, sl_dist, tp_rr = "LONG", max(atr * 2.0, c_px * 0.012), 2.5
                    elif e20 < e50 < e200 and mbear and h_px >= e20 and c_px < e20 and c_px < o_px:
                        direction, sl_dist, tp_rr = "SHORT", max(atr * 2.0, c_px * 0.012), 2.5

            elif strat_id == "KELTNER_BO":
                e20_p, atr_p = d["ema20"][i - 1], d["atr"][i - 1]
                if e20_p is not None and atr_p is not None:
                    kc_u, kc_l = e20 + 2.0 * atr, e20 - 2.0 * atr
                    kc_up, kc_lp = e20_p + 2.0 * atr_p, e20_p - 2.0 * atr_p
                    if c_px > kc_u and d["c"][i - 1] <= kc_up and c_px > e200 and mbull:
                        direction, sl_dist = "LONG", max(atr * 2.0, c_px * 0.012)
                    elif c_px < kc_l and d["c"][i - 1] >= kc_lp and c_px < e200 and mbear:
                        direction, sl_dist = "SHORT", max(atr * 2.0, c_px * 0.012)

            elif strat_id == "MACD_CROSS":
                m_now, s_now = d["macd"][i], d["macd_sig"][i]
                m_prv, s_prv = d["macd"][i - 1], d["macd_sig"][i - 1]
                if None not in (m_now, s_now, m_prv, s_prv) and adx > 18.0:
                    if m_now > s_now and m_prv <= s_prv and c_px > e200 and mbull:
                        direction, sl_dist = "LONG", max(atr * 2.0, c_px * 0.012)
                    elif m_now < s_now and m_prv >= s_prv and c_px < e200 and mbear:
                        direction, sl_dist = "SHORT", max(atr * 2.0, c_px * 0.012)

            elif strat_id == "RSI_RECLAIM":
                rsi_p = d["rsi"][i - 1]
                if (not btc_crash) and rsi_p < 35.0 and rsi >= 35.0 and c_px > e200:
                    direction, sl_dist, tp_rr = "LONG", max(atr * 2.5, c_px * 0.015), 2.0
                elif (not btc_pump) and rsi_p > 65.0 and rsi <= 65.0 and c_px < e200:
                    direction, sl_dist, tp_rr = "SHORT", max(atr * 2.5, c_px * 0.015), 2.0

            elif strat_id == "ZSCORE_REV":
                z_v = d["z50"][i]
                if z_v is not None:
                    if (not btc_crash) and z_v < -2.0 and c_px > e200:
                        direction, sl_dist = "LONG", max(atr * 3.0, c_px * 0.015)
                    elif (not btc_pump) and z_v > 2.0 and c_px < e200:
                        direction, sl_dist = "SHORT", max(atr * 3.0, c_px * 0.015)

            elif strat_id == "ADX_ATR_BO":
                hh, ll = d["hh20_prev"][i], d["ll20_prev"][i]
                if hh is not None and ll is not None and adx > 20.0 and adx > d["adx"][i - 1]:
                    if c_px > hh and c_px > e200 and mbull:
                        direction, sl_dist = "LONG", max(atr * 2.5, c_px * 0.015)
                    elif c_px < ll and c_px < e200 and mbear:
                        direction, sl_dist = "SHORT", max(atr * 2.5, c_px * 0.015)

            if direction:
                cands.append((d["quant"][i], sym, direction, c_px, sl_dist, tp_rr))

        # 4. EKSEKUSI KANDIDAT QUANT TERTINGGI HINGGA KAPASITAS SLOT PENUH
        if cands:
            cands.sort(key=lambda x: -x[0])
            risk_pct = 0.08 if strat_id == "BB_2LAYER" else 0.03
            for _, sym, direction, c_px, sl_dist, tp_rr in cands:
                if len(open_pos) >= max_slots:
                    break
                sized = _size_order(sym, c_px, sl_dist, risk_pct, dd_mult, max_slots)
                if not sized:
                    continue
                lev, eff_sl, notional = sized
                sl_px = (c_px - eff_sl) if direction == "LONG" else (c_px + eff_sl)
                tp_px = None
                if tp_rr is not None:
                    tp_px = (c_px + eff_sl * tp_rr) if direction == "LONG" else (c_px - eff_sl * tp_rr)
                open_pos[sym] = {
                    "d": direction, "e1": c_px, "avg": c_px, "sl": sl_px, "tp": tp_px,
                    "peak_px": c_px, "layers": 1, "notional": notional, "lev": lev
                }

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else 0.0
    growth = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0
    return {
        "tot": tot, "wr": wr, "pf": pf, "max_sl": max_sl,
        "max_dd": max_dd, "eq": eq, "growth": growth,
        "s3": "YA" if slot3_triggered else "TIDAK",
    }

# ==============================================================================
# 4. EKSEKUSI & LAPORAN RINGKAS KE GITHUB SUMMARY
# ==============================================================================
def main():
    end_ms = int(time.time() * 1000)
    max_start_ms = end_ms - MAX_DAYS * 24 * 3_600_000
    print(f"🏁 AUDIT 6 KANDIDAT STRATEGI BARU (1H & 4H) + 3 BENCHMARK (Top 7 | Full 2 -> 3 Slot @ $30 | 10x)...")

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

    benchmarks = [
        ("BB_2LAYER",  "1H", "Benchmark 1: 2-Layer BB (1H — Full Slot)"),
        ("SUPERTREND", "1H", "Benchmark 2: Supertrend 1H Aligned 4H (Full Slot)"),
        ("SUPERTREND", "4H", "Benchmark 3: Supertrend 4H Makro (Full Slot)"),
    ]
    candidates = [
        ("EMA_PULLBACK", "1. EMA Trend Pullback"),
        ("KELTNER_BO",   "2. Keltner Channel Breakout"),
        ("MACD_CROSS",   "3. MACD Momentum Cross"),
        ("RSI_RECLAIM",  "4. RSI Reclaim Confirmation"),
        ("ZSCORE_REV",   "5. Z-Score Swing Reversion"),
        ("ADX_ATR_BO",   "6. ADX-Filtered ATR Breakout"),
    ]

    s90 = end_ms - 90 * 24 * 3_600_000
    s180 = end_ms - 180 * 24 * 3_600_000
    s360 = end_ms - MAX_DAYS * 24 * 3_600_000

    def _eval_row(sid, tf, label):
        r90 = run_strategy_sim(data_map, specs, s90, sid, tf)
        r180 = run_strategy_sim(data_map, specs, s180, sid, tf)
        r360 = run_strategy_sim(data_map, specs, s360, sid, tf)
        lolos = (r360["growth"] > 0.0) and (r360["pf"] >= 1.10) and (r360["tot"] >= 15)
        badge = "✅ LOLOS" if lolos else "❌ GUGUR"
        row = (
            f"| **{label}** | {r360['tot']} | {r360['s3']} | {r360['wr']:.1f}% | **{r360['pf']:.2f}** | "
            f"{r360['max_sl']}x | -{r360['max_dd']:.1f}% | {r90['growth']:+.1f}% | "
            f"{r180['growth']:+.1f}% | **${r360['eq']:.2f} ({r360['growth']:+.1f}%)** | {badge} |"
        )
        return row, lolos, r360

    header = (
        "| Strategi | Trd 360H | Slot3 | WR | PF | Max SL | Max DD | 90H | 180H | 360H (Saldo/Growth) | Status |\n"
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    )

    lines = [f"## 🧪 AUDIT PENYISIHAN KANDIDAT BARU: 1H vs 4H (Top 7 | Full 2 -> 3 Slot @ `$30` | Modal `${INITIAL_CAPITAL:.2f}` | `10x`)"]
    winners = []

    lines.append("\n### A. Benchmark 3 Strategi Terbukti (Pembanding)")
    lines.append(header)
    for sid, tf, lbl in benchmarks:
        row, lolos, r360 = _eval_row(sid, tf, lbl)
        lines.append(row)

    lines.append("\n### B. 6 Kandidat Baru — Timeframe `1H` (Aligned Makro 4H)")
    lines.append(header)
    for sid, lbl in candidates:
        row, lolos, r360 = _eval_row(sid, "1H", f"{lbl} (`1H`)")
        lines.append(row)
        if lolos:
            winners.append((f"{lbl} (`1H`)", r360))

    lines.append("\n### C. 6 Kandidat Baru — Timeframe `4H`")
    lines.append(header)
    for sid, lbl in candidates:
        row, lolos, r360 = _eval_row(sid, "4H", f"{lbl} (`4H`)")
        lines.append(row)
        if lolos:
            winners.append((f"{lbl} (`4H`)", r360))

    lines.append("\n### 🏆 Rekap Kandidat Baru yang Lolos 1 Tahun (`Growth > 0%`, `PF >= 1.10`, `>= 15 Trade`)")
    if winners:
        winners.sort(key=lambda x: -x[1]["growth"])
        for idx, (name, r) in enumerate(winners, 1):
            lines.append(f"{idx}. **{name}** — Growth `{r['growth']:+.1f}%` (`${r['eq']:.2f}`), WR `{r['wr']:.1f}%`, PF `{r['pf']:.2f}`, Max DD `-{r['max_dd']:.1f}%`, Slot3: `{r['s3']}`")
    else:
        lines.append("- Belum ada kandidat baru yang memenuhi kriteria ketat 1 tahun.")

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
