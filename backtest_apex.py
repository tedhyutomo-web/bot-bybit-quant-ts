import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# STRESS TEST B3 (1H EARLY BREAKOUT + 4H BIAS) — 730 HARI (2 TAHUN) + SLIPPAGE
# ==============================================================================
# Tujuan Stress Test:
#   Memvalidasi apakah edge B3 (+320.8%, PF 1.27, MC 94.2% pada uji 365H) tetap
#   kokoh selama 2 TAHUN PENUH (730 Hari) ketika diberi friksi ekstrem (Non-VIP
#   Taker 0.055%/sisi + Slippage 0.050%/sisi = 0.210% round-trip!) sekaligus
#   menemukan setelan Risk & Max Slot terbaik agar Max DD turun di bawah 20%.
#
# 4 Profil Stress Test yang Diadu (Modal $100 | Lev 5x):
#   T1. B3 Baseline (Fee Only 0.11%)      : Risk 4.0% | Max 4 Slot | Pure Runner
#   T2. B3 Stress Slippage (0.21% RT)     : Risk 4.0% | Max 4 Slot | Pure Runner
#   T3. B3 Low-DD Tuning (0.21% RT)       : Risk 2.5% | Max 3 Slot | Pure Runner
#   T4. B3 Safe-Compound (0.21% RT)       : Risk 2.0% | Max 3 Slot | Partial 30%@2R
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

FEE_MAKER_SIDE = 0.00020
FEE_TAKER_SIDE = 0.00055
STRESS_SLIP_SIDE = float(os.getenv("STRESS_SLIP_SIDE", "0.00050"))  # +0.05%/sisi

PROFILES = [
    {
        "id": "T1",
        "label": "T1. B3 Baseline (Risk 4% | 4 Slot | Fee 0.11%)",
        "risk_pct": 0.040,
        "max_slots": 4,
        "slip_side": 0.0,
        "partial_w": 0.0,
        "partial_r": 2.0,
    },
    {
        "id": "T2",
        "label": "T2. B3 Stress Slip (Risk 4% | 4 Slot | 0.21% RT)",
        "risk_pct": 0.040,
        "max_slots": 4,
        "slip_side": STRESS_SLIP_SIDE,
        "partial_w": 0.0,
        "partial_r": 2.0,
    },
    {
        "id": "T3",
        "label": "T3. B3 Low-DD (Risk 2.5% | 3 Slot | 0.21% RT)",
        "risk_pct": 0.025,
        "max_slots": 3,
        "slip_side": STRESS_SLIP_SIDE,
        "partial_w": 0.0,
        "partial_r": 2.0,
    },
    {
        "id": "T4",
        "label": "T4. B3 Safe (Risk 2% | 3 Slot | Part 30%@2R)",
        "risk_pct": 0.020,
        "max_slots": 3,
        "slip_side": STRESS_SLIP_SIDE,
        "partial_w": 0.30,
        "partial_r": 2.0,
    },
]

# Parameter Inti B3 (terkunci dari uji 365H agar bebas curve-fitting)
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
    h = {"Accept": "application/json", "User-Agent": "ApexB3Stress730d/1.0"}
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


def build_4h_bias_map(kl_4h):
    t, c = kl_4h["t"], kl_4h["c"]
    ema100 = calc_ema_series(c, 100)
    out = []
    for i in range(100, len(t)):
        if ema100[i] is None:
            continue
        out.append((t[i] + 14_400_000, "BULL" if c[i] > ema100[i] else "BEAR"))
    return out


def lookup_bias_at(bias_map, ts_ms, ptr_hint=0):
    n = len(bias_map)
    p = ptr_hint
    while p + 1 < n and bias_map[p + 1][0] <= ts_ms:
        p += 1
    if p < n and bias_map[p][0] <= ts_ms:
        return bias_map[p][1], p
    return "NEUTRAL", p


def scan_b3_signals(sym, kl_1h, bias_4h_coin, bias_4h_btc, partial_w=0.0, partial_r=2.0, slip_side=0.0):
    """Scan sinyal B3 (1H Early Breakout + 4H Bias) dengan opsi Partial & Slippage."""
    t, o, h, l, c, v = kl_1h["t"], kl_1h["o"], kl_1h["h"], kl_1h["l"], kl_1h["c"], kl_1h["v"]
    n = len(t)
    dc = B3_CFG["dc_len"]
    if n < 120:
        return []

    atr14 = calc_atr_series(h, l, c, 14)
    bbw = calc_bb_width_series(c, 20)
    rvol = calc_rvol_series(v, 20)

    taker_cost = FEE_TAKER_SIDE + slip_side
    maker_cost = FEE_MAKER_SIDE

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

        bc, ptr_c = lookup_bias_at(bias_4h_coin, t[i], ptr_c)
        bb, ptr_b = lookup_bias_at(bias_4h_btc, t[i], ptr_b)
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
        partial_px = (entry + sl_dist * partial_r) if is_long else (entry - sl_dist * partial_r)
        partial_done = (partial_w <= 0.0)

        rem_w = 1.0
        realized_pnl_pct = 0.0
        realized_fee_pct = 0.0
        peak_px = entry
        trail_active = False
        exit_idx = i_entry
        exit_reason = "MAX_HOLD"

        max_end = min(n, i_entry + B3_CFG["max_hold_bars"])
        for k in range(i_entry, max_end):
            hit_sl = (l[k] <= cur_sl) if is_long else (h[k] >= cur_sl)
            if hit_sl:
                leg_pnl = ((cur_sl - entry) / entry) if is_long else ((entry - cur_sl) / entry)
                realized_pnl_pct += rem_w * leg_pnl
                realized_fee_pct += rem_w * (taker_cost + taker_cost)
                rem_w = 0.0
                exit_idx = k
                exit_reason = "TRAIL" if trail_active else "SL"
                break

            if not partial_done:
                hit_part = (h[k] >= partial_px) if is_long else (l[k] <= partial_px)
                if hit_part:
                    leg_p = ((partial_px - entry) / entry) if is_long else ((entry - partial_px) / entry)
                    realized_pnl_pct += partial_w * leg_p
                    realized_fee_pct += partial_w * (taker_cost + maker_cost)
                    rem_w -= partial_w
                    partial_done = True
                    cur_sl = max(cur_sl, be_px) if is_long else min(cur_sl, be_px)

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

        if rem_w > 1e-9:
            exit_idx = max_end - 1
            exit_px = c[exit_idx]
            leg_pnl = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
            realized_pnl_pct += rem_w * leg_pnl
            realized_fee_pct += rem_w * (taker_cost + taker_cost)

        r_mult = (realized_pnl_pct - realized_fee_pct) / (sl_dist / entry)
        signals.append({
            "entry_ts": t[i_entry],
            "exit_ts": t[exit_idx],
            "sym": sym,
            "dir": direction,
            "entry": entry,
            "sl_dist": sl_dist,
            "pnl_pct": realized_pnl_pct,
            "fee": realized_fee_pct,
            "r_mult": r_mult,
            "reason": exit_reason,
            "score": rvol[i] * (body / rng),
        })
        cooldown_until_idx = exit_idx + 2

    return signals


def run_sim_portfolio(all_signals, specs, start_ms, end_ms, risk_pct, max_slots):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs, r_mults = [], [], []
    exit_counts = {"TRAIL": 0, "SL": 0, "MAX_HOLD": 0}

    cands = [s for s in all_signals if start_ms <= s["entry_ts"] <= end_ms]
    cands.sort(key=lambda x: (x["entry_ts"], -x["score"]))

    active_exits = []
    for ev in cands:
        if eq < 2.0:
            break
        ts = ev["entry_ts"]
        active_exits = [x for x in active_exits if x[0] > ts]
        if any(x[1] == ev["sym"] for x in active_exits):
            continue

        base_slots = max_slots if eq >= 60.0 else min(max_slots, 2)
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if len(active_exits) >= allow_slots:
            continue

        sp = specs.get(ev["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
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
        exit_counts[ev["reason"]] = exit_counts.get(ev["reason"], 0) + 1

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
        "exit_counts": exit_counts,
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
        f"🔥 STRESS TEST B3 (1H EARLY BREAKOUT + 4H BIAS • TOP {SCAN_TOP_N} KOIN • {SCAN_DAYS} HARI)..."
    )

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=15_000_000.0)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $15M).")
    specs = fetch_specs(coins)

    print("  📡 Mengambil data 4H BTCUSDT (2 tahun)...")
    btc_4h = fetch_klines_range("BTCUSDT", "240", warmup_4h_ms, end_ms)
    if not btc_4h:
        print("❌ Gagal mengambil data 4H BTCUSDT.")
        return
    btc_bias_4h = build_4h_bias_map(btc_4h)

    # Kumpulkan sinyal 3 mode friksi/partial (hemat komputasi: T2 & T3 berbagi sinyal!)
    sigs_no_slip = []
    sigs_slip = []
    sigs_slip_part = []

    for idx, sym in enumerate(coins, 1):
        print(f"  ⬇️ Unduh & Scan 2Y [{idx}/{len(coins)}] {sym}...")
        kl_4h = btc_4h if sym == "BTCUSDT" else fetch_klines_range(sym, "240", warmup_4h_ms, end_ms)
        kl_1h = fetch_klines_range(sym, "60", warmup_1h_ms, end_ms)
        if not kl_4h or not kl_1h:
            continue
        coin_bias_4h = btc_bias_4h if sym == "BTCUSDT" else build_4h_bias_map(kl_4h)
        sigs_no_slip.extend(scan_b3_signals(sym, kl_1h, coin_bias_4h, btc_bias_4h, 0.0, 2.0, 0.0))
        sigs_slip.extend(scan_b3_signals(sym, kl_1h, coin_bias_4h, btc_bias_4h, 0.0, 2.0, STRESS_SLIP_SIDE))
        sigs_slip_part.extend(scan_b3_signals(sym, kl_1h, coin_bias_4h, btc_bias_4h, 0.30, 2.0, STRESS_SLIP_SIDE))

    sig_map = {
        "T1": sigs_no_slip,
        "T2": sigs_slip,
        "T3": sigs_slip,
        "T4": sigs_slip_part,
    }

    mid_ms = start_ms + (end_ms - start_ms) // 2
    wf_days = 60
    roll_days = 180 if SCAN_DAYS >= 540 else 90

    lines = [
        f"## 🔥 HASIL STRESS TEST B3 — 2 TAHUN + SLIPPAGE & TUNING RISK (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        (
            f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | "
            f"**Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x`"
        ),
        (
            f"- **Uji Ketahanan Friksi:** Baseline Fee Taker `0.110%` RT vs Stress Fee + Slippage "
            f"`{(FEE_TAKER_SIDE + STRESS_SLIP_SIDE)*200:.3f}%` RT"
        ),
        "",
        f"| Profil Stress Test B3 (1H + 4H Bias) | Tahun 1 OOS | Tahun 2 IS | Full 2Y (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | Best R | WR / PF / MaxSL / DD | WF {wf_days}H | Roll 12x{roll_days}H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for pr in PROFILES:
        sigs = sig_map[pr["id"]]
        rp, ms = pr["risk_pct"], pr["max_slots"]

        r1 = run_sim_portfolio(sigs, specs, start_ms, mid_ms, rp, ms)
        r2 = run_sim_portfolio(sigs, specs, mid_ms, end_ms, rp, ms)
        rf = run_sim_portfolio(sigs, specs, start_ms, end_ms, rp, ms)

        n_m = max(1, int((end_ms - start_ms) // (wf_days * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * wf_days * day_ms
            qe = min(end_ms, qs + wf_days * day_ms)
            if run_sim_portfolio(sigs, specs, qs, qe, rp, ms)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - roll_days * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + roll_days * day_ms)
            rr = run_sim_portfolio(sigs, specs, rs, re, rp, ms)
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
