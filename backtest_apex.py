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
# BACKTEST 2 TAHUN (4 METODE UJI) — PURE 2-LAYER BB (WR >70%–86%) | MODAL $100
# ==============================================================================
# Uji Kekuatan Maksimal Modal $100 dengan Max Slot = 5 (Sesuai Tangga S1 >= $75):
#   - Margin per slot = ~$19.00 (cukup lega untuk 5x/10x & Min Order $5 Bybit)
#   - Auto DD Brake (DD >= 15% -> Risk 0.5x & Max Slot turun ke 2 agar aman)
#
# 5 Skenario Lengkap (Mencakup #6–#9 + Varian WR >80% dari Rekap 90H/180H):
#   #6  Pure 2-Layer BB (Hybrid Anti-Miss | Top 7   | 10x | Quant)
#   #7  Pure 2-Layer BB (Maker Quant      | 10 Koin | 5x  | Quant) [WR 85.7% 90H / 80.3% 180H]
#   #8  Pure 2-Layer BB (Hybrid Anti-Miss | 10 Koin | 10x | Quant)
#   #9  Super Defensif  (Maker VIP        | 10 Koin | Min 1x-Nx)   [WR 83.8% 90H / Max DD -11.7%]
#   #10 Pure 2-Layer BB (Maker Quant      | 10 Koin | 10x | Quant) [WR 86.5% 90H / +91.2% 360H]
#
# 4 Metode Validasi Penuh (720 Hari / 2 Tahun):
#   1. OOS vs IS      : Thn 1 OOS vs Thn 2 IS vs Full 2Thn
#   2. Walk-Forward   : Per Kuartal (90 Hari)
#   3. Rolling 12 Bln : 12 Titik Start x 360 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap 1Thn + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("BB_TEST_DAYS", "720"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_PCT = 0.08
MAX_SLOTS_100 = 5        # Kekuatan maksimal untuk modal $100 (Tangga S1 >= $75 -> 5 Slot)
MIN_ORDER_USD = 5.0

FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (Limit PostOnly 0.02% x 2)
FEE_HYBRID_PCT = 0.00075 # 0.075% round-trip (L1 Market 0.055% + TP/L2 Maker 0.02%)

TOP_7 = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
TOP_10 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT"]

SCENARIOS = [
    {"id": "#6",  "label": "#6. Hybrid Anti-Miss (Top 7 | 10x | Quant)",           "pool": TOP_7,  "lev_mode": 10,         "fee_pct": FEE_HYBRID_PCT, "use_vip": False},
    {"id": "#7",  "label": "#7. Maker Quant 5x (10 Koin | WR>80% 90H-180H)",       "pool": TOP_10, "lev_mode": 5,          "fee_pct": FEE_MAKER_PCT,  "use_vip": False},
    {"id": "#8",  "label": "#8. Hybrid Anti-Miss (10 Koin | 10x | Quant)",         "pool": TOP_10, "lev_mode": 10,         "fee_pct": FEE_HYBRID_PCT, "use_vip": False},
    {"id": "#9",  "label": "#9. Super Defensif Maker VIP (10 Koin | Min 1x-Nx)",   "pool": TOP_10, "lev_mode": "MIN_COIN", "fee_pct": FEE_MAKER_PCT,  "use_vip": True},
    {"id": "#10", "label": "#10. Maker Quant 10x (10 Koin | WR 86.5% 90H)",        "pool": TOP_10, "lev_mode": 10,         "fee_pct": FEE_MAKER_PCT,  "use_vip": False},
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
    h = {"Accept": "application/json", "User-Agent": "ApexPureBBMax100/1.0"}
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


def fetch_klines_1h(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = 3_600_000
    for _ in range(25):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "60", "limit": 1000, "end": cur_end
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


# ==============================================================================
# INDIKATOR KUANTITATIF (PERSIS `backtest_apex (1).py`)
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
# SIMULATOR KRONOLOGIS (MAX SLOT 5 UNTUK MODAL $100 + AUTO DD BRAKE)
# ==============================================================================
def run_sim_exact(precomp, btc_pc, specs, all_ts, start_ms, end_ms, sc):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    pool = [s for s in sc["pool"] if s in precomp]
    lev_mode = sc["lev_mode"]
    fee_pct = sc["fee_pct"]
    use_vip = sc["use_vip"]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    open_pos, coin_stats, trades_log, ret_fracs = {}, {}, [], []

    def is_vip(sym):
        st = coin_stats.get(sym)
        if not st:
            return False
        tot = st["wins"] + st["losses"]
        wr = (st["wins"] / tot * 100.0) if tot > 0 else 0.0
        return (st["wins"] - st["losses"] >= 3) and (wr >= 70.0) and (st["net_pnl"] > 0.0)

    for ts in window_ts:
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
                active_notional = pos["notional"] * size_mult

                pnl_pct = ((exit_px - pos["avg"]) / pos["avg"]) if is_long else ((pos["avg"] - exit_px) / pos["avg"])
                pnl_usd = (active_notional * pnl_pct) - (active_notional * fee_pct)

                used_margin = active_notional / float(pos["leverage"])
                if pnl_usd < -used_margin:
                    pnl_usd = -used_margin

                eq_before = max(0.01, eq)
                eq = max(0.01, eq + pnl_usd)
                peak = max(peak, eq)
                max_dd = max(max_dd, (peak - eq) / peak * 100.0)
                ret_fracs.append(max(-0.95, pnl_usd / eq_before))

                status = "TP" if pnl_usd > 0 else "SL"
                if status == "SL":
                    cur_sl += 1
                    if cur_sl > max_sl:
                        max_sl = cur_sl
                else:
                    cur_sl = 0

                cs = coin_stats.setdefault(sym, {"wins": 0, "losses": 0, "net_pnl": 0.0})
                cs["net_pnl"] += pnl_usd
                if status == "TP":
                    cs["wins"] += 1
                else:
                    cs["losses"] += 1

                trades_log.append(pnl_usd)
                del open_pos[sym]

        # 2. HITUNG KAPASITAS SLOT (MAX 5 SLOT UNTUK $100 + AUTO DD BRAKE)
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

        btc_crash, btc_pump = False, False
        if btc_pc:
            bi = btc_pc["t_idx"].get(ts)
            if bi is not None and bi >= 4:
                chg = (btc_pc["kl"]["c"][bi] - btc_pc["kl"]["c"][bi - 4]) / btc_pc["kl"]["c"][bi - 4]
                btc_crash, btc_pump = (chg <= -0.025), (chg >= 0.025)

        candidates = []
        for sym in pool:
            if sym in open_pos:
                continue
            pc = precomp[sym]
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
                sl_dist = max(atr * 3.0, c_px * 0.015)
                candidates.append({
                    "sym": sym, "d": d, "entry": c_px,
                    "sl_dist": sl_dist, "quant": pc["quant"][i], "vip": is_vip(sym),
                })

        if not candidates:
            continue

        if use_vip:
            candidates.sort(key=lambda x: (0 if x["vip"] else 1, -x["quant"]))
        else:
            candidates.sort(key=lambda x: -x["quant"])

        for cand in candidates:
            if len(open_pos) >= allow_slots:
                break
            sp = specs.get(cand["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            margin_per_slot = (eq / float(base_slots)) * 0.95
            coin_min_notional = max(sp["min_notional"], sp["min_qty"] * cand["entry"])

            if lev_mode == "MIN_COIN":
                eff_lev = max(1, math.ceil(coin_min_notional / max(margin_per_slot, 0.01)))
                if eff_lev > sp["max_lev"]:
                    continue
            else:
                eff_lev = min(int(lev_mode), sp["max_lev"])

            max_notional = margin_per_slot * float(eff_lev)
            if max_notional < coin_min_notional:
                continue

            liq_dist = cand["entry"] * (0.85 / float(eff_lev))
            eff_sl_dist = min(cand["sl_dist"], liq_dist)
            sl_px = (cand["entry"] - eff_sl_dist) if cand["d"] == "LONG" else (cand["entry"] + eff_sl_dist)

            target_notional = (eq * RISK_PCT * risk_mult) / max(eff_sl_dist / cand["entry"], 0.005)
            notional = max(coin_min_notional, min(target_notional, max_notional))

            open_pos[cand["sym"]] = {
                "d": cand["d"], "e1": cand["entry"], "avg": cand["entry"],
                "sl": sl_px, "layers": 1, "notional": notional, "leverage": eff_lev,
            }

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0

    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))
    trd_wk = tot / weeks_span
    avg_pnl = (sum(trades_log) / tot) if tot > 0 else 0.0
    avg_w = (gw / len(wins)) if wins else 0.0
    avg_l = (gl / len(losses)) if losses else 0.0

    return {
        "tot": tot, "trd_wk": trd_wk, "wr": wr, "pf": pf,
        "avg_pnl": avg_pnl, "avg_w": avg_w, "avg_l": avg_l,
        "max_sl": max_sl, "max_dd": max_dd,
        "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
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
    print(f"🧪 BACKTEST 2 TAHUN (4 METODE UJI) — PURE 2-LAYER BB MAX SLOT {MAX_SLOTS_100} | MODAL ${INIT_CAP:.2f}...")

    specs = fetch_specs(TOP_10)
    precomp = {}
    for sym in TOP_10:
        print(f"  ⬇️ Fetch 1H {sym}...")
        kl = fetch_klines_1h(sym, start_ms - 220 * 3_600_000, end_ms)
        if kl:
            precomp[sym] = precompute_coin(kl)

    btc_pc = precomp.get("BTCUSDT")
    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    a_start, a_end = all_ts[0], all_ts[-1]
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2

    lines = [
        f"## 🧪 HASIL BACKTEST 2 TAHUN (4 METODE UJI) — PURE 2-LAYER BB (#6–#10 | MAX SLOT {MAX_SLOTS_100})",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Max Slot:** `{MAX_SLOTS_100}` (Auto DD Brake) | **Risk:** `8%`",
        f"- **Pool Top 7:** `{', '.join(TOP_7)}`",
        f"- **Pool 10 Koin Asli:** `{', '.join(TOP_10)}`",
        "",
        "| Strategi (WR >70%–86%) | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (Avg Win / Avg Loss) | WR / PF / MaxSL / DD | WF 90H | Roll 12B (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for sc in SCENARIOS:
        r1 = run_sim_exact(precomp, btc_pc, specs, all_ts, a_start, mid_ms, sc)
        r2 = run_sim_exact(precomp, btc_pc, specs, all_ts, mid_ms, a_end, sc)
        rf = run_sim_exact(precomp, btc_pc, specs, all_ts, a_start, a_end, sc)

        # Walk-Forward 90H
        n_q = max(1, int((a_end - a_start) // (90 * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * 90 * day_ms
            qe = min(a_end, qs + 90 * day_ms)
            if run_sim_exact(precomp, btc_pc, specs, all_ts, qs, qe, sc)["growth"] > 0:
                wf_pos += 1

        # Rolling 12 Bulan (12 titik start x 360H)
        span_roll = max(1, (a_end - 360 * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + 360 * day_ms)
            rr = run_sim_exact(precomp, btc_pc, specs, all_ts, rs, re, sc)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{sc['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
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
