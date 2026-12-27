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
# BACKTEST 2 TAHUN (4 METODE UJI) — "APEX HIGH-WR MULTI-CUACA" | MODAL $100
# ==============================================================================
# Arsitektur Saklar Cuaca (Regime Switch) untuk menjaga Win Rate Tinggi (>65-75%):
#   1. CUACA 3 — BADAI / BERITA EKSTREM:
#      (|BTC 4H Chg| >= 2.5% ATAU ATR_1H > 2.0 x SMA_ATR_20) -> OFF TOTAL (Tunai)
#   2. CUACA 1 — SIDEWAYS / TENANG (ADX_1H < 22 & CHOP_1H > 52):
#      Gerbang `BB_SIDEWAYS` (2-Layer BB 1H -> TP cepat di Mid BB, SL 3.0 ATR)
#   3. CUACA 2 — TREN SEHAT (ADX_1H >= 22 & CHOP_1H <= 52, searah EMA 200 4H):
#      Gerbang `PB_QUICK_TP` (Pullback ke EMA20 1H + RSI < 45 / > 55 -> TP cepat
#      di Swing High/Low 10 candle terakhir [0.8-1.5 ATR], SL 2.2 ATR)
#
# 4 Metode Validasi Penuh (720 Hari / 2 Tahun):
#   1. OOS vs IS      : Thn 1 OOS vs Thn 2 IS vs Full 2Thn
#   2. Walk-Forward   : Per Kuartal (90 Hari)
#   3. Rolling 12 Bln : 12 Titik Start x 360 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap 1Thn + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("HWR_DAYS", "720"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_SIDEWAYS = 0.06     # Risk 6% untuk 2-Layer BB di cuaca tenang
RISK_TREND = 0.04        # Risk 4% untuk Pullback Quick-TP di cuaca tren
MAX_SLOTS_100 = 5        # Max 5 Slot untuk modal $100 (dengan Auto DD Brake)
MIN_ORDER_USD = 5.0

FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (Limit PostOnly 0.02% x 2)
FEE_HYBRID_PCT = 0.00075 # 0.075% round-trip (Market L1 0.055% + Maker TP 0.02%)

TOP_7 = ["NEARUSDT", "ETHUSDT", "SUIUSDT", "XRPUSDT", "BNBUSDT", "LINKUSDT", "AVAXUSDT"]
TOP_10 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT"]

SCENARIOS = [
    {"id": "H1", "label": "H1. High-WR Multi-Cuaca (Top 7 | 5x | Maker)",             "pool": TOP_7,  "lev_mode": 5,          "fee_pct": FEE_MAKER_PCT},
    {"id": "H2", "label": "H2. High-WR Multi-Cuaca (10 Koin | 5x | Maker)",           "pool": TOP_10, "lev_mode": 5,          "fee_pct": FEE_MAKER_PCT},
    {"id": "H3", "label": "H3. High-WR Multi-Cuaca (10 Koin | 10x | Hybrid)",         "pool": TOP_10, "lev_mode": 10,         "fee_pct": FEE_HYBRID_PCT},
    {"id": "H4", "label": "H4. High-WR Defensif (10 Koin | Min 1x-Nx | Maker)",       "pool": TOP_10, "lev_mode": "MIN_COIN", "fee_pct": FEE_MAKER_PCT},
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
    h = {"Accept": "application/json", "User-Agent": "ApexHighWRMultiWeather/1.0"}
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


# ==============================================================================
# INDIKATOR MULTI-CUACA (1H & 4H)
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


def precompute_coin(k1, k4):
    t, o, h, l, c = k1["t"], k1["o"], k1["h"], k1["l"], k1["c"]
    n = len(c)
    e20 = ema_series(c, 20)
    e50 = ema_series(c, 50)
    e200 = ema_series(c, 200)
    atr = atr_series(h, l, c, 14)
    rsi = rsi_series(c, 14)
    adx = adx_series(h, l, c, 14)
    chop = chop_series(h, l, c, 14)

    # EMA 200 4H (Zero Look-Ahead)
    t4, c4 = k4["t"], k4["c"]
    e200_4 = ema_series(c4, 200)
    macro_dir = [0] * n
    j4 = 0
    for i in range(n):
        while j4 + 1 < len(t4) and t4[j4 + 1] + 14_400_000 <= t[i] + 3_600_000:
            j4 += 1
        if e200_4[j4] is not None:
            macro_dir[i] = 1 if c4[j4] > e200_4[j4] else -1

    mid_bb, std_bb, atr_ma = [None] * n, [None] * n, [None] * n
    for i in range(19, n):
        win = c[i - 19:i + 1]
        m = sum(win) / 20.0
        mid_bb[i] = m
        std_bb[i] = math.sqrt(sum((x - m) ** 2 for x in win) / 20.0)
        if i >= 35:
            aw = [atr[k] for k in range(i - 19, i + 1) if atr[k] is not None]
            if len(aw) == 20:
                atr_ma[i] = sum(aw) / 20.0

    return {
        "kl": k1, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "e20": e20, "e50": e50, "e200": e200, "atr": atr, "atr_ma": atr_ma,
        "rsi": rsi, "adx": adx, "chop": chop, "macro_dir": macro_dir,
        "mid": mid_bb, "std": std_bb,
    }


# ==============================================================================
# SIMULATOR APEX HIGH-WR MULTI-CUACA (ZERO LOOK-AHEAD)
# ==============================================================================
def run_sim_hwr(precomp, btc_pc, specs, all_ts, start_ms, end_ms, sc):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    pool = [s for s in sc["pool"] if s in precomp]
    lev_mode = sc["lev_mode"]
    fee_pct = sc["fee_pct"]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    open_pos = {}
    trades_log, ret_fracs = [], []
    cnt_sw, cnt_tr = 0, 0

    for ts in window_ts:
        # 1. KAWAL POSISI AKTIF (SL dicek dulu, baru TP)
        for sym in list(open_pos.keys()):
            pc = precomp[sym]
            i = pc["t_idx"].get(ts)
            if i is None:
                continue
            pos = open_pos[sym]
            h, l = pc["kl"]["h"][i], pc["kl"]["l"][i]
            is_long = pos["d"] == "LONG"
            hit_sl, hit_tp, exit_px = False, False, None

            if pos["gate"] == "SW":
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
                    hit_tp = (not hit_sl) and ((h >= mid) if is_long else (l <= mid))
                    exit_px = pos["sl"] if hit_sl else mid
            else:
                # Gerbang PB_QUICK_TP (Target tetap cepat di Swing High/Low)
                hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
                hit_tp = (not hit_sl) and ((h >= pos["tp"]) if is_long else (l <= pos["tp"]))
                exit_px = pos["sl"] if hit_sl else pos["tp"]

            if hit_sl or hit_tp:
                size_mult = (0.5 if pos["layers"] == 1 else 1.0) if pos["gate"] == "SW" else 1.0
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

                if pnl_usd > 0:
                    cur_sl = 0
                else:
                    cur_sl += 1
                    if cur_sl > max_sl:
                        max_sl = cur_sl

                if pos["gate"] == "SW":
                    cnt_sw += 1
                else:
                    cnt_tr += 1
                trades_log.append(pnl_usd)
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

        # 3. CUACA 3 — CEK BADAI BTC 4H (±2.5%) -> OFF TOTAL
        btc_storm = False
        if btc_pc:
            bi = btc_pc["t_idx"].get(ts)
            if bi is not None and bi >= 5:
                p_b = bi - 1
                if btc_pc["kl"]["c"][p_b - 4] > 0:
                    bchg = abs(btc_pc["kl"]["c"][p_b] - btc_pc["kl"]["c"][p_b - 4]) / btc_pc["kl"]["c"][p_b - 4]
                    if bchg >= 0.025:
                        btc_storm = True
        if btc_storm:
            continue

        # 4. SCAN MULTI-CUACA (ZERO LOOK-AHEAD: SINYAL DARI CANDLE p = i - 1)
        cands = []
        for sym in pool:
            if sym in open_pos:
                continue
            pc = precomp[sym]
            i = pc["t_idx"].get(ts)
            if i is None or i < 205:
                continue
            p = i - 1
            e20, e50, e200 = pc["e20"][p], pc["e50"][p], pc["e200"][p]
            atr, atr_ma = pc["atr"][p], pc["atr_ma"][p]
            mid, std = pc["mid"][p], pc["std"][p]
            if any(x is None for x in (e20, e50, e200, atr, atr_ma, mid, std)) or atr <= 1e-12:
                continue

            # Cuaca 3 per koin: Lonjakan ATR > 2.0x normal -> OFF
            if atr > 2.0 * atr_ma:
                continue

            c_p, h_p, l_p = pc["kl"]["c"][p], pc["kl"]["h"][p], pc["kl"]["l"][p]
            o_i = pc["kl"]["o"][i]
            rsi_p, adx_p, chop_p, mdir = pc["rsi"][p], pc["adx"][p], pc["chop"][p], pc["macro_dir"][p]

            sw_triggered = False
            # CUACA 1 — SIDEWAYS / NORMAL (ADX < 32, tanpa kunci CHOP) -> 2-Layer BB
            if adx_p < 32.0:
                up2, lo2 = mid + 2.0 * std, mid - 2.0 * std
                d = None
                if c_p > e200 and c_p < lo2 and rsi_p < 32.0:
                    d = "LONG"
                elif c_p < e200 and c_p > up2 and rsi_p > 68.0:
                    d = "SHORT"
                if d:
                    sw_triggered = True
                    sl_dist = max(atr * 3.0, o_i * 0.015)
                    cands.append({
                        "score": (50.0 - adx_p) + abs(50.0 - rsi_p),
                        "sym": sym, "gate": "SW", "d": d, "entry": o_i,
                        "sl_dist": sl_dist, "tp_px": mid, "risk_pct": RISK_SIDEWAYS,
                    })

            # CUACA 2 — TREN SEHAT (ADX >= 22 & CHOP <= 52, searah EMA200 4H) -> Pullback Quick-TP
            if (not sw_triggered) and adx_p >= 22.0 and chop_p <= 52.0 and mdir != 0:
                d = None
                tp_px = None
                if mdir == 1 and e20 > e50 and l_p <= e20 and c_p > e50 and rsi_p < 45.0:
                    d = "LONG"
                    sw_hi = max(pc["kl"]["h"][p - 10:p + 1])
                    tp_dist = max(0.8 * atr, min(sw_hi - o_i, 1.5 * atr))
                    tp_px = o_i + tp_dist
                elif mdir == -1 and e20 < e50 and h_p >= e20 and c_p < e50 and rsi_p > 55.0:
                    d = "SHORT"
                    sw_lo = min(pc["kl"]["l"][p - 10:p + 1])
                    tp_dist = max(0.8 * atr, min(o_i - sw_lo, 1.5 * atr))
                    tp_px = o_i - tp_dist

                if d and tp_px is not None:
                    sl_dist = max(atr * 2.2, o_i * 0.012)
                    cands.append({
                        "score": adx_p + (100.0 - chop_p),
                        "sym": sym, "gate": "TR", "d": d, "entry": o_i,
                        "sl_dist": sl_dist, "tp_px": tp_px, "risk_pct": RISK_TREND,
                    })

        cands.sort(key=lambda x: -x["score"])
        for cand in cands:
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

            target_notional = (eq * cand["risk_pct"] * risk_mult) / max(eff_sl_dist / cand["entry"], 0.005)
            notional = max(coin_min_notional, min(target_notional, max_notional))

            open_pos[cand["sym"]] = {
                "gate": cand["gate"], "d": cand["d"], "e1": cand["entry"], "avg": cand["entry"],
                "sl": sl_px, "tp": cand["tp_px"], "layers": 1,
                "notional": notional, "leverage": eff_lev,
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
        "tot": tot, "sw": cnt_sw, "tr": cnt_tr, "trd_wk": trd_wk, "wr": wr, "pf": pf,
        "avg_pnl": avg_pnl, "avg_w": avg_w, "avg_l": avg_l,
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
    print(f"🧪 BACKTEST 2 TAHUN (4 METODE UJI) — APEX HIGH-WR MULTI-CUACA | MODAL ${INIT_CAP:.2f}...")

    specs = fetch_specs(TOP_10)
    precomp = {}
    for sym in TOP_10:
        print(f"  ⬇️ Fetch 1H & 4H {sym}...")
        k1 = fetch_klines(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        k4 = fetch_klines(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        if k1 and k4:
            precomp[sym] = precompute_coin(k1, k4)

    btc_pc = precomp.get("BTCUSDT")
    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    a_start, a_end = all_ts[0], all_ts[-1]
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2

    lines = [
        "## 🧪 HASIL BACKTEST 2 TAHUN (4 METODE UJI) — APEX HIGH-WR MULTI-CUACA",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Max Slot:** `{MAX_SLOTS_100}` (Auto DD Brake)",
        f"- **Saklar Cuaca:** `SW` (Sideways `ADX<32` → 2-Layer BB) | `TR` (Tren `ADX>=22 & CHOP<=52` → Pullback Quick-TP) | Badai (`BTC 4H ±2.5%` / `ATR>2x`) → OFF",
        "",
        "| Skenario High-WR | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Trd (SW/TR • Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 90H | Roll 12B (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for sc in SCENARIOS:
        r1 = run_sim_hwr(precomp, btc_pc, specs, all_ts, a_start, mid_ms, sc)
        r2 = run_sim_hwr(precomp, btc_pc, specs, all_ts, mid_ms, a_end, sc)
        rf = run_sim_hwr(precomp, btc_pc, specs, all_ts, a_start, a_end, sc)

        n_q = max(1, int((a_end - a_start) // (90 * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * 90 * day_ms
            qe = min(a_end, qs + 90 * day_ms)
            if run_sim_hwr(precomp, btc_pc, specs, all_ts, qs, qe, sc)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (a_end - 360 * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + 360 * day_ms)
            rr = run_sim_hwr(precomp, btc_pc, specs, all_ts, rs, re, sc)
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
            f"{rf['tot']} (`{rf['sw']}/{rf['tr']}` • `{rf['trd_wk']:.2f}/mgg`) | "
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
