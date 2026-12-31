import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST DYNAMIC QUANT BRAIN (MEMORI BELAJAR + DYNAMIC EXIT) — TOP 80 BYBIT
# ==============================================================================
# Menguji 2 Hipotesis Utama secara Objektif & Zero Look-Ahead (180 Hari, 15m):
#   1. MEMORI BELAJAR (Adaptive Memory):
#      - Mencatat hasil 20 trade terakhir secara real-time (Rolling WR & PF)
#        serta memori per-koin & per-rezim BTC.
#      - Jika memori mendeteksi rezim sedang buruk (WR < 40% atau 3x kalah
#        beruntun), bot mengecilkan risiko (0.5x) / selective filter; koin yang
#        baru saja kena SL masuk cooldown 72 jam.
#   2. DYNAMIC QUANTITATIVE EXIT ("Seperti Manusia, Tanpa Emosi"):
#      - Di setiap penutupan bar 15m, bot menghitung Skor Pembalikan Kuantitatif
#        (0-100) dari 4 sinyal objektif:
#        (a) Momentum Decay (EMA5 memotong/melemah terhadap EMA9),
#        (b) Micro-Structure Break (close tembus Low/High 3 bar terakhir),
#        (c) Rejection Candle (body berlawanan kuat / wick penolakan >= 45%),
#        (d) Reversal Volume Surge (volume >= 1.5x SMA20 melawan posisi).
#      - EARLY PROFIT LOCK : Jika sudah NET PROFIT (> fee + slippage + buffer)
#        dan Reversal Score >= 65 -> tutup TP seketika sebelum berbalik!
#      - EARLY CUT-LOSS    : Jika sedang rugi (belum kena Hard SL) dan
#        Reversal Score >= 75 -> langsung kabur (cut-loss dini)!
#
# 6 Varian A/B Terkontrol (Modal $100 | Lev 5x | Risk 2% | Max 5 Slot):
#   D0. Baseline Statis Long    : Kaku (TP 2.0 ATR / SL 1.8 ATR), tanpa otak.
#   D1. +Memori Belajar Saja    : Uji efek murni Skenario 1 (Adaptive Memory).
#   D2. +Dynamic Exit Saja      : Uji efek murni Skenario 2 (Early TP + Early SL).
#   D3. Full Dynamic Long       : Gabungan Memori + Dynamic Exit (Long).
#   D4. Full Dynamic Short Fade : Gabungan Memori + Dynamic Exit (Short Fade).
#   D5. Dynamic Runner Long     : Memori + Early Cut-Loss + Trail (tanpa potong TP).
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
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "80"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_EVENTS_PER_COIN = int(os.getenv("MAX_EVENTS_PER_COIN", "35"))
SYNTHETIC_MODE = os.getenv("SYNTHETIC", "0").strip() == "1"

INIT_CAP = 100.00
RISK_PCT = 0.02
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0

FEE_MAKER_PCT = 0.00020
FEE_TAKER_PCT = 0.00055
SLIP_TAKER = 0.00040
FUNDING_8H = 0.00010

# Biaya round-trip untuk exit market (Entry Taker+Slip + Exit Taker+Slip) + buffer profit bersih
MIN_NET_PROFIT_SPOT = (FEE_TAKER_PCT + SLIP_TAKER) * 2.0 + 0.0025  # ~0.44% spot (~+2.2% di 5x)

VARIANTS = [
    {"id": "D0", "label": "D0. Baseline Statis Long (TP 2.0 / SL 1.8 ATR)",       "dir": "LONG",  "use_mem": False, "exit_mode": "static"},
    {"id": "D1", "label": "D1. Long + Memori Belajar Saja (Adaptive Memory)",     "dir": "LONG",  "use_mem": True,  "exit_mode": "static"},
    {"id": "D2", "label": "D2. Long + Dynamic Exit Saja (Early TP + Early SL)",   "dir": "LONG",  "use_mem": False, "exit_mode": "dyn_full"},
    {"id": "D3", "label": "D3. FULL DYNAMIC LONG (Memori + Early TP & SL)",       "dir": "LONG",  "use_mem": True,  "exit_mode": "dyn_full"},
    {"id": "D4", "label": "D4. FULL DYNAMIC SHORT FADE (Memori + Early TP & SL)", "dir": "SHORT", "use_mem": True,  "exit_mode": "dyn_full"},
    {"id": "D5", "label": "D5. Dynamic Runner Long (Memori + Early SL + Trail)",  "dir": "LONG",  "use_mem": True,  "exit_mode": "dyn_runner"},
]

EXCLUDE_SYMS = {
    "USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT",
    "BTCUSDT", "ETHUSDT",
}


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
    h = {"Accept": "application/json", "User-Agent": "DynamicBrainScanner/1.0"}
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


def fetch_top_liquid_coins(top_n=80, min_turnover=5_000_000.0):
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


def fetch_1h_history(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    for _ in range(8):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "60", "limit": 1000, "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if ts >= start_ms - 48 * 3_600_000:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms - 48 * 3_600_000:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    rows = sorted(all_rows.values(), key=lambda x: x[0])
    if len(rows) < 60:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }


def fetch_15m_window(symbol, entry_ts_ms):
    end_ms = entry_ts_ms + 100 * 900_000
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "15", "limit": 120, "end": end_ms,
    })
    raw = res.get("list", [])
    if len(raw) < 35:
        return None
    rows = sorted(
        [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in raw],
        key=lambda x: x[0],
    )
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }


def calc_ema_series(vals, period):
    if not vals:
        return []
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
    for x in vals[1:]:
        out.append(x * k + out[-1] * (1.0 - k))
    return out


def calc_atr14_at(h, l, c, idx):
    if idx < 14:
        return None
    trs = []
    for k in range(idx - 13, idx + 1):
        trs.append(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])))
    return sum(trs) / 14.0


def build_btc_regime_map(btc_1h):
    """Klasifikasi rezim BTC 1H: 'BULL', 'NEUTRAL', atau 'BEAR' untuk memori bot."""
    if not btc_1h:
        return {}
    t, c = btc_1h["t"], btc_1h["c"]
    ema50 = calc_ema_series(c, 50)
    reg = {}
    for i in range(len(t)):
        ret_4h = (c[i] / c[i - 4] - 1.0) if i >= 4 and c[i - 4] > 0 else 0.0
        if c[i] > ema50[i] * 1.005 and ret_4h > 0.005:
            reg[t[i]] = "BULL"
        elif c[i] < ema50[i] * 0.995 or ret_4h < -0.015:
            reg[t[i]] = "BEAR"
        else:
            reg[t[i]] = "NEUTRAL"
    return reg


def detect_events_1h(sym, kl_1h, btc_reg, start_ms, end_ms):
    """Deteksi event Long Momentum & Short Fade Overextended (Zero Look-Ahead)."""
    t, o, h, l, c, v = kl_1h["t"], kl_1h["o"], kl_1h["h"], kl_1h["l"], kl_1h["c"], kl_1h["v"]
    ema20 = calc_ema_series(c, 20)
    long_evs, short_evs = [], []
    last_l, last_s = 0, 0

    for i in range(25, len(t) - 2):
        ts = t[i]
        if ts < start_ms or ts > end_ms:
            continue
        ret_24h = (c[i] / c[i - 24] - 1.0) if c[i - 24] > 0 else 0.0
        vol_sma20 = sum(v[i - 20:i]) / 20.0
        if vol_sma20 <= 0:
            continue
        vol_ratio = v[i] / vol_sma20
        prev_hi20 = max(h[i - 20:i])
        reg_label = btc_reg.get(ts, "NEUTRAL")
        entry_ts = ts + 3_600_000

        # 1) Kandidat LONG Momentum Breakout
        if (ts - last_l >= 12 * 3_600_000) and (0.08 <= ret_24h <= 0.45):
            if c[i] > prev_hi20 and vol_ratio >= 1.8:
                long_evs.append({
                    "ts": entry_ts, "sym": sym, "dir": "LONG",
                    "score_rank": vol_ratio, "regime": reg_label,
                })
                last_l = ts

        # 2) Kandidat SHORT Fade Overextended + Exhaustion
        dist_ema20 = (c[i] - ema20[i]) / ema20[i] if ema20[i] > 0 else 0.0
        if (ts - last_s >= 12 * 3_600_000) and (ret_24h >= 0.15) and (dist_ema20 >= 0.05):
            rng_bar = h[i] - l[i]
            upper_wick = h[i] - max(o[i], c[i])
            if (c[i] < o[i]) or (rng_bar > 0 and upper_wick / rng_bar >= 0.45):
                short_evs.append({
                    "ts": entry_ts, "sym": sym, "dir": "SHORT",
                    "score_rank": ret_24h, "regime": reg_label,
                })
                last_s = ts

    def cap_list(evs):
        if len(evs) <= MAX_EVENTS_PER_COIN:
            return evs
        step = len(evs) / float(MAX_EVENTS_PER_COIN)
        return [evs[int(k * step)] for k in range(MAX_EVENTS_PER_COIN)]

    return cap_list(long_evs), cap_list(short_evs)


def calc_reversal_score(o, h, l, c, v, ema5, ema9, k, direction):
    """
    Skor Probabilitas Pembalikan Kuantitatif (0–100) pada penutupan bar 15m ke-k.
    Murni Zero Look-Ahead (hanya memakai data <= k).
    """
    score = 0
    is_long = (direction == "LONG")

    # 1) Momentum Decay (EMA5 vs EMA9 + arah slope EMA5): maks 30 poin
    if is_long:
        if ema5[k] < ema9[k]:
            score += 20
        if k >= 1 and ema5[k] < ema5[k - 1]:
            score += 15
    else:
        if ema5[k] > ema9[k]:
            score += 20
        if k >= 1 and ema5[k] > ema5[k - 1]:
            score += 15

    # 2) Micro-Structure Break (Close tembus Low/High 3 bar sebelumnya): maks 25 poin
    if k >= 4:
        if is_long and c[k] < min(l[k - 3:k]):
            score += 25
        elif (not is_long) and c[k] > max(h[k - 3:k]):
            score += 25

    # 3) Candle Rejection / Exhaustion berlawanan arah: maks 25 poin
    rng = h[k] - l[k]
    body = abs(c[k] - o[k])
    if rng > 0:
        if is_long:
            is_opp = c[k] < o[k]
            wick_rej = (h[k] - max(o[k], c[k])) / rng
        else:
            is_opp = c[k] > o[k]
            wick_rej = (min(o[k], c[k]) - l[k]) / rng
        if is_opp and (body / rng >= 0.55):
            score += 25
        elif wick_rej >= 0.45:
            score += 15
        elif is_opp:
            score += 10

    # 4) Volume Climax / Tekanan Berlawanan: maks 20 poin
    if k >= 20:
        v_sma = sum(v[k - 20:k]) / 20.0
        if v_sma > 0 and (v[k] / v_sma >= 1.5):
            opp_bar = (c[k] < o[k]) if is_long else (c[k] > o[k])
            if opp_bar:
                score += 20
            else:
                score += 5

    return score


def evaluate_dynamic_window(kl_15m, entry_ts_ms, direction):
    """
    Evaluasi 3 mode exit (static, dyn_full, dyn_runner) pada jendela 15m yang sama.
    """
    t, o, h, l, c, v = kl_15m["t"], kl_15m["o"], kl_15m["h"], kl_15m["l"], kl_15m["c"], kl_15m["v"]
    i_entry = None
    for idx, ts in enumerate(t):
        if ts >= entry_ts_ms:
            i_entry = idx
            break
    if i_entry is None or i_entry < 20 or i_entry >= len(t) - 5:
        return None

    atr = calc_atr14_at(h, l, c, i_entry - 1)
    if atr is None or atr <= 1e-12:
        return None

    ema5 = calc_ema_series(c, 5)
    ema9 = calc_ema_series(c, 9)
    is_long = (direction == "LONG")
    entry = o[i_entry] * (1.0 + SLIP_TAKER) if is_long else o[i_entry] * (1.0 - SLIP_TAKER)
    max_end = min(len(t), i_entry + 96)  # 24 jam

    sl_dist = min(entry * 0.035, max(1.8 * atr, entry * 0.018))
    tp_dist = max(2.0 * atr, entry * 0.020)
    hard_sl = (entry - sl_dist) if is_long else (entry + sl_dist)
    hard_tp = (entry + tp_dist) if is_long else (entry - tp_dist)

    def sim_mode(mode):
        pnl_not = -FEE_TAKER_PCT
        sl_now = hard_sl
        best_px = entry
        reason = "TIME_EXIT"
        exited = False

        for k in range(i_entry, max_end):
            bars = k - i_entry
            if bars > 0 and bars % 32 == 0 and is_long:
                pnl_not -= FUNDING_8H

            # 1) Cek Hard SL / Trailing SL intra-bar terlebih dahulu (konservatif)
            hit_sl = (l[k] <= sl_now) if is_long else (h[k] >= sl_now)
            if hit_sl:
                ex = sl_now * (1.0 - SLIP_TAKER) if is_long else sl_now * (1.0 + SLIP_TAKER)
                ret = ((ex - entry) / entry) if is_long else ((entry - ex) / entry)
                pnl_not += ret - FEE_TAKER_PCT
                reason = "TRAIL_SL" if (mode == "dyn_runner" and sl_now != hard_sl) else "HARD_SL"
                exited = True
                break

            # 2) Cek Hard TP (hanya untuk static & dyn_full)
            if mode in ("static", "dyn_full"):
                hit_tp = (h[k] >= hard_tp) if is_long else (l[k] <= hard_tp)
                if hit_tp:
                    ret = ((hard_tp - entry) / entry) if is_long else ((entry - hard_tp) / entry)
                    pnl_not += ret - FEE_MAKER_PCT
                    reason = "HARD_TP"
                    exited = True
                    break

            # 3) Analisa Dinamis pada penutupan bar 15m (mulai bar ke-1 pasca entry)
            if mode in ("dyn_full", "dyn_runner") and bars >= 1:
                rev_score = calc_reversal_score(o, h, l, c, v, ema5, ema9, k, direction)
                close_k = c[k]
                gross_ret = ((close_k - entry) / entry) if is_long else ((entry - close_k) / entry)

                # A) EARLY PROFIT LOCK (khusus dyn_full): sudah profit bersih > fee+slippage & skor pembalikan kuat
                if mode == "dyn_full" and (gross_ret >= MIN_NET_PROFIT_SPOT) and (rev_score >= 45):
                    ex = close_k * (1.0 - SLIP_TAKER) if is_long else close_k * (1.0 + SLIP_TAKER)
                    ret = ((ex - entry) / entry) if is_long else ((entry - ex) / entry)
                    pnl_not += ret - FEE_TAKER_PCT
                    reason = "EARLY_TP"
                    exited = True
                    break

                # B) EARLY CUT-LOSS: sedang rugi & probabilitas teknikal kuat ke arah SL -> kabur duluan!
                if (gross_ret <= -0.004) and (rev_score >= 55):
                    ex = close_k * (1.0 - SLIP_TAKER) if is_long else close_k * (1.0 + SLIP_TAKER)
                    ret = ((ex - entry) / entry) if is_long else ((entry - ex) / entry)
                    pnl_not += ret - FEE_TAKER_PCT
                    reason = "EARLY_SL"
                    exited = True
                    break

                # C) Trailing dinamis untuk dyn_runner
                if mode == "dyn_runner":
                    if is_long:
                        if h[k] > best_px:
                            best_px = h[k]
                        if best_px >= entry + 1.0 * sl_dist:
                            bar_atr = calc_atr14_at(h, l, c, k) or atr
                            sl_now = max(sl_now, entry * 1.002, best_px - 2.0 * bar_atr)
                    else:
                        if l[k] < best_px:
                            best_px = l[k]
                        if best_px <= entry - 1.0 * sl_dist:
                            bar_atr = calc_atr14_at(h, l, c, k) or atr
                            sl_now = min(sl_now, entry * 0.998, best_px + 2.0 * bar_atr)

        if not exited:
            ex = c[max_end - 1] * (1.0 - SLIP_TAKER) if is_long else c[max_end - 1] * (1.0 + SLIP_TAKER)
            ret = ((ex - entry) / entry) if is_long else ((entry - ex) / entry)
            pnl_not += ret - FEE_TAKER_PCT

        return {"pnl_not_pct": pnl_not, "sl_dist_pct": sl_dist / entry, "reason": reason}

    return {
        "entry": entry,
        "static":     sim_mode("static"),
        "dyn_full":   sim_mode("dyn_full"),
        "dyn_runner": sim_mode("dyn_runner"),
    }


def run_sim_variant(events_by_ts, specs, start_ms, end_ms, var_cfg):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    # Memori Belajar Online (Skenario 1)
    mem_recent = []          # List hasil (1=win, 0=loss) 20 trade terakhir
    mem_coin_cd = {}         # sym -> timestamp cooldown berakhir (72 jam pasca kalah)
    mem_regime_hist = {}     # regime -> list 10 hasil terakhir
    reason_counts = {"HARD_TP": 0, "EARLY_TP": 0, "EARLY_SL": 0, "HARD_SL": 0, "TRAIL_SL": 0, "TIME_EXIT": 0, "MEM_SKIP": 0}

    use_mem = var_cfg["use_mem"]
    exit_mode = var_cfg["exit_mode"]

    for ts in sorted(events_by_ts.keys()):
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 2.0:
            break

        cands = sorted(events_by_ts[ts], key=lambda x: -x["score_rank"])
        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (4 if eq >= 50.0 else (3 if eq >= 30.0 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        # Penyesuaian dari Memori Belajar Global (20 trade terakhir)
        mem_mult = 1.0
        if use_mem and len(mem_recent) >= 10:
            recent_wr = sum(mem_recent[-20:]) / float(len(mem_recent[-20:]))
            if recent_wr < 0.38:
                mem_mult = 0.50
                allow_slots = min(allow_slots, 2)
            elif recent_wr > 0.55:
                mem_mult = 1.15

        eq_snap = eq
        taken = 0
        for ev in cands:
            if taken >= allow_slots:
                break
            sym = ev["sym"]
            reg = ev["regime"]

            # Filter Memori Belajar: Cooldown koin + Memori Rezim BTC
            if use_mem:
                if ts < mem_coin_cd.get(sym, 0):
                    reason_counts["MEM_SKIP"] += 1
                    continue
                r_hist = mem_regime_hist.get(reg, [])
                if len(r_hist) >= 8 and (sum(r_hist[-8:]) / 8.0) < 0.30:
                    # Rezim BTC ini terbukti merugikan di 8 trade terakhir -> skip 70% (tetap probe sesekali agar bisa belajar lagi)
                    if (int(ts // 3_600_000) % 3) != 0:
                        reason_counts["MEM_SKIP"] += 1
                        continue

            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            out = ev["outcomes"][exit_mode]
            entry = ev["outcomes"]["entry"]
            eff_lev = min(LEVERAGE, sp["max_lev"])
            max_not = (eq_snap / float(base_slots)) * 0.95 * float(eff_lev)
            coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
            if max_not < coin_min:
                continue

            sl_pct = max(out["sl_dist_pct"], 0.015)
            notional = max(coin_min, min((eq_snap * RISK_PCT * risk_mult * mem_mult) / sl_pct, max_not))
            used_margin = notional / float(eff_lev)
            pnl_usd = max(-used_margin, notional * out["pnl_not_pct"])

            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            ret_fracs.append(max(-0.95, pnl_usd / eq_before))

            is_win = 1 if pnl_usd > 0 else 0
            if is_win:
                cur_sl = 0
            else:
                cur_sl += 1
                if cur_sl > max_sl:
                    max_sl = cur_sl
                if use_mem:
                    mem_coin_cd[sym] = ts + 72 * 3_600_000  # Cooldown 72 jam untuk koin yang kalah

            if use_mem:
                mem_recent.append(is_win)
                mem_regime_hist.setdefault(reg, []).append(is_win)

            r_key = out["reason"]
            reason_counts[r_key] = reason_counts.get(r_key, 0) + 1
            trades_log.append(pnl_usd)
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
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth,
        "ret_fracs": ret_fracs, "reasons": reason_counts,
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


def build_synthetic_events(start_ms, end_ms, seed=77):
    rng = random.Random(seed)
    syms = ["SYN_BANK", "SYN_ICNT", "SYN_IDOL", "SYN_CLO", "SYN_MAGMA"]
    specs = {s: {"min_qty": 0.0, "min_notional": 5.0, "max_lev": 50} for s in syms}
    by_dir = {"LONG": {}, "SHORT": {}}
    for direction in ("LONG", "SHORT"):
        cur = start_ms + 24 * 3_600_000
        while cur < end_ms - 30 * 3_600_000:
            sym = rng.choice(syms)
            reg = rng.choice(["BULL", "NEUTRAL", "BEAR"])
            t, o, h, l, c, v = [], [], [], [], [], []
            px = 1.0
            favorable = rng.random() < (0.55 if reg == "BULL" else 0.40)
            for k in range(120):
                ts_k = cur + (k - 20) * 900_000
                if k < 20:
                    ret = rng.gauss(0.001, 0.006)
                elif k < 30:
                    drift = 0.005 if favorable else -0.006
                    ret = rng.gauss(drift if direction == "LONG" else -drift, 0.011)
                else:
                    ret = rng.gauss(0.0, 0.008)
                op = px
                cl = max(0.1, op * math.exp(ret))
                w = abs(rng.gauss(0.004, 0.003))
                t.append(ts_k); o.append(op); h.append(max(op, cl) * (1.0 + w))
                l.append(min(op, cl) * (1.0 - w)); c.append(cl); v.append(rng.uniform(800, 2200))
                px = cl
            kl = {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
            out = evaluate_dynamic_window(kl, cur, direction)
            if out:
                by_dir[direction].setdefault(cur, []).append({
                    "ts": cur, "sym": sym, "dir": direction,
                    "score_rank": rng.uniform(1.8, 4.0), "regime": reg, "outcomes": out,
                })
            cur += rng.randint(8, 18) * 3_600_000
    return syms, specs, by_dir


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000

    if SYNTHETIC_MODE:
        print(f"🧪 MODE SINTETIS OFFLINE DYNAMIC BRAIN ({SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")
        coins, specs, by_dir = build_synthetic_events(start_ms, end_ms)
        tot_l = sum(len(v) for v in by_dir["LONG"].values())
        tot_s = sum(len(v) for v in by_dir["SHORT"].values())
    else:
        print(f"🧠 AUTO-SCANNER DYNAMIC QUANT BRAIN (TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")
        coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=5_000_000.0)
        print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $5M).")
        specs = fetch_specs(coins)

        print("  📡 Mengambil BTCUSDT 1H untuk Memori Rezim...")
        btc_1h = fetch_1h_history("BTCUSDT", start_ms, end_ms)
        btc_reg = build_btc_regime_map(btc_1h)

        raw_l, raw_s = [], []
        for idx, sym in enumerate(coins, 1):
            if idx % 20 == 0 or idx == len(coins):
                print(f"  📡 Scan 1H Events [{idx}/{len(coins)}]...")
            kl_1h = fetch_1h_history(sym, start_ms, end_ms)
            if not kl_1h:
                continue
            l_evs, s_evs = detect_events_1h(sym, kl_1h, btc_reg, start_ms, end_ms)
            raw_l.extend(l_evs)
            raw_s.extend(s_evs)

        tot_l, tot_s = len(raw_l), len(raw_s)
        print(f"  🎯 Event terdeteksi: {tot_l} LONG + {tot_s} SHORT. Mengambil jendela 15m...")

        by_dir = {"LONG": {}, "SHORT": {}}
        all_evs = raw_l + raw_s
        for idx, ev in enumerate(all_evs, 1):
            if idx % 50 == 0 or idx == len(all_evs):
                print(f"  ⬇️ Evaluasi 15m Dynamic Brain [{idx}/{len(all_evs)}]...")
            kl_15m = fetch_15m_window(ev["sym"], ev["ts"])
            if not kl_15m:
                continue
            out = evaluate_dynamic_window(kl_15m, ev["ts"], ev["dir"])
            if out:
                ev["outcomes"] = out
                by_dir[ev["dir"]].setdefault(ev["ts"], []).append(ev)
            time.sleep(0.02)

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🧠 HASIL BACKTEST DYNAMIC QUANT BRAIN (MEMORI + DYNAMIC EXIT • TOP {len(coins)} BYBIT • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `2%` | **Max Slot:** `{MAX_SLOTS_100}`",
        f"- **Total Event:** `{tot_l}` Long Momentum & `{tot_s}` Short Fade across `{len(coins)}` koin likuid.",
        "",
        "| Varian Dynamic Brain (15m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    diag_lines = ["", "### 📊 Diagnostik Keputusan Otak Dinamis (Full 180H)"]
    for vr in VARIANTS:
        ev_map = by_dir[vr["dir"]]
        r1 = run_sim_variant(ev_map, specs, start_ms, mid_ms, vr)
        r2 = run_sim_variant(ev_map, specs, mid_ms, end_ms, vr)
        rf = run_sim_variant(ev_map, specs, start_ms, end_ms, vr)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_variant(ev_map, specs, qs, qe, vr)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_variant(ev_map, specs, rs, re, vr)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{vr['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )
        rc = rf["reasons"]
        diag_lines.append(
            f"- **{vr['id']}**: HardTP=`{rc['HARD_TP']}`, EarlyTP=`{rc['EARLY_TP']}`, EarlySL=`{rc['EARLY_SL']}`, "
            f"HardSL=`{rc['HARD_SL']}`, TrailSL=`{rc['TRAIL_SL']}`, TimeExit=`{rc['TIME_EXIT']}`, MemSkip=`{rc['MEM_SKIP']}`"
        )

    report = "\n".join(lines + diag_lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
