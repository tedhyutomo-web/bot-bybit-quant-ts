import os
import time
import math
import json
import bisect
import urllib.parse
import urllib.request

# ==============================================================================
# UJI FINAL REALISTIS: MAX SLOT 2 | MODAL $14.50 | FULL QUANT vs KASTA VIP
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_TAKER_PCT = 0.0010   # 0.10% pulang-pergi (konservatif)
INITIAL_CAPITAL = 14.50
MAX_SLOTS = 2

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexFinalBacktest/1.0"}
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
# INDIKATOR KUANTITATIF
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
        basic_u, basic_l = hl2 + mult * atr[i], hl2 - mult * atr[i]
        if i == period or st_val[i - 1] is None:
            upper[i], lower[i] = basic_u, basic_l
            st_dir[i] = 1 if c[i] >= hl2 else -1
            st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
            continue
        upper[i] = basic_u if (basic_u < upper[i - 1] or c[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = basic_l if (basic_l > lower[i - 1] or c[i - 1] < lower[i - 1]) else lower[i - 1]
        st_dir[i] = (-1 if c[i] < lower[i] else 1) if st_dir[i - 1] == 1 else (1 if c[i] > upper[i] else -1)
        st_val[i] = lower[i] if st_dir[i] == 1 else upper[i]
    return st_dir, st_val, atr

# ==============================================================================
# PRA-HITUNG SEMUA INDIKATOR PER KOIN
# ==============================================================================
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
    ema200_4h = ema_series(k4h["c"], 200)

    mid_bb, std_bb, quant = [None] * n, [None] * n, [0.0] * n
    for i in range(19, n):
        win = c[i - 19:i + 1]
        m = sum(win) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win) / 20.0)
        quant[i] = (adx[i] * er[i]) / max(chop[i], 1.0) * 100.0

    return {
        "k1h": k1h, "k4h": k4h, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "ema200": ema200, "rsi": rsi, "atr": atr, "mid": mid_bb, "std": std_bb,
        "quant": quant, "st_dir": st_dir, "st_val": st_val, "ema200_4h": ema200_4h,
    }

# ==============================================================================
# SIMULATOR KRONOLOGIS EVENT-DRIVEN (MAX SLOT 2 | MODAL $14.50)
# ==============================================================================
def run_event_simulation(precomp, start_ms, mode="COMBO", use_vip=False, dd_brake=True):
    # Kumpulkan semua timestamp 1H secara kronologis
    all_ts = sorted({ts for pc in precomp.values() for ts in pc["k1h"]["t"] if ts >= start_ms})
    btc_pc = precomp.get("BTCUSDT")

    eq = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    max_sl, cur_sl = 0, 0

    open_pos = {}   # symbol -> dict posisi aktif
    coin_stats = {} # symbol -> {"wins": 0, "losses": 0, "net_pnl": 0.0}
    trades_log = []

    def is_vip(sym):
        st = coin_stats.get(sym)
        if not st:
            return False
        tot = st["wins"] + st["losses"]
        wr = (st["wins"] / tot * 100.0) if tot > 0 else 0.0
        return (st["wins"] - st["losses"] >= 3) and (wr >= 70.0) and (st["net_pnl"] > 0.0)

    for ts in all_ts:
        # 1. KAWAL POSISI AKTIF (CEK LAYER 2, SL, TP, EXIT SUPERTREND)
        for sym in list(open_pos.keys()):
            pc = precomp[sym]
            i = pc["t_idx"].get(ts)
            if i is None:
                continue
            pos = open_pos[sym]
            h, l, c = pc["k1h"]["h"][i], pc["k1h"]["l"][i], pc["k1h"]["c"][i]
            is_long = pos["d"] == "LONG"
            closed, exit_px = False, None

            if pos["engine"] == "M1":
                mid, std = pc["mid"][i], pc["std"][i]
                if mid is not None and std is not None:
                    up3, lo3 = mid + 3.0 * std, mid - 3.0 * std
                    if pos["layers"] == 1:
                        if is_long and l <= lo3 and lo3 > pos["sl"]:
                            pos["avg"] = (pos["e1"] + lo3) / 2.0
                            pos["layers"] = 2
                        elif (not is_long) and h >= up3 and up3 < pos["sl"]:
                            pos["avg"] = (pos["e1"] + up3) / 2.0
                            pos["layers"] = 2
                    hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
                    hit_tp = (h >= mid) if is_long else (l <= mid)
                    if hit_sl or hit_tp:
                        closed, exit_px = True, (pos["sl"] if hit_sl else mid)
            else:
                # Mesin 2 (Supertrend 1H)
                hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
                flip_exit = (pc["st_dir"][i] == -1) if is_long else (pc["st_dir"][i] == 1)
                if hit_sl or flip_exit:
                    closed, exit_px = True, (pos["sl"] if hit_sl else c)

            if closed:
                size_mult = (0.5 if pos["layers"] == 1 else 1.0) if pos["engine"] == "M1" else 1.0
                raw_r = (((exit_px - pos["avg"]) / pos["risk"]) if is_long else ((pos["avg"] - exit_px) / pos["risk"])) * size_mult
                fee_r = ((FEE_TAKER_PCT * pos["avg"]) / pos["risk"]) * size_mult
                net_r = raw_r - fee_r

                pnl_usd = pos["risk_usd"] * net_r
                eq = max(0.01, eq + pnl_usd)
                if eq > peak:
                    peak = eq
                dd = (peak - eq) / peak * 100.0
                if dd > max_dd:
                    max_dd = dd

                status = "TP" if net_r > 0 else "SL"
                if status == "SL":
                    cur_sl += 1
                    if cur_sl > max_sl:
                        max_sl = cur_sl
                else:
                    cur_sl = 0

                cs = coin_stats.setdefault(sym, {"wins": 0, "losses": 0, "net_pnl": 0.0})
                cs["net_pnl"] += pnl_usd
                if status == "TP": cs["wins"] += 1
                else: cs["losses"] += 1

                hold_h = (ts - pos["t_in"]) / 3_600_000.0
                trades_log.append({"engine": pos["engine"], "status": status, "pnl_usd": pnl_usd, "hold_h": hold_h})
                del open_pos[sym]

        # 2. SCAN SINYAL BARU JIKA SLOT MASIH TERSEDIA (< MAX_SLOTS)
        if len(open_pos) >= MAX_SLOTS:
            continue

        # Cek Rem Crash/Pump BTC 4 Jam (>= 2.5%)
        btc_crash, btc_pump = False, False
        if btc_pc:
            bi = btc_pc["t_idx"].get(ts)
            if bi is not None and bi >= 4:
                chg = (btc_pc["k1h"]["c"][bi] - btc_pc["k1h"]["c"][bi - 4]) / btc_pc["k1h"]["c"][bi - 4]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

        candidates = []
        for sym, pc in precomp.items():
            if sym in open_pos:
                continue
            i = pc["t_idx"].get(ts)
            if i is None or i < 205:
                continue
            ema200, atr, mid, std = pc["ema200"][i], pc["atr"][i], pc["mid"][i], pc["std"][i]
            if any(x is None for x in (ema200, atr, mid, std)):
                continue

            c_px = pc["k1h"]["c"][i]
            rsi_v = pc["rsi"][i]
            q_pow = pc["quant"][i]

            # Cek Sinyal Mesin 1 (2-Layer BB + Rem Crash BTC)
            up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
            m1_dir = None
            if (not btc_crash) and c_px > ema200 and c_px < lo2 and rsi_v < 32.0:
                m1_dir = "LONG"
            elif (not btc_pump) and c_px < ema200 and c_px > up2 and rsi_v > 68.0:
                m1_dir = "SHORT"

            if m1_dir:
                sl_dist = max(atr * 3.0, c_px * 0.015)
                candidates.append({
                    "sym": sym, "engine": "M1", "d": m1_dir, "entry": c_px,
                    "sl": (c_px - sl_dist) if m1_dir == "LONG" else (c_px + sl_dist),
                    "risk": sl_dist, "risk_pct": 0.04 if mode == "M1_ONLY" else 0.035,
                    "quant": q_pow, "vip": is_vip(sym),
                })
                continue

            # Cek Sinyal Mesin 2 (Supertrend 1H Aligned 4H) jika mode COMBO
            if mode == "COMBO" and pc["st_val"][i] is not None:
                i4 = bisect.bisect_right(pc["k4h"]["t"], ts) - 1
                if i4 >= 200 and pc["ema200_4h"][i4] is not None:
                    c4 = pc["k4h"]["c"][i4]
                    macro_bull = c4 > pc["ema200_4h"][i4]
                    macro_bear = c4 < pc["ema200_4h"][i4]
                    st_d, st_prev = pc["st_dir"][i], pc["st_dir"][i - 1]
                    m2_dir = None
                    if st_d == 1 and st_prev == -1 and c_px > ema200 and macro_bull:
                        m2_dir = "LONG"
                    elif st_d == -1 and st_prev == 1 and c_px < ema200 and macro_bear:
                        m2_dir = "SHORT"

                    if m2_dir:
                        sl_dist = max(abs(c_px - pc["st_val"][i]), atr * 1.5, c_px * 0.01)
                        candidates.append({
                            "sym": sym, "engine": "M2", "d": m2_dir, "entry": c_px,
                            "sl": (c_px - sl_dist) if m2_dir == "LONG" else (c_px + sl_dist),
                            "risk": sl_dist, "risk_pct": 0.015,
                            "quant": q_pow, "vip": is_vip(sym),
                        })

        if not candidates:
            continue

        # Urutkan antrean entry: VIP + Quant vs Full Quant
        if use_vip:
            candidates.sort(key=lambda x: (0 if x["vip"] else 1, -x["quant"]))
        else:
            candidates.sort(key=lambda x: -x["quant"])

        # Isi slot yang kosong (maks 2 posisi bersamaan)
        cur_dd = (peak - eq) / peak if peak > 0 else 0.0
        dd_mult = 0.5 if (dd_brake and cur_dd >= 0.10) else 1.0

        for cand in candidates:
            if len(open_pos) >= MAX_SLOTS:
                break
            open_pos[cand["sym"]] = {
                "engine": cand["engine"], "d": cand["d"], "e1": cand["entry"], "avg": cand["entry"],
                "sl": cand["sl"], "risk": cand["risk"], "layers": 1,
                "risk_usd": eq * cand["risk_pct"] * dd_mult, "t_in": ts,
            }

    # Rekap Metrik Lengkap
    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
    wr = (tp / tot * 100.0) if tot > 0 else 0.0
    gw = sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] > 0)
    gl = abs(sum(x["pnl_usd"] for x in trades_log if x["pnl_usd"] < 0))
    pf = (gw / gl) if gl > 0 else 0.0
    per_week = tot / max(1.0, DAYS / 7.0)
    avg_hold = (sum(x["hold_h"] for x in trades_log) / tot) if tot > 0 else 0.0
    growth = (eq - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100.0

    # Estimasi waktu tembus $100 (berdasarkan laju compounding aktual)
    est_100 = "N/A"
    if eq > INITIAL_CAPITAL and DAYS > 0:
        years_elapsed = DAYS / 365.0
        cagr = (eq / INITIAL_CAPITAL) ** (1.0 / years_elapsed) - 1.0
        if cagr > 0:
            yrs_to_100 = math.log(100.0 / INITIAL_CAPITAL) / math.log(1.0 + cagr)
            est_100 = f"{yrs_to_100 * 12:.1f} bln"

    return {
        "tot": tot, "per_week": per_week, "avg_hold": avg_hold, "wr": wr, "pf": pf,
        "max_sl": max_sl, "max_dd": max_dd, "final_eq": eq, "growth": growth,
        "est_100": est_100, "vip_cnt": sum(1 for s in precomp if is_vip(s)),
    }

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"🏁 UJI FINAL REALISTIS ({DAYS} Hari | Max Slot {MAX_SLOTS} | Modal ${INITIAL_CAPITAL:.2f})...")

    precomp = {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (4H & 1H)...")
        k4 = fetch_klines_range(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        k1 = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        if k4 and k1:
            precomp[sym] = precompute_coin(k1, k4)

    tests = [
        ("1. Standalone 2-Layer BB (4%) — Full Quant",               "M1_ONLY", False, False),
        ("2. Standalone 2-Layer BB (4%) — Kasta VIP + Quant",        "M1_ONLY", True,  False),
        ("3. Kombinasi 2 (BB+ST1H+DD Brake) — Full Quant",           "COMBO",   False, True),
        ("4. Kombinasi 2 (BB+ST1H+DD Brake) — Kasta VIP + Quant",    "COMBO",   True,  True),
    ]

    lines = [
        f"## 🏁 UJI FINAL REALISTIS ({DAYS} Hari | Max Slot {MAX_SLOTS} | Modal ${INITIAL_CAPITAL:.2f})",
        "",
        "| Skenario | Trade/Mgg | Avg Hold | WR | PF | Max SL | Max DD | Saldo Akhir | Growth | Est. ke $100 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for label, mode, use_vip, brake in tests:
        s = run_event_simulation(precomp, start_ms, mode=mode, use_vip=use_vip, dd_brake=brake)
        lines.append(
            f"| **{label}** | {s['per_week']:.1f}x | {s['avg_hold']:.1f}j | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | {s['max_sl']}x | **-{s['max_dd']:.1f}%** | **${s['final_eq']:.2f}** | **{s['growth']:+.1f}%** | {s['est_100']} |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
