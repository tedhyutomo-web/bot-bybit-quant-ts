import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST EKSPANSI F3 COMBO ASLI (100% EXACT LOGIC f3_combo.py • STRICT AUDIT)
# ==============================================================================
# Memindahkan persis logika produksi f3_combo.py ke pengujian 18 altcoin likuid:
#   - Sesi Entry   : Senin–Jumat 07:00–16:00 UTC
#   - Filter Makro : Veto ADX(14) 4H > 30 + Bias 1H (EMA20/EMA50) Zero Look-Ahead
#   - Trigger 15m  : RSI(14) <= 38 (LONG, bias_1h >= 0) / >= 62 (SHORT, bias_1h <= 0)
#   - Entry L1     : Maker Post-Only @ c15 -/+ 0.12 * ATR15 (expire 2 bar / 30m)
#   - Layer 2 & 3  : 2x @ 0.8% dari L1, 3x @ 1.6% dari L1 (1x–2x–3x)
#   - TP Dinamis   : +1.20% (L1 saja) / +0.65% (jika L2/L3 terisi) Maker Post-Only
#   - Hard SL      : -1.50% di luar L3 (~3.08% dari L1) + Time-Exit 8 Jam (32 bar)
#   - Sizing Asli  : Base lot 1x (calc_base_qty: minQty / minNotional $5)
#   - Proteksi     : Daily Kill-Switch -4% + Auto-WD $10 (Modal Awal $60 default)
#
# Audit Ketat:
#   1. STRICT NO SAME-BAR TP: TP baru aktif di bar k+1 setelah bar fill L1/L2/L3;
#      SL tetap dicek konservatif di setiap bar termasuk bar fill.
#   2. Uji 2, 3, dan 4 Slot Bebas Arah pada Stress S1 (Realistis) & S2 (3x).
#   3. Tabel Ranking Performa Per Koin (18 Koin) untuk seleksi universe bersih.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = float(os.getenv("INITIAL_CAPITAL_USDT", "60.0"))
AUTO_WD_STEP = float(os.getenv("WD_STEP_USDT", "10.0"))
DAILY_LOSS_LIMIT = -0.04
MAX_HOLD_15M_BARS = 32
MIN_ORDER_USD = 5.0
TARGET_LEVERAGE = int(os.getenv("LEVERAGE_F3", "100"))

# Parameter Persis f3_combo.py
ADX_4H_VETO = 30.0
RSI_LONG_MAX = 38.0
RSI_SHORT_MIN = 62.0
L1_OFFSET_ATR = 0.12
STEP_L2_PCT = 0.008
STEP_L3_PCT = 0.016
SL_BELOW_L3_PCT = 0.015
TP_L1_ONLY_PCT = 0.012
TP_AVG_PCT = 0.0065

# Profil biaya & slippage Round-Trip: S1 (Realistis) vs S2 (3x Stress)
STRESS_PROFILES = {
    "S1": {
        "maker_fee": 0.0004, "maker_slip": 0.0002,   # total 0.06% RT
        "taker_fee": 0.0011, "taker_slip": 0.0006,   # total 0.17% RT
        "fund_8h": 0.0001,                           # 0.01% / 8H
    },
    "S2": {
        "maker_fee": 0.0004, "maker_slip": 0.0005,   # total 0.09% RT
        "taker_fee": 0.0011, "taker_slip": 0.0015,   # total 0.26% RT
        "fund_8h": 0.0003,                           # 0.03% / 8H
    },
}

BASE_6_COINS = [
    "ETHUSDT", "BTCUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT",
]

EXTRA_12_ALTCOINS = [
    "AVAXUSDT", "LINKUSDT", "ADAUSDT", "NEARUSDT", "LTCUSDT", "BCHUSDT",
    "UNIUSDT", "ARBUSDT", "OPUSDT", "APTUSDT", "HBARUSDT", "AAVEUSDT",
]

ALL_18_COINS = BASE_6_COINS + EXTRA_12_ALTCOINS

SCENARIOS = [
    {"id": "E1", "label": "E1. F3-Asli (6 Koin | 2 Slot | S1)",      "coins": set(BASE_6_COINS), "slots": 2, "stress": "S1"},
    {"id": "E2", "label": "E2. F3-Alt18 (18 Koin | 2 Slot | S1)",    "coins": set(ALL_18_COINS), "slots": 2, "stress": "S1"},
    {"id": "E3", "label": "E3. F3-Alt18 (18 Koin | 3 Slot | S1)",    "coins": set(ALL_18_COINS), "slots": 3, "stress": "S1"},
    {"id": "E4", "label": "E4. F3-Alt18 (18 Koin | 4 Slot | S1)",    "coins": set(ALL_18_COINS), "slots": 4, "stress": "S1"},
    {"id": "E5", "label": "E5. F3-Asli (6 Koin | 2 Slot | S2 3x)",   "coins": set(BASE_6_COINS), "slots": 2, "stress": "S2"},
    {"id": "E6", "label": "E6. F3-Alt18 (18 Koin | 2 Slot | S2 3x)", "coins": set(ALL_18_COINS), "slots": 2, "stress": "S2"},
    {"id": "E7", "label": "E7. F3-Alt18 (18 Koin | 3 Slot | S2 3x)", "coins": set(ALL_18_COINS), "slots": 3, "stress": "S2"},
    {"id": "E8", "label": "E8. F3-Alt18 (18 Koin | 4 Slot | S2 3x)", "coins": set(ALL_18_COINS), "slots": 4, "stress": "S2"},
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_day_key(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def is_f3_session(ts_ms):
    """Senin-Jumat 07:00-16:00 UTC (identik f3_combo.py)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


def round_step_ceil_float(val, step):
    if step <= 0:
        return val
    return math.ceil((val - 1e-12) / step) * step


def calc_base_qty(px, sp):
    """Identik calc_base_qty() di f3_combo.py."""
    return max(sp["min_qty"], round_step_ceil_float(sp["min_notional"] / max(px, 1e-9), sp["qty_step"]))


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _headers():
    h = {"Accept": "application/json", "User-Agent": "F3ExactExpandBacktest/3.0"}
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
        if sym in sym_set and item.get("status") == "Trading":
            lot = item.get("lotSizeFilter", {})
            lev = item.get("leverageFilter", {})
            specs[sym] = {
                "qty_step": float(lot.get("qtyStep", 0.01) or 0.01),
                "min_qty": float(lot.get("minOrderQty", 0.01) or 0.01),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_kline_range(symbol, interval_str, start_ms, end_ms, max_pages=25):
    all_rows = {}
    cur_end = end_ms
    for _ in range(max_pages):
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
            if ts >= start_ms:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms or len(raw) < 200:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    if not all_rows:
        return None
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows],
        "o": [x[1] for x in rows],
        "h": [x[2] for x in rows],
        "l": [x[3] for x in rows],
        "c": [x[4] for x in rows],
    }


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


def calc_adx14_series(h, l, c, period=14):
    """Wilder-smoothed ADX(14) identik adx_last() di f3_combo.py."""
    n = len(c)
    adx = [None] * n
    if n < period * 2 + 1:
        return adx
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0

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
        den = pdi + mdi
        dx[i] = (100.0 * abs(pdi - mdi) / den) if den > 1e-12 else 0.0

    cur_adx = sum(dx[period:period * 2]) / float(period)
    adx[period * 2 - 1] = cur_adx
    for i in range(period * 2, n):
        cur_adx = (cur_adx * (period - 1) + dx[i]) / float(period)
        adx[i] = cur_adx
    return adx


def calc_rsi14_series(c, period=14):
    """Wilder-smoothed RSI(14) identik rsi_last() di f3_combo.py."""
    n = len(c)
    rsi = [None] * n
    if n <= period:
        return rsi
    gains = [max(c[i] - c[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(c[i - 1] - c[i], 0.0) for i in range(1, period + 1)]
    ag = sum(gains) / float(period)
    al = sum(losses) / float(period)
    rsi[period] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    for i in range(period + 1, n):
        d = c[i] - c[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / float(period)
        al = (al * (period - 1) + max(-d, 0.0)) / float(period)
        rsi[i] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    return rsi


def calc_atr14_series(h, l, c, period=14):
    """Wilder-smoothed ATR(14) identik atr_last() di f3_combo.py."""
    n = len(c)
    atr = [None] * n
    if n <= period:
        return atr
    trs = [h[0] - l[0]]
    for i in range(1, n):
        trs.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    cur = sum(trs[1:period + 1]) / float(period)
    atr[period] = cur
    for i in range(period + 1, n):
        cur = (cur * (period - 1) + trs[i]) / float(period)
        atr[i] = cur
    return atr


def build_1h_bias_lookup(kl_1h):
    """Zero Look-Ahead 1H Bias (EMA20/EMA50) identik compute_coin_snapshot()."""
    t, c = kl_1h["t"], kl_1h["c"]
    e20 = ema_series(c, 20)
    e50 = ema_series(c, 50)
    out = []
    for i in range(len(t)):
        if e20[i] is None or e50[i] is None:
            continue
        bias = 0
        if c[i] > e20[i] and e20[i] > e50[i]:
            bias = 1
        elif c[i] < e20[i] and e20[i] < e50[i]:
            bias = -1
        # Candle 1H selesai di t[i] + 1 jam
        out.append((t[i] + 3_600_000, bias))
    return out


def build_4h_adx_lookup(kl_4h):
    """Zero Look-Ahead 4H ADX(14)."""
    t, h, l, c = kl_4h["t"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    adx = calc_adx14_series(h, l, c, 14)
    out = []
    for i in range(len(t)):
        if adx[i] is None:
            continue
        out.append((t[i] + 4 * 3_600_000, adx[i]))
    return out


def calc_trade_cost(reason, hold_bars, stress_key):
    sp = STRESS_PROFILES[stress_key]
    fund = sp["fund_8h"] * (max(1, hold_bars) / 32.0)
    if reason == "TP":
        return sp["maker_fee"] + sp["maker_slip"] + fund
    return sp["taker_fee"] + sp["taker_slip"] + fund


def simulate_f3_exact_strict(kl, i_sig, is_long, atr_val):
    """
    Simulasi EXACT f3_combo.py + STRICT NO SAME-BAR TP:
      - L1 (1x): Maker Post-Only @ c15 -/+ 0.12 * atr15 (expire 2 bar = 30 menit).
      - L2 (2x): -/+ 0.8% dari L1.
      - L3 (3x): -/+ 1.6% dari L1.
      - Hard Global SL: -/+ 1.5% di luar L3 (selalu dicek di setiap bar termasuk bar fill).
      - Dynamic TP Post-Only: +1.20% (L1 saja) / +0.65% (jika L2 atau L3 terisi),
        HANYA boleh terisi pada bar k > entry_bar yang tidak mengalami fill L2/L3 baru.
      - Time-Exit: 32 bar (8 jam).
    """
    t, h, l, c = kl["t"], kl["h"], kl["l"], kl["c"]
    i_start = i_sig + 1
    if i_start >= len(t):
        return None

    c15 = c[i_sig]
    l1_px = (c15 - L1_OFFSET_ATR * atr_val) if is_long else (c15 + L1_OFFSET_ATR * atr_val)
    if is_long:
        l2_px = l1_px * (1.0 - STEP_L2_PCT)
        l3_px = l1_px * (1.0 - STEP_L3_PCT)
        sl_px = l3_px * (1.0 - SL_BELOW_L3_PCT)
    else:
        l2_px = l1_px * (1.0 + STEP_L2_PCT)
        l3_px = l1_px * (1.0 + STEP_L3_PCT)
        sl_px = l3_px * (1.0 + SL_BELOW_L3_PCT)

    # L1 expire setelah 30 menit (2 bar 15m)
    entry_bar = None
    for k in range(i_start, min(len(t), i_start + 2)):
        touched = (l[k] <= l1_px) if is_long else (h[k] >= l1_px)
        if touched:
            entry_bar = k
            break
    if entry_bar is None:
        return None

    filled_units = 1.0
    cost_sum = 1.0 * l1_px
    l2_done = False
    l3_done = False

    max_end = min(len(t), entry_bar + MAX_HOLD_15M_BARS)
    for k in range(entry_bar, max_end):
        filled_this_bar = (k == entry_bar)

        if not l2_done:
            if (is_long and l[k] <= l2_px) or ((not is_long) and h[k] >= l2_px):
                l2_done = True
                filled_units += 2.0
                cost_sum += 2.0 * l2_px
                filled_this_bar = True
        if not l3_done:
            if (is_long and l[k] <= l3_px) or ((not is_long) and h[k] >= l3_px):
                l3_done = True
                filled_units += 3.0
                cost_sum += 3.0 * l3_px
                filled_this_bar = True

        avg_entry = cost_sum / filled_units
        tp_pct = TP_L1_ONLY_PCT if (not l2_done and not l3_done) else TP_AVG_PCT
        tp_px = avg_entry * (1.0 + tp_pct) if is_long else avg_entry * (1.0 - tp_pct)

        # Konservatif: SL dicek di setiap bar (termasuk bar pengisian)
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        if hit_sl:
            gross = ((sl_px - avg_entry) / avg_entry) if is_long else ((avg_entry - sl_px) / avg_entry)
            return {
                "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
                "pnl_pct": gross, "hold_bars": max(1, k - entry_bar + 1),
                "entry_ts": t[entry_bar], "exit_ts": t[k], "reason": "SL",
            }

        # STRICT: TP hanya boleh terisi jika BUKAN bar pengisian L1/L2/L3
        if not filled_this_bar:
            hit_tp = (h[k] >= tp_px) if is_long else (l[k] <= tp_px)
            if hit_tp:
                gross = ((tp_px - avg_entry) / avg_entry) if is_long else ((avg_entry - tp_px) / avg_entry)
                return {
                    "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
                    "pnl_pct": gross, "hold_bars": max(1, k - entry_bar + 1),
                    "entry_ts": t[entry_bar], "exit_ts": t[k], "reason": "TP",
                }

    # Time-Exit 8 Jam
    close_px = c[max_end - 1]
    avg_entry = cost_sum / filled_units
    gross = ((close_px - avg_entry) / avg_entry) if is_long else ((avg_entry - close_px) / avg_entry)
    return {
        "l1_px": l1_px, "entry": avg_entry, "units": filled_units,
        "pnl_pct": gross, "hold_bars": max(1, max_end - entry_bar),
        "entry_ts": t[entry_bar], "exit_ts": t[max_end - 1], "reason": "TIME",
    }


def scan_coin_f3_exact(sym, kl_15, bias_1h_lk, adx_4h_lk, start_ms):
    t, h, l, c = kl_15["t"], kl_15["h"], kl_15["l"], kl_15["c"]
    n = len(t)
    if n < 60 or not bias_1h_lk or not adx_4h_lk:
        return []

    rsi = calc_rsi14_series(c, 14)
    atr = calc_atr14_series(h, l, c, 14)
    events = []
    i1, n1 = 0, len(bias_1h_lk)
    i4, n4 = 0, len(adx_4h_lk)
    cooldown_until_ts = 0

    for i in range(25, n - 2):
        # Candle 15m di index i baru closed pada ts_close = t[i] + 900_000
        ts_close = t[i] + 900_000
        if ts_close < start_ms or ts_close < cooldown_until_ts:
            continue
        if not is_f3_session(ts_close):
            continue
        if rsi[i] is None or atr[i] is None or atr[i] <= 1e-12:
            continue

        while (i1 + 1 < n1) and (bias_1h_lk[i1 + 1][0] <= ts_close):
            i1 += 1
        while (i4 + 1 < n4) and (adx_4h_lk[i4 + 1][0] <= ts_close):
            i4 += 1
        if bias_1h_lk[i1][0] > ts_close or adx_4h_lk[i4][0] > ts_close:
            continue

        bias_1h = bias_1h_lk[i1][1]
        adx_4h = adx_4h_lk[i4][1]
        if adx_4h > ADX_4H_VETO:
            continue

        is_long = (rsi[i] <= RSI_LONG_MAX) and (bias_1h >= 0)
        is_short = (rsi[i] >= RSI_SHORT_MIN) and (bias_1h <= 0)
        if not (is_long or is_short):
            continue

        sim = simulate_f3_exact_strict(kl_15, i, is_long, atr[i])
        if sim:
            sim["sym"] = sym
            sim["dir"] = "LONG" if is_long else "SHORT"
            sim["score"] = (RSI_LONG_MAX - rsi[i]) if is_long else (rsi[i] - RSI_SHORT_MIN)
            events.append(sim)
            cooldown_until_ts = sim["exit_ts"] + 900_000

    return events


def run_sim_f3_exact(events, specs, start_ms, end_ms, allowed_coins, max_slots, stress_key):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    wd_total = 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    filtered = []
    for ev in events:
        if ev["sym"] not in allowed_coins:
            continue
        if ev["entry_ts"] < start_ms or ev["entry_ts"] > end_ms:
            continue
        filtered.append((ev["entry_ts"], -ev["score"], ev))
    filtered.sort(key=lambda x: (x[0], x[1]))

    active_exits = []
    day_start_eq = {}
    day_locked = set()

    for entry_ts, _, ev in filtered:
        if eq < 15.0:
            break

        active_exits = [(ex_t, s) for ex_t, s in active_exits if ex_t > entry_ts]
        active_syms = {s for _, s in active_exits}
        sym = ev["sym"]
        if sym in active_syms or len(active_exits) >= max_slots:
            continue

        day_k = utc_day_key(entry_ts)
        if day_k not in day_start_eq:
            day_start_eq[day_k] = eq
        if day_k in day_locked:
            continue
        if (eq - day_start_eq[day_k]) / max(day_start_eq[day_k], 0.01) <= DAILY_LOSS_LIMIT:
            day_locked.add(day_k)
            continue

        sp = specs.get(sym)
        if not sp:
            continue
        # Sizing identik f3_combo.py: base_qty 1x (minQty / minNotional $5)
        base_qty = calc_base_qty(ev["l1_px"], sp)
        eff_lev = min(TARGET_LEVERAGE, sp["max_lev"])
        max_6x_notional = (base_qty * 6.0) * ev["l1_px"]
        if (max_6x_notional / float(eff_lev)) > eq * 0.85:
            continue

        total_notional = (base_qty * ev["units"]) * ev["entry"]
        cost_pct = calc_trade_cost(ev["reason"], ev["hold_bars"], stress_key)
        pnl_usd = (total_notional * ev["pnl_pct"]) - (total_notional * cost_pct)

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)

        while eq >= INIT_CAP + AUTO_WD_STEP:
            eq -= AUTO_WD_STEP
            wd_total += AUTO_WD_STEP

        total_wealth = eq + wd_total
        peak = max(peak, total_wealth)
        max_dd = max(max_dd, (peak - total_wealth) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        active_exits.append((ev["exit_ts"], sym))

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
    total_wealth = eq + wd_total
    growth = (total_wealth - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": total_wealth,
        "wd": wd_total, "growth": growth, "ret_fracs": ret_fracs,
    }


def compute_coin_ranking(events, specs, active_coins, start_ms, end_ms):
    rows = []
    for sym in active_coins:
        sp = specs.get(sym)
        if not sp:
            continue
        evs = [e for e in events if e["sym"] == sym and start_ms <= e["entry_ts"] <= end_ms]
        tot = len(evs)
        if tot == 0:
            rows.append((sym, 0, 0.0, 0.0, 0.0, 0.0, 0, "⚪ NO DATA"))
            continue

        def eval_stress(sk):
            pnls, sl_cnt = [], 0
            for e in evs:
                bq = calc_base_qty(e["l1_px"], sp)
                notional = (bq * e["units"]) * e["entry"]
                cost = calc_trade_cost(e["reason"], e["hold_bars"], sk)
                pnls.append((notional * e["pnl_pct"]) - (notional * cost))
                if e["reason"] == "SL":
                    sl_cnt += 1
            wins = [x for x in pnls if x > 0]
            losses = [x for x in pnls if x <= 0]
            wr = len(wins) / tot * 100.0
            gw, gl = sum(wins), abs(sum(losses))
            pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
            return wr, pf, sum(pnls), sl_cnt

        wr1, pf1, net1, sl_cnt = eval_stress("S1")
        _, pf2, net2, _ = eval_stress("S2")

        if pf1 >= 1.20 and pf2 >= 1.15 and net2 > 0:
            status = "✅ KEEP"
        elif pf1 >= 1.05 and net1 > 0:
            status = "⚠️ WATCH"
        else:
            status = "❌ DROP"

        rows.append((sym, tot, wr1, pf1, pf2, net1, sl_cnt, status))

    rows.sort(key=lambda x: (-x[4], -x[5]))
    return rows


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
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    fetch_4h_start = start_ms - 25 * 86_400_000
    fetch_1h_start = start_ms - 10 * 86_400_000
    fetch_15m_start = start_ms - 2 * 86_400_000

    pages_4h = max(3, math.ceil((SCAN_DAYS + 30) * 6 / 1000.0) + 1)
    pages_1h = max(6, math.ceil((SCAN_DAYS + 15) * 24 / 1000.0) + 1)
    pages_15m = max(22, math.ceil((SCAN_DAYS + 5) * 96 / 1000.0) + 2)

    print(f"🔎 BACKTEST EXACT f3_combo.py — 6 KOIN VS 18 ALTCOIN (STRICT NO SAME-BAR TP • 2/3/4 SLOT • {SCAN_DAYS} HARI)...")
    specs = fetch_specs(ALL_18_COINS)
    active_coins = [s for s in ALL_18_COINS if s in specs]
    print(f"  ✅ Koin aktif ditemukan di Bybit Linear: {len(active_coins)}/{len(ALL_18_COINS)} koin.")

    all_events = []
    for idx, sym in enumerate(active_coins, 1):
        print(f"  📡 Fetch 4H / 1H / 15m [{idx}/{len(active_coins)}] {sym}...")
        kl_4h = fetch_kline_range(sym, "240", fetch_4h_start, end_ms, max_pages=pages_4h)
        kl_1h = fetch_kline_range(sym, "60", fetch_1h_start, end_ms, max_pages=pages_1h)
        kl_15 = fetch_kline_range(sym, "15", fetch_15m_start, end_ms, max_pages=pages_15m)
        if not kl_4h or not kl_1h or not kl_15:
            continue
        adx_4h_lk = build_4h_adx_lookup(kl_4h)
        bias_1h_lk = build_1h_bias_lookup(kl_1h)
        evs = scan_coin_f3_exact(sym, kl_15, bias_1h_lk, adx_4h_lk, start_ms)
        all_events.extend(evs)

    print(f"  🎯 Total sinyal EXACT F3 COMBO terdeteksi: {len(all_events)} event.")

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🔎 BACKTEST EXACT `f3_combo.py` — 6 KOIN VS {len(active_coins)} ALTCOIN LIKUID (STRICT • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Auto-WD:** `${AUTO_WD_STEP:.0f}` | **RSI 15m:** `<=38 / >=62` | **Bias 1H:** `EMA20/50` | **Veto ADX 4H:** `>{ADX_4H_VETO:.0f}`",
        "- **Eksekusi Exact + Strict:** L1 `-0.12 ATR` (expire 30m), L2 `0.8%`, L3 `1.6%`, TP `+1.2%` (L1) / `+0.65%` (L2/L3), Hard SL `-1.5%` luar L3, **NO Same-Bar TP** (baru aktif bar `k+1`).",
        "",
        "| Skenario Exact F3 COMBO (Strict No Same-Bar TP) | Paruh 1 OOS | Paruh 2 IS | Full (Total / Growth / WD) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for sc in SCENARIOS:
        cset, sl, sk = sc["coins"], sc["slots"], sc["stress"]
        r1 = run_sim_f3_exact(all_events, specs, start_ms, mid_ms, cset, sl, sk)
        r2 = run_sim_f3_exact(all_events, specs, mid_ms, end_ms, cset, sl, sk)
        rf = run_sim_f3_exact(all_events, specs, start_ms, end_ms, cset, sl, sk)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_f3_exact(all_events, specs, qs, qe, cset, sl, sk)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_f3_exact(all_events, specs, rs, re, cset, sl, sk)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{sc['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}% / WD ${rf['wd']:.0f})** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    coin_rows = compute_coin_ranking(all_events, specs, active_coins, start_ms, end_ms)
    lines.extend([
        "",
        "### 🏆 RANKING PERFORMA PER KOIN (EXACT `f3_combo.py` • STRICT NO SAME-BAR TP)",
        "| Koin | Total Trd | WR (S1) | PF (S1) | PF (S2 3x) | Net PnL (S1) | Hard SL | Rekomendasi |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for sym, tot, wr1, pf1, pf2, net1, sl_cnt, status in coin_rows:
        tag = " *(Base)*" if sym in BASE_6_COINS else ""
        lines.append(
            f"| **{sym}**{tag} | {tot} | `{wr1:.1f}%` | `{pf1:.2f}` | **`{pf2:.2f}`** | `${net1:+.2f}` | {sl_cnt}x | {status} |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
