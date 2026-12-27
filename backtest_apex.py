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
# TURNAMEN 5 KANDIDAT HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL $100 • MAX 5 SLOT)
# ==============================================================================
# Menguji 5 strategi ber-WR tinggi secara mandiri (apples-to-apples: 10 Koin,
# Leverage 5x, Fee Maker 0.04%, Risk 4%, Auto DD Brake) untuk mencari pasangan
# terbaik bagi `PB_QUICK_TP` (khususnya yang HIJAU di Tahun 2 IS):
#   C1. SFP / Liquidity Sweep Fade (1H)   : Panen fakeout 20-bar (ADX < 28)
#   C2. Connors RSI(2) Snapback (1H)      : Panik singkat searah EMA200 -> TP EMA5
#   C3. Rolling VWAP 48H ±2.2σ Reversion  : Melar dari VWAP + wick -> TP VWAP
#   C4. Time-Stop Mean Reversion (16H)    : Z-Score ±2.0 + potong paksa di 16 jam
#   C5. Extreme Exhaustion Fade (4H->1H)  : Euforia/panik 4H >= 3 ATR -> TP EMA10
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("TOURNEY_DAYS", "720"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_PCT = 0.04
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip

TOP_10 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT"]

CANDIDATES = [
    {"id": "C1", "label": "C1. SFP Liquidity Sweep Fade (1H | ADX<28)"},
    {"id": "C2", "label": "C2. Connors RSI(2) Snapback (1H | TP EMA5)"},
    {"id": "C3", "label": "C3. Rolling VWAP 48H ±2.2σ Reversion (1H)"},
    {"id": "C4", "label": "C4. Time-Stop Mean Reversion (1H | Max 16H)"},
    {"id": "C5", "label": "C5. Extreme Exhaustion Fade (4H>=3ATR -> 1H)"},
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
    h = {"Accept": "application/json", "User-Agent": "Apex5CandTourney/1.0"}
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
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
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
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }


# ==============================================================================
# INDIKATOR LENGKAP UNTUK 5 KANDIDAT (1H & 4H)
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


def precompute_coin(k1, k4):
    t, o, h, l, c, v = k1["t"], k1["o"], k1["h"], k1["l"], k1["c"], k1["v"]
    n = len(c)
    e5 = ema_series(c, 5)
    e10 = ema_series(c, 10)
    e200 = ema_series(c, 200)
    atr = atr_series(h, l, c, 14)
    rsi2 = rsi_series(c, 2)
    rsi14 = rsi_series(c, 14)
    adx = adx_series(h, l, c, 14)

    mid_bb, z_s = [None] * n, [0.0] * n
    don_hi, don_lo = [None] * n, [None] * n
    vwap, vwap_sd = [None] * n, [None] * n
    tp = [(h[i] + l[i] + c[i]) / 3.0 for i in range(n)]

    for i in range(20, n):
        wc = c[i - 19:i + 1]
        m = sum(wc) / 20.0
        sd = math.sqrt(sum((x - m) ** 2 for x in wc) / 20.0)
        mid_bb[i] = m
        z_s[i] = ((c[i] - m) / sd) if sd > 1e-12 else 0.0
        don_hi[i] = max(h[i - 20:i])
        don_lo[i] = min(l[i - 20:i])

    for i in range(47, n):
        sv = sum(v[i - 47:i + 1])
        if sv > 1e-12:
            vm = sum(tp[k] * v[k] for k in range(i - 47, i + 1)) / sv
            var = sum(v[k] * ((tp[k] - vm) ** 2) for k in range(i - 47, i + 1)) / sv
            vwap[i] = vm
            vwap_sd[i] = math.sqrt(max(0.0, var))

    t4, h4, l4, c4 = k4["t"], k4["h"], k4["l"], k4["c"]
    e20_4 = ema_series(c4, 20)
    atr4 = atr_series(h4, l4, c4, 14)
    rsi4 = rsi_series(c4, 14)
    exh4 = [0] * n
    j4 = 0
    for i in range(n):
        while j4 + 1 < len(t4) and t4[j4 + 1] + 14_400_000 <= t[i] + 3_600_000:
            j4 += 1
        if e20_4[j4] is not None and atr4[j4] is not None and atr4[j4] > 1e-12:
            dist = (c4[j4] - e20_4[j4]) / atr4[j4]
            if dist <= -3.0 and rsi4[j4] < 25.0:
                exh4[i] = 1
            elif dist >= 3.0 and rsi4[j4] > 75.0:
                exh4[i] = -1

    return {
        "kl": k1, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "e5": e5, "e10": e10, "e200": e200, "atr": atr,
        "rsi2": rsi2, "rsi14": rsi14, "adx": adx,
        "mid_bb": mid_bb, "z": z_s, "don_hi": don_hi, "don_lo": don_lo,
        "vwap": vwap, "vwap_sd": vwap_sd, "exh4": exh4,
    }


# ==============================================================================
# SIMULATOR STANDALONE UNTUK MASING-MASING DARI 5 KANDIDAT (ZERO LOOK-AHEAD)
# ==============================================================================
def run_sim_cand(precomp, specs, all_ts, start_ms, end_ms, cid):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    open_pos = {}
    trades_log, ret_fracs = [], []

    for ts in window_ts:
        # 1. KELOLA POSISI AKTIF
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
            exit_px = pos["sl"] if hit_sl else None

            if exit_px is None:
                if cid == "C1":
                    if (is_long and h >= pos["tp"]) or ((not is_long) and l <= pos["tp"]):
                        exit_px = pos["tp"]
                elif cid == "C2":
                    e5 = pc["e5"][i]
                    if e5 is not None and ((is_long and c > e5) or ((not is_long) and c < e5)):
                        exit_px = c
                elif cid == "C3":
                    vw = pc["vwap"][i]
                    if vw is not None and ((is_long and h >= vw) or ((not is_long) and l <= vw)):
                        exit_px = vw
                elif cid == "C4":
                    mb = pc["mid_bb"][i]
                    if mb is not None and ((is_long and h >= mb) or ((not is_long) and l <= mb)):
                        exit_px = mb
                    elif pos["bars"] >= 16:
                        exit_px = c  # Time-Stop 16 jam
                elif cid == "C5":
                    e10 = pc["e10"][i]
                    if e10 is not None and ((is_long and h >= e10) or ((not is_long) and l <= e10)):
                        exit_px = e10

            if exit_px is not None:
                pnl_pct = ((exit_px - pos["entry"]) / pos["entry"]) if is_long else ((pos["entry"] - exit_px) / pos["entry"])
                pnl_usd = (pos["notional"] * pnl_pct) - (pos["notional"] * FEE_MAKER_PCT)
                used_margin = pos["notional"] / float(pos["lev"])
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

        # 3. SCAN SINYAL (ZERO LOOK-AHEAD: p = i - 1, ENTRY DI o[i])
        cands = []
        for sym in TOP_10:
            if sym not in precomp or sym in open_pos:
                continue
            pc = precomp[sym]
            i = pc["t_idx"].get(ts)
            if i is None or i < 205:
                continue
            p = i - 1
            o_p, h_p, l_p, c_p = pc["kl"]["o"][p], pc["kl"]["h"][p], pc["kl"]["l"][p], pc["kl"]["c"][p]
            o_i = pc["kl"]["o"][i]
            atr = pc["atr"][p]
            if atr is None or atr <= 1e-12:
                continue

            d, sl_dist, tp_px, score = None, None, None, 0.0

            if cid == "C1":
                dh, dl, adx_p = pc["don_hi"][p], pc["don_lo"][p], pc["adx"][p]
                if dh is not None and dl is not None and adx_p < 28.0:
                    mid_r = (dh + dl) / 2.0
                    if l_p < dl and c_p > dl:
                        d = "LONG"
                        sl_dist = max(o_i - (l_p - 0.3 * atr), 1.0 * atr)
                        tp_px = o_i + max(0.8 * atr, min(mid_r - o_i, 1.5 * atr))
                        score = (dl - l_p) / atr
                    elif h_p > dh and c_p < dh:
                        d = "SHORT"
                        sl_dist = max((h_p + 0.3 * atr) - o_i, 1.0 * atr)
                        tp_px = o_i - max(0.8 * atr, min(o_i - mid_r, 1.5 * atr))
                        score = (h_p - dh) / atr

            elif cid == "C2":
                e200, r2 = pc["e200"][p], pc["rsi2"][p]
                if e200 is not None:
                    if c_p > e200 and r2 < 5.0:
                        d, sl_dist, score = "LONG", max(2.5 * atr, o_i * 0.012), (10.0 - r2)
                    elif c_p < e200 and r2 > 95.0:
                        d, sl_dist, score = "SHORT", max(2.5 * atr, o_i * 0.012), (r2 - 90.0)

            elif cid == "C3":
                vw, vsd = pc["vwap"][p], pc["vwap_sd"][p]
                rng = max(h_p - l_p, 1e-12)
                if vw is not None and vsd is not None and vsd > 1e-12:
                    if c_p < vw - 2.2 * vsd and ((min(o_p, c_p) - l_p) / rng >= 0.30):
                        d, sl_dist, score = "LONG", max(2.8 * atr, o_i * 0.015), (vw - c_p) / vsd
                    elif c_p > vw + 2.2 * vsd and ((h_p - max(o_p, c_p)) / rng >= 0.30):
                        d, sl_dist, score = "SHORT", max(2.8 * atr, o_i * 0.015), (c_p - vw) / vsd

            elif cid == "C4":
                e200, zp, r14 = pc["e200"][p], pc["z"][p], pc["rsi14"][p]
                if e200 is not None:
                    if c_p > e200 and zp < -2.0 and r14 < 35.0:
                        d, sl_dist, score = "LONG", max(2.8 * atr, o_i * 0.015), abs(zp)
                    elif c_p < e200 and zp > 2.0 and r14 > 65.0:
                        d, sl_dist, score = "SHORT", max(2.8 * atr, o_i * 0.015), abs(zp)

            elif cid == "C5":
                ex = pc["exh4"][p]
                if ex == 1 and c_p > o_p:
                    d, sl_dist, score = "LONG", max(2.5 * atr, o_i * 0.015), (c_p - o_p) / atr
                elif ex == -1 and c_p < o_p:
                    d, sl_dist, score = "SHORT", max(2.5 * atr, o_i * 0.015), (o_p - c_p) / atr

            if d:
                cands.append((score, sym, d, o_i, sl_dist, tp_px))

        cands.sort(key=lambda x: -x[0])
        for score, sym, d, entry, sl_dist, tp_px in cands:
            if len(open_pos) >= allow_slots:
                break
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            eff_lev = min(LEVERAGE, sp["max_lev"])
            margin_slot = (eq / float(base_slots)) * 0.95
            coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
            max_notional = margin_slot * float(eff_lev)
            if max_notional < coin_min:
                continue

            eff_sl = min(sl_dist, entry * (0.85 / float(eff_lev)))
            sl_px = (entry - eff_sl) if d == "LONG" else (entry + eff_sl)
            target_notional = (eq * RISK_PCT * risk_mult) / max(eff_sl / entry, 0.005)
            notional = max(coin_min, min(target_notional, max_notional))

            open_pos[sym] = {
                "d": d, "entry": entry, "sl": sl_px, "tp": tp_px,
                "notional": notional, "lev": eff_lev, "bars": 0,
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
    print(f"🧪 TURNAMEN 5 KANDIDAT HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL ${INIT_CAP:.2f})...")

    specs = fetch_specs(TOP_10)
    precomp = {}
    for sym in TOP_10:
        print(f"  ⬇️ Fetch 1H & 4H {sym}...")
        k1 = fetch_klines(sym, 60, start_ms - 220 * 3_600_000, end_ms)
        k4 = fetch_klines(sym, 240, start_ms - 220 * 14_400_000, end_ms)
        if k1 and k4:
            precomp[sym] = precompute_coin(k1, k4)

    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    a_start, a_end = all_ts[0], all_ts[-1]
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2

    lines = [
        "## 🏆 HASIL TURNAMEN 5 KANDIDAT HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL $100)",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Pool:** `10 Koin` | **Lev:** `{LEVERAGE}x` | **Risk:** `4%` | **Max Slot:** `{MAX_SLOTS_100}`",
        "",
        "| Kandidat Strategi | Thn 1 OOS | Thn 2 IS | Full 2Thn (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 90H | Roll 12B (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for cnd in CANDIDATES:
        cid = cnd["id"]
        r1 = run_sim_cand(precomp, specs, all_ts, a_start, mid_ms, cid)
        r2 = run_sim_cand(precomp, specs, all_ts, mid_ms, a_end, cid)
        rf = run_sim_cand(precomp, specs, all_ts, a_start, a_end, cid)

        n_q = max(1, int((a_end - a_start) // (90 * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * 90 * day_ms
            qe = min(a_end, qs + 90 * day_ms)
            if run_sim_cand(precomp, specs, all_ts, qs, qe, cid)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (a_end - 360 * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + 360 * day_ms)
            rr = run_sim_cand(precomp, specs, all_ts, rs, re, cid)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{cnd['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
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
