import os
import time
import math
import json
import urllib.parse
import urllib.request

# ==============================================================================
# UJI FINAL 24 SKENARIO: 6% vs 8% | MAKER vs TAKER | VIP vs NO-VIP | LEV 1x/5x/10x
# ==============================================================================
BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS = int(os.getenv("BACKTEST_DAYS", "360"))

COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT",
]

FEE_MAKER_PCT = 0.0004   # 0.04% pulang-pergi (Limit PostOnly 0.02% x 2)
FEE_TAKER_PCT = 0.0010   # 0.10% pulang-pergi (Market Taker konservatif)
INITIAL_CAPITAL = 14.50
MIN_ORDER_USD = 5.0      # Batas minimal notional order Bybit Linear
SLOT_3_THRESHOLD = 30.0  # Saldo >= $30.00 -> Max Slot otomatis naik dari 2 ke 3

# ==============================================================================
# FETCH DATA HISTORIS BYBIT V5 (1H ONLY — CEPAT ~30 DETIK)
# ==============================================================================
def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexMatrix24Backtest/1.0"}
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
                if sym in COINS:
                    lot = item.get("lotSizeFilter", {})
                    lev = item.get("leverageFilter", {})
                    specs[sym] = {
                        "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
                        "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                        "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
                    }
    except Exception as e:
        print(f"⚠️ Gagal fetch specs Bybit (pakai default): {e}")
    return specs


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

def precompute_coin(kl):
    h, l, c, t = kl["h"], kl["l"], kl["c"], kl["t"]
    n = len(c)
    ema200 = ema_series(c, 200)
    rsi = rsi_series(c, 14)
    atr = atr_series(h, l, c, 14)
    adx = adx_series(h, l, c, 14)
    chop = chop_series(h, l, c, 14)
    er = er_series(c, 10)

    mid_bb, std_bb, quant = [None] * n, [None] * n, [0.0] * n
    for i in range(19, n):
        win = c[i - 19:i + 1]
        m = sum(win) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win) / 20.0)
        quant[i] = (adx[i] * er[i]) / max(chop[i], 1.0) * 100.0

    return {
        "kl": kl, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "ema200": ema200, "rsi": rsi, "atr": atr,
        "mid": mid_bb, "std": std_bb, "quant": quant,
    }

# ==============================================================================
# SIMULATOR KRONOLOGIS: SLOT DINAMIS (2->3) + COMPOUNDING + LEVERAGE CAP
# ==============================================================================
def run_simulation(precomp, specs, start_ms, risk_pct, exec_mode, use_vip, lev_mode, target_coins=None):
    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    btc_pc = precomp.get("BTCUSDT")

    eq, peak, max_dd = INITIAL_CAPITAL, INITIAL_CAPITAL, 0.0
    max_sl, cur_sl = 0, 0
    max_slots_used = 2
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

            # Cek Layer 2 (BB 3.0) jika belum terisi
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
                active_notional = pos["notional"] * size_mult

                pnl_pct = ((exit_px - pos["avg"]) / pos["avg"]) if is_long else ((pos["avg"] - exit_px) / pos["avg"])
                gross_usd = active_notional * pnl_pct

                # Hitung fee riil (Maker 0.02% | Taker 0.055%) sesuai mode eksekusi
                if exec_mode == "FULL_MAKER":
                    eff_fee = 0.0004
                elif exec_mode == "FULL_TAKER":
                    eff_fee = 0.0011
                elif exec_mode == "HYBRID_MAKER_L1":
                    eff_fee = 0.0002 + (0.00055 if hit_sl else 0.0002)
                else:  # HYBRID_TAKER_L1 (L1 Taker, L2 Maker, TP Maker, SL Taker)
                    entry_fee = 0.00055 if pos["layers"] == 1 else 0.000375
                    exit_fee = 0.00055 if hit_sl else 0.0002
                    eff_fee = entry_fee + exit_fee

                fee_usd = active_notional * eff_fee
                pnl_usd = gross_usd - fee_usd

                # Batasi kerugian maksimal sebesar isolated margin yang dipakai
                used_margin = active_notional / float(pos["leverage"])
                if pnl_usd < -used_margin:
                    pnl_usd = -used_margin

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

                cs = coin_stats.setdefault(sym, {"wins": 0, "losses": 0, "net_pnl": 0.0})
                cs["net_pnl"] += pnl_usd
                if status == "TP": cs["wins"] += 1
                else: cs["losses"] += 1

                trades_log.append({"sym": sym, "status": status, "pnl_usd": pnl_usd})
                del open_pos[sym]

        # 2. HITUNG SLOT DINAMIS BERDASARKAN SALDO SAAT INI
        cur_max_slots = 3 if eq >= SLOT_3_THRESHOLD else 2
        if cur_max_slots > max_slots_used:
            max_slots_used = cur_max_slots

        if len(open_pos) >= cur_max_slots:
            continue

        # Rem Crash/Pump BTC 4 Jam (>= 2.5%)
        btc_crash, btc_pump = False, False
        if btc_pc:
            bi = btc_pc["t_idx"].get(ts)
            if bi is not None and bi >= 4:
                chg = (btc_pc["kl"]["c"][bi] - btc_pc["kl"]["c"][bi - 4]) / btc_pc["kl"]["c"][bi - 4]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

        candidates = []
        for sym, pc in precomp.items():
            if (target_coins and sym not in target_coins) or (sym in open_pos):
                continue
            i = pc["t_idx"].get(ts)
            if i is None or i < 205:
                continue
            ema200, atr, mid, std = pc["ema200"][i], pc["atr"][i], pc["mid"][i], pc["std"][i]
            if any(x is None for x in (ema200, atr, mid, std)):
                continue

            c_px = pc["kl"]["c"][i]
            rsi_v = pc["rsi"][i]
            up2, lo2 = mid + 2.0 * std, mid - 2.0 * std

            d = None
            if (not btc_crash) and c_px > ema200 and c_px < lo2 and rsi_v < 32.0:
                d = "LONG"
            elif (not btc_pump) and c_px < ema200 and c_px > up2 and rsi_v > 68.0:
                d = "SHORT"

            if d:
                # Simulasi Limit Maker L1 Miss: harus tersentuh (retrace 0.05%) di candle berikutnya
                if exec_mode == "HYBRID_MAKER_L1":
                    if i + 1 >= len(pc["kl"]["c"]):
                        continue
                    next_l, next_h = pc["kl"]["l"][i + 1], pc["kl"]["h"][i + 1]
                    filled = (next_l <= c_px * 0.9995) if d == "LONG" else (next_h >= c_px * 1.0005)
                    if not filled:
                        continue  # Order Limit Maker L1 tidak tersentuh (missed)

                sl_dist = max(atr * 3.0, c_px * 0.015)
                candidates.append({
                    "sym": sym, "d": d, "entry": c_px,
                    "sl_dist": sl_dist,
                    "quant": pc["quant"][i], "vip": is_vip(sym),
                })

        if not candidates:
            continue

        if use_vip:
            candidates.sort(key=lambda x: (0 if x["vip"] else 1, -x["quant"]))
        else:
            candidates.sort(key=lambda x: -x["quant"])

        for cand in candidates:
            if len(open_pos) >= cur_max_slots:
                break

            sp = specs.get(cand["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            margin_per_slot = (eq / float(cur_max_slots)) * 0.95
            coin_min_notional = max(sp["min_notional"], sp["min_qty"] * cand["entry"])

            # Tentukan leverage efektif per koin
            if lev_mode == "MIN_COIN":
                eff_lev = max(1, math.ceil(coin_min_notional / max(margin_per_slot, 0.01)))
                if eff_lev > sp["max_lev"]:
                    continue
            else:
                eff_lev = min(int(lev_mode), sp["max_lev"])

            max_notional = margin_per_slot * float(eff_lev)
            if max_notional < coin_min_notional:
                continue  # Modal slot x leverage tidak cukup untuk min order koin ini

            # Cek batas likuidasi isolated (85% dari jarak 1/eff_lev)
            liq_dist = cand["entry"] * (0.85 / float(eff_lev))
            eff_sl_dist = min(cand["sl_dist"], liq_dist)
            sl_px = (cand["entry"] - eff_sl_dist) if cand["d"] == "LONG" else (cand["entry"] + eff_sl_dist)

            target_notional = (eq * risk_pct) / max(eff_sl_dist / cand["entry"], 0.005)
            notional = max(coin_min_notional, min(target_notional, max_notional))

            open_pos[cand["sym"]] = {
                "d": cand["d"], "e1": cand["entry"], "avg": cand["entry"],
                "sl": sl_px, "layers": 1, "notional": notional, "leverage": eff_lev,
            }

    tp = sum(1 for x in trades_log if x["status"] == "TP")
    sl = sum(1 for x in trades_log if x["status"] == "SL")
    tot = tp + sl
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
        "tot": tot, "per_week": per_week, "wr": wr, "pf": pf, "max_sl": max_sl,
        "max_dd": max_dd, "final_eq": eq, "growth": growth,
        "est_100": est_100, "slots_max": max_slots_used, "trades": trades_log,
    }
def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - DAYS * 24 * 3_600_000
    print(f"🚀 UJI 24 SKENARIO FINAL ({DAYS} Hari | Modal ${INITIAL_CAPITAL:.2f} | Slot Dinamis 2->3 @ ${SLOT_3_THRESHOLD:.0f})...")

    specs = fetch_instrument_specs()
    precomp = {}
    for sym in COINS:
        print(f"  ⬇️ Mengambil data {sym} (1H)...")
        k1h = fetch_klines_range(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        if k1h:
            precomp[sym] = precompute_coin(k1h)

    lines = [
        f"## 🔍 AUDIT PER KOIN: HYBRID ANTI-MISS ({DAYS} Hari | 10x | Risk 8% | Modal ${INITIAL_CAPITAL:.2f})",
        "",
        "### 1. Kontribusi Per Koin (Dalam Portofolio 10 Koin | Max Slot 2)",
        "| Koin | Total Trd | WR | PF | Net PnL ($) |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ]

    port_all = run_simulation(precomp, specs, start_ms, 0.08, "HYBRID_TAKER_L1", False, 10)
    by_coin = {}
    for tr in port_all["trades"]:
        c = by_coin.setdefault(tr["sym"], {"tp": 0, "sl": 0, "gw": 0.0, "gl": 0.0, "net": 0.0})
        if tr["status"] == "TP":
            c["tp"] += 1
        else:
            c["sl"] += 1
        if tr["pnl_usd"] > 0:
            c["gw"] += tr["pnl_usd"]
        else:
            c["gl"] += abs(tr["pnl_usd"])
        c["net"] += tr["pnl_usd"]

    for sym, st in sorted(by_coin.items(), key=lambda kv: kv[1]["net"], reverse=True):
        tot = st["tp"] + st["sl"]
        wr = (st["tp"] / tot * 100.0) if tot > 0 else 0.0
        pf = (st["gw"] / st["gl"]) if st["gl"] > 0 else (99.0 if st["gw"] > 0 else 0.0)
        lines.append(f"| **{sym}** | {tot} | **{wr:.1f}%** | **{pf:.2f}** | **${st['net']:+.2f}** |")

    lines.extend([
        "",
        "### 2. Uji Mandiri Per Koin (1 Koin Sendirian | Modal $14.50)",
        "| Koin | Trd/Mgg | WR | PF | Max SL | Max DD | Saldo Akhir | Growth |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    solo_res = []
    for sym in precomp:
        s = run_simulation(precomp, specs, start_ms, 0.08, "HYBRID_TAKER_L1", False, 10, target_coins={sym})
        solo_res.append((sym, s))
    solo_res.sort(key=lambda x: x[1]["final_eq"], reverse=True)

    for sym, s in solo_res:
        lines.append(
            f"| **{sym}** | {s['per_week']:.2f}x | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | {s['max_sl']}x | **-{s['max_dd']:.1f}%** | **${s['final_eq']:.2f}** | **{s['growth']:+.1f}%** |"
        )

    top7 = {sym for sym, _ in solo_res[:7]}
    top5 = {sym for sym, _ in solo_res[:5]}
    lines.extend([
        "",
        "### 3. Perbandingan Portofolio: 10 Koin vs Top 7 vs Top 5 (Max Slot 2)",
        "| Kelompok Koin | Trd/Mgg | WR | PF | Max SL | Max DD | Saldo Akhir | Growth | Est. $100 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for lbl, subset in [("Semua 10 Koin", None), ("Top 7 Koin Terbaik", top7), ("Top 5 Koin Terbaik", top5)]:
        s = port_all if subset is None else run_simulation(precomp, specs, start_ms, 0.08, "HYBRID_TAKER_L1", False, 10, target_coins=subset)
        lines.append(
            f"| **{lbl}** | {s['per_week']:.1f}x | **{s['wr']:.1f}%** | **{s['pf']:.2f}** | {s['max_sl']}x | **-{s['max_dd']:.1f}%** | **${s['final_eq']:.2f}** | **{s['growth']:+.1f}%** | {s['est_100']} |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")

if __name__ == "__main__":
    main()
