import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST HEAD-TO-HEAD STRESS-TEST 730 HARI: F3 COMBO vs F1 (A3 ETH/BTC)
# ==============================================================================
# Membandingkan secara langsung Juara 1 (F3 COMBO: ETH/BTC + Alts Min $5) vs
# Juara 2 (F1 A3: ETH/BTC murni) di Modal $60 (~Rp1 Juta) selama 730 Hari
# pada 4 level stress-test identik:
#   S0. Baseline   : Tanpa Funding, Slippage 0.02%
#   S1. Realistis  : Funding 0.01%/8j, Slippage 0.02%
#   S2. Stress 3x  : Funding 0.03%/8j, Slippage 0.05%
#   S3. Extreme    : Funding 0.03%/8j, Slippage 0.10%
#
# Lengkap dengan Audit Hari >=2x SL, Worst Day DD, Compound vs Auto-WD ($10),
# Walk-Forward 24 Bulan, Rolling 12x90H, dan Monte Carlo 2.000x.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

DEFAULT_SYMBOLS = "ETHUSDT,BTCUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,SUIUSDT"
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", DEFAULT_SYMBOLS).split(",") if s.strip()]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}
ALT5_COINS = {"SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT"}

INIT_CAP = 60.0
WD_STEP = 10.0
FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_DEXTAR = 150
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

STRESS_LEVELS = [
    ("S0. Baseline (No Fund, Slip 0.02%)", 0.0000, 0.0002),
    ("S1. Realistis (Fund 0.01%/8j, Slip 0.02%)", 0.0001, 0.0002),
    ("S2. Stress 3x (Fund 0.03%/8j, Slip 0.05%)", 0.0003, 0.0005),
    ("S3. Extreme (Fund 0.03%/8j, Slip 0.10%)", 0.0003, 0.0010),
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


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def count_funding_settlements(entry_ts_ms, exit_ts_ms):
    if exit_ts_ms <= entry_ts_ms:
        return 0
    eight_h = 8 * 3_600_000
    first_settle = ((entry_ts_ms // eight_h) + 1) * eight_h
    if first_settle > exit_ts_ms:
        return 0
    return int((exit_ts_ms - first_settle) // eight_h) + 1


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3vsF1Stress/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def api_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    for attempt in range(4):
        req = urllib.request.Request(url, headers=_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                j = json.loads(resp.read().decode())
                if j.get("retCode") == 0:
                    return j.get("result", {})
        except Exception as e:
            if attempt == 3:
                print(f"⚠️ Gagal GET {path}: {e}")
            time.sleep(0.6 * (attempt + 1))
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
                "min_qty": float(lot.get("minOrderQty", 0.001) or 0.001),
                "qty_step": float(lot.get("qtyStep", 0.001) or 0.001),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 50) or 50)),
            }
    return specs


def fetch_15m_klines(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (1000 * 900_000)) + 8
    for page in range(max_pages):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "15", "limit": 1000, "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r[0])
            if ts >= start_ms:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        if (page + 1) % 25 == 0:
            print(f"     ... {symbol}: {len(all_rows)} bar dimuat (sampai {fmt_date(oldest)})")
        time.sleep(0.03)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows],
        "o": [x[1] for x in rows],
        "h": [x[2] for x in rows],
        "l": [x[3] for x in rows],
        "c": [x[4] for x in rows],
    }


def calc_ema_series(vals, period):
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


def calc_rsi_series(closes, period=14):
    n = len(closes)
    out = [None] * n
    if n <= period:
        return out
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains) / float(period)
    avg_l = sum(losses) / float(period)
    out[period] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / float(period)
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / float(period)
        out[i] = 100.0 if avg_l == 0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    return out


def calc_atr_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    trs[0] = h[0] - l[0]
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
    if n < period * 2 + 1:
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

    tr_s = sum(tr[1:period + 1])
    pdm_s = sum(pdm[1:period + 1])
    mdm_s = sum(mdm[1:period + 1])
    dx = [0.0] * n
    for i in range(period, n):
        if i > period:
            tr_s = tr_s - (tr_s / period) + tr[i]
            pdm_s = pdm_s - (pdm_s / period) + pdm[i]
            mdm_s = mdm_s - (mdm_s / period) + mdm[i]
        pdi = (100.0 * pdm_s / tr_s) if tr_s > 1e-12 else 0.0
        mdi = (100.0 * mdm_s / tr_s) if tr_s > 1e-12 else 0.0
        denom = pdi + mdi
        dx[i] = (100.0 * abs(pdi - mdi) / denom) if denom > 1e-12 else 0.0

    adx = sum(dx[period:period * 2]) / float(period)
    out[period * 2 - 1] = adx
    for i in range(period * 2, n):
        adx = (adx * (period - 1) + dx[i]) / float(period)
        out[i] = adx
    return out


def aggregate_htf_closed(kl_15m, tf_ms):
    t, h, l, c = kl_15m["t"], kl_15m["h"], kl_15m["l"], kl_15m["c"]
    htf_t, htf_h, htf_l, htf_c = [], [], [], []
    cur_b = None
    ch, cl, cc = None, None, None
    for i in range(len(t)):
        b = (t[i] // tf_ms) * tf_ms
        if cur_b is None:
            cur_b, ch, cl, cc = b, h[i], l[i], c[i]
        elif b != cur_b:
            htf_t.append(cur_b); htf_h.append(ch); htf_l.append(cl); htf_c.append(cc)
            cur_b, ch, cl, cc = b, h[i], l[i], c[i]
        else:
            if h[i] > ch:
                ch = h[i]
            if l[i] < cl:
                cl = l[i]
            cc = c[i]
    if cur_b is not None:
        htf_t.append(cur_b); htf_h.append(ch); htf_l.append(cl); htf_c.append(cc)

    ema20 = calc_ema_series(htf_c, 20)
    ema50 = calc_ema_series(htf_c, 50)
    adx14 = calc_adx_series(htf_h, htf_l, htf_c, 14)

    n = len(t)
    bias_out = [0] * n
    adx_out = [None] * n
    htf_idx = -1
    m_htf = len(htf_t)
    for i in range(n):
        cur_b = (t[i] // tf_ms) * tf_ms
        while (htf_idx + 1) < m_htf and htf_t[htf_idx + 1] < cur_b:
            htf_idx += 1
        if htf_idx >= 0:
            adx_out[i] = adx14[htf_idx]
            if htf_idx >= 50 and ema20[htf_idx] is not None and ema50[htf_idx] is not None:
                if htf_c[htf_idx] > ema20[htf_idx] and ema20[htf_idx] > ema50[htf_idx]:
                    bias_out[i] = 1
                elif htf_c[htf_idx] < ema20[htf_idx] and ema20[htf_idx] < ema50[htf_idx]:
                    bias_out[i] = -1
    return bias_out, adx_out


def prepare_symbol_features(kl):
    b1h, _ = aggregate_htf_closed(kl, 3_600_000)
    _, adx4h = aggregate_htf_closed(kl, 14_400_000)
    return {
        "t": kl["t"], "o": kl["o"], "h": kl["h"], "l": kl["l"], "c": kl["c"],
        "rsi14": calc_rsi_series(kl["c"], 14),
        "atr14": calc_atr_series(kl["h"], kl["l"], kl["c"], 14),
        "bias_1h": b1h, "adx_4h": adx4h,
    }


def is_liquid_session(ts_ms):
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


def simulate_m4_safe_trade(feat, idx, direction):
    t, o, h, l, c, atr14 = feat["t"], feat["o"], feat["h"], feat["l"], feat["c"], feat["atr14"]
    n = len(t)
    if idx + 2 >= n or atr14[idx] is None or atr14[idx] <= 1e-12:
        return None
    atr = atr14[idx]
    is_long = (direction == "LONG")

    entry_bar, p1 = None, None
    limit_px = (c[idx] - 0.12 * atr) if is_long else (c[idx] + 0.12 * atr)
    for k in range(idx + 1, min(n, idx + 3)):
        if is_long and l[k] < limit_px and o[k] >= limit_px:
            entry_bar, p1 = k, limit_px
            break
        if (not is_long) and h[k] > limit_px and o[k] <= limit_px:
            entry_bar, p1 = k, limit_px
            break
    if entry_bar is None:
        return None

    layer_mults = [1.0, 2.0, 3.0]
    step_pcts = [0.008, 0.016]
    layer_pxs = [p1] + [p1 * (1.0 - st) if is_long else p1 * (1.0 + st) for st in step_pcts]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    max_hold_bars = 32
    exit_bar = min(n - 1, entry_bar + max_hold_bars)
    exit_px = c[exit_bar]
    exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, False

    for k in range(entry_bar + 1, min(n, entry_bar + max_hold_bars + 1)):
        while filled_layers < len(layer_mults):
            nxt_px = layer_pxs[filled_layers]
            if (l[k] <= nxt_px) if is_long else (h[k] >= nxt_px):
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            else:
                break
        avg_entry = tot_cost / tot_units
        cur_tp_pct = 0.012 if filled_layers == 1 else 0.0065
        tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)

        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_bar, exit_px = k, sl_px
            exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, True
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
            break

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "entry_ts": t[entry_bar], "exit_ts": t[exit_bar],
        "entry_px": avg_entry, "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker, "size_mult": tot_units,
        "is_sl_hit": is_sl_hit,
        "fund_events": count_funding_settlements(t[entry_bar], t[exit_bar]),
    }


def extract_f1_and_f3_signals(features_by_sym):
    sig_f1, sig_alts = [], []
    for sym, f in features_by_sym.items():
        if sym not in BLUECHIPS and sym not in ALT5_COINS:
            continue
        t, rsi14, atr14 = f["t"], f["rsi14"], f["atr14"]
        b1h, adx4h = f["bias_1h"], f["adx_4h"]
        cd = 0
        for i in range(120, len(t) - 40):
            if t[i] < cd or not is_liquid_session(t[i]):
                continue
            if rsi14[i] is None or atr14[i] is None:
                continue
            if adx4h[i] is not None and adx4h[i] > 30.0:
                continue
            direction = None
            if rsi14[i] <= 38.0 and b1h[i] >= 0:
                direction = "LONG"
            elif rsi14[i] >= 62.0 and b1h[i] <= 0:
                direction = "SHORT"
            if not direction:
                continue
            out = simulate_m4_safe_trade(f, i, direction)
            if out:
                out["sym"] = sym
                out["dir"] = direction
                if sym in BLUECHIPS:
                    sig_f1.append(out)
                else:
                    sig_alts.append(out)
                cd = out["exit_ts"]
    sig_f1.sort(key=lambda x: x["entry_ts"])
    sig_f3 = sorted(sig_f1 + sig_alts, key=lambda x: x["entry_ts"])
    return sig_f1, sig_f3


def run_sim(signals, specs, start_ms, end_ms, funding_per_8h=0.0,
            slippage_taker=0.0002, use_vault_wd=False):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    vault = 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []
    day_pnl, day_sl_count, day_start_eq = {}, {}, {}
    total_funding_usd = 0.0
    active_exits = []

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        active_exits = [ex for ex in active_exits if ex > ts]
        if len(active_exits) >= 2:
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
            day_sl_count[day_key] = 0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = sig["entry_px"]
        base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        total_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
        notional = total_qty * px
        eff_lev = min(LEVERAGE_DEXTAR, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = sig["base_fee_rt"] + (sig["taker_sides"] * slippage_taker)
        fund_cost_usd = notional * funding_per_8h * sig["fund_events"]
        total_funding_usd += fund_cost_usd

        raw_pnl = (notional * sig["gross_pct"]) - (notional * fee_cost_pct) - fund_cost_usd
        pnl_usd = max(-eq * 0.95, raw_pnl)

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        day_pnl[day_key] += pnl_usd
        if sig.get("is_sl_hit") and pnl_usd < 0:
            day_sl_count[day_key] += 1
        active_exits.append(sig["exit_ts"])

        if use_vault_wd:
            while eq >= (INIT_CAP + WD_STEP):
                eq -= WD_STEP
                vault += WD_STEP
                peak = min(peak, eq)

        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)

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
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)
    days_2sl = sum(1 for c in day_sl_count.values() if c >= 2)
    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "vault": vault,
        "wealth": wealth, "growth": growth, "ret_fracs": ret_fracs,
        "fund_usd": total_funding_usd, "days_2sl": days_2sl,
        "worst_day_pct": worst_day_pct,
    }


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "bt_p5": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = INIT_CAP, INIT_CAP, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_gs = []
    for _ in range(n_runs):
        eq = INIT_CAP
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(0.01, eq * (1.0 + r))
        bt_gs.append((eq - INIT_CAP) / INIT_CAP * 100.0)
    bt_gs.sort()
    return {
        "bt_prob": sum(1 for g in bt_gs if g > 0) / float(n_runs) * 100.0,
        "bt_p5": percentile(bt_gs, 5),
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def build_report(sig_f3, sig_f1, specs, start_ms, end_ms):
    day_ms = 86_400_000
    n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    lines = [
        f"## ⚔️ HEAD-TO-HEAD STRESS-TEST {SCAN_DAYS} HARI: `F3 COMBO` vs `F1 (A3 ETH/BTC)` (MODAL $60)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **2 Slot Bebas Arah** | **Auto-WD Step:** `$10`",
        "",
        "| Level Stress & Strategi | Compound (`Growth`) | Auto-WD (`WD / Wealth`) | Trd (`Trd/Hr`) | WR / PF / MaxDD | Funding | Hari ≥2x SL / Worst Day | WF 30H | Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / P5 / DD>=50%`) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for s_lbl, f_rate, slip in STRESS_LEVELS:
        for name, sigs in [("F3 COMBO", sig_f3), ("F1 ETH/BTC", sig_f1)]:
            r = run_sim(sigs, specs, start_ms, end_ms, f_rate, slip, False)
            rw = run_sim(sigs, specs, start_ms, end_ms, f_rate, slip, True)
            wf_pos = sum(
                1 for m in range(n_m)
                if run_sim(sigs, specs, start_ms + m * 30 * day_ms, min(end_ms, start_ms + (m + 1) * 30 * day_ms), f_rate, slip)["growth"] > 0
            )
            r_gs, r_dds = [], []
            for k in range(12):
                rs = start_ms + int(span_roll * k / 11.0)
                rr = run_sim(sigs, specs, rs, min(end_ms, rs + roll_win * day_ms), f_rate, slip)
                r_gs.append(rr["growth"])
                r_dds.append(rr["max_dd"])
            r_pos = sum(1 for g in r_gs if g > 0)
            r_wdd = max(r_dds) if r_dds else 0.0
            mc = run_mc(r["ret_fracs"], MC_RUNS)

            lines.append(
                f"| **{s_lbl} — {name}** | **${r['eq']:.2f} (`{r['growth']:+.1f}%`)** | "
                f"WD `${rw['vault']:.0f}` → **${rw['wealth']:.2f} (`{rw['growth']:+.1f}%`)** | "
                f"{r['tot']} (`{r['trd_day']:.2f}/hr`) | "
                f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
                f"`-${r['fund_usd']:.2f}` | `{r['days_2sl']} hr` / `{r['worst_day_pct']:+.1f}%` | "
                f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
                f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['sh_dd50']:.1f}%` |"
            )
    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"⚔️ HEAD-TO-HEAD STRESS-TEST {SCAN_DAYS} HARI: F3 COMBO vs F1 (ETH/BTC)...")
    specs = fetch_specs(SYMBOLS)
    features_by_sym = {}
    for idx, sym in enumerate(SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline {SCAN_DAYS}H [{idx}/{len(SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)

    sig_f1, sig_f3 = extract_f1_and_f3_signals(features_by_sym)
    print(f"  🎯 Sinyal ditemukan: F3 COMBO = {len(sig_f3)} | F1 ETH/BTC = {len(sig_f1)}")

    report = build_report(sig_f3, sig_f1, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
