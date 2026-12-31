import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST ADAPTASI STRATEGI BRC (MODUL A & B • 15m + 4H) — TOP 60 KOIN BYBIT
# ==============================================================================
# Adaptasi teknikal dari pola chart 15m Bull Run Crypto dengan manajemen risiko
# kuantitatif (Fixed Risk 1.5%, Lev Cap 5x, Partial 1.5R + BEP + ATR Trail,
# Daily Kill-Switch -4%, Slippage Realistis) — menggunakan arsitektur 2-Tahap
# Anti Rate-Limit seperti backtest_apex.py:
#
#   Tahap 1: Ambil Top N koin Linear USDT paling likuid (Turnover 24H >= $25M)
#            lalu fetch candle 4H (180 Hari) untuk mendeteksi jendela kandidat:
#              - Modul A (Breakout Long) : Tren 4H bullish (Close > EMA50 > EMA200)
#              - Modul B (Post-Pump Short): Koin pump >= +18% dalam 24 jam (6 bar 4H)
#   Tahap 2: Fetch jendela candle 15m (200 bar = 50 jam) hanya di sekitar momen
#            kandidat untuk simulasi eksekusi presisi Zero Look-Ahead.
#
# 4 Skenario yang Diadu (Modal $100 | Risk 1.5% | Lev Cap 5x | Max 3 Slot):
#   M1. Modul A — 15m Volatility Breakout Long  (Safe 1.5% Risk + Partial/Trail)
#   M2. Modul B — 15m Post-Pump Exhaustion Short (Safe 1.5% Risk + Partial/Trail)
#   M3. Gabungan Modul A + B                     (Safe 1.5% Risk + Daily Limit -4%)
#   M4. Kontrol Gaya Asli BRC                    (TP1 Dekat 3% / SL 6% / Lev 20x)
#
# 4 Metode Validasi Penuh (180 Hari):
#   1. OOS vs IS      : Paruh 1 OOS (90H) vs Paruh 2 IS (90H) vs Full 180H
#   2. Walk-Forward   : Per 30 Hari (6 Bulan)
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "60"))
MIN_TURNOVER_USD = float(os.getenv("MIN_TURNOVER_USD", "25000000"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = float(os.getenv("INIT_CAP", "100.0"))
RISK_PCT_SAFE = float(os.getenv("RISK_PCT", "0.015"))     # 1.5% fixed risk per trade
LEVERAGE_SAFE = int(os.getenv("LEVERAGE", "5"))           # cap leverage aman 5x
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "3"))
DAILY_LOSS_LIMIT = float(os.getenv("DAILY_LOSS_LIMIT", "-0.04"))  # -4% per hari UTC
MIN_ORDER_USD = 5.0

# Biaya & slippage realistis untuk altcoin mid-cap (Round-Trip)
FEE_MAKER_PCT = 0.0004
FEE_TAKER_PCT = 0.0011
SLIPPAGE_RT_PCT = float(os.getenv("SLIPPAGE_RT_PCT", "0.0010"))   # 0.10% RT slippage

# Parameter Modul A & B
PUMP_24H_THR = 0.18          # +18% pump dalam 24 jam (6 bar 4H) untuk Modul B
COOLDOWN_4H_BARS = 4         # minimal jarak 16 jam antar jendela kandidat koin sama
MAX_HOLD_15M_BARS = 32       # max hold 8 jam (32 bar x 15m)

SCENARIOS = [
    {"id": "M1", "label": "M1. Modul A — 15m Breakout Long (Safe 1.5%)",       "modes": {"A"},      "style": "SAFE"},
    {"id": "M2", "label": "M2. Modul B — 15m Post-Pump Short (Safe 1.5%)",     "modes": {"B"},      "style": "SAFE"},
    {"id": "M3", "label": "M3. Gabungan Modul A + B (Safe 1.5%)",              "modes": {"A", "B"}, "style": "SAFE"},
    {"id": "M4", "label": "M4. Kontrol Gaya BRC (TP 3% / SL 6% / Lev 20x)",    "modes": {"A", "B"}, "style": "BRC_RAW"},
]

EXCLUDE_SYMS = {
    "USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT",
    "USDTUSDT", "BUSDUSDT",
}


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_day_key(ts_ms):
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
    h = {"Accept": "application/json", "User-Agent": "BRCAdaptScanner/1.0"}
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


def fetch_top_liquid_coins(top_n=60, min_turnover=25_000_000.0):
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
    return [s for _, s in rows[:top_n]]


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


def fetch_kline_range(symbol, interval_str, start_ms, end_ms):
    """Fetch kline berurutan mundur dari end_ms ke start_ms (max 1000/call)."""
    all_rows = {}
    cur_end = end_ms
    for _ in range(4):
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
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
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
        "v": [x[5] for x in rows],
    }


def fetch_15m_window(symbol, anchor_ts_ms):
    """Fetch 200 candle 15m (48 bar sebelum anchor + 152 bar sesudah anchor)."""
    end_ms = anchor_ts_ms + 152 * 900_000
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "15", "limit": 200, "end": end_ms,
    })
    raw = res.get("list", [])
    if len(raw) < 60:
        return None
    rows = sorted(
        [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in raw],
        key=lambda x: x[0],
    )
    return {
        "t": [x[0] for x in rows],
        "o": [x[1] for x in rows],
        "h": [x[2] for x in rows],
        "l": [x[3] for x in rows],
        "c": [x[4] for x in rows],
        "v": [x[5] for x in rows],
    }


def calc_ema_series(vals, period):
    n = len(vals)
    ema = [None] * n
    if n < period:
        return ema
    k = 2.0 / (period + 1.0)
    ema[period - 1] = sum(vals[:period]) / float(period)
    for i in range(period, n):
        ema[i] = vals[i] * k + ema[i - 1] * (1.0 - k)
    return ema


def calc_atr14_at(h, l, c, idx):
    if idx < 14:
        return None
    trs = []
    for k in range(idx - 13, idx + 1):
        trs.append(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])))
    return sum(trs) / 14.0


def detect_4h_candidates(kl_4h, start_ms):
    """
    Tahap 1 — Scan cepat 4H untuk menemukan jendela kandidat Modul A & Modul B:
      - Modul A (Breakout Long): Close > EMA50 > EMA200 & ada dorongan momentum 4H
        (return 6 bar >= +3%) lalu jeda/konsolidasi (body 4H < 2.5%).
      - Modul B (Post-Pump Short): Return 24H (6 bar 4H) >= +18% (overextended).
    Mengembalikan list tuple: (anchor_ts_ms, mode, score)
    """
    t, o, h, l, c = kl_4h["t"], kl_4h["o"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    n = len(t)
    if n < 210:
        return []

    ema50 = calc_ema_series(c, 50)
    ema200 = calc_ema_series(c, 200)
    cands = []
    last_a = -999
    last_b = -999

    for i in range(200, n - 2):
        if t[i] < start_ms:
            continue
        if ema50[i] is None or ema200[i] is None:
            continue

        ret_24h = (c[i] - c[i - 6]) / max(c[i - 6], 1e-12)
        body_pct = abs(c[i] - o[i]) / max(o[i], 1e-12)

        # Kandidat Modul A: tren 4H naik + ada impuls sebelumnya + candle 4H sedang konsolidasi
        if (i - last_a) >= COOLDOWN_4H_BARS:
            if c[i] > ema50[i] > ema200[i] and (0.03 <= ret_24h <= 0.25) and body_pct <= 0.035:
                cands.append((t[i], "A", ret_24h))
                last_a = i

        # Kandidat Modul B: koin baru saja mengalami pump tajam >= +18% dalam 24 jam
        if (i - last_b) >= COOLDOWN_4H_BARS:
            high_24h = max(h[i - 5:i + 1])
            low_24h = min(l[i - 6:i])
            pump_amp = (high_24h - low_24h) / max(low_24h, 1e-12)
            if ret_24h >= PUMP_24H_THR or pump_amp >= (PUMP_24H_THR + 0.04):
                cands.append((t[i], "B", max(ret_24h, pump_amp)))
                last_b = i

    return cands


def simulate_trade_safe(kl, i_entry, is_long, sl_dist):
    """
    Eksekusi Zero Look-Ahead gaya SAFE:
      - Entry = Open bar i_entry
      - Partial TP1 50% di 1.5R -> setelah kena TP1, SL sisa 50% geser ke BEP (+0.15% buffer)
      - Sisa 50% memakai Trailing Stop 2.0x ATR14 (atau max hold 32 bar = 8 jam)
    """
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    entry = o[i_entry]
    sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
    tp1_px = (entry + 1.5 * sl_dist) if is_long else (entry - 1.5 * sl_dist)
    bep_px = (entry * 1.0015) if is_long else (entry * 0.9985)

    tp1_hit = False
    pnl_part1 = 0.0
    fee_part1 = 0.0
    best_px = entry
    exit_ts = t[min(len(t) - 1, i_entry + MAX_HOLD_15M_BARS - 1)]

    max_end = min(len(t), i_entry + MAX_HOLD_15M_BARS)
    for k in range(i_entry, max_end):
        atr_k = calc_atr14_at(h, l, c, k - 1) or (sl_dist / 1.5)
        if not tp1_hit:
            hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
            hit_tp1 = (not hit_sl) and ((h[k] >= tp1_px) if is_long else (l[k] <= tp1_px))
            if hit_sl:
                gross = ((sl_px - entry) / entry) if is_long else ((entry - sl_px) / entry)
                return {
                    "entry": entry, "sl_dist": sl_dist,
                    "pnl_pct": gross, "fee": FEE_TAKER_PCT + SLIPPAGE_RT_PCT,
                    "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "SL",
                }
            if hit_tp1:
                tp1_hit = True
                pnl_part1 = 0.5 * (1.5 * sl_dist / entry)
                fee_part1 = 0.5 * (FEE_MAKER_PCT + 0.5 * SLIPPAGE_RT_PCT)
                sl_px = bep_px
                best_px = max(best_px, h[k]) if is_long else min(best_px, l[k])
        else:
            # Update trailing stop untuk sisa 50% posisi
            if is_long:
                best_px = max(best_px, h[k])
                trail_px = max(sl_px, best_px - 2.0 * atr_k)
                if l[k] <= trail_px:
                    pnl_part2 = 0.5 * ((trail_px - entry) / entry)
                    fee_part2 = 0.5 * (FEE_TAKER_PCT + SLIPPAGE_RT_PCT)
                    return {
                        "entry": entry, "sl_dist": sl_dist,
                        "pnl_pct": pnl_part1 + pnl_part2, "fee": fee_part1 + fee_part2,
                        "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "TP1+TRAIL",
                    }
                sl_px = trail_px
            else:
                best_px = min(best_px, l[k])
                trail_px = min(sl_px, best_px + 2.0 * atr_k)
                if h[k] >= trail_px:
                    pnl_part2 = 0.5 * ((entry - trail_px) / entry)
                    fee_part2 = 0.5 * (FEE_TAKER_PCT + SLIPPAGE_RT_PCT)
                    return {
                        "entry": entry, "sl_dist": sl_dist,
                        "pnl_pct": pnl_part1 + pnl_part2, "fee": fee_part1 + fee_part2,
                        "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "TP1+TRAIL",
                    }
                sl_px = trail_px

    # Time-exit di akhir jendela hold
    close_px = c[max_end - 1]
    exit_ts = t[max_end - 1]
    if not tp1_hit:
        gross = ((close_px - entry) / entry) if is_long else ((entry - close_px) / entry)
        return {
            "entry": entry, "sl_dist": sl_dist,
            "pnl_pct": gross, "fee": FEE_TAKER_PCT + SLIPPAGE_RT_PCT,
            "entry_ts": t[i_entry], "exit_ts": exit_ts, "reason": "TIME",
        }
    pnl_part2 = 0.5 * (((close_px - entry) / entry) if is_long else ((entry - close_px) / entry))
    fee_part2 = 0.5 * (FEE_TAKER_PCT + SLIPPAGE_RT_PCT)
    return {
        "entry": entry, "sl_dist": sl_dist,
        "pnl_pct": pnl_part1 + pnl_part2, "fee": fee_part1 + fee_part2,
        "entry_ts": t[i_entry], "exit_ts": exit_ts, "reason": "TP1+TIME",
    }


def simulate_trade_brc_raw(kl, i_entry, is_long):
    """
    Kontrol Gaya Asli BRC (TP1 dekat +3%, SL lebar -6%, Lev 20x):
    Di akun real bermodal kecil dengan Lev 20x, penurunan harga -4.5% sudah
    menyentuh likuidasi (isolated) sebelum SL -6% tercapai.
    """
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    entry = o[i_entry]
    tp_dist = entry * 0.030
    liq_dist = entry * 0.045  # ~90% margin loss pada 20x (likuidasi sebelum SL 6%)
    tp_px = (entry + tp_dist) if is_long else (entry - tp_dist)
    liq_px = (entry - liq_dist) if is_long else (entry + liq_dist)

    max_end = min(len(t), i_entry + MAX_HOLD_15M_BARS)
    for k in range(i_entry, max_end):
        hit_liq = (l[k] <= liq_px) if is_long else (h[k] >= liq_px)
        hit_tp = (not hit_liq) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_liq:
            return {
                "entry": entry, "sl_dist": liq_dist,
                "pnl_pct": -liq_dist / entry, "fee": FEE_TAKER_PCT + SLIPPAGE_RT_PCT,
                "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "LIQ",
            }
        if hit_tp:
            return {
                "entry": entry, "sl_dist": liq_dist,
                "pnl_pct": tp_dist / entry, "fee": FEE_MAKER_PCT + 0.5 * SLIPPAGE_RT_PCT,
                "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "TP1_BRC",
            }
    close_px = c[max_end - 1]
    gross = ((close_px - entry) / entry) if is_long else ((entry - close_px) / entry)
    return {
        "entry": entry, "sl_dist": liq_dist,
        "pnl_pct": gross, "fee": FEE_TAKER_PCT + SLIPPAGE_RT_PCT,
        "entry_ts": t[i_entry], "exit_ts": t[max_end - 1], "reason": "TIME",
    }


def evaluate_15m_candidate(kl, anchor_ts_ms, mode):
    """
    Mencari sinyal 15m pertama yang valid dalam 48 bar (12 jam) setelah anchor 4H.
    Mengembalikan dict berisi hasil simulasi SAFE dan BRC_RAW secara paralel.
    """
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    start_idx = None
    for idx, ts in enumerate(t):
        if ts >= anchor_ts_ms:
            start_idx = idx
            break
    if start_idx is None or start_idx < 25:
        return None

    scan_end = min(len(t) - 2, start_idx + 48)
    for p in range(start_idx, scan_end):
        atr = calc_atr14_at(h, l, c, p)
        if atr is None or atr <= 1e-12:
            continue
        avg_vol = sum(v[p - 20:p]) / 20.0
        if avg_vol <= 0:
            continue

        if mode == "A":
            # Modul A — 15m Volatility Breakout Long (seperti ENJ)
            box_hi = max(h[p - 8:p])
            box_lo = min(l[p - 8:p])
            box_rng = box_hi - box_lo
            is_tight = box_rng <= (2.4 * atr)
            is_break = (c[p] > box_hi) and (c[p] > o[p]) and (v[p] >= 1.6 * avg_vol)
            if is_tight and is_break:
                i_entry = p + 1
                entry = o[i_entry]
                raw_sl = max(entry - box_lo, 1.2 * atr, entry * 0.008)
                sl_dist = min(raw_sl, 2.2 * atr, entry * 0.045)
                safe_out = simulate_trade_safe(kl, i_entry, True, sl_dist)
                brc_out = simulate_trade_brc_raw(kl, i_entry, True)
                return {"mode": "A", "dir": "LONG", "safe": safe_out, "brc": brc_out}

        elif mode == "B":
            # Modul B — 15m Post-Pump Exhaustion Short (seperti MAGMA Short)
            peak_16 = max(h[p - 16:p - 3])
            recent_hi = max(h[p - 4:p + 1])
            has_lower_high = recent_hi < peak_16 * 0.997
            sup_4 = min(l[p - 4:p])
            is_bos_down = (c[p] < sup_4) and (c[p] < o[p]) and (v[p] >= 1.3 * avg_vol)
            if has_lower_high and is_bos_down:
                i_entry = p + 1
                entry = o[i_entry]
                raw_sl = max(recent_hi - entry, 1.2 * atr, entry * 0.008)
                sl_dist = min(raw_sl, 2.2 * atr, entry * 0.045)
                safe_out = simulate_trade_safe(kl, i_entry, False, sl_dist)
                brc_out = simulate_trade_brc_raw(kl, i_entry, False)
                return {"mode": "B", "dir": "SHORT", "safe": safe_out, "brc": brc_out}

    return None


def run_sim_events(events, specs, start_ms, end_ms, allowed_modes, style):
    """
    Simulasi portofolio kronologis dengan:
      - Pelacakan slot aktif nyata (posisi tidak tumpang tindih melebihi slot)
      - Daily Kill-Switch (-4% per hari UTC untuk mode SAFE)
      - Drawdown throttling bertahap
    """
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    # Filter & urutkan kronologis berdasarkan waktu entry
    filtered = []
    for ev in events:
        if ev["mode"] not in allowed_modes:
            continue
        tr = ev["safe"] if style == "SAFE" else ev["brc"]
        if tr["entry_ts"] < start_ms or tr["entry_ts"] > end_ms:
            continue
        filtered.append((tr["entry_ts"], -ev["score"], ev, tr))
    filtered.sort(key=lambda x: (x[0], x[1]))

    active_exits = []          # list of (exit_ts, sym)
    day_start_eq = {}          # day_str -> eq di awal hari UTC
    day_locked = set()

    for entry_ts, _, ev, tr in filtered:
        if eq < 2.0:
            break

        # Bebaskan slot yang sudah selesai sebelum entry_ts
        active_exits = [(ex_t, s) for ex_t, s in active_exits if ex_t > entry_ts]
        active_syms = {s for _, s in active_exits}
        sym = ev["sym"]
        if sym in active_syms:
            continue

        day_k = utc_day_key(entry_ts)
        if day_k not in day_start_eq:
            day_start_eq[day_k] = eq

        if style == "SAFE":
            if day_k in day_locked:
                continue
            day_ret = (eq - day_start_eq[day_k]) / max(day_start_eq[day_k], 0.01)
            if day_ret <= DAILY_LOSS_LIMIT:
                day_locked.add(day_k)
                continue

        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, MAX_SLOTS
        if style == "SAFE":
            if dd_now >= 0.20:
                risk_mult, allow_slots = 0.40, 1
            elif dd_now >= 0.12:
                risk_mult, allow_slots = 0.65, min(MAX_SLOTS, 2)
        if len(active_exits) >= allow_slots:
            continue

        sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        if style == "SAFE":
            eff_lev = min(LEVERAGE_SAFE, sp["max_lev"])
            max_not = (eq / float(MAX_SLOTS)) * 0.90 * float(eff_lev)
            coin_min = max(sp["min_notional"], sp["min_qty"] * tr["entry"])
            if max_not < coin_min:
                continue
            sl_frac = max(tr["sl_dist"] / tr["entry"], 0.005)
            notional = max(coin_min, min((eq * RISK_PCT_SAFE * risk_mult) / sl_frac, max_not))
        else:
            # Gaya BRC Raw: margin ~15% modal per slot x 20x leverage
            eff_lev = min(20, sp["max_lev"])
            coin_min = max(sp["min_notional"], sp["min_qty"] * tr["entry"])
            notional = max(coin_min, (eq * 0.15) * float(eff_lev))

        used_margin = notional / float(eff_lev)
        if used_margin > eq * 0.95:
            continue

        pnl_usd = max(-used_margin, (notional * tr["pnl_pct"]) - (notional * tr["fee"]))
        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        active_exits.append((tr["exit_ts"], sym))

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


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    # Buffer 40 hari ke belakang khusus untuk pemanasan EMA200 4H
    fetch_4h_start = start_ms - 40 * 86_400_000

    print(f"🔎 BACKTEST ADAPTASI BRC (MODUL A & B • TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=MIN_TURNOVER_USD)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= ${MIN_TURNOVER_USD/1e6:.0f}M).")
    specs = fetch_specs(coins)

    # Tahap 1: Scan cepat 4H untuk mencari jendela kandidat Modul A & B
    raw_cands = []
    for idx, sym in enumerate(coins, 1):
        if idx % 15 == 0 or idx == len(coins):
            print(f"  📡 Scan 4H Regime & Pump [{idx}/{len(coins)}]...")
        kl_4h = fetch_kline_range(sym, "240", fetch_4h_start, end_ms)
        if not kl_4h:
            continue
        for anchor_ts, mode, score in detect_4h_candidates(kl_4h, start_ms):
            raw_cands.append((anchor_ts, sym, mode, score))
        time.sleep(0.02)

    cnt_a = sum(1 for x in raw_cands if x[2] == "A")
    cnt_b = sum(1 for x in raw_cands if x[2] == "B")
    print(f"  🎯 Kandidat 4H ditemukan: {len(raw_cands)} jendela (Modul A: {cnt_a} | Modul B: {cnt_b}). Evaluasi 15m...")

    # Tahap 2: Fetch jendela 15m (200 bar) & evaluasi sinyal Zero Look-Ahead
    events = []
    for idx, (anchor_ts, sym, mode, score) in enumerate(raw_cands, 1):
        if idx % 50 == 0 or idx == len(raw_cands):
            print(f"  ⬇️ Evaluasi 15m Window [{idx}/{len(raw_cands)}] (Valid: {len(events)})...")
        kl_15 = fetch_15m_window(sym, anchor_ts)
        if not kl_15:
            continue
        out = evaluate_15m_candidate(kl_15, anchor_ts, mode)
        if out:
            out.update({"sym": sym, "score": score})
            events.append(out)
        time.sleep(0.02)

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🔎 HASIL BACKTEST ADAPTASI BRC — MODUL A & B (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Safe Risk:** `{RISK_PCT_SAFE*100:.1f}%` | **Lev Cap:** `{LEVERAGE_SAFE}x` | **Max Slot:** `{MAX_SLOTS}` | **Slippage RT:** `{SLIPPAGE_RT_PCT*100:.2f}%`",
        f"- **Total Sinyal 15m Valid:** `{len(events)}` trade (`Modul A`: `{sum(1 for e in events if e['mode']=='A')}` | `Modul B`: `{sum(1 for e in events if e['mode']=='B')}`) dari `{len(raw_cands)}` jendela 4H across `{len(coins)}` koin likuid.",
        "",
        "| Skenario Strategi (15m + 4H) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for sc in SCENARIOS:
        modes, style = sc["modes"], sc["style"]
        r1 = run_sim_events(events, specs, start_ms, mid_ms, modes, style)
        r2 = run_sim_events(events, specs, mid_ms, end_ms, modes, style)
        rf = run_sim_events(events, specs, start_ms, end_ms, modes, style)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_events(events, specs, qs, qe, modes, style)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_events(events, specs, rs, re, modes, style)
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
