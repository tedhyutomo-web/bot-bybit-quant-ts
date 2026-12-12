import os
import time
import math
import json
import urllib.parse
import urllib.request

# ==============================================================================
# UJI SEIMBANG: 30m vs 1H | NO VWAP vs +VWAP | RISK 4% vs 6% vs 8%
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_MAKER_PCT = 0.0004   # 0.04% pulang-pergi (Limit Maker PostOnly 0.02% x 2)
INITIAL_CAPITAL = 14.50
MAX_SLOTS = 2

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5 (TERMASUK VOLUME UNTUK VWAP)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexBalancedBacktest/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h

def fetch_klines_range(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(25):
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
            # [ts, o, h, l, c, vol]
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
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
        "v": [x[5] for x in sorted_rows],
    }

# ==============================================================================
# INDIKATOR KUANTITATIF & DAILY ANCHORED VWAP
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

def daily_vwap_series(t, h, l, c, v):
    n = len(c)
    out = [None] * n
    cum_pv, cum_v, cur_day = 0.0, 0.0, None
    for i in range(n):
        day = t[i] // 86_400_000
        if day != cur_day:
            cum_pv, cum_v, cur_day = 0.0, 0.0, day
        tp = (h[i] + l[i] + c[i]) / 3.0
        cum_pv += tp * v[i]
        cum_v += v[i]
        out[i] = (cum_pv / cum_v) if cum_v > 1e-12 else c[i]
    return out

# ==============================================================================
# PRA-HITUNG INDIKATOR PER KOIN
# ==============================================================================
def precompute_coin(kl):
    h, l, c, t, v = kl["h"], kl["l"], kl["c"], kl["t"], kl["v"]
    n = len(c)
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    adx = adx_series(h, l, c, 14)
    chop = chop_series(h, l, c, 14)
    er = er_series(c, 10)
    vwap = daily_vwap_series(t, h, l, c, v)

    mid_bb, std_bb, quant = [None] * n, [None] * n, [0.0] * n
    for i in range(19, n):
        win = c[i - 19:i + 1]
        m = sum(win) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win) / 20.0)
        quant[i] = (adx[i] * er[i]) / max(chop[i], 1.0) * 100.0

    return {
        "kl": kl, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "ema200": ema200, "rsi": rsi, "atr": atr, "vwap": vwap,
        "mid": mid_bb, "std": std_bb, "quant": quant,
    }

# ==============================================================================
# SIMULATOR KRONOLOGIS (MAX SLOT 2 | MODAL $14.50 | VIP + QUANT)
# ==============================================================================
def run_simulation(precomp, start_ms, tf_min, risk_pct, use_vwap=False):
    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    btc_pc = precomp.get("BTCUSDT")
    btc_4h_bars = 8 if tf_min == 30 else 4  # 4 jam konsisten di 30m & 1H

    eq, peak, max_dd = INITIAL_CAPITAL, INITIAL_CAPITAL, 0.0
    max_sl, cur_sl = 0, 0
    open_pos, coin_stats, trades_log = {}, {}, []

    def is_vip(sym):
        st = coin_stats.get(sym)
        if not st:
            return False
        tot = st["wins"] + st["losses"]
        wr = (st["wins"] / tot * 100.0) if tot > 0 else 0.0
        return (st["wins"] - st["losses"] >= 3) and (wr >= 70.0) and (st["net_pnl"] > 0.0)

    for ts in all_ts:
        # 1. KAWAL POSISI AKTIF
        for sym in list(open_pos.keys()):
            pc = precomp[sym]
            i = pc["t_idx"].get(ts)
            if i is None:
                continue
            pos = open_pos[sym]
            h, l = pc["kl"]["h"][i], pc["kl"]["l"][i]
            mid, std = pc["mid"][i], pc["std"][i]
            if mid is None or std is None:
                continue

            is_long = pos["d"] == "LONG"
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
                exit_px = pos["sl"] if hit_sl else mid
                size_mult = 0.5 if pos["layers"] == 1 else 1.0
                raw_r = (((exit_px - pos["avg"]) / pos["risk"]) if is_long else ((pos["avg"] - exit_px) / pos["risk"])) * size_mult
                fee_r = ((FEE_MAKER_PCT * pos["avg"]) / pos["risk"]) * size_mult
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
                trades_log.append({"status": status, "pnl_usd": pnl_usd, "hold_h": hold_h})
                del open_pos[sym]

        # 2. SCAN SINYAL BARU JIKA SLOT TERSEDIA
        if len(open_pos) >= MAX_SLOTS:
            continue

        btc_crash, btc_pump = False, False
        if btc_pc:
            bi = btc_pc["t_idx"].get(ts)
            if bi is not None and bi >= btc_4h_bars:
                chg = (btc_pc["kl"]["c"][bi] - btc_pc["kl"]["c"][bi - btc_4h_bars]) / btc_pc["kl"]["c"][bi - btc_4h_bars]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

        candidates = []
        for sym, pc in precomp.items():
            if sym in open_pos:
                continue
            i = pc["t_idx"].get(ts)
            if i is None or i < 205:
                continue
            ema200, atr, mid, std, vwap = pc["ema200"][i], pc["atr"][i], pc["mid"][i], pc["std"][i], pc["vwap"][i]
            if any(x is None for x in (ema200, atr, mid, std, vwap)):
                continue

            c_px = pc["kl"]["c"][i]
            rsi_v = pc["rsi"][i]
            up2, lo2 = mid + 2.0 * std, mid - 2.0 * std

            vwap_ok_long = (c_px < vwap) if use_vwap else True
            vwap_ok_short = (c_px > vwap) if use_vwap else True

            d = None
            if (not btc_crash) and c_px > ema200 and c_px < lo2 and rsi_v < 32.0 and vwap_ok_long:
                d = "LONG"
            elif (not btc_pump) and c_px < ema200 and c_px > up2 and rsi_v > 68.0 and vwap_ok_short:
                d = "SHORT"

            if d:
                sl_dist = max(atr * 3.0, c_px * 0.015)
                candidates.append({
                    "sym": sym, "d": d, "entry": c_px,
                    "sl": (c_px - sl_dist) if d == "LONG" else (c_px + sl_dist),
                    "risk": sl_dist, "quant": pc["quant"][i], "vip": is_vip(sym),
                })

        if not candidates:
            continue

        candidates.sort(key=lambda x: (0 if x["vip"] else 1, -x["quant"]))
        for cand in candidates:
            if len(open_pos) >= MAX_SLOTS:
                break
            open_pos[cand["sym"]] = {
                "d": cand["d"], "e1": cand["entry"], "avg": cand["entry"],
                "sl": cand["sl"], "risk": cand["risk"], "layers": 1,
                "risk_usd": eq * risk_pct, "t_in": ts,
            }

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

    est_100 = "N/A"
    if eq > INITIAL_CAPITAL and DAYS > 0:
        cagr = (eq / INITIAL_CAPITAL) ** (365.0 / DAYS) - 1.0
        if cagr > 0:
            est_100 = f"{math.log(100.0 / INITIAL_CAPITAL) / math.log(1.0 + cagr) * 12:.1f} bln"

    return {
        "per_week": per_week, "avg_hold": avg_hold, "wr": wr, "pf": pf,
        "max_sl": max_sl, "max_dd": max_dd, "final_eq": eq, "growth": growth, "est_100": est_100,
    }

def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"⚖️ UJI SEIMBANG 30m vs 1H ({DAYS} Hari | Max Slot {MAX_SLOTS} | Modal ${INITIAL_CAPITAL:.2f} | Maker 0.04%)...")

    pc_30m, pc_1h = {}, {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (30m & 1H)...")
        k30 = fetch_klines_range(sym, 30, start_ms - 220 * 1_800_000, end_ms)
        k1h = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        if k30: pc_30m[sym] = precompute_coin(k30)
        if k1h: pc_1h[sym] = precompute_coin(k1h)

    tests = [
        ("1. 30m | No VWAP | Risk 4%", pc_30m, 30, 0.04, False),
        ("2. 30m | + VWAP  | Risk 4%", pc_30m, 30, 0.04, True),
        ("3. 1H  | No VWAP | Risk 4%", pc_1h,  60, 0.04, False),
        ("4. 1H  | + VWAP  | Risk 4%", pc_1h,  60, 0.04, True),
        ("5. 30m | No VWAP | Risk 6%", pc_30m, 30, 0.06, False),
        ("6. 30m | No VWAP | Risk 8%", pc_30m, 30, 0.08, False),
        ("7. 1H  | No VWAP | Risk 6%", pc_1h,  60, 0.06, False),
        ("8. 1H  | No VWAP | Risk 8%", pc_1h,  60, 0.08, False),
    ]

    lines = [
        f"## ⚖️ UJI SEIMBANG 30m vs 1H ({DAYS} Hari | Max Slot {MAX_SLOTS} | Modal ${INITIAL_CAPITAL:.2f} | Maker)",
        "",
        "| Skenario | Trade/Mgg | Avg Hold | WR | PF | Max SL | Max DD | Saldo Akhir | Growth | Est. $100 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for label, pc_map, tf, r_pct, use_v in tests:
        s = run_simulation(pc_map, start_ms, tf, r_pct, use_vwap=use_v)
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
