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
# TURNAMEN 5 PARADIGMA BARU HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL $100)
# ==============================================================================
# Menguji 5 pendekatan non-konvensional (berbeda sumber data & mekanisme):
#   P1. Statistical Arbitrage / Pairs Trading (Market-Neutral 6 Pasangan Koin)
#   P2. Derivatives Microstructure (Anomali Funding Rate Bybit V5)
#   P3. Cross-Sectional Lead-Lag (BTC Impulsif -> Tangkap Altcoin Tertinggal)
#   P4. Time-of-Day Seasonality (Efek Funding Settlement 00/08/16 UTC)
#   P5. Regime-Gated Micro-Grid (Panen Fluktuasi saat ADX 4H < 20 + Circuit Breaker)
#
# 4 Metode Validasi Penuh (720 Hari / 2 Tahun):
#   1. OOS vs IS      : Thn 1 OOS vs Thn 2 IS vs Full 2Thn
#   2. Walk-Forward   : Per Kuartal (90 Hari)
#   3. Rolling 12 Bln : 12 Titik Start x 360 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap 1Thn + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("PARADIGM_DAYS", "720"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_PCT = 0.04
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (PostOnly)
FEE_TAKER_PCT = 0.0011   # 0.11% round-trip (Market)

TOP_10 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT"]
PAIRS_LIST = [
    ("ETHUSDT", "BTCUSDT"),
    ("SOLUSDT", "ETHUSDT"),
    ("AVAXUSDT", "SOLUSDT"),
    ("LINKUSDT", "ETHUSDT"),
    ("NEARUSDT", "SOLUSDT"),
    ("ADAUSDT", "XRPUSDT"),
]

STRATEGIES = [
    {"id": "P1", "label": "P1. Pairs Trading / Stat-Arb (Market-Neutral 6 Pairs)"},
    {"id": "P2", "label": "P2. Funding Rate Anomaly Fade (Derivatives Bybit)"},
    {"id": "P3", "label": "P3. Cross-Sectional BTC Lead-Lag (Altcoin Catch-Up)"},
    {"id": "P4", "label": "P4. Session Seasonality (Funding Settlement 00/08/16 UTC)"},
    {"id": "P5", "label": "P5. Regime-Gated Micro-Grid (ADX 4H<20 + Circuit Breaker)"},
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


def _headers():
    h = {"Accept": "application/json", "User-Agent": "Apex5Paradigms/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def api_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    for attempt in range(3):
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                j = json.loads(resp.read().decode())
                if j.get("retCode") == 0:
                    return j.get("result", {})
        except Exception as e:
            if attempt == 2:
                print(f"⚠️ Gagal GET {path}: {e}")
            time.sleep(0.5 * (attempt + 1))
    return {}


def fetch_specs(symbols):
    res = api_get("/v5/market/instruments-info", {"category": "linear", "limit": 1000})
    specs = {}
    sym_set = set(symbols)
    for item in res.get("list", []):
        sym = item.get("symbol")
        if sym in sym_set:
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            specs[sym] = {
                "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_klines(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(25):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": str(interval_min), "limit": 1000, "end": cur_end
        })
        raw = res.get("list", [])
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
        time.sleep(0.03)

    rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(rows) < 500:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_funding_history(symbol, start_ms, end_ms):
    """Ambil riwayat Funding Rate 8-jam Bybit V5 untuk 2 tahun."""
    all_f = {}
    cur_end = end_ms
    for _ in range(15):
        res = api_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            all_f[ts] = float(r["fundingRate"])
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.03)
    ts_sorted = sorted(all_f.keys())
    return ts_sorted, [all_f[t] for t in ts_sorted]


# ==============================================================================
# INDIKATOR DASAR (ATR, ADX, RSI)
# ==============================================================================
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
    ag, al = wilder_rma(gains[1:], period), wilder_rma(losses[1:], period)
    for i in range(len(ag)):
        if ag[i] is None or al[i] is None:
            continue
        out[i + 1] = (100.0 if ag[i] > 0 else 50.0) if al[i] <= 1e-12 else 100.0 - (100.0 / (1.0 + ag[i] / al[i]))
    return out


def adx_series(h, l, c, period=14):
    n = len(c)
    adx_o = [25.0] * n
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


def precompute_coin(k1, k4, fund_ts, fund_vals):
    t, o, h, l, c = k1["t"], k1["o"], k1["h"], k1["l"], k1["c"]
    n = len(c)
    atr = atr_series(h, l, c, 14)
    rsi = rsi_series(c, 14)

    # ADX 4H dipetakan Zero Look-Ahead ke 1H
    t4 = k4["t"]
    adx4_raw = adx_series(k4["h"], k4["l"], k4["c"], 14)
    adx4 = [25.0] * n
    j4 = 0
    for i in range(n):
        while j4 + 1 < len(t4) and t4[j4 + 1] + 14_400_000 <= t[i] + 3_600_000:
            j4 += 1
        adx4[i] = adx4_raw[j4]

    # Funding Rate terbaru sebelum atau tepat di timestamp 1H
    fr_1h = [0.0] * n
    jf = 0
    nf = len(fund_ts)
    for i in range(n):
        while jf + 1 < nf and fund_ts[jf + 1] <= t[i]:
            jf += 1
        if nf > 0 and fund_ts[jf] <= t[i]:
            fr_1h[i] = fund_vals[jf]

    return {
        "kl": k1, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "atr": atr, "rsi": rsi, "adx4": adx4, "fr": fr_1h,
    }


def precompute_pairs(precomp, all_ts):
    """Hitung Z-Score log-ratio 48H untuk 6 pasangan koin secara Zero Look-Ahead."""
    pair_z = {}
    for a, b in PAIRS_LIST:
        if a not in precomp or b not in precomp:
            continue
        pa, pb = precomp[a], precomp[b]
        ratios = []
        z_map = {}
        for ts in all_ts:
            ia, ib = pa["t_idx"].get(ts), pb["t_idx"].get(ts)
            if ia is None or ib is None:
                continue
            ca, cb = pa["kl"]["c"][ia], pb["kl"]["c"][ib]
            if ca > 0 and cb > 0:
                r = math.log(ca / cb)
                ratios.append(r)
                if len(ratios) >= 48:
                    win = ratios[-48:]
                    m = sum(win) / 48.0
                    sd = math.sqrt(sum((x - m) ** 2 for x in win) / 48.0)
                    z_map[ts] = ((r - m) / sd) if sd > 1e-12 else 0.0
        pair_z[(a, b)] = z_map
    return pair_z


# ==============================================================================
# SIMULATOR 5 PARADIGMA BARU (ZERO LOOK-AHEAD)
# ==============================================================================
def run_sim_paradigm(precomp, pair_z, specs, all_ts, start_ms, end_ms, pid):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    open_pos = {}
    trades_log, ret_fracs = [], []

    def record_trade(pnl_usd):
        nonlocal eq, peak, max_dd, cur_sl, max_sl
        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        if pnl_usd > 0:
            cur_sl = 0
        else:
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
        trades_log.append(pnl_usd)

    btc_pc = precomp.get("BTCUSDT")

    for idx_w, ts in enumerate(window_ts):
        # 1. KELOLA POSISI AKTIF
        if pid == "P1":
            for pk_key in list(open_pos.keys()):
                pos = open_pos[pk_key]
                a, b = pk_key
                ia, ib = precomp[a]["t_idx"].get(ts), precomp[b]["t_idx"].get(ts)
                if ia is None or ib is None:
                    continue
                pos["bars"] += 1
                z_now = pair_z.get(pk_key, {}).get(ts)
                ca, cb = precomp[a]["kl"]["c"][ia], precomp[b]["kl"]["c"][ib]

                close_now = False
                if z_now is not None:
                    if pos["d"] == "SHORT_A_LONG_B" and (z_now <= 0.0 or z_now >= 4.0):
                        close_now = True
                    elif pos["d"] == "LONG_A_SHORT_B" and (z_now >= 0.0 or z_now <= -4.0):
                        close_now = True
                if pos["bars"] >= 72:
                    close_now = True

                if close_now:
                    ra = (ca - pos["ea"]) / pos["ea"]
                    rb = (cb - pos["eb"]) / pos["eb"]
                    net_pct = (rb - ra) if pos["d"] == "SHORT_A_LONG_B" else (ra - rb)
                    pnl_usd = (pos["leg_not"] * net_pct) - (2.0 * pos["leg_not"] * FEE_MAKER_PCT)
                    max_loss = -(2.0 * pos["leg_not"] / float(LEVERAGE))
                    record_trade(max(max_loss, pnl_usd))
                    del open_pos[pk_key]

        elif pid == "P5":
            for sym in list(open_pos.keys()):
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None:
                    continue
                pos = open_pos[sym]
                pos["bars"] += 1
                h, l, c = pc["kl"]["h"][i], pc["kl"]["l"][i], pc["kl"]["c"][i]
                step = pos["step"]

                breaker = (abs(c - pos["center"]) >= pos["break_dist"]) or (pc["adx4"][i] >= 25.0) or (pos["bars"] >= 96)
                if breaker:
                    pnl_usd = pos["realized"]
                    if pos["inv_qty"] != 0.0:
                        pnl_usd += pos["inv_qty"] * (c - pos["inv_avg"]) - abs(pos["inv_qty"] * c) * FEE_TAKER_PCT
                    record_trade(max(-pos["margin"], pnl_usd))
                    del open_pos[sym]
                else:
                    if l <= pos["last_px"] - step:
                        lot_not = pos["lot_not"]
                        qty = lot_not / (pos["last_px"] - step)
                        if pos["inv_qty"] < 0:
                            pos["realized"] += lot_not * (step / pos["center"]) - lot_not * FEE_MAKER_PCT
                            pos["inv_qty"] += qty
                        elif abs(pos["inv_qty"] * pos["center"]) < pos["max_not"]:
                            old_cost = pos["inv_qty"] * pos["inv_avg"]
                            pos["inv_qty"] += qty
                            pos["inv_avg"] = (old_cost + lot_not) / pos["inv_qty"]
                        pos["last_px"] -= step
                    elif h >= pos["last_px"] + step:
                        lot_not = pos["lot_not"]
                        qty = lot_not / (pos["last_px"] + step)
                        if pos["inv_qty"] > 0:
                            pos["realized"] += lot_not * (step / pos["center"]) - lot_not * FEE_MAKER_PCT
                            pos["inv_qty"] -= qty
                        elif abs(pos["inv_qty"] * pos["center"]) < pos["max_not"]:
                            old_cost = abs(pos["inv_qty"]) * pos["inv_avg"]
                            pos["inv_qty"] -= qty
                            pos["inv_avg"] = (old_cost + lot_not) / abs(pos["inv_qty"])
                        pos["last_px"] += step

        else:
            for sym in list(open_pos.keys()):
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None:
                    continue
                pos = open_pos[sym]
                pos["bars"] += 1
                h, l, c = pc["kl"]["h"][i], pc["kl"]["l"][i], pc["kl"]["c"][i]
                is_long = pos["d"] == "LONG"

                hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
                hit_tp = (not hit_sl) and ((h >= pos["tp"]) if is_long else (l <= pos["tp"]))
                hit_ts = (not hit_sl) and (not hit_tp) and (pos["bars"] >= pos["max_bars"])

                if hit_sl or hit_tp or hit_ts:
                    exit_px = pos["sl"] if hit_sl else (pos["tp"] if hit_tp else c)
                    fee_use = FEE_TAKER_PCT if (hit_sl or hit_ts) else FEE_MAKER_PCT
                    pnl_pct = ((exit_px - pos["entry"]) / pos["entry"]) if is_long else ((pos["entry"] - exit_px) / pos["entry"])
                    pnl_usd = (pos["notional"] * pnl_pct) - (pos["notional"] * fee_use)
                    used_margin = pos["notional"] / float(pos["lev"])
                    record_trade(max(-used_margin, pnl_usd))
                    del open_pos[sym]

        # 2. KAPASITAS SLOT + AUTO DD BRAKE
        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (4 if eq >= 50.0 else (3 if eq >= 30.0 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if eq < 2.0 or len(open_pos) >= allow_slots:
            continue

        # 3. SCAN ENTRY MASING-MASING PARADIGMA (ZERO LOOK-AHEAD)
        if pid == "P1":
            if idx_w == 0:
                continue
            prev_ts = window_ts[idx_w - 1]
            for a, b in PAIRS_LIST:
                if len(open_pos) >= allow_slots:
                    break
                if (a, b) in open_pos or (a, b) not in pair_z:
                    continue
                z_prev = pair_z[(a, b)].get(prev_ts)
                ia, ib = precomp[a]["t_idx"].get(ts), precomp[b]["t_idx"].get(ts)
                if z_prev is None or ia is None or ib is None:
                    continue
                d = "SHORT_A_LONG_B" if z_prev > 2.2 else ("LONG_A_SHORT_B" if z_prev < -2.2 else None)
                if d:
                    leg_not = max(MIN_ORDER_USD, (eq / float(base_slots)) * 0.45 * float(LEVERAGE) * risk_mult)
                    open_pos[(a, b)] = {
                        "d": d, "ea": precomp[a]["kl"]["o"][ia], "eb": precomp[b]["kl"]["o"][ib],
                        "leg_not": leg_not, "bars": 0,
                    }

        elif pid == "P2":
            cands = []
            for sym in TOP_10:
                if sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                fr, atr, rsi_p = pc["fr"][p], pc["atr"][p], pc["rsi"][p]
                if atr is None or atr <= 1e-12:
                    continue
                d = None
                if fr >= 0.00035 and rsi_p > 60.0:
                    d = "SHORT"
                elif fr <= -0.00020 and rsi_p < 40.0:
                    d = "LONG"
                if d:
                    cands.append((abs(fr), sym, i, p, d, atr))
            cands.sort(key=lambda x: -x[0])
            for _, sym, i, p, d, atr in cands:
                if len(open_pos) >= allow_slots:
                    break
                entry = precomp[sym]["kl"]["o"][i]
                sl_dist = max(2.5 * atr, entry * 0.015)
                tp_dist = max(1.2 * atr, entry * 0.008)
                sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
                eff_lev = min(LEVERAGE, sp["max_lev"])
                max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
                coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
                if max_not < coin_min:
                    continue
                notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / max(sl_dist / entry, 0.005), max_not))
                open_pos[sym] = {
                    "d": d, "entry": entry,
                    "sl": (entry - sl_dist) if d == "LONG" else (entry + sl_dist),
                    "tp": (entry + tp_dist) if d == "LONG" else (entry - tp_dist),
                    "notional": notional, "lev": eff_lev, "bars": 0, "max_bars": 24,
                }

        elif pid == "P3":
            if not btc_pc:
                continue
            bi = btc_pc["t_idx"].get(ts)
            if bi is None or bi < 2:
                continue
            bp = bi - 1
            btc_ret = (btc_pc["kl"]["c"][bp] - btc_pc["kl"]["o"][bp]) / max(btc_pc["kl"]["o"][bp], 1e-12)
            if abs(btc_ret) < 0.012:
                continue
            btc_dir = "LONG" if btc_ret > 0 else "SHORT"
            cands = []
            for sym in TOP_10:
                if sym == "BTCUSDT" or sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                atr = pc["atr"][p]
                if atr is None or atr <= 1e-12:
                    continue
                alt_ret = (pc["kl"]["c"][p] - pc["kl"]["o"][p]) / max(pc["kl"]["o"][p], 1e-12)
                lag = (btc_ret - alt_ret) if btc_dir == "LONG" else (alt_ret - btc_ret)
                if lag >= 0.008 and ((btc_dir == "LONG" and alt_ret < 0.004) or (btc_dir == "SHORT" and alt_ret > -0.004)):
                    cands.append((lag, sym, i, atr))
            cands.sort(key=lambda x: -x[0])
            for _, sym, i, atr in cands[:2]:
                if len(open_pos) >= allow_slots:
                    break
                entry = precomp[sym]["kl"]["o"][i]
                sl_dist = max(2.2 * atr, entry * 0.012)
                tp_dist = max(1.0 * atr, entry * 0.006)
                sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
                eff_lev = min(LEVERAGE, sp["max_lev"])
                max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
                coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
                if max_not < coin_min:
                    continue
                notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / max(sl_dist / entry, 0.005), max_not))
                open_pos[sym] = {
                    "d": btc_dir, "entry": entry,
                    "sl": (entry - sl_dist) if btc_dir == "LONG" else (entry + sl_dist),
                    "tp": (entry + tp_dist) if btc_dir == "LONG" else (entry - tp_dist),
                    "notional": notional, "lev": eff_lev, "bars": 0, "max_bars": 12,
                }

        elif pid == "P4":
            hr_utc = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).hour
            if hr_utc not in (0, 8, 16):
                continue
            cands = []
            for sym in TOP_10:
                if sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                fr, atr = pc["fr"][p], pc["atr"][p]
                if atr is None or atr <= 1e-12:
                    continue
                d = "SHORT" if fr >= 0.00025 else ("LONG" if fr <= -0.00020 else None)
                if d:
                    cands.append((abs(fr), sym, i, d, atr))
            cands.sort(key=lambda x: -x[0])
            for _, sym, i, d, atr in cands:
                if len(open_pos) >= allow_slots:
                    break
                entry = precomp[sym]["kl"]["o"][i]
                sl_dist = max(2.2 * atr, entry * 0.012)
                tp_dist = max(1.0 * atr, entry * 0.006)
                sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
                eff_lev = min(LEVERAGE, sp["max_lev"])
                max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
                coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
                if max_not < coin_min:
                    continue
                notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / max(sl_dist / entry, 0.005), max_not))
                open_pos[sym] = {
                    "d": d, "entry": entry,
                    "sl": (entry - sl_dist) if d == "LONG" else (entry + sl_dist),
                    "tp": (entry + tp_dist) if d == "LONG" else (entry - tp_dist),
                    "notional": notional, "lev": eff_lev, "bars": 0, "max_bars": 8,
                }

        elif pid == "P5":
            for sym in TOP_10:
                if len(open_pos) >= allow_slots:
                    break
                if sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                atr = pc["atr"][p]
                if atr is None or atr <= 1e-12 or pc["adx4"][p] >= 20.0:
                    continue
                center = pc["kl"]["o"][i]
                margin_slot = (eq / float(base_slots)) * 0.90 * risk_mult
                max_not = margin_slot * float(LEVERAGE)
                lot_not = max(MIN_ORDER_USD, max_not / 3.0)
                if max_not < MIN_ORDER_USD:
                    continue
                open_pos[sym] = {
                    "center": center, "last_px": center, "step": 0.5 * atr,
                    "break_dist": 2.2 * atr, "lot_not": lot_not, "max_not": max_not,
                    "margin": margin_slot, "inv_qty": 0.0, "inv_avg": center,
                    "realized": 0.0, "bars": 0,
                }

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
    }


def run_mc_full(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0, "bt_med": 0.0}
    rng = random.Random(seed)
    n = len(ret_fracs)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = INIT_CAP, INIT_CAP, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            dd = (pk - eq) / pk * 100.0
            if dd > mdd:
                mdd = dd
        sh_dds.append(mdd)
    sh_dds.sort()

    k1y = max(1, n // 2)
    bt_gs = []
    for _ in range(n_runs):
        seq = rng.choices(ret_fracs, k=k1y)
        eq = INIT_CAP
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
        bt_gs.append((eq - INIT_CAP) / INIT_CAP * 100.0)
    bt_gs.sort()

    return {
        "sh_dd95": percentile(sh_dds, 95),
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
        "bt_prob": sum(1 for g in bt_gs if g > 0) / float(n_runs) * 100.0,
        "bt_p5": percentile(bt_gs, 5),
        "bt_med": percentile(bt_gs, 50),
    }


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - TEST_DAYS * 86_400_000
    print(f"🧪 TURNAMEN 5 PARADIGMA BARU HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL ${INIT_CAP:.2f})...")

    specs = fetch_specs(TOP_10)
    precomp = {}
    for sym in TOP_10:
        print(f"  ⬇️ Fetch 1H, 4H & Funding History {sym}...")
        k1 = fetch_klines(sym, 60, start_ms - 100 * 3_600_000, end_ms)
        k4 = fetch_klines(sym, 240, start_ms - 100 * 14_400_000, end_ms)
        fts, fvals = fetch_funding_history(sym, start_ms - 30 * 86_400_000, end_ms)
        if k1 and k4:
            precomp[sym] = precompute_coin(k1, k4, fts, fvals)

    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    print("  📐 Menghitung Z-Score Pairs Trading (6 Pasangan)...")
    pair_z = precompute_pairs(precomp, all_ts)

    a_start, a_end = all_ts[0], all_ts[-1]
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2

    lines = [
        "## 🏆 HASIL TURNAMEN 5 PARADIGMA BARU HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL $100)",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Pool:** `10 Koin` | **Lev:** `{LEVERAGE}x` | **Risk:** `4%` | **Max Slot:** `{MAX_SLOTS_100}`",
        "",
        "| Paradigma Baru | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 90H | Roll 12B (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for st in STRATEGIES:
        pid = st["id"]
        r1 = run_sim_paradigm(precomp, pair_z, specs, all_ts, a_start, mid_ms, pid)
        r2 = run_sim_paradigm(precomp, pair_z, specs, all_ts, mid_ms, a_end, pid)
        rf = run_sim_paradigm(precomp, pair_z, specs, all_ts, a_start, a_end, pid)

        n_q = max(1, int((a_end - a_start) // (90 * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * 90 * day_ms
            qe = min(a_end, qs + 90 * day_ms)
            if run_sim_paradigm(precomp, pair_z, specs, all_ts, qs, qe, pid)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (a_end - 360 * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + 360 * day_ms)
            rr = run_sim_paradigm(precomp, pair_z, specs, all_ts, rs, re, pid)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{st['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_q}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
