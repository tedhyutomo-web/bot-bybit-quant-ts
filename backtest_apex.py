import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST VERIFIKASI KETAT EKSPANSI F3 COMBO (ANTI SAME-BAR TP • S1 VS S2)
# ==============================================================================
# Versi audit ketat dari backtest_f3_altcoin_expansion.py:
#   1. STRICT NO SAME-BAR TP:
#      - TP TIDAK BOLEH terisi pada bar yang sama saat L1, L2, atau L3 terisi
#        (TP baru dievaluasi mulai bar k+1 setelah bar pengisian terakhir).
#      - Hard Global SL (-1.5% di luar L3) tetap dievaluasi konservatif di SETIAP
#        bar termasuk bar pengisian.
#   2. UJI SLOT BEBAS ARAH: 2 Slot vs 3 Slot vs 4 Slot (Cross Margin).
#   3. STRESS-TEST S1 (Realistis) vs S2 (3x Slippage & Funding).
#   4. TABEL RANKING PER KOIN (18 Altcoin) untuk membuang koin perusak PF.
#
# 4 Metode Validasi Penuh:
#   1. OOS vs IS      : Paruh 1 OOS vs Paruh 2 IS vs Full
#   2. Walk-Forward   : Per 30 Hari
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = float(os.getenv("INIT_CAP", "100.0"))
AUTO_WD_STEP = float(os.getenv("AUTO_WD_STEP", "10.0"))
DAILY_LOSS_LIMIT = float(os.getenv("DAILY_LOSS_LIMIT", "-0.04"))  # -4% per hari UTC
MAX_HOLD_15M_BARS = 32                                            # 8 jam (32 x 15m)

# Profil biaya & slippage Round-Trip: S1 (Realistis) vs S2 (3x Stress)
STRESS_PROFILES = {
    "S1": {
        "maker_fee": 0.0004, "maker_slip": 0.0002,   # total 0.06% RT
        "taker_fee": 0.0011, "taker_slip": 0.0006,   # total 0.17% RT
        "fund_8h": 0.0001,                           # 0.01% / 8H
    },
    "S2": {
        "maker_fee": 0.0004, "maker_slip": 0.0006,   # total 0.10% RT (3x slip)
        "taker_fee": 0.0011, "taker_slip": 0.0018,   # total 0.29% RT (3x slip)
        "fund_8h": 0.0003,                           # 0.03% / 8H (3x fund)
    },
}

# Parameter F3 COMBO + Adaptasi Altcoin
ADX_4H_VETO = 30.0
ANTI_PUMP_THR = float(os.getenv("ANTI_PUMP_THR", "0.12"))         # Veto jika |24h ret| > 12%
BASE_UNIT_PCT = float(os.getenv("BASE_UNIT_PCT", "0.22"))         # 1x unit (pada 2 slot); diskalakan proporsional untuk 3-4 slot
HARD_SL_BELOW_L3 = 0.015                                          # Hard Global SL 1.5% di luar L3
MIN_ORDER_USD = 5.0

BASE_6_COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT",
]

EXTRA_12_ALTCOINS = [
    "AVAXUSDT", "LINKUSDT", "ADAUSDT", "NEARUSDT", "LTCUSDT", "BCHUSDT",
    "UNIUSDT", "ARBUSDT", "OPUSDT", "APTUSDT", "HBARUSDT", "AAVEUSDT",
]

ALL_18_COINS = BASE_6_COINS + EXTRA_12_ALTCOINS

SCENARIOS = [
    {"id": "E1", "label": "E1. F3-Base (6 Koin | 2 Slot | S1)",      "coins": set(BASE_6_COINS), "slots": 2, "stress": "S1"},
    {"id": "E2", "label": "E2. F3-Alt18 (18 Koin | 2 Slot | S1)",    "coins": set(ALL_18_COINS), "slots": 2, "stress": "S1"},
    {"id": "E3", "label": "E3. F3-Alt18 (18 Koin | 3 Slot | S1)",    "coins": set(ALL_18_COINS), "slots": 3, "stress": "S1"},
    {"id": "E4", "label": "E4. F3-Alt18 (18 Koin | 4 Slot | S1)",    "coins": set(ALL_18_COINS), "slots": 4, "stress": "S1"},
    {"id": "E5", "label": "E5. F3-Alt18 (18 Koin | 2 Slot | S2 3x)", "coins": set(ALL_18_COINS), "slots": 2, "stress": "S2"},
    {"id": "E6", "label": "E6. F3-Alt18 (18 Koin | 3 Slot | S2 3x)", "coins": set(ALL_18_COINS), "slots": 3, "stress": "S2"},
    {"id": "E7", "label": "E7. F3-Alt18 (18 Koin | 4 Slot | S2 3x)", "coins": set(ALL_18_COINS), "slots": 4, "stress": "S2"},
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_day_key(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def is_f3_session(ts_ms):
    """Senin-Jumat 07:00-16:00 UTC."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _headers():
    h = {"Accept": "application/json", "User-Agent": "F3AltStrictVerify/2.0"}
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
                "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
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


def calc_adx14_series(h, l, c):
    """Wilder-smoothed ADX(14) pada series 4H."""
    n = len(c)
    adx = [None] * n
    if n < 30:
        return adx
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))

    atr_s = sum(tr[1:15])
    p_s = sum(pdm[1:15])
    m_s = sum(mdm[1:15])
    dx_list = []
    for i in range(14, n):
        if i > 14:
            atr_s = atr_s - (atr_s / 14.0) + tr[i]
            p_s = p_s - (p_s / 14.0) + pdm[i]
            m_s = m_s - (m_s / 14.0) + mdm[i]
        pdi = 100.0 * (p_s / atr_s) if atr_s > 1e-12 else 0.0
        mdi = 100.0 * (m_s / atr_s) if atr_s > 1e-12 else 0.0
        denom = pdi + mdi
        dx = 100.0 * abs(pdi - mdi) / denom if denom > 1e-12 else 0.0
        dx_list.append((i, dx))
        if len(dx_list) == 14:
            adx[i] = sum(x[1] for x in dx_list) / 14.0
        elif len(dx_list) > 14:
            adx[i] = (adx[i - 1] * 13.0 + dx) / 14.0
    return adx


def build_4h_regime_lookup(kl_4h):
    """Kembalikan list terurut (ts_close_4h, adx_val, abs_ret_24h) tanpa look-ahead."""
    t, h, l, c = kl_4h["t"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    adx = calc_adx14_series(h, l, c)
    out = []
    for i in range(6, len(t)):
        if adx[i] is None:
            continue
        ret_24h = abs(c[i] - c[i - 6]) / max(c[i - 6], 1e-12)
        out.append((t[i] + 4 * 3_600_000, adx[i], ret_24h))
    return out


def calc_rsi14_series(c):
    n = len(c)
    rsi = [None] * n
    if n < 16:
        return rsi
    gains, losses = 0.0, 0.0
    for i in range(1, 15):
        d = c[i] - c[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    ag, al = gains / 14.0, losses / 14.0
    rsi[14] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    for i in range(15, n):
        d = c[i] - c[i - 1]
        g = d if d > 0 else 0.0
        ls = -d if d < 0 else 0.0
        ag = (ag * 13.0 + g) / 14.0
        al = (al * 13.0 + ls) / 14.0
        rsi[i] = 100.0 if al <= 1e-12 else (100.0 - 100.0 / (1.0 + ag / al))
    return rsi


def calc_atr14_series(h, l, c):
    n = len(c)
    atr = [None] * n
    if n < 15:
        return atr
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    s = sum(trs[1:15]) / 14.0
    atr[14] = s
    for i in range(15, n):
        s = (s * 13.0 + trs[i]) / 14.0
        atr[i] = s
    return atr


def calc_trade_cost(reason, hold_bars, stress_key):
    sp = STRESS_PROFILES[stress_key]
    fund = sp["fund_8h"] * (max(1, hold_bars) / 32.0)
    if reason == "TP":
        return sp["maker_fee"] + sp["maker_slip"] + fund
    return sp["taker_fee"] + sp["taker_slip"] + fund


def simulate_f3_3layer_strict(kl, i_sig, is_long, atr_val):
    """
    Simulasi STRICT F3 COMBO 3-Layer (1x-2x-3x) — BEBAS SAME-BAR TP BIAS:
      - L1 (1x): Maker limit di close candle sinyal (harus disentuh dalam 2 bar).
      - L2 (2x): jarak 1.0x ATR (min 0.6%) dari L1.
      - L3 (3x): jarak 2.2x ATR (min 1.3%) dari L1.
      - Hard Global SL: 1.5% di luar L3 — dicek KONSERVATIF di SETIAP bar
        termasuk bar pengisian L1/L2/L3.
      - TP Post-Only: 0.9x ATR (min 0.45%) dari average entry aktif — HANYA
        boleh terisi pada bar k > entry_bar yang TIDAK mengalami pengisian
        L2/L3 baru di bar k tersebut.
      - Time-Exit: 32 bar (8 jam).
    """
    t, h, l, c = kl["t"], kl["h"], kl["l"], kl["c"]
    i_start = i_sig + 1
    if i_start >= len(t):
        return None

    l1_px = c[i_sig]
    step2 = max(1.0 * atr_val, l1_px * 0.006)
    step3 = max(2.2 * atr_val, l1_px * 0.013)
    tp_dist = max(0.9 * atr_val, l1_px * 0.0045)

    if is_long:
        l2_px = l1_px - step2
        l3_px = l1_px - step3
        sl_px = l3_px * (1.0 - HARD_SL_BELOW_L3)
    else:
        l2_px = l1_px + step2
        l3_px = l1_px + step3
        sl_px = l3_px * (1.0 + HARD_SL_BELOW_L3)

    filled_l1 = False
    entry_bar = None
    for k in range(i_start, min(len(t), i_start + 2)):
        touched = (l[k] <= l1_px) if is_long else (h[k] >= l1_px)
        if touched:
            filled_l1 = True
            entry_bar = k
            break
    if not filled_l1:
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
        tp_px = (avg_entry + tp_dist) if is_long else (avg_entry - tp_dist)

        # Konservatif: SL selalu dicek di setiap bar (termasuk bar fill)
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        if hit_sl:
            gross = ((sl_px - avg_entry) / avg_entry) if is_long else ((avg_entry - sl_px) / avg_entry)
            return {
                "entry": avg_entry, "units": filled_units,
                "pnl_pct": gross, "hold_bars": max(1, k - entry_bar + 1),
                "entry_ts": t[entry_bar], "exit_ts": t[k], "reason": "SL",
            }

        # STRICT: TP hanya boleh terisi jika BUKAN bar pengisian L1/L2/L3
        if not filled_this_bar:
            hit_tp = (h[k] >= tp_px) if is_long else (l[k] <= tp_px)
            if hit_tp:
                gross = ((tp_px - avg_entry) / avg_entry) if is_long else ((avg_entry - tp_px) / avg_entry)
                return {
                    "entry": avg_entry, "units": filled_units,
                    "pnl_pct": gross, "hold_bars": max(1, k - entry_bar + 1),
                    "entry_ts": t[entry_bar], "exit_ts": t[k], "reason": "TP",
                }

    # Time-exit 8 jam
    close_px = c[max_end - 1]
    avg_entry = cost_sum / filled_units
    gross = ((close_px - avg_entry) / avg_entry) if is_long else ((avg_entry - close_px) / avg_entry)
    return {
        "entry": avg_entry, "units": filled_units,
        "pnl_pct": gross, "hold_bars": max(1, max_end - entry_bar),
        "entry_ts": t[entry_bar], "exit_ts": t[max_end - 1], "reason": "TIME",
    }


def scan_coin_f3_events(sym, kl_15, regime_4h, start_ms):
    t, h, l, c = kl_15["t"], kl_15["h"], kl_15["l"], kl_15["c"]
    n = len(t)
    if n < 60 or not regime_4h:
        return []

    rsi = calc_rsi14_series(c)
    atr = calc_atr14_series(h, l, c)
    events = []
    r_idx = 0
    r_len = len(regime_4h)
    cooldown_until_ts = 0

    for i in range(25, n - 2):
        ts = t[i]
        if ts < start_ms or ts < cooldown_until_ts:
            continue
        if not is_f3_session(ts):
            continue
        if rsi[i] is None or atr[i] is None or atr[i] <= 1e-12:
            continue

        while (r_idx + 1 < r_len) and (regime_4h[r_idx + 1][0] <= ts):
            r_idx += 1
        if regime_4h[r_idx][0] > ts:
            continue
        adx_4h, ret_24h = regime_4h[r_idx][1], regime_4h[r_idx][2]
        if adx_4h > ADX_4H_VETO:
            continue

        win = c[i - 19:i + 1]
        ma20 = sum(win) / 20.0
        var = sum((x - ma20) ** 2 for x in win) / 20.0
        sd = math.sqrt(var)
        if sd <= 1e-12:
            continue
        upper = ma20 + 2.0 * sd
        lower = ma20 - 2.0 * sd

        is_long = (c[i] <= lower) and (rsi[i] <= 30.0)
        is_short = (c[i] >= upper) and (rsi[i] >= 70.0)
        if not (is_long or is_short):
            continue

        sim = simulate_f3_3layer_strict(kl_15, i, is_long, atr[i])
        if sim:
            sim["sym"] = sym
            sim["dir"] = "LONG" if is_long else "SHORT"
            sim["ret_24h"] = ret_24h
            sim["score"] = abs(rsi[i] - 50.0)
            events.append(sim)
            cooldown_until_ts = sim["exit_ts"] + 900_000

    return events


def run_sim_f3(events, specs, start_ms, end_ms, allowed_coins, max_slots, stress_key, use_anti_pump=True):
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
        if use_anti_pump and ev["ret_24h"] > ANTI_PUMP_THR:
            continue
        filtered.append((ev["entry_ts"], -ev["score"], ev))
    filtered.sort(key=lambda x: (x[0], x[1]))

    active_exits = []
    day_start_eq = {}
    day_locked = set()

    for entry_ts, _, ev in filtered:
        if eq < 5.0:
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

        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        slot_scale = 2.0 / float(max_slots)
        unit_notional = max(sp["min_notional"], sp["min_qty"] * ev["entry"], eq * BASE_UNIT_PCT * slot_scale)
        total_notional = unit_notional * ev["units"]
        cap_notional = (eq / float(max_slots)) * 5.0
        total_notional = min(total_notional, cap_notional)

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


def compute_coin_ranking(events, active_coins, start_ms, end_ms):
    """Hitung performa standalone per koin (Anti-Pump 12% aktif) pada Stress S1 & S2."""
    rows = []
    unit_base = INIT_CAP * BASE_UNIT_PCT  # $22 per unit 1x untuk perbandingan adil antar koin
    for sym in active_coins:
        evs = [
            e for e in events
            if e["sym"] == sym and start_ms <= e["entry_ts"] <= end_ms and e["ret_24h"] <= ANTI_PUMP_THR
        ]
        tot = len(evs)
        if tot == 0:
            rows.append((sym, 0, 0.0, 0.0, 0.0, 0.0, 0, "⚪ NO DATA"))
            continue

        def eval_stress(sk):
            pnls = []
            sl_cnt = 0
            for e in evs:
                notional = min(unit_base * e["units"], (INIT_CAP / 2.0) * 5.0)
                cost = calc_trade_cost(e["reason"], e["hold_bars"], sk)
                p = (notional * e["pnl_pct"]) - (notional * cost)
                pnls.append(p)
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

        if pf1 >= 1.25 and pf2 >= 1.15 and net2 > 0:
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
    fetch_4h_start = start_ms - 20 * 86_400_000
    fetch_15m_start = start_ms - 2 * 86_400_000
    pages_4h = max(3, math.ceil((SCAN_DAYS + 25) * 6 / 1000.0) + 1)
    pages_15m = max(22, math.ceil((SCAN_DAYS + 5) * 96 / 1000.0) + 2)

    print(f"🔎 VERIFIKASI KETAT F3 COMBO ALTCOIN (NO SAME-BAR TP • 2/3/4 SLOT • S1 vs S2 • {SCAN_DAYS} HARI)...")
    specs = fetch_specs(ALL_18_COINS)
    active_coins = [s for s in ALL_18_COINS if s in specs]
    print(f"  ✅ Koin aktif ditemukan di Bybit Linear: {len(active_coins)}/{len(ALL_18_COINS)} koin.")

    all_events = []
    for idx, sym in enumerate(active_coins, 1):
        print(f"  📡 Fetch 4H & 15m [{idx}/{len(active_coins)}] {sym}...")
        kl_4h = fetch_kline_range(sym, "240", fetch_4h_start, end_ms, max_pages=pages_4h)
        kl_15 = fetch_kline_range(sym, "15", fetch_15m_start, end_ms, max_pages=pages_15m)
        if not kl_4h or not kl_15:
            continue
        reg_4h = build_4h_regime_lookup(kl_4h)
        evs = scan_coin_f3_events(sym, kl_15, reg_4h, start_ms)
        all_events.extend(evs)

    print(f"  🎯 Total sinyal STRICT F3 COMBO terdeteksi: {len(all_events)} event.")

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🔎 VERIFIKASI KETAT F3 COMBO ALTCOIN (NO SAME-BAR TP • 2/3/4 SLOT • S1 VS S2 • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Auto-WD:** `${AUTO_WD_STEP:.0f}` | **Veto ADX 4H:** `>{ADX_4H_VETO:.0f}` | **Anti-Pump 24H:** `>{ANTI_PUMP_THR*100:.0f}%`",
        "- **Aturan Audit Ketat:** TP dilarang terisi di bar pengisian L1/L2/L3 (baru aktif bar `k+1`), SL tetap dicek di setiap bar. **S1:** Maker `0.06%`/Taker `0.17%`/Fund `0.01%` | **S2 (3x):** Maker `0.10%`/Taker `0.29%`/Fund `0.03%`.",
        "",
        "| Skenario F3 COMBO (Strict 15m Maker 3-Layer) | Paruh 1 OOS | Paruh 2 IS | Full (Total / Growth / WD) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for sc in SCENARIOS:
        cset, sl, sk = sc["coins"], sc["slots"], sc["stress"]
        r1 = run_sim_f3(all_events, specs, start_ms, mid_ms, cset, sl, sk)
        r2 = run_sim_f3(all_events, specs, mid_ms, end_ms, cset, sl, sk)
        rf = run_sim_f3(all_events, specs, start_ms, end_ms, cset, sl, sk)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_f3(all_events, specs, qs, qe, cset, sl, sk)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_f3(all_events, specs, rs, re, cset, sl, sk)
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

    # Tabel 2: Ranking Performa Per Koin
    coin_rows = compute_coin_ranking(all_events, active_coins, start_ms, end_ms)
    lines.extend([
        "",
        "### 🏆 RANKING PERFORMA PER KOIN (STANDALONE STRICT • ANTI-PUMP 12%)",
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
