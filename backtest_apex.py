import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST BOT DINAMIS BRC: MEMORI BELAJAR + QUANT DYNAMIC EXIT ("MANUSIA RASIONAL")
# ==============================================================================
# Menguji hipotesis bahwa bot kaku gagal karena tidak adaptif, dengan 2 modul dinamis
# yang 100% Zero Look-Ahead dan bebas Same-Bar TP:
#
#   1. MEMORI BELAJAR ADAPTIF (Adaptive Learning Memory):
#      - Mencatat histori trade yang SUDAH TUTUP (exit_ts <= entry_ts baru) per koin,
#        per modul (A Long / B Short), dan global.
#      - Karantina koin 72 jam jika 2x kalah beruntun; pangkas risk 0.5x jika net R buruk;
#        throttling modul yang sedang tidak cocok regime; boost ringan 1.25x jika koin panas.
#
#   2. DYNAMIC QUANTITATIVE EXIT ("Manusia Rasional" — Evaluasi Tiap Candle 15m Closed):
#      - Menghitung Skor Probabilitas Pembalikan (RevScore 0-100) dari 5 faktor teknikal:
#        EMA9 break (+25), RSI drop/cross (+20), Rejection/Opposite body (+20),
#        Volume pressure (+20), Micro-structure break (+15).
#      - EARLY PROFIT LOCK: Jika sudah NET PROFIT setelah fee+slippage (>= +0.25% bersih)
#        dan RevScore >= 60 (atau sempat >= 1.0R lalu RevScore >= 45) -> Tutup Profit!
#      - EARLY CUT-LOSS: Jika floating loss dan RevScore >= 75 (atau >= 65 saat loss > 0.35R)
#        -> Kabur cepat sebelum menyentuh Hard SL penuh (-1.0R)!
#
#   3. TABEL BEDAH COUNTERFACTUAL:
#      - Membuktikan secara jujur apakah Early TP lebih sering menyelamatkan profit atau
#        malah memotong profit besar, apakah Early Cut-Loss menghemat SL atau kena whipsaw,
#        dan apakah sinyal yang diblokir Memori Belajar memang aslinya merugi.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "60"))
MIN_TURNOVER_USD = float(os.getenv("MIN_TURNOVER_USD", "25000000"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = float(os.getenv("INIT_CAP", "100.0"))
RISK_PCT_BASE = float(os.getenv("RISK_PCT", "0.015"))     # 1.5% fixed risk
LEVERAGE_SAFE = int(os.getenv("LEVERAGE", "5"))
MAX_SLOTS = int(os.getenv("MAX_SLOTS", "3"))
DAILY_LOSS_LIMIT = float(os.getenv("DAILY_LOSS_LIMIT", "-0.04"))
MIN_ORDER_USD = 5.0

# Biaya & Slippage Round-Trip
FEE_MAKER_PCT = 0.0004
FEE_TAKER_PCT = 0.0011
SLIP_S1_RT = float(os.getenv("SLIPPAGE_RT_PCT", "0.0010"))  # S1: 0.10% RT
SLIP_S2_RT = SLIP_S1_RT * 2.0                               # S2: 0.20% RT (2x Stress)

# Parameter Sinyal BRC Adaptasi
PUMP_24H_THR = 0.18
COOLDOWN_4H_BARS = 4
MAX_HOLD_15M_BARS = 32       # 8 jam

EXCLUDE_SYMS = {
    "USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT",
    "USDTUSDT", "BUSDUSDT",
}

SCENARIOS = [
    {"id": "D0", "label": "D0. Kontrol Kaku (BRC Adapt M3 | S1)",              "modes": {"A", "B"}, "exit": "RIGID", "mem": False, "slip": SLIP_S1_RT},
    {"id": "D1", "label": "D1. + Memori Belajar Saja (Exit Kaku | S1)",        "modes": {"A", "B"}, "exit": "RIGID", "mem": True,  "slip": SLIP_S1_RT},
    {"id": "D2", "label": "D2. + Dynamic Quant Exit Saja (Tanpa Memori | S1)", "modes": {"A", "B"}, "exit": "DYN",   "mem": False, "slip": SLIP_S1_RT},
    {"id": "D3", "label": "D3. FULL DINAMIS (Memori + Dynamic Exit | S1)",     "modes": {"A", "B"}, "exit": "DYN",   "mem": True,  "slip": SLIP_S1_RT},
    {"id": "D4", "label": "D4. FULL DINAMIS Modul A Long Saja (S1)",           "modes": {"A"},      "exit": "DYN",   "mem": True,  "slip": SLIP_S1_RT},
    {"id": "D5", "label": "D5. FULL DINAMIS Stress S2 (Slip 2x)",              "modes": {"A", "B"}, "exit": "DYN",   "mem": True,  "slip": SLIP_S2_RT},
]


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
    h = {"Accept": "application/json", "User-Agent": "BRCDynamicMemory/1.0"}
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
        if not sym.endswith("USDT") or sym in EXCLUDE_SYMS:
            continue
        try:
            turn = float(it.get("turnover24h", 0.0) or 0.0)
        except ValueError:
            turn = 0.0
        if turn >= min_turnover:
            rows.append((turn, sym))
    rows.sort(reverse=True)
    return [sym for _, sym in rows[:top_n]]


def fetch_kline_range(symbol, interval_str, start_ms, end_ms, max_pages=6):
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
    # Ambil 200 bar 15m: 50 bar sebelum anchor s/d 150 bar sesudahnya
    start_ms = anchor_ts_ms - 50 * 900_000
    end_ms = anchor_ts_ms + 150 * 900_000
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "15", "limit": 200, "start": start_ms, "end": end_ms,
    })
    raw = res.get("list", [])
    if len(raw) < 60:
        return None
    rows = sorted(
        ((int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in raw),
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


def rsi_series(c, period=14):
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


def atr_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [h[0] - l[0]]
    for i in range(1, n):
        trs.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    cur = sum(trs[1:period + 1]) / float(period)
    out[period] = cur
    for i in range(period + 1, n):
        cur = (cur * (period - 1) + trs[i]) / float(period)
        out[i] = cur
    return out


def scan_4h_candidates(kl_4h, start_ms):
    t, o, h, l, c = kl_4h["t"], kl_4h["o"], kl_4h["h"], kl_4h["l"], kl_4h["c"]
    n = len(t)
    if n < 210:
        return []
    ema50 = ema_series(c, 50)
    ema200 = ema_series(c, 200)
    cands = []
    last_a, last_b = -999, -999

    for i in range(205, n - 2):
        if t[i] < start_ms or ema50[i] is None or ema200[i] is None:
            continue
        ret_24h = (c[i] - c[i - 6]) / max(c[i - 6], 1e-12)
        body_pct = abs(c[i] - o[i]) / max(o[i], 1e-12)

        if (i - last_a) >= COOLDOWN_4H_BARS:
            if c[i] > ema50[i] > ema200[i] and (0.03 <= ret_24h <= 0.25) and body_pct <= 0.035:
                cands.append((t[i], "A", ret_24h))
                last_a = i

        if (i - last_b) >= COOLDOWN_4H_BARS:
            high_24h = max(h[i - 5:i + 1])
            low_24h = min(l[i - 6:i])
            pump_amp = (high_24h - low_24h) / max(low_24h, 1e-12)
            if ret_24h >= PUMP_24H_THR or pump_amp >= (PUMP_24H_THR + 0.04):
                cands.append((t[i], "B", max(ret_24h, pump_amp)))
                last_b = i

    return cands


def calc_reversal_score(kl, ema9, rsi14, k, is_long):
    """
    Skor Probabilitas Pembalikan Kuantitatif (0-100) di akhir candle 15m closed `k`.
    100% Zero Look-Ahead (hanya menggunakan data hingga bar `k`).
    """
    o, h, l, c, v = kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    score = 0
    rng = max(h[k] - l[k], 1e-12)
    avg_vol = sum(v[max(0, k - 20):k]) / float(max(1, k - max(0, k - 20)))

    if is_long:
        # 1. Patah EMA9 (+25)
        if ema9[k] is not None and c[k] < ema9[k]:
            score += 25
        # 2. Momentum RSI melemah tajam / tembus 50 (+20)
        if rsi14[k] is not None and rsi14[k - 1] is not None:
            if (rsi14[k] < rsi14[k - 1] - 4.0) or (rsi14[k] < 48.0 and rsi14[k - 1] >= 48.0):
                score += 20
        # 3. Tekanan jual: candle merah kuat atau upper wick rejection panjang (+20)
        opp_body = (o[k] - c[k]) / rng
        upper_wick = (h[k] - max(o[k], c[k])) / rng
        if opp_body >= 0.45 or upper_wick >= 0.55:
            score += 20
        # 4. Volume tekanan jual di atas rata-rata (+20)
        if c[k] < o[k] and avg_vol > 0 and v[k] >= 1.25 * avg_vol:
            score += 20
        # 5. Struktur mikro patah di bawah Low bar sebelumnya (+15)
        if c[k] < l[k - 1]:
            score += 15
    else:
        # 1. Patah EMA9 (+25)
        if ema9[k] is not None and c[k] > ema9[k]:
            score += 25
        # 2. Momentum RSI menguat tajam / tembus 50 (+20)
        if rsi14[k] is not None and rsi14[k - 1] is not None:
            if (rsi14[k] > rsi14[k - 1] + 4.0) or (rsi14[k] > 52.0 and rsi14[k - 1] <= 52.0):
                score += 20
        # 3. Tekanan beli: candle hijau kuat atau lower wick rejection panjang (+20)
        opp_body = (c[k] - o[k]) / rng
        lower_wick = (min(o[k], c[k]) - l[k]) / rng
        if opp_body >= 0.45 or lower_wick >= 0.55:
            score += 20
        # 4. Volume tekanan beli di atas rata-rata (+20)
        if c[k] > o[k] and avg_vol > 0 and v[k] >= 1.25 * avg_vol:
            score += 20
        # 5. Struktur mikro patah di atas High bar sebelumnya (+15)
        if c[k] > h[k - 1]:
            score += 15

    return score


def simulate_rigid(kl, atr14, i_entry, is_long, sl_dist):
    """
    Kontrol Kaku (Strict No Same-Bar TP pada bar entry):
      - Partial TP1 50% di 1.5R -> BEP + Trailing 2.0x ATR.
      - Hard SL selalu dicek di setiap bar (termasuk bar entry).
      - TP1 baru boleh terisi mulai bar i_entry + 1 (anti bias same-bar).
    """
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    entry = o[i_entry]
    sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
    tp1_px = (entry + 1.5 * sl_dist) if is_long else (entry - 1.5 * sl_dist)
    bep_px = (entry * 1.0015) if is_long else (entry * 0.9985)

    tp1_hit = False
    pnl_p1 = 0.0
    best_px = entry
    max_end = min(len(t), i_entry + MAX_HOLD_15M_BARS)

    for k in range(i_entry, max_end):
        atr_k = atr14[k - 1] or (sl_dist / 1.5)
        if not tp1_hit:
            hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
            if hit_sl:
                gross = ((sl_px - entry) / entry) if is_long else ((entry - sl_px) / entry)
                return {
                    "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross,
                    "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "SL",
                }
            if k > i_entry:
                hit_tp1 = (h[k] >= tp1_px) if is_long else (l[k] <= tp1_px)
                if hit_tp1:
                    tp1_hit = True
                    pnl_p1 = 0.5 * (1.5 * sl_dist / entry)
                    sl_px = bep_px
                    best_px = max(best_px, h[k]) if is_long else min(best_px, l[k])
        else:
            if is_long:
                best_px = max(best_px, h[k])
                trail_px = max(sl_px, best_px - 2.0 * atr_k)
                if l[k] <= trail_px:
                    pnl_p2 = 0.5 * ((trail_px - entry) / entry)
                    return {
                        "entry": entry, "sl_dist": sl_dist, "pnl_pct": pnl_p1 + pnl_p2,
                        "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "TP1+TRAIL",
                    }
                sl_px = trail_px
            else:
                best_px = min(best_px, l[k])
                trail_px = min(sl_px, best_px + 2.0 * atr_k)
                if h[k] >= trail_px:
                    pnl_p2 = 0.5 * ((entry - trail_px) / entry)
                    return {
                        "entry": entry, "sl_dist": sl_dist, "pnl_pct": pnl_p1 + pnl_p2,
                        "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "TP1+TRAIL",
                    }
                sl_px = trail_px

    close_px = c[max_end - 1]
    if not tp1_hit:
        gross = ((close_px - entry) / entry) if is_long else ((entry - close_px) / entry)
        return {
            "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross,
            "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[max_end - 1], "reason": "TIME",
        }
    pnl_p2 = 0.5 * (((close_px - entry) / entry) if is_long else ((entry - close_px) / entry))
    return {
        "entry": entry, "sl_dist": sl_dist, "pnl_pct": pnl_p1 + pnl_p2,
        "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[max_end - 1], "reason": "TP1+TIME",
    }


def simulate_dynamic_rational(kl, ema9, rsi14, i_entry, is_long, sl_dist):
    """
    Skenario 2 — Dynamic Quant Exit ("Manusia Rasional"):
      - Cek Hard SL (-1.0R) lebih dulu di setiap bar (konservatif).
      - Cek Hard TP (+2.5R) mulai bar k > i_entry (Strict No Same-Bar TP).
      - Di akhir tiap candle 15m closed, hitung RevScore (0-100):
          * EARLY PROFIT LOCK (DYN_TP):
              Jika net profit bersih >= +0.25% (setelah fee+slip 0.21% est) & RevScore >= 60,
              ATAU sempat puncak >= +1.0R lalu net >= +0.15% & RevScore >= 45 -> Tutup di Close[k]!
          * EARLY CUT-LOSS (DYN_CL):
              Jika floating loss < -0.15% & RevScore >= 75,
              ATAU (k >= i_entry + 2, loss < -0.35R, RevScore >= 65) -> Kabur di Close[k]!
    """
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    entry = o[i_entry]
    sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
    hard_tp_px = (entry + 2.5 * sl_dist) if is_long else (entry - 2.5 * sl_dist)
    est_cost_pct = FEE_TAKER_PCT + SLIP_S1_RT  # ~0.21%

    max_fav_r = 0.0
    max_end = min(len(t), i_entry + MAX_HOLD_15M_BARS)

    for k in range(i_entry, max_end):
        # 1. Hard SL selalu dicek dulu (konservatif)
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        if hit_sl:
            gross = ((sl_px - entry) / entry) if is_long else ((entry - sl_px) / entry)
            return {
                "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross,
                "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "HARD_SL",
            }

        # 2. Hard TP (+2.5R) hanya boleh kena mulai bar k > i_entry
        if k > i_entry:
            hit_tp = (h[k] >= hard_tp_px) if is_long else (l[k] <= hard_tp_px)
            if hit_tp:
                gross = (2.5 * sl_dist) / entry
                return {
                    "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross,
                    "is_maker_exit": True, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "HARD_TP",
                }

        # Update puncak profit (MFE dalam satuan R)
        fav_px = (h[k] - entry) if is_long else (entry - l[k])
        max_fav_r = max(max_fav_r, fav_px / max(sl_dist, 1e-12))

        # 3. Evaluasi Kuantitatif di Penutupan Candle `k` (Zero Look-Ahead)
        close_px = c[k]
        gross_now = ((close_px - entry) / entry) if is_long else ((entry - close_px) / entry)
        net_now = gross_now - est_cost_pct
        r_now = ((close_px - entry) if is_long else (entry - close_px)) / max(sl_dist, 1e-12)
        rev_score = calc_reversal_score(kl, ema9, rsi14, k, is_long)

        # Keputusan A: Ambil Profit Cepat saat probabilitas berbalik tinggi
        if (net_now >= 0.0025 and rev_score >= 60) or (max_fav_r >= 1.0 and net_now >= 0.0015 and rev_score >= 45):
            return {
                "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross_now,
                "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "DYN_TP",
            }

        # Keputusan B: Kabur Cepat (Early Cut-Loss) saat probabilitas ke SL kuat
        if (gross_now < -0.0015 and rev_score >= 75) or (k >= i_entry + 2 and r_now <= -0.35 and rev_score >= 65):
            return {
                "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross_now,
                "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[k], "reason": "DYN_CL",
            }

    close_px = c[max_end - 1]
    gross = ((close_px - entry) / entry) if is_long else ((entry - close_px) / entry)
    return {
        "entry": entry, "sl_dist": sl_dist, "pnl_pct": gross,
        "is_maker_exit": False, "entry_ts": t[i_entry], "exit_ts": t[max_end - 1], "reason": "TIME",
    }


def evaluate_15m_candidate(kl, anchor_ts_ms, mode):
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    start_idx = None
    for idx, ts in enumerate(t):
        if ts >= anchor_ts_ms:
            start_idx = idx
            break
    if start_idx is None or start_idx < 25:
        return None

    ema9 = ema_series(c, 9)
    rsi14 = rsi_series(c, 14)
    atr14 = atr_series(h, l, c, 14)

    scan_end = min(len(t) - 2, start_idx + 48)
    for p in range(start_idx, scan_end):
        atr = atr14[p]
        if atr is None or atr <= 1e-12:
            continue
        avg_vol = sum(v[p - 20:p]) / 20.0
        if avg_vol <= 0:
            continue

        if mode == "A":
            box_hi = max(h[p - 8:p])
            box_lo = min(l[p - 8:p])
            is_tight = (box_hi - box_lo) <= (2.4 * atr)
            is_break = (c[p] > box_hi) and (c[p] > o[p]) and (v[p] >= 1.6 * avg_vol)
            if is_tight and is_break:
                i_entry = p + 1
                entry = o[i_entry]
                raw_sl = max(entry - box_lo, 1.2 * atr, entry * 0.008)
                sl_dist = min(raw_sl, 2.2 * atr, entry * 0.045)
                return {
                    "mode": "A", "dir": "LONG",
                    "rigid": simulate_rigid(kl, atr14, i_entry, True, sl_dist),
                    "dyn": simulate_dynamic_rational(kl, ema9, rsi14, i_entry, True, sl_dist),
                }

        elif mode == "B":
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
                return {
                    "mode": "B", "dir": "SHORT",
                    "rigid": simulate_rigid(kl, atr14, i_entry, False, sl_dist),
                    "dyn": simulate_dynamic_rational(kl, ema9, rsi14, i_entry, False, sl_dist),
                }
    return None


def calc_pnl_usd(eq, risk_mult, sim, slip_rt):
    sl_frac = max(sim["sl_dist"] / max(sim["entry"], 1e-12), 0.004)
    risk_usd = eq * (RISK_PCT_BASE * risk_mult)
    raw_notional = risk_usd / sl_frac
    notional = min(raw_notional, eq * LEVERAGE_SAFE)
    if notional < MIN_ORDER_USD:
        return 0.0, 0.0
    fee_rt = (FEE_MAKER_PCT + 0.5 * slip_rt) if sim["is_maker_exit"] else (FEE_TAKER_PCT + slip_rt)
    pnl_usd = notional * (sim["pnl_pct"] - fee_rt)
    r_real = (sim["pnl_pct"] - fee_rt) / sl_frac
    return pnl_usd, r_real


def run_portfolio_sim(events, start_ms, end_ms, allowed_modes, exit_key, use_memory, slip_rt, track_mem_diag=False):
    """
    Simulator Portofolio dengan Memori Belajar Adaptif (Zero Look-Ahead):
    Hanya trade yang SUDAH TUTUP (exit_ts <= entry_ts saat ini) yang masuk ke Memori Belajar!
    """
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    filtered = []
    for ev in events:
        if ev["mode"] not in allowed_modes:
            continue
        sim = ev["rigid"] if exit_key == "RIGID" else ev["dyn"]
        if start_ms <= sim["entry_ts"] <= end_ms:
            filtered.append((sim["entry_ts"], -ev["strength"], ev, sim))
    filtered.sort(key=lambda x: (x[0], x[1]))

    # Active positions: (exit_ts, sym, mode, r_real, pnl_usd)
    active_pos = []
    day_start_eq = {}
    day_locked = set()

    # Memori Belajar (hanya diisi dari posisi yang sudah resmi ditutup)
    mem_coin = {}       # sym -> list of (exit_ts, r_real)
    mem_mode = {}       # mode -> list of (exit_ts, r_real)
    mem_global = []     # list of r_real
    coin_ban_until = {} # sym -> ts_ms
    mode_ban_until = {} # mode -> ts_ms

    mem_blocked_stats = {"count": 0, "wins_if_taken": 0, "sum_r_if_taken": 0.0}

    def settle_closed_positions(now_ts):
        nonlocal active_pos
        still_open = []
        closed_now = []
        for item in active_pos:
            if item[0] <= now_ts:
                closed_now.append(item)
            else:
                still_open.append(item)
        active_pos = still_open
        closed_now.sort(key=lambda x: x[0])
        for ex_t, s, md, r_val in closed_now:
            mem_coin.setdefault(s, []).append((ex_t, r_val))
            mem_coin[s] = mem_coin[s][-6:]
            mem_mode.setdefault(md, []).append((ex_t, r_val))
            mem_mode[md] = mem_mode[md][-12:]
            mem_global.append(r_val)
            if len(mem_global) > 10:
                mem_global.pop(0)

            # Update karantina koin jika 2x kalah beruntun (72 jam)
            c_hist = mem_coin[s]
            if len(c_hist) >= 2 and c_hist[-1][1] <= 0 and c_hist[-2][1] <= 0:
                coin_ban_until[s] = max(coin_ban_until.get(s, 0), ex_t + 72 * 3_600_000)

            # Update karantina modul jika 4x kalah beruntun (48 jam)
            m_hist = mem_mode[md]
            if len(m_hist) >= 4 and all(x[1] <= 0 for x in m_hist[-4:]):
                mode_ban_until[md] = max(mode_ban_until.get(md, 0), ex_t + 48 * 3_600_000)

    for entry_ts, _, ev, sim in filtered:
        if eq < 10.0:
            break

        settle_closed_positions(entry_ts)
        active_syms = {x[1] for x in active_pos}
        sym, mode = ev["sym"], ev["mode"]
        if sym in active_syms or len(active_pos) >= MAX_SLOTS:
            continue

        day_k = utc_day_key(entry_ts)
        if day_k not in day_start_eq:
            day_start_eq[day_k] = eq
        if day_k in day_locked:
            continue
        if (eq - day_start_eq[day_k]) / max(day_start_eq[day_k], 0.01) <= DAILY_LOSS_LIMIT:
            day_locked.add(day_k)
            continue

        # Keputusan Memori Belajar (Skenario 1)
        risk_mult = 1.0
        if use_memory:
            blocked = False
            if entry_ts < coin_ban_until.get(sym, 0) or entry_ts < mode_ban_until.get(mode, 0):
                blocked = True
            else:
                c_hist = mem_coin.get(sym, [])
                if len(c_hist) >= 3:
                    c_net_r = sum(x[1] for x in c_hist)
                    if c_net_r <= -2.0:
                        blocked = True
                    elif c_net_r < -0.8:
                        risk_mult *= 0.50
                    elif c_net_r >= 1.5:
                        risk_mult *= 1.25

                m_hist = mem_mode.get(mode, [])
                if len(m_hist) >= 6:
                    m_avg_r = sum(x[1] for x in m_hist) / float(len(m_hist))
                    if m_avg_r <= -0.25:
                        risk_mult *= 0.50

                if len(mem_global) >= 3 and all(r <= 0 for r in mem_global[-3:]):
                    risk_mult *= 0.65

            if blocked:
                if track_mem_diag:
                    _, r_hyp = calc_pnl_usd(eq, 1.0, sim, slip_rt)
                    mem_blocked_stats["count"] += 1
                    if r_hyp > 0:
                        mem_blocked_stats["wins_if_taken"] += 1
                    mem_blocked_stats["sum_r_if_taken"] += r_hyp
                continue

        risk_mult = max(0.35, min(1.25, risk_mult))
        pnl_usd, r_real = calc_pnl_usd(eq, risk_mult, sim, slip_rt)
        if pnl_usd == 0.0 and r_real == 0.0:
            continue

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        active_pos.append((sim["exit_ts"], sym, mode, r_real))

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
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq,
        "growth": growth, "ret_fracs": ret_fracs,
        "mem_diag": mem_blocked_stats,
    }


def compute_exit_counterfactual(events, start_ms, end_ms, slip_rt):
    """Membedah secara jujur efek Dynamic Early TP & Early Cut-Loss vs Kontrol Kaku."""
    stats = {
        "dyn_tp_n": 0, "dyn_tp_net_r": 0.0, "dyn_tp_saved_from_loss": 0, "dyn_tp_cut_bigger_win": 0, "dyn_tp_rigid_r": 0.0,
        "dyn_cl_n": 0, "dyn_cl_net_r": 0.0, "dyn_cl_saved_from_sl": 0, "dyn_cl_whipsaw_to_win": 0, "dyn_cl_rigid_r": 0.0,
    }
    for ev in events:
        d, r = ev["dyn"], ev["rigid"]
        if not (start_ms <= d["entry_ts"] <= end_ms):
            continue
        _, r_dyn = calc_pnl_usd(100.0, 1.0, d, slip_rt)
        _, r_rig = calc_pnl_usd(100.0, 1.0, r, slip_rt)

        if d["reason"] == "DYN_TP":
            stats["dyn_tp_n"] += 1
            stats["dyn_tp_net_r"] += r_dyn
            stats["dyn_tp_rigid_r"] += r_rig
            if r_rig <= 0:
                stats["dyn_tp_saved_from_loss"] += 1
            elif r_rig > r_dyn + 0.15:
                stats["dyn_tp_cut_bigger_win"] += 1
        elif d["reason"] == "DYN_CL":
            stats["dyn_cl_n"] += 1
            stats["dyn_cl_net_r"] += r_dyn
            stats["dyn_cl_rigid_r"] += r_rig
            if r_rig < r_dyn - 0.10:
                stats["dyn_cl_saved_from_sl"] += 1
            elif r_rig > 0:
                stats["dyn_cl_whipsaw_to_win"] += 1
    return stats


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
    fetch_4h_start = start_ms - 45 * 86_400_000
    pages_4h = max(3, math.ceil((SCAN_DAYS + 50) * 6 / 1000.0) + 1)

    print(f"🧠 BACKTEST BRC DINAMIS (MEMORI BELAJAR + DYNAMIC QUANT EXIT • {SCAN_DAYS} HARI)...")
    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=MIN_TURNOVER_USD)
    print(f"  ✅ Menemukan {len(coins)} koin likuid Bybit (Turnover 24H >= ${MIN_TURNOVER_USD/1e6:.0f}M).")

    all_events = []
    for idx, sym in enumerate(coins, 1):
        kl_4h = fetch_kline_range(sym, "240", fetch_4h_start, end_ms, max_pages=pages_4h)
        if not kl_4h:
            continue
        cands = scan_4h_candidates(kl_4h, start_ms)
        if not cands:
            continue
        print(f"  📡 [{idx}/{len(coins)}] {sym}: {len(cands)} kandidat 4H -> fetch jendela 15m...")
        for anchor_ts, mode, strength in cands:
            kl_15 = fetch_15m_window(sym, anchor_ts)
            if not kl_15:
                continue
            ev = evaluate_15m_candidate(kl_15, anchor_ts, mode)
            if ev:
                ev["sym"] = sym
                ev["strength"] = strength
                all_events.append(ev)
            time.sleep(0.02)

    print(f"  🎯 Total event 15m valid terdeteksi: {len(all_events)} event.")

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🧠 BACKTEST BOT DINAMIS BRC: MEMORI BELAJAR + QUANT EXIT ({SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Universe:** `{len(coins)}` Koin Likuid | **Event:** `{len(all_events)}` | **Modal:** `${INIT_CAP:.2f}` | **Risk:** `{RISK_PCT_BASE*100:.1f}%` | **Max Slot:** `{MAX_SLOTS}`",
        "- **Aturan Audit Ketat:** 100% Zero Look-Ahead (Memori hanya mencatat trade yang sudah tutup; Dynamic Exit hanya pakai candle 15m closed; **NO Same-Bar TP**).",
        "",
        "| Skenario Bot Dinamis vs Kontrol Kaku | Paruh 1 OOS | Paruh 2 IS | Full (Eq / Growth) | Trd (Trd/Mgg) | Avg PnL (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    d1_mem_diag = None
    for sc in SCENARIOS:
        md, ex, um, slp = sc["modes"], sc["exit"], sc["mem"], sc["slip"]
        r1 = run_portfolio_sim(all_events, start_ms, mid_ms, md, ex, um, slp)
        r2 = run_portfolio_sim(all_events, mid_ms, end_ms, md, ex, um, slp)
        rf = run_portfolio_sim(all_events, start_ms, end_ms, md, ex, um, slp, track_mem_diag=(sc["id"] == "D1"))
        if sc["id"] == "D1":
            d1_mem_diag = rf["mem_diag"]

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_portfolio_sim(all_events, qs, qe, md, ex, um, slp)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_portfolio_sim(all_events, rs, re, md, ex, um, slp)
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

    cf = compute_exit_counterfactual(all_events, start_ms, end_ms, SLIP_S1_RT)
    tp_n = max(1, cf["dyn_tp_n"])
    cl_n = max(1, cf["dyn_cl_n"])
    mb = d1_mem_diag or {"count": 0, "wins_if_taken": 0, "sum_r_if_taken": 0.0}
    mb_n = max(1, mb["count"])

    lines.extend([
        "",
        "### 🔬 BEDAH KEPUTUSAN DINAMIS (APA YANG TERJADI JIKA DIBIARKAN KAKU?)",
        "| Mekanisme Dinamis | Jumlah | Hasil Dinamis (Total R) | Jika Dibiarkan Kaku (Total R) | Efektivitas Nyata |",
        "| :--- | :---: | :---: | :---: | :--- |",
        f"| **Early Profit Lock (`DYN_TP`)** | `{cf['dyn_tp_n']}` | `{cf['dyn_tp_net_r']:+.1f}R` | `{cf['dyn_tp_rigid_r']:+.1f}R` | Selamat dari rugi: `{cf['dyn_tp_saved_from_loss']}` (`{cf['dyn_tp_saved_from_loss']/tp_n*100:.1f}%`) · Kepotong profit besar: `{cf['dyn_tp_cut_bigger_win']}` (`{cf['dyn_tp_cut_bigger_win']/tp_n*100:.1f}%`) |",
        f"| **Early Cut-Loss (`DYN_CL`)** | `{cf['dyn_cl_n']}` | `{cf['dyn_cl_net_r']:+.1f}R` | `{cf['dyn_cl_rigid_r']:+.1f}R` | Benar hemat SL: `{cf['dyn_cl_saved_from_sl']}` (`{cf['dyn_cl_saved_from_sl']/cl_n*100:.1f}%`) · Kena whipsaw (balik profit): `{cf['dyn_cl_whipsaw_to_win']}` (`{cf['dyn_cl_whipsaw_to_win']/cl_n*100:.1f}%`) |",
        f"| **Sinyal Diblokir Memori (D1)** | `{mb['count']}` | `0.0R` (Skip) | `{mb['sum_r_if_taken']:+.1f}R` | WR jika tetap diambil: `{mb['wins_if_taken']/mb_n*100:.1f}%` (Jika Total R negatif = Memori berhasil menghindar rugi!) |",
    ])

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
