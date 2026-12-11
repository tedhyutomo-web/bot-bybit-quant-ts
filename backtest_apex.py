import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# KONFIGURASI BACKTEST: DUAL-ENGINE + SAKLAR REZIM ADX 4H (SIMULASI SALDO $13.7)
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_TAKER_PCT = 0.0010   # 0.10% pulang-pergi (konservatif)
INITIAL_CAPITAL = 13.70
RISK_M1_PCT = 0.03       # Mesin 1 (2-Layer BB 1H): 3.0% per trade
RISK_M2_PCT = 0.015      # Mesin 2 (Supertrend 4H): 1.5% per trade

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexDualEngineBacktest/1.0"}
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
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr = wilder_rma(tr_s, period)
    sm_p = wilder_rma(pdm_s, period)
    sm_m = wilder_rma(mdm_s, period)
    dx_vals, dx_idx = [], []
    for i, (tv, pv, mv) in enumerate(zip(sm_tr, sm_p, sm_m)):
        if tv is None or tv <= 1e-12:
            continue
        pdi = 100.0 * pv / tv
        mdi = 100.0 * mv / tv
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
        dx_idx.append(i + 1)
    adx_s = wilder_rma(dx_vals, period)
    for idx, val in zip(dx_idx, adx_s):
        if val is not None:
            adx_o[idx] = val
    return adx_o

def supertrend_series(h, l, c, period=10, mult=3.0):
    n = len(c)
    atr = atr_series(h, l, c, period)
    st_dir = [0] * n
    st_val = [None] * n
    upper = [0.0] * n
    lower = [0.0] * n

    for i in range(period, n):
        if atr[i] is None:
            continue
        hl2 = (h[i] + l[i]) / 2.0
        basic_u = hl2 + mult * atr[i]
        basic_l = hl2 - mult * atr[i]

        if i == period or st_val[i - 1] is None:
            upper[i], lower[i] = basic_u, basic_l
            st_dir[i] = 1 if c[i] >= hl2 else -1
            st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
            continue

        upper[i] = basic_u if (basic_u < upper[i - 1] or c[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = basic_l if (basic_l > lower[i - 1] or c[i - 1] < lower[i - 1]) else lower[i - 1]

        if st_dir[i - 1] == 1:
            st_dir[i] = -1 if c[i] < lower[i] else 1
        else:
            st_dir[i] = 1 if c[i] > upper[i] else -1
        st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
    return st_dir, st_val, atr

# ==============================================================================
# MESIN 1: 2-LAYER SCALED BB + REM CRASH BTC (1H)
# ==============================================================================
def run_m1_2layer_bb(k1h, k4h, adx4h, btc_1h, start_ms, adx_switch=None):
    h, l, c, t = k1h["h"], k1h["l"], k1h["c"], k1h["t"]
    t4 = k4h["t"]
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    btc_t_map = {ts: idx for idx, ts in enumerate(btc_1h["t"])} if btc_1h else {}
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or atr[i] is None:
            continue
        win = c[i - 19:i + 1]
        mid = sum(win) / 20.0
        std = math.sqrt(sum((x - mid) ** 2 for x in win) / 20.0)
        up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
        up3, lo3 = mid + 3.0 * std, mid - 3.0 * std

        if pos is None:
            # Saklar Rezim: Jika aktif, Mesin 1 hanya boleh jalan saat ADX 4H < adx_switch
            if adx_switch is not None:
                i4 = bisect.bisect_right(t4, t[i]) - 1
                if i4 < 30 or adx4h[i4] >= adx_switch:
                    continue

            btc_crash, btc_pump = False, False
            if btc_1h:
                bi = btc_t_map.get(t[i])
                if bi is not None and bi >= 4:
                    chg = (btc_1h["c"][bi] - btc_1h["c"][bi - 4]) / btc_1h["c"][bi - 4]
                    btc_crash = chg <= -0.025
                    btc_pump = chg >= 0.025

            if (not btc_crash) and c[i] > ema200[i] and c[i] < lo2 and rsi[i] < 32.0:
                sl_dist = max(atr[i] * 3.0, c[i] * 0.015)
                pos = {"d": "LONG", "e1": c[i], "avg": c[i], "sl": c[i] - sl_dist, "sl_dist": sl_dist, "layers": 1}
            elif (not btc_pump) and c[i] < ema200[i] and c[i] > up2 and rsi[i] > 68.0:
                sl_dist = max(atr[i] * 3.0, c[i] * 0.015)
                pos = {"d": "SHORT", "e1": c[i], "avg": c[i], "sl": c[i] + sl_dist, "sl_dist": sl_dist, "layers": 1}
        else:
            is_long = pos["d"] == "LONG"
            if pos["layers"] == 1:
                if is_long and l[i] <= lo3 and lo3 > pos["sl"]:
                    pos["avg"] = (pos["e1"] + lo3) / 2.0
                    pos["layers"] = 2
                elif (not is_long) and h[i] >= up3 and up3 < pos["sl"]:
                    pos["avg"] = (pos["e1"] + up3) / 2.0
                    pos["layers"] = 2

            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            hit_tp = (h[i] >= mid) if is_long else (l[i] <= mid)
            if hit_sl or hit_tp:
                exit_px = pos["sl"] if hit_sl else mid
                size_mult = 0.5 if pos["layers"] == 1 else 1.0
                raw_r = (((exit_px - pos["avg"]) / pos["sl_dist"]) if is_long else ((pos["avg"] - exit_px) / pos["sl_dist"])) * size_mult
                fee_r = ((FEE_TAKER_PCT * pos["avg"]) / pos["sl_dist"]) * size_mult
                net_r = raw_r - fee_r
                trades.append({"engine": "M1", "status": "TP" if net_r > 0 else "SL", "r": net_r, "risk_pct": RISK_M1_PCT, "t_out": t[i]})
                pos = None
    return trades

# ==============================================================================
# MESIN 2: SUPERTREND (10,3) + EMA200 (4H)
# ==============================================================================
def run_m2_supertrend_4h(k4h, adx4h, start_ms, adx_switch=None):
    h, l, c, t = k4h["h"], k4h["l"], k4h["c"], k4h["t"]
    ema200 = ema_series(c, 200)
    st_dir, st_val, atr = supertrend_series(h, l, c, 10, 3.0)
    trades = []
    pos = None

    for i in range(205, len(c)):
        if t[i] < start_ms or ema200[i] is None or st_val[i] is None or atr[i] is None:
            continue
        if pos is None:
            # Saklar Rezim: Jika aktif, Mesin 2 hanya boleh jalan saat ADX 4H >= adx_switch
            if adx_switch is not None and adx4h[i] < adx_switch:
                continue

            flip_bull = (st_dir[i] == 1 and st_dir[i - 1] == -1 and c[i] > ema200[i])
            flip_bear = (st_dir[i] == -1 and st_dir[i - 1] == 1 and c[i] < ema200[i])
            if flip_bull:
                risk = max(abs(c[i] - st_val[i]), atr[i] * 1.5, c[i] * 0.01)
                pos = {"d": "LONG", "entry": c[i], "sl": c[i] - risk, "risk": risk}
            elif flip_bear:
                risk = max(abs(st_val[i] - c[i]), atr[i] * 1.5, c[i] * 0.01)
                pos = {"d": "SHORT", "entry": c[i], "sl": c[i] + risk, "risk": risk}
        else:
            is_long = pos["d"] == "LONG"
            hit_sl = (l[i] <= pos["sl"]) if is_long else (h[i] >= pos["sl"])
            flip_exit = (st_dir[i] == -1) if is_long else (st_dir[i] == 1)
            if hit_sl or flip_exit:
                exit_px = pos["sl"] if hit_sl else c[i]
                raw_r = ((exit_px - pos["entry"]) / pos["risk"]) if is_long else ((pos["entry"] - exit_px) / pos["risk"])
                fee_r = (FEE_TAKER_PCT * pos["entry"]) / pos["risk"]
                net_r = raw_r - fee_r
                trades.append({"engine": "M2", "status": "TP" if net_r > 0 else "SL", "r": net_r, "risk_pct": RISK_M2_PCT, "t_out": t[i]})
                pos = None
    return trades

# ==============================================================================
# SIMULASI PORTOFOLIO & COMPOUNDING SALDO $13.70
# ==============================================================================
def simulate_portfolio(trades, days):
    ts = sorted(trades, key=lambda x: x["t_out"])
    eq = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    max_sl, cur_sl = 0, 0

    for x in ts:
        pnl_usd = eq * x["risk_pct"] * x["r"]
        eq = max(0.01, eq + pnl_usd)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0
        if dd > max_dd:
            max_dd = dd

        if x["status"] == "SL":
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
        else:
            cur_sl = 0

    tp = sum(1 for x in ts if x["status"] == "TP")
    sl = sum(1 for x in ts if x["status"] == "SL")
    decided = tp + sl
    wr = (tp / decided * 100.0) if decided > 0 else 0.0
    gw = sum(x["r"] * x["risk_pct"] for x in ts if x["r"] > 0)
    gl = abs(sum(x["r"] * x["risk_pct"] for x in ts if x["r"] < 0))
    pf = (gw / gl) if gl > 0 else 0.0
    per_week = len(ts) / max(1.0, days / 7.0)
    growth_pct = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0

    return {
        "per_week": per_week, "wr": wr, "pf": pf, "max_sl": max_sl,
        "max_dd": max_dd, "final_eq": eq, "growth": growth_pct,
        "m1_cnt": sum(1 for x in ts if x["engine"] == "M1"),
        "m2_cnt": sum(1 for x in ts if x["engine"] == "M2"),
    }

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"⚡ Memulai Simulasi Dual-Engine & Saklar ADX 4H ({DAYS} Hari | Modal ${INITIAL_CAPITAL:.2f})...")

    data_1h, data_4h, adx_4h_map = {}, {}, {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (4H & 1H)...")
        k4 = fetch_klines_range(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        k1 = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        if k4 and k1:
            data_4h[sym] = k4
            data_1h[sym] = k1
            adx_4h_map[sym] = adx_series(k4["h"], k4["l"], k4["c"], 14)

    btc_1h = data_1h.get("BTCUSDT")

    scenarios = [
        ("1. Dual-Engine TANPA Saklar (M1 & M2 Bebas)",    None),
        ("2. Dual-Engine Saklar ADX 4H = 20 (<20 M1, >=20 M2)", 20.0),
        ("3. Dual-Engine Saklar ADX 4H = 25 (<25 M1, >=25 M2)", 25.0),
    ]

    lines = [
        f"## ⚡ SIMULASI DUAL-ENGINE + SAKLAR ADX 4H ({DAYS} Hari | {len(data_1h)} Koin | Modal ${INITIAL_CAPITAL:.2f})",
        "",
        "| Skenario | Trade/Mgg (M1/M2) | WR | PF | Max SL | Max DD | Saldo Akhir | Growth |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for label, sw in scenarios:
        all_t = []
        for sym in data_1h:
            all_t.extend(run_m1_2layer_bb(data_1h[sym], data_4h[sym], adx_4h_map[sym], btc_1h, start_ms, adx_switch=sw))
            all_t.extend(run_m2_supertrend_4h(data_4h[sym], adx_4h_map[sym], start_ms, adx_switch=sw))
        s = simulate_portfolio(all_t, DAYS)
        lines.append(
            f"| **{label}** | {s['per_week']:.1f}x ({s['m1_cnt']}/{s['m2_cnt']}) | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | {s['max_sl']}x | **-{s['max_dd']:.1f}%** | **${s['final_eq']:.2f}** | **{s['growth']:+.1f}%** |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
