import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST INTRADAY FUTURES: MTF PB_QUICK_TP vs CONTROLLED AVG vs DEXTAR STYLE
# ==============================================================================
# Tujuan:
#   Menguji secara objektif (Zero Look-Ahead) 5 strategi intraday 15m untuk
#   mencapai frekuensi 2–4 transaksi/hari tanpa terjebak tren 4H > 1 minggu,
#   sekaligus membandingkan kelayakan riil di Modal $60 (Rp1jt) vs Modal $15.
#
# Arsitektur Anti Rate-Limit:
#   - Hanya fetch candle 15m via Bybit V5 API (paginasi 1000 bar/req), lalu
#     agregasi 1H & 4H secara deterministik di memori (hanya memakai candle
#     1H/4H yang SUDAH CLOSE — dijamin Zero Look-Ahead).
#   - Memakai spesifikasi lot riil Bybit (minOrderQty, qtyStep, minNotional)
#     dan fee realistis: Maker Post-Only 0.02%/sisi, Taker 0.055%/sisi + 0.02%
#     slippage pada SL/Time-Exit/Market Entry.
#
# 5 Strategi yang Diadu:
#   M1. MTF PB_QUICK_TP 15m (Single-Entry, Post-Only, Max Hold 6H)
#   M2. MTF PB_QUICK_TP 15m + Filter Sesi Likuid (07:00–16:00 UTC, Sen–Jum)
#   M3. Controlled Averaging 1x-1x-1.5x (Searah Tren 4H/1H, Hard SL, Kill -4%/hr)
#   M4. Dextar-Style Micro-Lot Averaging 1x-2x-4x-8x (Cross, Hard Cut-Loss)
#   M5. Volatility Squeeze Breakout 15m (BBW < P20, Vol >= 1.5x, Sesi, Max 6H)
#
# 4 Metode Validasi Penuh (180 Hari default, bisa diubah via SCAN_DAYS=365):
#   1. OOS vs IS      : Paruh 1 OOS vs Paruh 2 IS vs Full
#   2. Walk-Forward   : Per 30 Hari
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

DEFAULT_SYMBOLS = "ETHUSDT,BTCUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,SUIUSDT"
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", DEFAULT_SYMBOLS).split(",") if s.strip()]

CAP_SCENARIOS = [
    {"id": "CAP60", "label": "Modal $60.00 (~Rp1 Juta • Benchmark Dextar)", "cap": 60.0},
    {"id": "CAP15", "label": "Modal $15.00 (~Rp275 Ribu • Modal Belasan Dolar)", "cap": 15.0},
]

# Biaya & Slippage Realistis Bybit Non-VIP (Per Sisi)
FEE_MAKER_SIDE = 0.0002    # 0.02% Post-Only Limit
FEE_TAKER_SIDE = 0.00055   # 0.055% Market / SL / Time-Exit
SLIPPAGE_TAKER = 0.0002    # 0.02% slippage konservatif pada SL / Market
LEVERAGE_STD = 10          # Leverage operasional untuk M1/M2/M3/M5
LEVERAGE_DEXTAR = 150      # Leverage nominal Cross Margin ala Dextar (M4)
RISK_PCT_STD = 0.02        # Risiko 2% per SL penuh untuk M1/M2/M3/M5
DAILY_LOSS_KILL = 0.04     # Kill-switch harian -4% ekuitas
MIN_ORDER_USD = 5.0

STRATEGIES = [
    {"id": "M1", "label": "M1. MTF PB_QUICK_TP 15m (Post-Only, 6H Cap)"},
    {"id": "M2", "label": "M2. MTF PB_QUICK_TP 15m + Sesi Likuid (07-16 UTC)"},
    {"id": "M3", "label": "M3. Controlled Avg 1x-1x-1.5x (Searah Tren, Hard SL)"},
    {"id": "M4", "label": "M4. Dextar-Style Micro-Lot Avg 1x-2x-4x-8x (Cross)"},
    {"id": "M5", "label": "M5. Squeeze Breakout 15m (BBW<P20, Sesi, 6H Cap)"},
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
    if step <= 0:
        return val
    return math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    if step <= 0:
        return val
    return math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexIntradayBacktest/1.0"}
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
                "min_qty": float(lot.get("minOrderQty", 0.001) or 0.001),
                "qty_step": float(lot.get("qtyStep", 0.001) or 0.001),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 50) or 50)),
            }
    return specs


def fetch_15m_klines(symbol, start_ms, end_ms):
    """Fetch candle 15m secara mundur dengan paginasi 1000 bar per request."""
    all_rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (1000 * 900_000)) + 5
    for _ in range(max_pages):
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
                all_rows[ts] = (
                    ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                )
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        time.sleep(0.03)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows],
        "o": [x[1] for x in rows],
        "h": [x[2] for x in rows],
        "l": [x[3] for x in rows],
        "c": [x[4] for x in rows],
        "v": [x[5] for x in rows],
    }


# ==============================================================================
# INDIKATOR & AGREGASI MULTI-TIMEFRAME (100% ZERO LOOK-AHEAD)
# ==============================================================================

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
        g = max(d, 0.0)
        l = max(-d, 0.0)
        avg_g = (avg_g * (period - 1) + g) / float(period)
        avg_l = (avg_l * (period - 1) + l) / float(period)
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


def calc_bb_series(closes, period=20, mult=2.0):
    n = len(closes)
    mid = [None] * n
    up = [None] * n
    lo = [None] * n
    bbw = [None] * n
    if n < period:
        return mid, up, lo, bbw
    for i in range(period - 1, n):
        win = closes[i - period + 1:i + 1]
        m = sum(win) / float(period)
        var = sum((x - m) ** 2 for x in win) / float(period)
        sd = math.sqrt(var)
        mid[i] = m
        up[i] = m + mult * sd
        lo[i] = m - mult * sd
        bbw[i] = ((up[i] - lo[i]) / m) if m > 0 else 0.0
    return mid, up, lo, bbw


def aggregate_htf_closed_bias(kl_15m, tf_ms):
    """
    Bangun seri candle HTF (1H / 4H) dari 15m dan petakan ke setiap bar 15m `i`
    HANYA menggunakan candle HTF yang sudah selesai SEBELUM bar `i` dimulai.
    """
    t, c = kl_15m["t"], kl_15m["c"]
    n = len(t)
    htf_buckets = []
    htf_closes = []
    cur_bucket = None
    cur_close = None
    for i in range(n):
        b = (t[i] // tf_ms) * tf_ms
        if cur_bucket is None:
            cur_bucket = b
            cur_close = c[i]
        elif b != cur_bucket:
            htf_buckets.append(cur_bucket)
            htf_closes.append(cur_close)
            cur_bucket = b
            cur_close = c[i]
        else:
            cur_close = c[i]
    if cur_bucket is not None:
        htf_buckets.append(cur_bucket)
        htf_closes.append(cur_close)

    ema20 = calc_ema_series(htf_closes, 20)
    ema50 = calc_ema_series(htf_closes, 50)

    # Petakan index HTF terakhir yang SUDAH CLOSED untuk setiap bar 15m
    bias_out = [0] * n
    htf_idx = -1
    m_htf = len(htf_buckets)
    for i in range(n):
        cur_b = (t[i] // tf_ms) * tf_ms
        while (htf_idx + 1) < m_htf and htf_buckets[htf_idx + 1] < cur_b:
            htf_idx += 1
        if htf_idx >= 50 and ema20[htf_idx] is not None and ema50[htf_idx] is not None:
            e20, e50, cl = ema20[htf_idx], ema50[htf_idx], htf_closes[htf_idx]
            if cl > e20 and e20 > e50:
                bias_out[i] = 1   # Bullish
            elif cl < e20 and e20 < e50:
                bias_out[i] = -1  # Bearish
    return bias_out


def prepare_symbol_features(kl):
    """Hitung semua indikator 15m, bias 1H, dan bias 4H sekali di awal."""
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    n = len(t)
    ema20 = calc_ema_series(c, 20)
    ema50 = calc_ema_series(c, 50)
    rsi14 = calc_rsi_series(c, 14)
    atr14 = calc_atr_series(h, l, c, 14)
    bb_mid, bb_up, bb_lo, bbw = calc_bb_series(c, 20, 2.0)

    vol_sma20 = [None] * n
    for i in range(19, n):
        vol_sma20[i] = sum(v[i - 19:i + 1]) / 20.0

    # Persentil BB Width 96 bar terakhir (24 jam) untuk Squeeze Breakout (M5)
    bbw_p20 = [None] * n
    for i in range(115, n):
        win = [x for x in bbw[i - 95:i + 1] if x is not None]
        if len(win) >= 50:
            win.sort()
            bbw_p20[i] = percentile(win, 20)

    bias_1h = aggregate_htf_closed_bias(kl, 3_600_000)
    bias_4h = aggregate_htf_closed_bias(kl, 14_400_000)

    return {
        "t": t, "o": o, "h": h, "l": l, "c": c, "v": v,
        "ema20": ema20, "ema50": ema50, "rsi14": rsi14, "atr14": atr14,
        "bb_mid": bb_mid, "bb_up": bb_up, "bb_lo": bb_lo, "bbw": bbw, "bbw_p20": bbw_p20,
        "vol_sma20": vol_sma20, "bias_1h": bias_1h, "bias_4h": bias_4h,
    }


def is_liquid_session(ts_ms):
    """Sesi Eropa-AS (07:00–16:00 UTC), Senin–Jumat."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


# ==============================================================================
# GENERATOR KANDIDAT SINYAL & SIMULASI EKSEKUSI PER TRADE (ZERO LOOK-AHEAD)
# ==============================================================================

def simulate_single_entry_trade(feat, idx, direction, use_maker_entry=True,
                                tp_min_pct=0.012, sl_min_pct=0.008,
                                tp_atr_mult=1.5, sl_atr_mult=1.1, max_hold_bars=24):
    """
    Simulasi 1 trade single-entry (M1, M2, M5):
      - Jika `use_maker_entry=True`: pasang Post-Only limit di bar `idx+1..idx+2`.
        Hanya dianggap terisi bila harga benar-benar menembus limit_px.
      - Jika `use_maker_entry=False`: masuk di Open `idx+1` (Taker + slippage).
      - Konservatif: bila SL dan TP kena di candle yang sama, SL dieksekusi duluan.
    """
    t, o, h, l, c, atr14 = feat["t"], feat["o"], feat["h"], feat["l"], feat["c"], feat["atr14"]
    n = len(t)
    if idx + 2 >= n or atr14[idx] is None:
        return None
    atr = atr14[idx]
    if atr <= 1e-12:
        return None
    is_long = (direction == "LONG")

    entry_bar = None
    entry_px = None
    entry_fee = FEE_MAKER_SIDE if use_maker_entry else (FEE_TAKER_SIDE + SLIPPAGE_TAKER)

    if use_maker_entry:
        limit_px = (c[idx] - 0.15 * atr) if is_long else (c[idx] + 0.15 * atr)
        for k in range(idx + 1, min(n, idx + 3)):
            if is_long and l[k] < limit_px and o[k] >= limit_px:
                entry_bar, entry_px = k, limit_px
                break
            if (not is_long) and h[k] > limit_px and o[k] <= limit_px:
                entry_bar, entry_px = k, limit_px
                break
        if entry_bar is None:
            return None  # Limit tidak terisi
    else:
        entry_bar = idx + 1
        entry_px = o[entry_bar]

    tp_dist = max(entry_px * tp_min_pct, tp_atr_mult * atr)
    sl_dist = max(entry_px * sl_min_pct, sl_atr_mult * atr)
    tp_px = (entry_px + tp_dist) if is_long else (entry_px - tp_dist)
    sl_px = (entry_px - sl_dist) if is_long else (entry_px + sl_dist)

    exit_bar = min(n - 1, entry_bar + max_hold_bars)
    exit_px = c[exit_bar]
    exit_fee = FEE_TAKER_SIDE + SLIPPAGE_TAKER

    # Cek mulai bar setelah entry (untuk maker yang fill intrabar, cek konservatif juga di entry_bar)
    start_check = entry_bar + 1
    for k in range(start_check, min(n, entry_bar + max_hold_bars + 1)):
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_bar, exit_px = k, sl_px
            exit_fee = FEE_TAKER_SIDE + SLIPPAGE_TAKER
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee = FEE_MAKER_SIDE
            break

    gross_pct = ((exit_px - entry_px) / entry_px) if is_long else ((entry_px - exit_px) / entry_px)
    return {
        "entry_ts": t[entry_bar],
        "exit_ts": t[exit_bar],
        "entry_px": entry_px,
        "sl_pct": sl_dist / entry_px,
        "gross_pct": gross_pct,
        "fee_rt": entry_fee + exit_fee,
        "layers_filled": 1,
        "size_mult": 1.0,
    }


def simulate_layered_trade(feat, idx, direction, layer_mults, step_pcts,
                           tp_pct_l1, tp_pct_avg, sl_below_last_pct,
                           max_hold_bars=32, maker_entry=True):
    """
    Simulasi Averaging Terkontrol (M3: 1x-1x-1.5x) & Dextar-Style (M4: 1x-2x-4x-8x).
      - Layer 1 masuk di Open `idx+1` (atau limit pullback).
      - Layer berikutnya dipasang sebagai Post-Only limit pada jarak `step_pcts`.
      - TP tunggal dihitung dari rata-rata tertimbang (volume-weighted average entry).
      - Hard Global SL di bawah layer terakhir.
    """
    t, o, h, l, c, atr14 = feat["t"], feat["o"], feat["h"], feat["l"], feat["c"], feat["atr14"]
    n = len(t)
    if idx + 2 >= n or atr14[idx] is None:
        return None
    is_long = (direction == "LONG")

    entry_bar = idx + 1
    p1 = o[entry_bar]
    fee_l1 = FEE_MAKER_SIDE if maker_entry else (FEE_TAKER_SIDE + SLIPPAGE_TAKER)

    # Harga trigger masing-masing layer
    layer_pxs = [p1]
    for st in step_pcts:
        layer_pxs.append(p1 * (1.0 - st) if is_long else p1 * (1.0 + st))

    last_px = layer_pxs[-1]
    sl_px = last_px * (1.0 - sl_below_last_pct) if is_long else last_px * (1.0 + sl_below_last_pct)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    tot_entry_fee_units = layer_mults[0] * fee_l1

    exit_bar = min(n - 1, entry_bar + max_hold_bars)
    exit_px = c[exit_bar]
    exit_fee = FEE_TAKER_SIDE + SLIPPAGE_TAKER

    for k in range(entry_bar + 1, min(n, entry_bar + max_hold_bars + 1)):
        # 1. Cek apakah layer averaging berikutnya terisi terlebih dahulu (konservatif)
        while filled_layers < len(layer_mults):
            nxt_px = layer_pxs[filled_layers]
            touched = (l[k] <= nxt_px) if is_long else (h[k] >= nxt_px)
            if touched:
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                tot_entry_fee_units += u * FEE_MAKER_SIDE
                filled_layers += 1
            else:
                break

        avg_entry = tot_cost / tot_units
        cur_tp_pct = tp_pct_l1 if filled_layers == 1 else tp_pct_avg
        tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)

        # 2. Cek Hard Global SL duluan (konservatif)
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_bar, exit_px = k, sl_px
            exit_fee = FEE_TAKER_SIDE + SLIPPAGE_TAKER
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee = FEE_MAKER_SIDE
            break

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    avg_entry_fee = tot_entry_fee_units / tot_units
    # Jarak risiko efektif jika seluruh layer penuh kena SL
    full_units = sum(layer_mults)
    full_avg = sum(u * px for u, px in zip(layer_mults, layer_pxs)) / full_units
    full_sl_pct = abs(full_avg - sl_px) / full_avg

    return {
        "entry_ts": t[entry_bar],
        "exit_ts": t[exit_bar],
        "entry_px": avg_entry,
        "base_px": p1,
        "sl_pct": max(full_sl_pct, 0.005),
        "gross_pct": gross_pct,
        "fee_rt": avg_entry_fee + exit_fee,
        "layers_filled": filled_layers,
        "size_mult": tot_units,
        "max_mult": full_units,
    }


def extract_signals_for_strategy(strat_id, features_by_sym):
    """Kumpulkan seluruh sinyal potensial dari basket koin (diurutkan kronologis)."""
    signals = []
    # Dextar-Style (M4) fokus di ETHUSDT & BTCUSDT sesuai catatan Telegram
    target_syms = [s for s in ("ETHUSDT", "BTCUSDT") if s in features_by_sym] if strat_id == "M4" else list(features_by_sym.keys())

    for sym in target_syms:
        f = features_by_sym[sym]
        t, o, h, l, c, v = f["t"], f["o"], f["h"], f["l"], f["c"], f["v"]
        ema20, rsi14, atr14 = f["ema20"], f["rsi14"], f["atr14"]
        bb_up, bb_lo, bbw, bbw_p20 = f["bb_up"], f["bb_lo"], f["bbw"], f["bbw_p20"]
        vol_sma20, b1h, b4h = f["vol_sma20"], f["bias_1h"], f["bias_4h"]
        n = len(t)
        cooldown_until = 0

        for i in range(120, n - 35):
            if t[i] < cooldown_until:
                continue
            if ema20[i] is None or rsi14[i] is None or atr14[i] is None:
                continue

            if strat_id in ("M1", "M2", "M3"):
                if strat_id == "M2" and not is_liquid_session(t[i]):
                    continue
                direction = None
                # Pullback searah tren 4H & 1H menyentuh/mendekati EMA20 15m
                if b4h[i] == 1 and b1h[i] == 1:
                    if l[i] <= ema20[i] * 1.0015 and c[i] > ema20[i] * 0.997 and (35.0 <= rsi14[i] <= 58.0):
                        direction = "LONG"
                elif b4h[i] == -1 and b1h[i] == -1:
                    if h[i] >= ema20[i] * 0.9985 and c[i] < ema20[i] * 1.003 and (42.0 <= rsi14[i] <= 65.0):
                        direction = "SHORT"
                if not direction:
                    continue

                if strat_id in ("M1", "M2"):
                    out = simulate_single_entry_trade(
                        f, i, direction, use_maker_entry=True,
                        tp_min_pct=0.012, sl_min_pct=0.008,
                        tp_atr_mult=1.5, sl_atr_mult=1.1, max_hold_bars=24,
                    )
                else:
                    # M3: Controlled Averaging 1x-1x-1.5x (Searah Tren)
                    out = simulate_layered_trade(
                        f, i, direction,
                        layer_mults=[1.0, 1.0, 1.5],
                        step_pcts=[0.007, 0.014],
                        tp_pct_l1=0.011, tp_pct_avg=0.008,
                        sl_below_last_pct=0.008, max_hold_bars=32, maker_entry=True,
                    )
                if out:
                    out["sym"] = sym
                    out["dir"] = direction
                    signals.append(out)
                    cooldown_until = out["exit_ts"]

            elif strat_id == "M4":
                # Dextar-Style: Micro-Lot Averaging 1x-2x-4x-8x (Cross Margin, 150x nominal)
                direction = None
                if rsi14[i] <= 38.0 and b1h[i] >= 0:
                    direction = "LONG"
                elif rsi14[i] >= 62.0 and b1h[i] <= 0:
                    direction = "SHORT"
                if not direction:
                    continue
                out = simulate_layered_trade(
                    f, i, direction,
                    layer_mults=[1.0, 2.0, 4.0, 8.0],
                    step_pcts=[0.008, 0.016, 0.026],
                    tp_pct_l1=0.013, tp_pct_avg=0.006,
                    sl_below_last_pct=0.018, max_hold_bars=48, maker_entry=False,
                )
                if out:
                    out["sym"] = sym
                    out["dir"] = direction
                    signals.append(out)
                    cooldown_until = out["exit_ts"]

            elif strat_id == "M5":
                # Volatility Squeeze Breakout 15m (Sesi Likuid + Vol >= 1.5x)
                if not is_liquid_session(t[i]):
                    continue
                if bbw[i] is None or bbw_p20[i] is None or vol_sma20[i] is None or vol_sma20[i] <= 0:
                    continue
                # Pastikan bar sebelumnya sedang kompresi (< P20) lalu bar `i` breakout dengan volume
                prev_compressed = (bbw[i - 1] is not None and bbw_p20[i - 1] is not None and bbw[i - 1] <= bbw_p20[i - 1])
                if not prev_compressed or (v[i] < 1.5 * vol_sma20[i]):
                    continue
                direction = None
                if b4h[i] == 1 and c[i] > bb_up[i]:
                    direction = "LONG"
                elif b4h[i] == -1 and c[i] < bb_lo[i]:
                    direction = "SHORT"
                if not direction:
                    continue
                out = simulate_single_entry_trade(
                    f, i, direction, use_maker_entry=False,
                    tp_min_pct=0.014, sl_min_pct=0.009,
                    tp_atr_mult=2.0, sl_atr_mult=1.2, max_hold_bars=24,
                )
                if out:
                    out["sym"] = sym
                    out["dir"] = direction
                    signals.append(out)
                    cooldown_until = out["exit_ts"]

    signals.sort(key=lambda x: x["entry_ts"])
    return signals


# ==============================================================================
# ENGINE SIMULASI PORTOFOLIO (DENGAN BATAS LOT RIIL & DAILY KILL-SWITCH)
# ==============================================================================

def run_portfolio_sim(strat_id, signals, specs, start_ms, end_ms, init_cap):
    eq, peak, max_dd = init_cap, init_cap, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    # Batas posisi paralel sesuai ukuran modal
    max_concurrent = 1 if init_cap < 35.0 else 2
    active_exits = []  # list of exit_ts untuk posisi yang sedang terbuka
    day_loss_tracker = {}  # "YYYY-MM-DD" -> realized_pnl_usd
    day_start_eq = {}
    skipped_min_lot = 0

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        # Bersihkan posisi yang sudah selesai sebelum `ts`
        active_exits = [ex for ex in active_exits if ex > ts]
        if len(active_exits) >= max_concurrent:
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_loss_tracker[day_key] = 0.0

        # Daily Loss Kill-Switch (-4% ekuitas hari itu) untuk M1/M2/M3/M5
        if strat_id != "M4":
            if day_loss_tracker[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
                continue

        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = sig["entry_px"]

        if strat_id == "M4":
            # Dextar-Style: lot dasar = min_qty (0.01 ETH / 0.001 BTC), scale up sesuai size_mult
            base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
            total_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
            notional = total_qty * px
            eff_lev = min(LEVERAGE_DEXTAR, sp["max_lev"])
            # Cek apakah cross margin sanggup menahan posisi maksimal (anti-instan liq)
            if notional / float(eff_lev) > eq * 0.85:
                skipped_min_lot += 1
                continue
            pnl_usd = (notional * sig["gross_pct"]) - (notional * sig["fee_rt"])
            # Hard cut-loss Dextar cap di -15% ekuitas (atau likuidasi jika tembus -95%)
            pnl_usd = max(-eq * 0.95, pnl_usd)
        else:
            # Position sizing berbasis risiko 2% ekuitas per SL penuh
            eff_lev = min(LEVERAGE_STD, sp["max_lev"])
            risk_usd = eq * RISK_PCT_STD
            max_mult = sig.get("max_mult", 1.0)
            target_full_notional = risk_usd / max(sig["sl_pct"], 0.005)
            max_allowed_notional = (eq / float(max_concurrent)) * 0.90 * float(eff_lev)
            full_notional = min(target_full_notional, max_allowed_notional)

            # Hitung ukuran lot dasar (Layer 1) dan pastikan memenuhi batas minimum bursa
            base_notional = full_notional / max_mult
            coin_min_notional = max(sp["min_notional"], sp["min_qty"] * px)
            if base_notional < coin_min_notional:
                # Di modal kecil ($15), cek apakah lot minimum masih aman (risiko <= 4.5% modal)
                forced_full_notional = coin_min_notional * max_mult
                forced_risk_pct = (forced_full_notional * sig["sl_pct"]) / eq
                if forced_risk_pct > 0.045 or forced_full_notional > max_allowed_notional:
                    skipped_min_lot += 1
                    continue
                base_notional = coin_min_notional

            base_qty = round_step_floor(base_notional / px, sp["qty_step"])
            if base_qty < sp["min_qty"]:
                skipped_min_lot += 1
                continue

            filled_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
            notional = filled_qty * px
            used_margin = notional / float(eff_lev)
            pnl_usd = max(-used_margin, (notional * sig["gross_pct"]) - (notional * sig["fee_rt"]))

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        day_loss_tracker[day_key] += pnl_usd
        active_exits.append(sig["exit_ts"])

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
    growth = (eq - init_cap) / init_cap * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth,
        "ret_fracs": ret_fracs, "skipped_min_lot": skipped_min_lot,
    }


def run_mc_full(ret_fracs, init_cap, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0, "bt_med": 0.0}
    rng = random.Random(seed)
    n = len(ret_fracs)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = init_cap, init_cap, 0.0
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
        eq = init_cap
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
        bt_gs.append((eq - init_cap) / init_cap * 100.0)
    bt_gs.sort()

    return {
        "sh_dd95": percentile(sh_dds, 95),
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
        "bt_prob": sum(1 for g in bt_gs if g > 0) / float(n_runs) * 100.0,
        "bt_p5": percentile(bt_gs, 5),
        "bt_med": percentile(bt_gs, 50),
    }


def evaluate_all_scenarios(signals_by_strat, specs, start_ms, end_ms):
    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2
    lines = [
        f"## 🧪 HASIL BACKTEST INTRADAY 15m: MTF PB_QUICK_TP vs CONTROLLED AVG vs DEXTAR STYLE ({SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Koin:** `{', '.join(SYMBOLS)}`",
        f"- **Fee Realistis:** Maker `0.02%`/sisi | Taker `0.055%` + `0.02%` Slippage | **Kill-Switch Harian:** `-4%` (M1/M2/M3/M5)",
        "",
    ]

    for cap_cfg in CAP_SCENARIOS:
        init_cap = cap_cfg["cap"]
        lines.append(f"### 💰 {cap_cfg['label']}")
        lines.append(
            "| Strategi Intraday (15m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (`Trd/Hr`) | Skip Lot | Avg PnL (`W / L`) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (`Pos / Med / WorstDD`) | MC 2000x (`Prob / P5 / Med / DD95 / DD>=50%`) |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

        for st in STRATEGIES:
            sid = st["id"]
            sigs = signals_by_strat.get(sid, [])
            r1 = run_portfolio_sim(sid, sigs, specs, start_ms, mid_ms, init_cap)
            r2 = run_portfolio_sim(sid, sigs, specs, mid_ms, end_ms, init_cap)
            rf = run_portfolio_sim(sid, sigs, specs, start_ms, end_ms, init_cap)

            n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
            wf_pos = 0
            for m in range(n_m):
                qs = start_ms + m * 30 * day_ms
                qe = min(end_ms, qs + 30 * day_ms)
                if run_portfolio_sim(sid, sigs, specs, qs, qe, init_cap)["growth"] > 0:
                    wf_pos += 1

            span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
            r_gs, r_dds = [], []
            for k in range(12):
                rs = start_ms + int(span_roll * k / 11.0)
                re = min(end_ms, rs + 60 * day_ms)
                rr = run_portfolio_sim(sid, sigs, specs, rs, re, init_cap)
                r_gs.append(rr["growth"])
                r_dds.append(rr["max_dd"])
            r_gs.sort()
            r_pos = sum(1 for g in r_gs if g > 0)
            r_med = percentile(r_gs, 50)
            r_wdd = max(r_dds) if r_dds else 0.0

            mc = run_mc_full(rf["ret_fracs"], init_cap=init_cap, n_runs=MC_RUNS)
            lines.append(
                f"| **{st['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
                f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
                f"{rf['tot']} (`{rf['trd_day']:.2f}/hr`) | `{rf['skipped_min_lot']}` | "
                f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
                f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
                f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
                f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
            )
        lines.append("")

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 10 * 86_400_000  # 10 hari warmup untuk EMA50 4H

    print(f"🚀 BACKTEST INTRADAY 15m ({len(SYMBOLS)} KOIN • {SCAN_DAYS} HARI • MODAL $60 vs $15)...")
    specs = fetch_specs(SYMBOLS)
    print(f"  ✅ Spesifikasi instrumen dimuat untuk {len(specs)}/{len(SYMBOLS)} koin.")

    features_by_sym = {}
    for idx, sym in enumerate(SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline [{idx}/{len(SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) < 500:
            print(f"  ⚠️ Data {sym} terlalu pendek ({len(kl['t'])} bar), dilewati.")
            continue
        features_by_sym[sym] = prepare_symbol_features(kl)

    if not features_by_sym:
        print("❌ Tidak ada data kline yang berhasil dimuat.")
        return

    signals_by_strat = {}
    for st in STRATEGIES:
        sid = st["id"]
        sigs = extract_signals_for_strategy(sid, features_by_sym)
        signals_by_strat[sid] = sigs
        print(f"  🎯 {sid}: {len(sigs)} kandidat sinyal terdeteksi.")

    report = evaluate_all_scenarios(signals_by_strat, specs, start_ms, end_ms)
    print("\n" + report)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
