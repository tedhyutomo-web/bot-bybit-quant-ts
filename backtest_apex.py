import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

# ==============================================================================
# BACKTEST MICRO-TREND IMPULSE ("BULL-BULL / BEAR-BEAR") — BYBIT PERPETUALS
# ==============================================================================
# Diadaptasi dari arsitektur validasi 4-metode `backtest_apex (2).py` (Zero Deps).
#
# Fokus Strategi:
#   - Mencari tren kuat searah (1H Regime + BTC Confluence + 5m Micro-Structure)
#     agar entry cenderung langsung bergerak searah (low MAE).
#   - SL pendek berbasis ATR (anti-noise, minimal 0.50% gerak harga) + Limit TP.
#   - Time-Stop: jika dalam N candle 5m harga belum mencapai +0.5R MFE, keluar
#     lebih awal daripada menunggu SL penuh tersentuh.
#   - Circuit Breaker Harian (WITA / UTC+8):
#       * Maksimal 3 trade / hari
#       * 2x Menang berturut-turut -> Istirahat (kunci profit)
#       * 2x Kalah berturut-turut  -> Istirahat (hindari hari sideways/chop)
#
# 3 Varian Strategi yang Diadu (Modal $100 | Lev 5x | Risk 4%):
#   M1. Pullback Quick-TP   : Pantulan dangkal EMA9/21 + VWAP + RVOL>=1.5 (RRR 1.6)
#   M2. Volatility Squeeze  : Kompresi BB/KC -> Breakout + RVOL>=1.8      (RRR 2.0)
#   M3. Session Drive Hybrid: M1/M2 khusus jam likuid Eropa & AS          (RRR 1.8)
#
# 4 Metode Validasi Penuh:
#   1. OOS vs IS    : Paruh 1 OOS vs Paruh 2 IS vs Full
#   2. Walk-Forward : Per 30 Hari
#   3. Rolling 12x  : 12 Titik Start x Window Rolling (Pos / Med / WorstDD)
#   4. Monte Carlo  : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "90"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "15"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
TZ_OFFSET_HOURS = int(os.getenv("TZ_OFFSET_HOURS", "8"))  # Default WITA (UTC+8)

INIT_CAP = 100.00
RISK_PCT = float(os.getenv("RISK_PCT", "0.04"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MAX_SLOTS_100 = 2           # Maksimal posisi serentak agar risiko tidak menumpuk
MIN_ORDER_USD = 5.0

# Fee realistis Bybit Non-VIP (Taker 0.055% / sisi, Maker 0.020% / sisi)
FEE_TP_MAKER_PCT = 0.00075  # 0.055% Entry Taker + 0.020% TP Limit Maker
FEE_SL_TAKER_PCT = 0.00110  # 0.055% Entry Taker + 0.055% SL/Time-Stop Taker

# Aturan Circuit Breaker Harian
MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "3"))
STOP_AFTER_CONSEC_WINS = int(os.getenv("STOP_AFTER_CONSEC_WINS", "2"))
STOP_AFTER_CONSEC_LOSSES = int(os.getenv("STOP_AFTER_CONSEC_LOSSES", "2"))

STRATEGIES = [
    {
        "id": "M1",
        "label": "M1. Pullback Quick-TP (RRR 1.6 | TS 5b)",
        "mode": "PULLBACK",
        "rrr": 1.6,
        "sl_atr_mult": 1.0,
        "sl_min_pct": 0.005,
        "sl_max_pct": 0.012,
        "rvol_min": 1.5,
        "time_stop_bars": 5,
        "time_stop_mfe_r": 0.5,
        "max_hold_bars": 24,
        "session_only": False,
    },
    {
        "id": "M2",
        "label": "M2. Volatility Squeeze (RRR 2.0 | TS 5b)",
        "mode": "SQUEEZE",
        "rrr": 2.0,
        "sl_atr_mult": 1.0,
        "sl_min_pct": 0.005,
        "sl_max_pct": 0.012,
        "rvol_min": 1.8,
        "time_stop_bars": 5,
        "time_stop_mfe_r": 0.5,
        "max_hold_bars": 24,
        "session_only": False,
    },
    {
        "id": "M3",
        "label": "M3. Session Drive Hybrid (RRR 1.8 | TS 4b)",
        "mode": "HYBRID",
        "rrr": 1.8,
        "sl_atr_mult": 1.0,
        "sl_min_pct": 0.005,
        "sl_max_pct": 0.012,
        "rvol_min": 1.5,
        "time_stop_bars": 4,
        "time_stop_mfe_r": 0.5,
        "max_hold_bars": 20,
        "session_only": True,
    },
]

EXCLUDE_SYMS = {"USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT"}


# ------------------------------------------------------------------------------
# UTILITAS WAKTU, STATISTIK & API BYBIT
# ------------------------------------------------------------------------------

def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def local_day_key(ts_ms):
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=tz).strftime("%Y-%m-%d")


def is_liquid_session_utc(ts_ms):
    """Jam likuiditas tinggi: Eropa (07:00-10:00 UTC) & AS (12:30-16:30 UTC)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    mins = dt.hour * 60 + dt.minute
    eu_open = (7 * 60 <= mins < 10 * 60)
    us_open = (12 * 60 + 30 <= mins < 16 * 60 + 30)
    return eu_open or us_open


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexMicroTrendBacktest/1.0"}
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


def fetch_top_liquid_coins(top_n=15, min_turnover=20_000_000.0):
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
    """Fetch OHLCV kline secara paginasi mundur dari end_ms ke start_ms."""
    all_rows = {}
    cur_end = end_ms
    max_pages = 60
    for _ in range(max_pages):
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
                    ts,
                    float(r[1]),
                    float(r[2]),
                    float(r[3]),
                    float(r[4]),
                    float(r[5]),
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
# INDIKATOR TEKNIKAL MURNI (ZERO EXTERNAL LIBS)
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

    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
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
    """Choppiness Index: < 38.2 tren kuat, > 61.8 sideways/chop."""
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
        if rng <= 1e-12 or sum_tr <= 1e-12:
            out[i] = 50.0
        else:
            out[i] = 100.0 * math.log10(sum_tr / rng) / log_p
    return out


def calc_session_vwap_series(t, h, l, c, v):
    """Session VWAP harian (reset setiap 00:00 UTC)."""
    n = len(c)
    out = [None] * n
    cum_pv, cum_v = 0.0, 0.0
    cur_day = None
    for i in range(n):
        day = t[i] // 86_400_000
        if day != cur_day:
            cur_day = day
            cum_pv, cum_v = 0.0, 0.0
        tp = (h[i] + l[i] + c[i]) / 3.0
        vol = max(0.0, v[i])
        cum_pv += tp * vol
        cum_v += vol
        out[i] = (cum_pv / cum_v) if cum_v > 1e-12 else tp
    return out


def calc_squeeze_flags(h, l, c, period=20, bb_mult=2.0, kc_mult=1.5):
    """True jika Bollinger Band masuk ke dalam Keltner Channel (kompresi)."""
    n = len(c)
    out = [False] * n
    atr = calc_atr_series(h, l, c, period=period)
    for i in range(period, n):
        if atr[i] is None:
            continue
        win = c[i - period + 1:i + 1]
        mean = sum(win) / float(period)
        var = sum((x - mean) ** 2 for x in win) / float(period)
        std = math.sqrt(max(0.0, var))
        bb_half = bb_mult * std
        kc_half = kc_mult * atr[i]
        out[i] = bb_half < kc_half
    return out


def calc_rvol_series(v, period=20):
    n = len(v)
    out = [0.0] * n
    for i in range(period, n):
        avg_v = sum(v[i - period:i]) / float(period)
        out[i] = (v[i] / avg_v) if avg_v > 1e-12 else 0.0
    return out


# ------------------------------------------------------------------------------
# DETEKSI REGIME 1H ("BULL-BULL / BEAR-BEAR") & GENERATOR EVENT 5M
# ------------------------------------------------------------------------------

def build_1h_regime_map(kl_1h):
    """
    Kembalikan list terurut (ts_close_ms, regime_dir, strength_score)
    secara Zero Look-Ahead: regime baru aktif setelah candle 1H selesai (t + 3600s).
    """
    t, h, l, c = kl_1h["t"], kl_1h["h"], kl_1h["l"], kl_1h["c"]
    ema9 = calc_ema_series(c, 9)
    ema21 = calc_ema_series(c, 21)
    ema50 = calc_ema_series(c, 50)
    adx = calc_adx_series(h, l, c, 14)
    chop = calc_chop_series(h, l, c, 14)

    regimes = []
    for i in range(55, len(t)):
        if None in (ema9[i], ema21[i], ema50[i], adx[i], chop[i]):
            continue
        adx_rising = (adx[i - 1] is not None) and (adx[i] >= adx[i - 1] - 0.5)
        strong_trend = (adx[i] >= 23.0) and adx_rising and (chop[i] <= 45.0)
        bull_stack = (c[i] > ema9[i] > ema21[i] > ema50[i])
        bear_stack = (c[i] < ema9[i] < ema21[i] < ema50[i])

        reg = "NEUTRAL"
        score = 0.0
        if strong_trend and bull_stack:
            reg = "BULL"
            score = adx[i] + max(0.0, 50.0 - chop[i])
        elif strong_trend and bear_stack:
            reg = "BEAR"
            score = adx[i] + max(0.0, 50.0 - chop[i])
        regimes.append((t[i] + 3_600_000, reg, score))
    return regimes


def lookup_regime_at(regimes, ts_ms, ptr_hint=0):
    """Cari regime 1H terakhir yang sudah CLOSED sebelum/tepat di ts_ms."""
    n = len(regimes)
    p = ptr_hint
    while p + 1 < n and regimes[p + 1][0] <= ts_ms:
        p += 1
    if p < n and regimes[p][0] <= ts_ms:
        return regimes[p][1], regimes[p][2], p
    return "NEUTRAL", 0.0, p


def scan_coin_signals(sym, kl_5m, coin_reg_1h, btc_reg_1h, cfg):
    """
    Scan seluruh candle 5m secara Zero Look-Ahead untuk menghasilkan kandidat trade:
      - Filter 1: Regime 1H koin == BULL/BEAR & searah BTC 1H (BTC Confluence).
      - Filter 2: Harga 5m searah Session VWAP & struktur EMA9/21/50.
      - Filter 3: Trigger mikro (PULLBACK / SQUEEZE / HYBRID) + RVOL.
      - Simulasi Exit: SL pendek berbasis ATR, TP Limit, Time-Stop jika lambat jalan.
    """
    t, o, h, l, c, v = kl_5m["t"], kl_5m["o"], kl_5m["h"], kl_5m["l"], kl_5m["c"], kl_5m["v"]
    n = len(t)
    if n < 80:
        return []

    ema9 = calc_ema_series(c, 9)
    ema21 = calc_ema_series(c, 21)
    ema50 = calc_ema_series(c, 50)
    atr14 = calc_atr_series(h, l, c, 14)
    vwap = calc_session_vwap_series(t, h, l, c, v)
    rvol = calc_rvol_series(v, 20)
    sqz = calc_squeeze_flags(h, l, c, 20)

    signals = []
    ptr_c, ptr_b = 0, 0
    cooldown_until_idx = 0

    for i in range(55, n - 2):
        if i < cooldown_until_idx:
            continue
        if None in (ema9[i], ema21[i], ema50[i], atr14[i], vwap[i]):
            continue
        if cfg["session_only"] and not is_liquid_session_utc(t[i]):
            continue

        reg_c, score_c, ptr_c = lookup_regime_at(coin_reg_1h, t[i], ptr_c)
        reg_b, _, ptr_b = lookup_regime_at(btc_reg_1h, t[i], ptr_b)
        if reg_c == "NEUTRAL" or reg_c != reg_b:
            continue

        if rvol[i] < cfg["rvol_min"]:
            continue

        is_long = (reg_c == "BULL")
        body = abs(c[i] - o[i])
        rng = max(1e-12, h[i] - l[i])
        body_ratio = body / rng
        close_pos_bull = (c[i] - l[i]) / rng
        close_pos_bear = (h[i] - c[i]) / rng

        # Cek Trigger PULLBACK: pullback dangkal sentuh EMA9/21 lalu pantul (pinbar/engulfing)
        trig_pb = False
        if is_long:
            stack_5m = (ema9[i] > ema21[i] > ema50[i]) and (c[i] > vwap[i])
            touched_zone = (l[i] <= ema9[i] * 1.001 or l[i - 1] <= ema9[i - 1] * 1.001) and (l[i] > ema50[i])
            candle_ok = (c[i] > o[i]) and (c[i] > ema9[i]) and (close_pos_bull >= 0.65)
            trig_pb = stack_5m and touched_zone and candle_ok
        else:
            stack_5m = (ema9[i] < ema21[i] < ema50[i]) and (c[i] < vwap[i])
            touched_zone = (h[i] >= ema9[i] * 0.999 or h[i - 1] >= ema9[i - 1] * 0.999) and (h[i] < ema50[i])
            candle_ok = (c[i] < o[i]) and (c[i] < ema9[i]) and (close_pos_bear >= 0.65)
            trig_pb = stack_5m and touched_zone and candle_ok

        # Cek Trigger SQUEEZE: minimal 3 bar terakhir kompresi lalu breakout 6-bar hi/lo
        trig_sqz = False
        recent_sqz = sum(1 for k in range(i - 4, i) if sqz[k]) >= 3
        if recent_sqz:
            prev_hi = max(h[i - 6:i])
            prev_lo = min(l[i - 6:i])
            if is_long:
                trig_sqz = (c[i] > vwap[i]) and (c[i] > prev_hi) and (c[i] > o[i]) and (body_ratio >= 0.50)
            else:
                trig_sqz = (c[i] < vwap[i]) and (c[i] < prev_lo) and (c[i] < o[i]) and (body_ratio >= 0.50)

        mode = cfg["mode"]
        triggered = (
            (mode == "PULLBACK" and trig_pb)
            or (mode == "SQUEEZE" and trig_sqz)
            or (mode == "HYBRID" and (trig_pb or trig_sqz))
        )
        if not triggered:
            continue

        # Entry Zero Look-Ahead di Open candle berikutnya (i + 1)
        i_entry = i + 1
        entry = o[i_entry]
        atr = atr14[i]
        if entry <= 0 or atr <= 1e-12:
            continue

        sl_dist = max(cfg["sl_atr_mult"] * atr, entry * cfg["sl_min_pct"])
        if (sl_dist / entry) > cfg["sl_max_pct"]:
            continue  # Terlalu volatil / SL terlalu lebar untuk gaya mikro

        tp_dist = sl_dist * cfg["rrr"]
        sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
        tp_px = (entry + tp_dist) if is_long else (entry - tp_dist)

        exit_px = None
        exit_idx = i_entry
        exit_reason = "MAX_HOLD"
        fee_use = FEE_SL_TAKER_PCT
        best_mfe_r = 0.0

        max_end = min(n, i_entry + cfg["max_hold_bars"])
        for k in range(i_entry, max_end):
            bars_held = (k - i_entry) + 1
            fav_move = (h[k] - entry) if is_long else (entry - l[k])
            best_mfe_r = max(best_mfe_r, fav_move / sl_dist)

            # Konservatif: cek SL terlebih dulu jika menyentuh keduanya di 1 candle
            hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
            hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))

            if hit_sl:
                exit_px, exit_idx, exit_reason, fee_use = sl_px, k, "SL", FEE_SL_TAKER_PCT
                break
            if hit_tp:
                exit_px, exit_idx, exit_reason, fee_use = tp_px, k, "TP", FEE_TP_MAKER_PCT
                break

            # Time-Stop: jika setelah N candle belum lari minimal +0.5R, potong posisi
            if bars_held == cfg["time_stop_bars"] and best_mfe_r < cfg["time_stop_mfe_r"]:
                exit_px, exit_idx, exit_reason, fee_use = c[k], k, "TIME_STOP", FEE_SL_TAKER_PCT
                break

        if exit_px is None:
            exit_idx = max_end - 1
            exit_px = c[exit_idx]
            fee_use = FEE_SL_TAKER_PCT

        pnl_pct = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
        signals.append({
            "entry_ts": t[i_entry],
            "exit_ts": t[exit_idx],
            "sym": sym,
            "dir": "LONG" if is_long else "SHORT",
            "entry": entry,
            "sl_dist": sl_dist,
            "pnl_pct": pnl_pct,
            "fee": fee_use,
            "reason": exit_reason,
            "score": score_c + rvol[i] * 5.0,
        })
        cooldown_until_idx = exit_idx + 2  # Cooldown 2 bar di koin yang sama

    return signals


# ------------------------------------------------------------------------------
# SIMULATOR PORTOFOLIO DENGAN DAILY CIRCUIT BREAKER (2-3x/HARI ISTIRAHAT)
# ------------------------------------------------------------------------------

def run_sim_portfolio(all_signals, specs, start_ms, end_ms):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []
    exit_counts = {"TP": 0, "SL": 0, "TIME_STOP": 0, "MAX_HOLD": 0}

    # Filter & urutkan sinyal berdasarkan entry_ts lalu skor kualitas terbaik
    cands = [s for s in all_signals if start_ms <= s["entry_ts"] <= end_ms]
    cands.sort(key=lambda x: (x["entry_ts"], -x["score"]))

    active_exits = []  # list of (exit_ts, sym)
    day_state = {}     # day_key -> {"count": int, "c_win": int, "c_loss": int, "pnl": float}

    for ev in cands:
        if eq < 2.0:
            break
        ts = ev["entry_ts"]
        day_k = local_day_key(ts)
        ds = day_state.setdefault(day_k, {"count": 0, "c_win": 0, "c_loss": 0, "pnl": 0.0})

        # Circuit Breaker Harian (WITA)
        if ds["count"] >= MAX_TRADES_PER_DAY:
            continue
        if ds["c_win"] >= STOP_AFTER_CONSEC_WINS:
            continue
        if ds["c_loss"] >= STOP_AFTER_CONSEC_LOSSES:
            continue

        # Bersihkan posisi yang sudah tutup sebelum entry_ts ini
        active_exits = [x for x in active_exits if x[0] > ts]
        if any(x[1] == ev["sym"] for x in active_exits):
            continue

        # DD Risk Throttling (konsisten dengan backtest_apex)
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, MAX_SLOTS_100
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, 1
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if len(active_exits) >= allow_slots:
            continue

        sp = specs.get(ev["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        max_not = (eq / float(MAX_SLOTS_100)) * 0.95 * float(eff_lev)
        coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
        if max_not < coin_min:
            continue

        sl_frac = max(ev["sl_dist"] / ev["entry"], 0.003)
        notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / sl_frac, max_not))
        used_margin = notional / float(eff_lev)
        pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))

        active_exits.append((ev["exit_ts"], ev["sym"]))
        exit_counts[ev["reason"]] = exit_counts.get(ev["reason"], 0) + 1

        ds["count"] += 1
        ds["pnl"] += pnl_usd
        if pnl_usd > 0:
            cur_sl = 0
            ds["c_win"] += 1
            ds["c_loss"] = 0
        else:
            cur_sl += 1
            ds["c_loss"] += 1
            ds["c_win"] = 0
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
    days_active = [d for d in day_state.values() if d["count"] > 0]
    green_days = sum(1 for d in days_active if d["pnl"] > 0)
    green_day_pct = (green_days / len(days_active) * 100.0) if days_active else 0.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot,
        "trd_wk": tot / weeks_span,
        "wr": wr,
        "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl,
        "max_dd": max_dd,
        "eq": eq,
        "growth": growth,
        "green_days": green_days,
        "active_days": len(days_active),
        "green_day_pct": green_day_pct,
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


# ------------------------------------------------------------------------------
# MAIN RUNNER
# ------------------------------------------------------------------------------

def main():
    end_ms = int(time.time() * 1000)
    day_ms = 86_400_000
    start_ms = end_ms - SCAN_DAYS * day_ms
    warmup_1h_ms = start_ms - 5 * day_ms  # Warmup 5 hari untuk EMA50/ADX14 1H

    print(
        f"🚀 BACKTEST MICRO-TREND BULL-BULL / BEAR-BEAR "
        f"(TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})..."
    )

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=20_000_000.0)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $20M, termasuk BTCUSDT).")
    specs = fetch_specs(coins)

    # 1. Fetch data 1H BTC terlebih dahulu untuk filter BTC Confluence
    print("  📡 Mengambil data 1H BTCUSDT (filter konfluensi tren)...")
    btc_1h = fetch_klines_range("BTCUSDT", "60", warmup_1h_ms, end_ms)
    if not btc_1h:
        print("❌ Gagal mengambil data 1H BTCUSDT.")
        return
    btc_reg_1h = build_1h_regime_map(btc_1h)

    # 2. Fetch data 1H & 5m tiap koin dan kumpulkan kandidat sinyal per strategi
    signals_by_strat = {s["id"]: [] for s in STRATEGIES}
    for idx, sym in enumerate(coins, 1):
        print(f"  ⬇️ Unduh & Scan [{idx}/{len(coins)}] {sym}...")
        kl_1h = btc_1h if sym == "BTCUSDT" else fetch_klines_range(sym, "60", warmup_1h_ms, end_ms)
        kl_5m = fetch_klines_range(sym, "5", start_ms - day_ms, end_ms)
        if not kl_1h or not kl_5m:
            continue
        reg_1h = btc_reg_1h if sym == "BTCUSDT" else build_1h_regime_map(kl_1h)
        for cfg in STRATEGIES:
            sigs = scan_coin_signals(sym, kl_5m, reg_1h, btc_reg_1h, cfg)
            signals_by_strat[cfg["id"]].extend(sigs)

    # 3. Jalankan 4 Metode Validasi Penuh
    mid_ms = start_ms + (end_ms - start_ms) // 2
    roll_days = min(60, max(20, SCAN_DAYS // 3))

    lines = [
        f"## ⚡ HASIL BACKTEST MICRO-TREND IMPULSE (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        (
            f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | "
            f"**Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `{RISK_PCT*100:.0f}%` | "
            f"**Daily Cap:** Max `{MAX_TRADES_PER_DAY}` Trd / Stop `{STOP_AFTER_CONSEC_WINS}W` atau `{STOP_AFTER_CONSEC_LOSSES}L` (UTC+{TZ_OFFSET_HOURS})"
        ),
        (
            f"- **Biaya Realistis (Non-VIP):** Entry Taker + TP Maker `{FEE_TP_MAKER_PCT*100:.3f}%` | "
            f"Entry Taker + SL/Time-Stop Taker `{FEE_SL_TAKER_PCT*100:.3f}%`"
        ),
        "",
        "| Varian Strategi (5m + 1H Regime) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Green Days | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | Exit (TP/SL/TS) | WF 30H | Roll 12x (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for cfg in STRATEGIES:
        sid = cfg["id"]
        sigs = signals_by_strat[sid]

        r1 = run_sim_portfolio(sigs, specs, start_ms, mid_ms)
        r2 = run_sim_portfolio(sigs, specs, mid_ms, end_ms)
        rf = run_sim_portfolio(sigs, specs, start_ms, end_ms)

        # Walk-Forward per 30 Hari
        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_portfolio(sigs, specs, qs, qe)["growth"] > 0:
                wf_pos += 1

        # Rolling 12x
        span_roll = max(1, (end_ms - roll_days * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + roll_days * day_ms)
            rr = run_sim_portfolio(sigs, specs, rs, re)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        # Monte Carlo 2000x
        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        ec = rf["exit_counts"]

        lines.append(
            f"| **{cfg['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.1f}/mgg`) | "
            f"`{rf['green_days']}/{rf['active_days']}` (`{rf['green_day_pct']:.0f}%`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{ec['TP']}/{ec['SL']}/{ec['TIME_STOP']}` | "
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
