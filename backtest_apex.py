import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# STRESS TEST B3 v2 — FILTER ANTI-CHOP BTC 4H + MAX 2 SLOT (730 HARI • 0.21% RT)
# ==============================================================================
# Tujuan Uji v2:
#   Mengatasi correlated drawdown B3 (-43.9% s/d -57.9% pada uji v1) tanpa
#   memotong ekor kanan Pure Runner (+11.3R), dengan dua perbaikan struktural:
#     1. Filter Anti-Chop BTC 4H (Zero Look-Ahead): hanya izinkan breakout
#        ketika BTC 4H benar-benar trending (ADX >= ambang & CHOP <= ambang).
#     2. Pembatasan korelasi: Max 2 Slot serentak dengan Risk 1.5% - 2.0%.
#   Seluruh profil diuji pada friksi Stress Slippage (0.210% RT).
#
# 4 Profil A/B yang Diadu (Modal $100 | Lev 5x | Pure Runner | 0.210% RT):
#   P1. B3 Ref (No Anti-Chop)        : Risk 2.0% | Max 2 Slot | Tanpa filter ADX/CHOP
#   P2. B3 + BTC Anti-Chop Moderat   : Risk 2.0% | Max 2 Slot | BTC 4H ADX>=20, CHOP<=52
#   P3. B3 + BTC Anti-Chop Ketat     : Risk 2.0% | Max 2 Slot | BTC 4H ADX>=23, CHOP<=48
#   P4. B3 + Anti-Chop Mod (DD<20%)  : Risk 1.5% | Max 2 Slot | BTC 4H ADX>=20, CHOP<=52
#
# 4 Metode Validasi Penuh (Default 730 Hari / 2 Tahun):
#   1. OOS vs IS    : Tahun 1 OOS (365H) vs Tahun 2 IS (365H) vs Full 730H
#   2. Walk-Forward : Per 60 Hari (12 Blok x 2 Bulan)
#   3. Rolling 12x  : 12 Titik Start x 180 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo  : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "20"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MIN_ORDER_USD = 5.0

FEE_TAKER_SIDE = 0.00055
STRESS_SLIP_SIDE = float(os.getenv("STRESS_SLIP_SIDE", "0.00050"))  # +0.05%/sisi -> 0.21% RT

PROFILES = [
    {
        "id": "P1",
        "label": "P1. B3 Ref No-Filter (Risk 2.0% | 2 Slot)",
        "risk_pct": 0.020,
        "max_slots": 2,
        "btc_adx_min": 0.0,
        "btc_chop_max": 100.0,
    },
    {
        "id": "P2",
        "label": "P2. B3 + BTC Anti-Chop Mod (ADX>=20, CHOP<=52 | 2.0%)",
        "risk_pct": 0.020,
        "max_slots": 2,
        "btc_adx_min": 20.0,
        "btc_chop_max": 52.0,
    },
    {
        "id": "P3",
        "label": "P3. B3 + BTC Anti-Chop Ketat (ADX>=23, CHOP<=48 | 2.0%)",
        "risk_pct": 0.020,
        "max_slots": 2,
        "btc_adx_min": 23.0,
        "btc_chop_max": 48.0,
    },
    {
        "id": "P4",
        "label": "P4. B3 + BTC Anti-Chop Mod (ADX>=20, CHOP<=52 | 1.5%)",
        "risk_pct": 0.015,
        "max_slots": 2,
        "btc_adx_min": 20.0,
        "btc_chop_max": 52.0,
    },
]

# Parameter Inti B3 terkunci (Pure Runner, tanpa partial)
B3_CFG = {
    "dc_len": 24,
    "rvol_min": 1.6,
    "body_min": 0.50,
    "sl_atr_mult": 2.0,
    "trail_atr_mult": 2.8,
    "trail_activate_r": 1.5,
    "max_hold_bars": 120,
}

EXCLUDE_SYMS = {"USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT"}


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
    h = {"Accept": "application/json", "User-Agent": "ApexB3AntiChopV2/2.0"}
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


def fetch_top_liquid_coins(top_n=20, min_turnover=15_000_000.0):
    res = api_get("/v5/market/tickers", {"category": "linear"})
    rows = []
    for it in res.get("list", []):
        sym = it.get("symbol", "")
        if (not sym.endswith("USDT")) or (sym in EXCLUDE_SYMS):
            continue
        t24 = float(it.get("turnover24h", 0.0) or 0.0)
        if t24 >= min_turnover:
            rows.append((t24, sym))
    rows.sort(key=lambda x: -x[0])
    coins = [s for _, s in rows[:top_n]]
    if "BTCUSDT" not in coins:
        coins.insert(0, "BTCUSDT")
    return coins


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


def fetch_klines_range(symbol, interval, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    for _ in range(30):
        res = api_get("/v5/market/kline", {
            "category": "linear",
            "symbol": symbol,
            "interval": str(interval),
            "limit": 1000,
            "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if start_ms <= ts <= end_ms:
                all_rows[ts] = (
                    ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                )
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms or len(raw) < 2:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    ordered = sorted(all_rows.values(), key=lambda x: x[0])
    if not ordered:
        return None
    return {
        "t": [x[0] for x in ordered],
        "o": [x[1] for x in ordered],
        "h": [x[2] for x in ordered],
        "l": [x[3] for x in ordered],
        "c": [x[4] for x in ordered],
        "v": [x[5] for x in ordered],
    }


# ------------------------------------------------------------------------------
# INDIKATOR (EMA, ATR, ADX, CHOP, BB-WIDTH, RVOL)
# ------------------------------------------------------------------------------

def calc_ema_series(values, period):
    n = len(values)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / float(period)
    out[period - 1] = ema
    for i in range(period, n):
        ema = values[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_atr_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    atr = sum(trs[1:period + 1]) / float(period)
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / float(period)
        out[i] = atr
    return out


def calc_adx_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n < period * 2 + 2:
        return out
    tr, pdm, mdm = [0.0] * n, [0.0] * n, [0.0] * n
    for i in range(1, n):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))

    tr_s = sum(tr[1:period + 1])
    p_s = sum(pdm[1:period + 1])
    m_s = sum(mdm[1:period + 1])
    dx_vals = []
    for i in range(period, n):
        if i > period:
            tr_s = tr_s - (tr_s / period) + tr[i]
            p_s = p_s - (p_s / period) + pdm[i]
            m_s = m_s - (m_s / period) + mdm[i]
        if tr_s <= 1e-12:
            dx = 0.0
        else:
            pdi = 100.0 * (p_s / tr_s)
            mdi = 100.0 * (m_s / tr_s)
            denom = pdi + mdi
            dx = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
        dx_vals.append((i, dx))

    if len(dx_vals) < period:
        return out
    adx = sum(x[1] for x in dx_vals[:period]) / float(period)
    out[dx_vals[period - 1][0]] = adx
    for idx_k in range(period, len(dx_vals)):
        bar_i, dx = dx_vals[idx_k]
        adx = (adx * (period - 1) + dx) / float(period)
        out[bar_i] = adx
    return out


def calc_chop_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    log_p = math.log10(float(period))
    for i in range(period, n):
        sum_tr = sum(trs[i - period + 1:i + 1])
        hh = max(h[i - period + 1:i + 1])
        ll = min(l[i - period + 1:i + 1])
        rng = hh - ll
        out[i] = 50.0 if (rng <= 1e-12 or sum_tr <= 1e-12) else (100.0 * math.log10(sum_tr / rng) / log_p)
    return out


def calc_bb_width_series(c, period=20):
    n = len(c)
    out = [None] * n
    for i in range(period, n):
        win = c[i - period + 1:i + 1]
        mean = sum(win) / float(period)
        if mean <= 1e-12:
            continue
        var = sum((x - mean) ** 2 for x in win) / float(period)
        out[i] = (4.0 * math.sqrt(max(0.0, var))) / mean
    return out


def calc_rvol_series(v, period=20):
    n = len(v)
    out = [0.0] * n
    for i in range(period, n):
        avg_v = sum(v[i - period:i]) / float(period)
        out[i] = (v[i] / avg_v) if avg_v > 1e-12 else 0.0
    return out


def build_4h_state_map(kl_4h):
    """Kembalikan list (ts_close_ms, bias_ema100, adx14, chop14) secara Zero Look-Ahead."""
    t, h, l, c = kl_4h["t"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    ema100 = calc_ema_series(c, 100)
    adx14 = calc_adx_series(h, l, c, 14)
    chop14 = calc_chop_series(h, l, c, 14)
    out = []
    for i in range(100, len(t)):
        if None in (ema100[i], adx14[i], chop14[i]):
            continue
        bias = "BULL" if c[i] > ema100[i] else "BEAR"
        out.append((t[i] + 14_400_000, bias, adx14[i], chop14[i]))
    return out


def lookup_4h_state(state_map, ts_ms, ptr_hint=0):
    n = len(state_map)
    p = ptr_hint
    while p + 1 < n and state_map[p + 1][0] <= ts_ms:
        p += 1
    if p < n and state_map[p][0] <= ts_ms:
        _, bias, adx, chop = state_map[p]
        return bias, adx, chop, p
    return "NEUTRAL", 0.0, 100.0, p


# ------------------------------------------------------------------------------
# SCANNER SINYAL B3 (MENYIMPAN METADATA BTC_ADX & BTC_CHOP UNTUK FILTER A/B)
# ------------------------------------------------------------------------------

def scan_b3_signals(sym, kl_1h, state_4h_coin, state_4h_btc, slip_side):
    """Scan sinyal B3 Pure Runner sekali per koin; simpan btc_adx & btc_chop untuk uji A/B."""
    t, o, h, l, c, v = kl_1h["t"], kl_1h["o"], kl_1h["h"], kl_1h["l"], kl_1h["c"], kl_1h["v"]
    n = len(t)
    dc = B3_CFG["dc_len"]
    if n < 120:
        return []

    atr14 = calc_atr_series(h, l, c, 14)
    bbw = calc_bb_width_series(c, 20)
    rvol = calc_rvol_series(v, 20)
    taker_cost = FEE_TAKER_SIDE + slip_side

    signals = []
    ptr_c, ptr_b = 0, 0
    cooldown_until_idx = 0

    for i in range(100, n - 2):
        if i < cooldown_until_idx:
            continue
        if atr14[i] is None or bbw[i] is None:
            continue
        if rvol[i] < B3_CFG["rvol_min"]:
            continue

        hist_bbw = [x for x in bbw[max(20, i - 50):i] if x is not None]
        if len(hist_bbw) < 20:
            continue
        p40_bbw = percentile(sorted(hist_bbw), 40)
        if not any((bbw[k] is not None and bbw[k] <= p40_bbw) for k in range(i - 3, i)):
            continue

        prev_hi = max(h[i - dc:i])
        prev_lo = min(l[i - dc:i])
        body = abs(c[i] - o[i])
        rng = max(1e-12, h[i] - l[i])
        if (body / rng) < B3_CFG["body_min"]:
            continue

        direction = None
        if c[i] > prev_hi and c[i] > o[i]:
            direction = "LONG"
        elif c[i] < prev_lo and c[i] < o[i]:
            direction = "SHORT"
        if direction is None:
            continue

        bc, _, _, ptr_c = lookup_4h_state(state_4h_coin, t[i], ptr_c)
        bb, btc_adx, btc_chop, ptr_b = lookup_4h_state(state_4h_btc, t[i], ptr_b)
        need = "BULL" if direction == "LONG" else "BEAR"
        if bc != need or bb != need:
            continue

        i_entry = i + 1
        entry = o[i_entry]
        atr_in = atr14[i]
        if entry <= 0 or atr_in <= 1e-12:
            continue

        is_long = (direction == "LONG")
        sl_dist = max(B3_CFG["sl_atr_mult"] * atr_in, entry * 0.010)
        if (sl_dist / entry) > 0.08:
            continue

        cur_sl = (entry - sl_dist) if is_long else (entry + sl_dist)
        be_px = (entry * (1.0 + 2.0 * taker_cost + 0.0005)) if is_long else (entry * (1.0 - 2.0 * taker_cost - 0.0005))

        peak_px = entry
        trail_active = False
        exit_idx = i_entry
        exit_px = None
        exit_reason = "MAX_HOLD"

        max_end = min(n, i_entry + B3_CFG["max_hold_bars"])
        for k in range(i_entry, max_end):
            hit_sl = (l[k] <= cur_sl) if is_long else (h[k] >= cur_sl)
            if hit_sl:
                exit_px = cur_sl
                exit_idx = k
                exit_reason = "TRAIL" if trail_active else "SL"
                break

            atr_k = atr14[k] if atr14[k] is not None else atr_in
            if is_long:
                if h[k] > peak_px:
                    peak_px = h[k]
                if (peak_px - entry) >= sl_dist * B3_CFG["trail_activate_r"]:
                    trail_active = True
                    new_sl = max(be_px, peak_px - B3_CFG["trail_atr_mult"] * atr_k)
                    if new_sl > cur_sl:
                        cur_sl = new_sl
            else:
                if l[k] < peak_px:
                    peak_px = l[k]
                if (entry - peak_px) >= sl_dist * B3_CFG["trail_activate_r"]:
                    trail_active = True
                    new_sl = min(be_px, peak_px + B3_CFG["trail_atr_mult"] * atr_k)
                    if new_sl < cur_sl:
                        cur_sl = new_sl

        if exit_px is None:
            exit_idx = max_end - 1
            exit_px = c[exit_idx]

        pnl_pct = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
        fee_pct = 2.0 * taker_cost
        r_mult = (pnl_pct - fee_pct) / (sl_dist / entry)

        signals.append({
            "entry_ts": t[i_entry],
            "exit_ts": t[exit_idx],
            "sym": sym,
            "dir": direction,
            "entry": entry,
            "sl_dist": sl_dist,
            "pnl_pct": pnl_pct,
            "fee": fee_pct,
            "r_mult": r_mult,
            "reason": exit_reason,
            "btc_adx": btc_adx,
            "btc_chop": btc_chop,
            "score": rvol[i] * (body / rng),
        })
        cooldown_until_idx = exit_idx + 2

    return signals


# ------------------------------------------------------------------------------
# SIMULATOR PORTOFOLIO & MONTE CARLO
# ------------------------------------------------------------------------------

def run_sim_portfolio(all_signals, specs, start_ms, end_ms, pr):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs, r_mults = [], [], []

    adx_min = pr["btc_adx_min"]
    chop_max = pr["btc_chop_max"]
    risk_pct = pr["risk_pct"]
    max_slots = pr["max_slots"]

    cands = [
        s for s in all_signals
        if start_ms <= s["entry_ts"] <= end_ms
        and s["btc_adx"] >= adx_min
        and s["btc_chop"] <= chop_max
    ]
    cands.sort(key=lambda x: (x["entry_ts"], -x["score"]))

    active_exits = []
    for ev in cands:
        if eq < 2.0:
            break
        ts = ev["entry_ts"]
        active_exits = [x for x in active_exits if x[0] > ts]
        if any(x[1] == ev["sym"] for x in active_exits):
            continue

        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, max_slots
        if dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, 1
        elif dd_now >= 0.10:
            risk_mult = 0.75

        if len(active_exits) >= allow_slots:
            continue

        sp = specs.get(ev["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        max_not = (eq / float(max_slots)) * 0.95 * float(eff_lev)
        coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
        if max_not < coin_min:
            continue

        sl_frac = max(ev["sl_dist"] / ev["entry"], 0.005)
        notional = max(coin_min, min((eq * risk_pct * risk_mult) / sl_frac, max_not))
        used_margin = notional / float(eff_lev)
        pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        r_mults.append(ev["r_mult"])

        active_exits.append((ev["exit_ts"], ev["sym"]))
        if pnl_usd > 0:
            cur_sl = 0
        else:
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl
        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    best_r = max(r_mults) if r_mults else 0.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot,
        "trd_wk": tot / weeks_span,
        "wr": wr,
        "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "best_r": best_r,
        "max_sl": max_sl,
        "max_dd": max_dd,
        "eq": eq,
        "growth": growth,
        "ret_fracs": ret_fracs,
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

    k_half = max(1, n // 2)
    bt_gs = []
    for _ in range(n_runs):
        seq = rng.choices(ret_fracs, k=k_half)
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
    day_ms = 86_400_000
    start_ms = end_ms - SCAN_DAYS * day_ms
    warmup_4h_ms = start_ms - 25 * day_ms
    warmup_1h_ms = start_ms - 7 * day_ms

    print(
        f"🛡️ STRESS TEST B3 v2 — ANTI-CHOP BTC 4H + MAX 2 SLOT (TOP {SCAN_TOP_N} KOIN • {SCAN_DAYS} HARI)..."
    )

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=15_000_000.0)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $15M).")
    specs = fetch_specs(coins)

    print("  📡 Mengambil data 4H BTCUSDT (EMA100 + ADX14 + CHOP14)...")
    btc_4h = fetch_klines_range("BTCUSDT", "240", warmup_4h_ms, end_ms)
    if not btc_4h:
        print("❌ Gagal mengambil data 4H BTCUSDT.")
        return
    btc_state_4h = build_4h_state_map(btc_4h)

    all_signals = []
    for idx, sym in enumerate(coins, 1):
        print(f"  ⬇️ Unduh & Scan 2Y [{idx}/{len(coins)}] {sym}...")
        kl_4h = btc_4h if sym == "BTCUSDT" else fetch_klines_range(sym, "240", warmup_4h_ms, end_ms)
        kl_1h = fetch_klines_range(sym, "60", warmup_1h_ms, end_ms)
        if not kl_4h or not kl_1h:
            continue
        coin_state_4h = btc_state_4h if sym == "BTCUSDT" else build_4h_state_map(kl_4h)
        all_signals.extend(scan_b3_signals(sym, kl_1h, coin_state_4h, btc_state_4h, STRESS_SLIP_SIDE))

    mid_ms = start_ms + (end_ms - start_ms) // 2
    wf_days = 60
    roll_days = 180 if SCAN_DAYS >= 540 else 90

    lines = [
        f"## 🛡️ HASIL STRESS TEST B3 v2 — ANTI-CHOP BTC 4H + MAX 2 SLOT (TOP {len(coins)} KOIN • {SCAN_DAYS} HARI)",
        (
            f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | "
            f"**Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Pure Runner (No Partial)**"
        ),
        (
            f"- **Friksi Stress Test:** Taker Fee `0.055%`/sisi + Slippage `{STRESS_SLIP_SIDE*100:.3f}%`/sisi "
            f"= **`{(FEE_TAKER_SIDE + STRESS_SLIP_SIDE)*200:.3f}%` RT** di semua profil"
        ),
        "",
        f"| Profil B3 v2 (Max 2 Slot • Stress 0.21% RT) | Tahun 1 OOS | Tahun 2 IS | Full 2Y (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | Best R | WR / PF / MaxSL / DD | WF {wf_days}H | Roll 12x{roll_days}H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for pr in PROFILES:
        r1 = run_sim_portfolio(all_signals, specs, start_ms, mid_ms, pr)
        r2 = run_sim_portfolio(all_signals, specs, mid_ms, end_ms, pr)
        rf = run_sim_portfolio(all_signals, specs, start_ms, end_ms, pr)

        n_m = max(1, int((end_ms - start_ms) // (wf_days * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * wf_days * day_ms
            qe = min(end_ms, qs + wf_days * day_ms)
            if run_sim_portfolio(all_signals, specs, qs, qe, pr)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - roll_days * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + roll_days * day_ms)
            rr = run_sim_portfolio(all_signals, specs, rs, re, pr)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)

        lines.append(
            f"| **{pr['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.1f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"`+{rf['best_r']:.1f}R` | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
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
