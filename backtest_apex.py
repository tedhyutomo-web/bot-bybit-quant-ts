import os
import sys
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# UJI FINAL BERSIH 2 TAHUN (730H): ALCHEMIST S2 [4H] — BLUE-CHIP MURNI
# ==============================================================================
# Tujuan: Menentukan secara definitif (GO / NO-GO) apakah Alchemist S2 [4H]
# benar-benar memiliki edge konsisten saat dibersihkan dari koin meme, koin baru,
# dan aset sintetis yang mencemari Top 20 sebelumnya.
#
# 4 Varian yang Diadu (Modal $100 | Lev 5x | Risk 2% | Daily Cap 3% | No BE):
#   V1. Top 10 Blue-Chip Murni — Baseline (HTF 1D ADX >= 18, SL 1.8 ATR, TP 2.5R)
#   V2. Top 5  Blue-Chip Murni — Baseline (BTC, ETH, SOL, XRP, BNB)
#   V3. Top 10 Blue-Chip Murni — Strict Macro (HTF 1D ADX >= 22, anti-chop Tahun 2)
#   V4. Top 5  Blue-Chip Murni — Strict Macro (HTF 1D ADX >= 22)
#
# Hanya menarik candle native 4H + 1D untuk 10 koin (~60 request API, <10 detik).
# 4 Metode Validasi Penuh + Gate Kelulusan Otomatis (GO / NO-GO).
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

TOP_10_BLUECHIP = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT",
    "DOGEUSDT", "SUIUSDT", "LINKUSDT", "AVAXUSDT", "ADAUSDT",
]
TOP_5_BLUECHIP = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT"]

INIT_CAP = float(os.getenv("INIT_CAP", "100.00"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.02"))
DAILY_LOSS_CAP_PCT = float(os.getenv("DAILY_LOSS_CAP_PCT", "0.03"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MAX_SLOTS_100 = int(os.getenv("MAX_SLOTS_100", "3"))
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (TP PostOnly)
FEE_TAKER_PCT = 0.0011   # 0.11% round-trip (SL / Time-Stop)
SLIPPAGE_TAKER = 0.0003  # 0.03% slippage buffer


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


def in_session_4h(ts_ms):
    dt_u = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return dt_u.hour in (4, 8, 12, 16)


# ==============================================================================
# BYBIT PUBLIC API CLIENT (NATIVE 4H & 1D)
# ==============================================================================

def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexAlchemistBlueChip2Y/1.0"}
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


def fetch_kline_native(symbol, interval_str, bar_ms, start_ms, end_ms, warmup_days=120):
    warmup_ms = start_ms - warmup_days * 86_400_000
    all_rows = {}
    cur_end = end_ms
    max_reqs = max(3, int((end_ms - warmup_ms) / (1000 * bar_ms)) + 4)
    prev_oldest = None
    for _ in range(max_reqs):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": interval_str, "limit": 1000, "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if warmup_ms <= ts <= end_ms:
                all_rows[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= warmup_ms or oldest_ts == prev_oldest:
            break
        prev_oldest = oldest_ts
        cur_end = oldest_ts - bar_ms
        time.sleep(0.02)
    if len(all_rows) < 60:
        return None
    s_ts = sorted(all_rows.keys())
    return {
        "t": s_ts,
        "o": [all_rows[x][0] for x in s_ts],
        "h": [all_rows[x][1] for x in s_ts],
        "l": [all_rows[x][2] for x in s_ts],
        "c": [all_rows[x][3] for x in s_ts],
        "v": [all_rows[x][4] for x in s_ts],
    }


# ==============================================================================
# INDIKATOR & PEMETAAN 1D -> 4H (ZERO LOOK-AHEAD)
# ==============================================================================

def calc_ema(vals, period):
    n = len(vals)
    out = [None] * n
    if n < period:
        return out
    k = 2.0 / (period + 1.0)
    ema = sum(vals[:period]) / float(period)
    out[period - 1] = ema
    for i in range(period, n):
        ema = vals[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def calc_atr(h, l, c, period=14):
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


def calc_adx(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period * 2:
        return out
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0

    atr = sum(tr[1:period + 1])
    p_sm = sum(pdm[1:period + 1])
    m_sm = sum(mdm[1:period + 1])
    dx_list = []
    for i in range(period + 1, n):
        atr = atr - (atr / period) + tr[i]
        p_sm = p_sm - (p_sm / period) + pdm[i]
        m_sm = m_sm - (m_sm / period) + mdm[i]
        pdi = (100.0 * p_sm / atr) if atr > 1e-12 else 0.0
        mdi = (100.0 * m_sm / atr) if atr > 1e-12 else 0.0
        denom = pdi + mdi
        dx = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0
        dx_list.append(dx)
        if len(dx_list) == period:
            out[i] = sum(dx_list) / float(period)
        elif len(dx_list) > period:
            out[i] = (out[i - 1] * (period - 1) + dx) / float(period)
    return out


def align_1d_to_4h(t_4h, kl_1d, min_adx_1d=18.0):
    n = len(t_4h)
    ht_t, ht_h, ht_l, ht_c = kl_1d["t"], kl_1d["h"], kl_1d["l"], kl_1d["c"]
    m = len(ht_t)

    e20 = calc_ema(ht_c, 20)
    e50 = calc_ema(ht_c, 50)
    adx = calc_adx(ht_h, ht_l, ht_c, 14)

    piv_hi = [None] * m
    piv_lo = [None] * m
    last_hi = last_lo = None
    for j in range(m):
        if j >= 2:
            c0, c1, c2 = ht_c[j - 2], ht_c[j - 1], ht_c[j]
            if c1 > c0 and c1 > c2:
                last_hi = c1
            if c1 < c0 and c1 < c2:
                last_lo = c1
        piv_hi[j] = last_hi
        piv_lo[j] = last_lo

    trend_map = [0] * n
    msnr_hi_map = [None] * n
    msnr_lo_map = [None] * n

    j = -1
    for i in range(n):
        ti = t_4h[i]
        while (j + 1) < m and (ht_t[j + 1] + 86_400_000) <= ti:
            j += 1
        if j >= 0:
            if e50[j] is not None and e20[j] is not None and adx[j] is not None:
                if adx[j] >= min_adx_1d:
                    if ht_c[j] > e50[j] and e20[j] > e50[j]:
                        trend_map[i] = 1
                    elif ht_c[j] < e50[j] and e20[j] < e50[j]:
                        trend_map[i] = -1
            msnr_hi_map[i] = piv_hi[j]
            msnr_lo_map[i] = piv_lo[j]

    return trend_map, msnr_hi_map, msnr_lo_map


def simulate_trade(kl, i_sig, direction, sl_mult=1.8, rr_ratio=2.5, max_hold=30, min_sl_pct=0.015):
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    i_entry = i_sig + 1
    if i_entry >= len(t):
        return None
    atr = kl["atr14"][i_sig]
    if atr is None or atr <= 1e-12:
        return None

    entry = o[i_entry]
    sl_dist = max(sl_mult * atr, entry * min_sl_pct)
    tp_dist = sl_dist * rr_ratio
    is_long = (direction == "LONG")

    sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
    tp_px = (entry + tp_dist) if is_long else (entry - tp_dist)

    exit_px, fee_use, exit_idx = None, FEE_TAKER_PCT + SLIPPAGE_TAKER, min(len(t) - 1, i_entry + max_hold - 1)
    max_end = min(len(t), i_entry + max_hold)

    for k in range(i_entry, max_end):
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_px, fee_use, exit_idx = sl_px, FEE_TAKER_PCT + SLIPPAGE_TAKER, k
            break
        if hit_tp:
            exit_px, fee_use, exit_idx = tp_px, FEE_MAKER_PCT, k
            break

    if exit_px is None:
        exit_px = c[max_end - 1]
        exit_idx = max_end - 1

    pnl_pct = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
    return {
        "ts_entry": t[i_entry],
        "ts_exit": t[exit_idx],
        "dir": direction,
        "entry": entry,
        "sl_dist": sl_dist,
        "pnl_pct": pnl_pct,
        "fee": fee_use,
    }


def extract_alchemist_4h(sym, kl_4h, kl_1d, eval_start_ms, min_adx_1d=18.0):
    t, o, h, l, c = kl_4h["t"], kl_4h["o"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    n = len(t)
    if "atr14" not in kl_4h:
        kl_4h["atr14"] = calc_atr(h, l, c, 14)

    htf_trend, msnr_hi, msnr_lo = align_1d_to_4h(t, kl_1d, min_adx_1d=min_adx_1d)

    events = []
    cooldown = 0
    for i in range(30, n - 2):
        ts = t[i]
        if ts < eval_start_ms or i < cooldown or (not in_session_4h(ts)) or htf_trend[i] == 0:
            continue
        atr = kl_4h["atr14"][i]
        if atr is None:
            continue

        body_cur = abs(c[i] - o[i])
        body_prev = abs(c[i - 1] - o[i - 1])
        bull_engulf = (c[i] > o[i]) and (c[i - 1] < o[i - 1]) and (body_cur > body_prev * 1.05)
        bear_engulf = (c[i] < o[i]) and (c[i - 1] > o[i - 1]) and (body_cur > body_prev * 1.05)

        sig = None
        if htf_trend[i] == 1 and msnr_lo[i] is not None:
            if abs(l[i] - msnr_lo[i]) <= 1.8 * atr and l[i] < min(l[i - 5:i]) and bull_engulf:
                sig = "LONG"
        elif htf_trend[i] == -1 and msnr_hi[i] is not None:
            if abs(h[i] - msnr_hi[i]) <= 1.8 * atr and h[i] > max(h[i - 5:i]) and bear_engulf:
                sig = "SHORT"

        if sig:
            tr = simulate_trade(kl_4h, i, sig, sl_mult=1.8, rr_ratio=2.5, max_hold=30, min_sl_pct=0.015)
            if tr:
                tr["sym"] = sym
                tr["score"] = body_cur / max(atr, 1e-12)
                events.append(tr)
                cooldown = i + 2
    return events


# ==============================================================================
# ENGINE SIMULASI PORTOFOLIO & 4 METODE VALIDASI + GATE KELULUSAN
# ==============================================================================

def run_sim_events(events_list, specs, start_ms, end_ms):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    by_ts = {}
    for ev in events_list:
        ts = ev["ts_entry"]
        if start_ms <= ts <= end_ms:
            by_ts.setdefault(ts, []).append(ev)

    active_until = []
    daily_pnl = {}

    for ts in sorted(by_ts.keys()):
        if eq < 2.0:
            break
        active_until = [(tx, s) for (tx, s) in active_until if tx > ts]

        day_key = fmt_date(ts)
        day_start_eq = daily_pnl.setdefault(day_key, {"start": eq, "pnl": 0.0})["start"]
        if daily_pnl[day_key]["pnl"] <= -day_start_eq * DAILY_LOSS_CAP_PCT:
            continue

        cands = sorted(by_ts[ts], key=lambda x: -x.get("score", 0.0))
        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (2 if eq >= 40.0 else 1)
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        free_slots = max(0, allow_slots - len(active_until))
        if free_slots == 0:
            continue

        open_syms = {s for _, s in active_until}
        eq_snap = eq
        taken = 0
        for ev in cands:
            if taken >= free_slots:
                break
            sym = ev["sym"]
            if sym in open_syms:
                continue
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            lev_use = min(LEVERAGE, sp["max_lev"])
            max_not = (eq_snap / float(base_slots)) * 0.95 * float(lev_use)
            coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
            if max_not < coin_min:
                continue

            sl_pct = max(ev["sl_dist"] / ev["entry"], 0.008)
            notional = max(coin_min, min((eq_snap * RISK_PCT * risk_mult) / sl_pct, max_not))
            used_margin = notional / float(lev_use)
            pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            ret_fracs.append(max(-0.95, pnl_usd / eq_before))
            daily_pnl[day_key]["pnl"] += pnl_usd

            if pnl_usd > 0:
                cur_sl = 0
            else:
                cur_sl += 1
                if cur_sl > max_sl:
                    max_sl = cur_sl
            trades_log.append(pnl_usd)
            active_until.append((ev["ts_exit"], sym))
            open_syms.add(sym)
            taken += 1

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


def evaluate_row(label, events_list, specs, start_ms, end_ms):
    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    r1 = run_sim_events(events_list, specs, start_ms, mid_ms)
    r2 = run_sim_events(events_list, specs, mid_ms, end_ms)
    rf = run_sim_events(events_list, specs, start_ms, end_ms)

    n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
    wf_pos = 0
    for m in range(n_m):
        qs = start_ms + m * 30 * day_ms
        qe = min(end_ms, qs + 30 * day_ms)
        if run_sim_events(events_list, specs, qs, qe)["growth"] > 0:
            wf_pos += 1

    span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        re = min(end_ms, rs + 60 * day_ms)
        rr = run_sim_events(events_list, specs, rs, re)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_gs.sort()
    r_pos = sum(1 for g in r_gs if g > 0)
    r_med = percentile(r_gs, 50)
    r_wdd = max(r_dds) if r_dds else 0.0

    mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)

    passed = (
        r1["growth"] > 0 and r2["growth"] > 0 and rf["pf"] >= 1.20
        and wf_pos >= (n_m / 2.0) and r_pos >= 8
        and mc["bt_prob"] >= 75.0 and mc["sh_dd50"] == 0.0
    )
    verdict = "✅ GO" if passed else "❌ NO-GO"

    return (
        f"| **{label}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
        f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
        f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
        f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
        f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
        f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` | **{verdict}** |"
    )


# ==============================================================================
# SELF-TEST OFFLINE
# ==============================================================================

def _gen_synthetic_4h(start_ms, n_bars, seed=7, base_px=100.0):
    rng = random.Random(seed)
    t, o, h, l, c, v = [], [], [], [], [], []
    px = base_px
    drift = 0.0
    for i in range(n_bars):
        ts = start_ms + i * 14_400_000
        if i % 60 == 0:
            drift = rng.uniform(-0.002, 0.0025)
        step = drift + rng.gauss(0, 0.014)
        op = px
        cl = max(0.1, op * (1.0 + step))
        hi = max(op, cl) * (1.0 + abs(rng.gauss(0, 0.009)))
        lo = min(op, cl) * (1.0 - abs(rng.gauss(0, 0.009)))
        t.append(ts); o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(rng.uniform(500, 1500))
        px = cl
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def _agg_1d(kl_4h):
    t, o, h, l, c, v = kl_4h["t"], kl_4h["o"], kl_4h["h"], kl_4h["l"], kl_4h["c"], kl_4h["v"]
    out_t, out_o, out_h, out_l, out_c, out_v = [], [], [], [], [], []
    cur_b = None
    bo = bh = bl = bc = bv = None
    for i in range(len(t)):
        b = (t[i] // 86_400_000) * 86_400_000
        if cur_b is not None and b != cur_b:
            out_t.append(cur_b); out_o.append(bo); out_h.append(bh)
            out_l.append(bl); out_c.append(bc); out_v.append(bv)
            cur_b = b; bo = o[i]; bh = h[i]; bl = l[i]; bc = c[i]; bv = v[i]
        elif cur_b is None:
            cur_b = b; bo = o[i]; bh = h[i]; bl = l[i]; bc = c[i]; bv = v[i]
        else:
            if h[i] > bh: bh = h[i]
            if l[i] < bl: bl = l[i]
            bc = c[i]; bv += v[i]
    if cur_b is not None:
        out_t.append(cur_b); out_o.append(bo); out_h.append(bh)
        out_l.append(bl); out_c.append(bc); out_v.append(bv)
    return {"t": out_t, "o": out_o, "h": out_h, "l": out_l, "c": out_c, "v": out_v}


def run_self_test():
    print("🧪 SELF-TEST OFFLINE: ALCHEMIST S2 [4H] BLUE-CHIP MURNI (730 HARI)...")
    end_ms = int(datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    start_ms = end_ms - 730 * 86_400_000
    warmup_ms = start_ms - 120 * 86_400_000
    n_4h = (730 + 120) * 6

    specs = {s: {"min_qty": 0.001, "min_notional": 5.0, "max_lev": 25} for s in TOP_10_BLUECHIP}
    ev_18, ev_22 = [], []
    for idx, sym in enumerate(TOP_10_BLUECHIP):
        kl_4h = _gen_synthetic_4h(warmup_ms, n_4h, seed=700 + idx, base_px=50.0 + idx * 15)
        kl_1d = _agg_1d(kl_4h)
        ev_18.extend(extract_alchemist_4h(sym, kl_4h, kl_1d, start_ms, min_adx_1d=18.0))
        ev_22.extend(extract_alchemist_4h(sym, kl_4h, kl_1d, start_ms, min_adx_1d=22.0))

    top5_set = set(TOP_5_BLUECHIP)
    variants = [
        ("V1. Top 10 Blue-Chip (1D ADX>=18)", ev_18),
        ("V2. Top 5  Blue-Chip (1D ADX>=18)", [e for e in ev_18 if e["sym"] in top5_set]),
        ("V3. Top 10 Blue-Chip (1D ADX>=22)", ev_22),
        ("V4. Top 5  Blue-Chip (1D ADX>=22)", [e for e in ev_22 if e["sym"] in top5_set]),
    ]
    print("| Varian Alchemist S2 [4H] | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H | MC 2000x | Status |")
    print("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
    for lbl, evs in variants:
        print(evaluate_row(lbl, evs, specs, start_ms, end_ms))
    print("✅ SELF-TEST BLUE-CHIP SELESAI TANPA ERROR.")


# ==============================================================================
# MAIN RUNNER (GITHUB ACTIONS)
# ==============================================================================

def main():
    if "--self-test" in sys.argv:
        run_self_test()
        return

    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    print(f"🔎 UJI FINAL BERSIH ALCHEMIST S2 [4H] — BLUE-CHIP MURNI ({SCAN_DAYS} HARI)...")

    specs = fetch_specs(TOP_10_BLUECHIP)
    ev_18, ev_22 = [], []

    for idx, sym in enumerate(TOP_10_BLUECHIP, 1):
        print(f"  ⬇️ Fetch Native 4H + 1D [{idx}/{len(TOP_10_BLUECHIP)}] {sym}...")
        kl_4h = fetch_kline_native(sym, "240", 14_400_000, start_ms, end_ms, warmup_days=60)
        kl_1d = fetch_kline_native(sym, "D",   86_400_000, start_ms, end_ms, warmup_days=120)
        if kl_4h and kl_1d:
            ev_18.extend(extract_alchemist_4h(sym, kl_4h, kl_1d, start_ms, min_adx_1d=18.0))
            ev_22.extend(extract_alchemist_4h(sym, kl_4h, kl_1d, start_ms, min_adx_1d=22.0))

    top5_set = set(TOP_5_BLUECHIP)
    variants = [
        ("V1. Top 10 Blue-Chip — Baseline (1D ADX>=18)", ev_18),
        ("V2. Top 5  Blue-Chip — Baseline (1D ADX>=18)", [e for e in ev_18 if e["sym"] in top5_set]),
        ("V3. Top 10 Blue-Chip — Strict   (1D ADX>=22)", ev_22),
        ("V4. Top 5  Blue-Chip — Strict   (1D ADX>=22)", [e for e in ev_22 if e["sym"] in top5_set]),
    ]

    lines = [
        f"## 🏁 UJI FINAL BERSIH ALCHEMIST S2 [4H] — BLUE-CHIP MURNI ({SCAN_DAYS} HARI • NO BE)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `{RISK_PCT*100:.1f}%` | **Daily Cap:** `-{DAILY_LOSS_CAP_PCT*100:.1f}%`",
        f"- **Top 10 Blue-Chip:** `{', '.join(TOP_10_BLUECHIP)}` | **Top 5:** `{', '.join(TOP_5_BLUECHIP)}`",
        f"- **Syarat Lulus (`✅ GO`):** `OOS > 0` & `IS > 0` & `PF >= 1.20` & `WF >= 50%` & `Rolling >= 8/12` & `MC Prob >= 75%` & `DD>=50% == 0%`",
        "",
        "| Varian Alchemist S2 [4H] | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) | Status |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for lbl, evs in variants:
        lines.append(evaluate_row(lbl, evs, specs, start_ms, end_ms))

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
