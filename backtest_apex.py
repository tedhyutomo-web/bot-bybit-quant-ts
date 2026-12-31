import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST AUDIT RESOLUSI 1-MENIT (HYBRID 15m SIGNAL + 1m TRADE REPLAY) — 730 HARI
# ==============================================================================
# Memvalidasi finalis F3 COMBO (P8 8 Koin & P6 6 Koin Dream Team) pada eksekusi
# KRONOLOGIS 1-MENIT untuk menghilangkan bias intrabar candle 15 menit:
#   - Deteksi Sinyal : 15m (RSI14, ATR14) + 1H (EMA20/50) + 4H (ADX14 <= 30)
#                      Zero Look-Ahead, Sesi Senin–Jumat 07:00–16:00 UTC.
#   - Eksekusi 1m    : Tarik candle 1-menit khusus pada blok jendela transaksi
#                      (digabung per blok <= 980 menit agar hemat ~60% API call).
#   - Aturan Ketat 1m:
#       1. L1 Post-Only kedaluwarsa setelah 30 menit (30 bar 1m).
#       2. Jika SL tersentuh di menit m, SL MENANG (worst-case: L2/L3 dianggap
#          terisi dulu sebelum menyentuh SL).
#       3. Jika L2 atau L3 terisi di menit m, TP harga rata-rata baru (+0.65%)
#          TIDAK boleh dipicu di menit m yang sama (anti-phantom TP, baru aktif
#          mulai menit m+1).
#       4. Time-Exit tepat setelah 480 menit (8 jam).
#   - Output Laporan :
#       * Bagian 1: Head-to-Head 15m vs 1m (S1 Realistis: Fund 0.01%/8j, Slip 0.02%)
#                   untuk E3 ($60, 2S), E3+ ($60, 3S), dan E6 ($90, 3S) pada P8 & P6.
#       * Bagian 2: Stress-Test S2 3x (Fund 0.03%/8j, Slip 0.05%) pada resolusi 1m.
#       * Bagian 3: Distribusi Lapisan & Jejak Kronologis Menit-per-Menit (6 contoh nyata).
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "6"))

P8_SYMBOLS = [
    "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT",
    "SUIUSDT", "BNBUSDT", "ADAUSDT", "AVAXUSDT",
]
P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0
ALT_BASE_USD = 10.0


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_dt(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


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
    h = {"Accept": "application/json", "User-Agent": "ApexF3Replay1m/1.0"}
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
        time.sleep(0.025)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_1m_block(symbol, block_start_ms, block_end_ms):
    """Tarik 1 blok candle 1-menit (maks 1000 bar = 16.6 jam per request)."""
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "1", "limit": 1000,
        "start": block_start_ms, "end": block_end_ms,
    })
    raw = res.get("list", [])
    bars = {}
    for r in raw:
        ts = int(r[0])
        if block_start_ms <= ts <= block_end_ms:
            bars[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
    time.sleep(0.03)
    return bars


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


# ==============================================================================
# SIMULATOR 15-MENIT (REFERENSI PEMBANDING)
# ==============================================================================
def simulate_m4_safe_15m(feat, idx, direction):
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
    exit_fee, exit_is_taker, is_sl_hit, outcome = FEE_TAKER_SIDE, 1.0, False, "TIME_8H"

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
            exit_fee, exit_is_taker, is_sl_hit, outcome = FEE_TAKER_SIDE, 1.0, True, "SL"
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee, exit_is_taker, outcome = FEE_MAKER_SIDE, 0.0, f"TP_L{filled_layers}"
            break

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "entry_ts": t[entry_bar], "exit_ts": t[exit_bar],
        "entry_px": avg_entry, "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker, "size_mult": tot_units,
        "is_sl_hit": is_sl_hit, "filled_layers": filled_layers, "outcome": outcome,
        "fund_events": count_funding_settlements(t[entry_bar], t[exit_bar]),
    }


# ==============================================================================
# SIMULATOR 1-MENIT KETAT (KRONOLOGIS MENIT-PER-MENIT, ANTI-PHANTOM TP)
# ==============================================================================
def merge_1m_windows(windows, max_span_ms=980 * 60_000):
    """Gabungkan jendela 1m yang berdekatan ke dalam blok <= 980 menit (1 request/blok)."""
    if not windows:
        return []
    wins = sorted(windows)
    blocks = []
    cur_s, cur_e = wins[0]
    for s, e in wins[1:]:
        if s <= cur_e + 15 * 60_000 and (max(cur_e, e) - cur_s) <= max_span_ms:
            cur_e = max(cur_e, e)
        else:
            blocks.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    blocks.append((cur_s, cur_e))
    return blocks


def simulate_m4_safe_1m(sym, sig_close_ms, c15_val, atr15_val, direction, bars_1m):
    """Replay transaksi menit-per-menit menggunakan data 1m aktual."""
    is_long = (direction == "LONG")
    limit_px = (c15_val - 0.12 * atr15_val) if is_long else (c15_val + 0.12 * atr15_val)

    # 1. Cek fill L1 (Maker Post-Only) dalam 30 menit (30 bar 1m)
    entry_ts, p1 = None, None
    for m in range(30):
        ts = sig_close_ms + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        if is_long and op >= limit_px and lo < limit_px:
            entry_ts, p1 = ts, limit_px
            break
        if (not is_long) and op <= limit_px and hi > limit_px:
            entry_ts, p1 = ts, limit_px
            break
    if entry_ts is None:
        return None

    layer_mults = [1.0, 2.0, 3.0]
    step_pcts = [0.008, 0.016]
    layer_pxs = [p1] + [p1 * (1.0 - st) if is_long else p1 * (1.0 + st) for st in step_pcts]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    timeline = [("L1_FILL", entry_ts, p1, p1, 1.0)]

    max_hold_min = 480  # 8 jam = 480 menit
    exit_ts = entry_ts + max_hold_min * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_is_taker, is_sl_hit, outcome = FEE_TAKER_SIDE, 1.0, False, "TIME_8H"

    # 2. Kawal setiap menit dari m=1 s/d m=480
    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl

        # A. Worst-case: cek apakah Hard Global SL tersentuh di menit ini
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            # Jika SL tersentuh, L2 & L3 yang dilewati di jalur turun pasti terisi dulu
            while filled_layers < len(layer_mults):
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
                timeline.append((f"L{filled_layers}_FILL", ts, nxt_px, tot_cost / tot_units, tot_units))
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker, is_sl_hit, outcome = FEE_TAKER_SIDE, 1.0, True, "SL"
            timeline.append(("SL_HIT", ts, sl_px, tot_cost / tot_units, tot_units))
            break

        # B. Cek apakah L2 atau L3 terisi di menit ini
        added_this_min = False
        while filled_layers < len(layer_mults):
            nxt_px = layer_pxs[filled_layers]
            if (lo <= nxt_px) if is_long else (hi >= nxt_px):
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
                added_this_min = True
                timeline.append((f"L{filled_layers}_FILL", ts, nxt_px, tot_cost / tot_units, tot_units))
            else:
                break

        # C. Anti-Phantom TP: jika layer baru terisi di menit m, TP baru aktif mulai menit m+1
        if not added_this_min:
            avg_entry = tot_cost / tot_units
            cur_tp_pct = 0.012 if filled_layers == 1 else 0.0065
            tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)
            hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
            if hit_tp:
                exit_ts, exit_px = ts, tp_px
                exit_fee, exit_is_taker, outcome = FEE_MAKER_SIDE, 0.0, f"TP_L{filled_layers}"
                timeline.append((outcome, ts, tp_px, avg_entry, tot_units))
                break
    else:
        exit_px = last_close
        timeline.append(("TIME_8H", exit_ts, exit_px, tot_cost / tot_units, tot_units))

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "sym": sym, "dir": direction,
        "entry_ts": entry_ts, "exit_ts": exit_ts,
        "entry_px": avg_entry, "exit_px": exit_px,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker, "size_mult": tot_units,
        "is_sl_hit": is_sl_hit, "filled_layers": filled_layers, "outcome": outcome,
        "dur_min": max(1, int((exit_ts - entry_ts) // 60_000)),
        "fund_events": count_funding_settlements(entry_ts, exit_ts),
        "timeline": timeline,
    }


def extract_15m_and_1m_signals(features_by_sym, start_ms, end_ms, custom_1m_map=None):
    """Deteksi kandidat 15m, tarik blok 1m paralel, lalu jalankan replay 15m & 1m."""
    sig15_by_sym = {}
    cand_by_sym = {}
    all_blocks = []

    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h = f["bias_1h"], f["adx_4h"]
        s15, cands, wins = [], [], []
        cd15 = 0
        for i in range(120, len(t) - 40):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_liquid_session(t[i]) or rsi14[i] is None or atr14[i] is None:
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

            # Simpan kandidat untuk replay 1m
            sig_close_ms = t[i] + 900_000
            cands.append((sig_close_ms, c[i], atr14[i], direction))
            wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))

            # Simulasi referensi 15m
            if t[i] >= cd15:
                out15 = simulate_m4_safe_15m(f, i, direction)
                if out15:
                    out15["sym"] = sym
                    out15["dir"] = direction
                    s15.append(out15)
                    cd15 = out15["exit_ts"]

        sig15_by_sym[sym] = sorted(s15, key=lambda x: x["entry_ts"])
        cand_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    # Tarik blok 1m secara paralel (atau gunakan custom_1m_map saat unit test offline)
    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    if custom_1m_map is not None:
        bars_1m_by_sym = custom_1m_map
    else:
        print(f"  ⏱️ Total blok 1-menit yang ditarik: {len(all_blocks)} blok (paralel {MAX_WORKERS} worker)...")
        done = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futs = {ex.submit(fetch_1m_block, sym, bs, be): sym for sym, bs, be in all_blocks}
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    bars_1m_by_sym[sym].update(fut.result())
                except Exception as e:
                    print(f"  ⚠️ Error blok 1m {sym}: {e}")
                done += 1
                if done % 250 == 0 or done == len(all_blocks):
                    print(f"     ... progres 1m: {done}/{len(all_blocks)} blok selesai")

    # Replay 1-menit dengan cooldown kronologis eksak per koin
    sig1m_by_sym = {}
    for sym, cands in cand_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        s1m = []
        cd1m = 0
        for sig_close_ms, c15_val, atr15_val, direction in cands:
            if sig_close_ms < cd1m:
                continue
            out1m = simulate_m4_safe_1m(sym, sig_close_ms, c15_val, atr15_val, direction, b1m)
            if out1m:
                s1m.append(out1m)
                cd1m = out1m["exit_ts"]
        sig1m_by_sym[sym] = sorted(s1m, key=lambda x: x["entry_ts"])

    return sig15_by_sym, sig1m_by_sym


def merge_pool(by_sym, pool_syms):
    merged = []
    for sym in pool_syms:
        merged.extend(by_sym.get(sym, []))
    merged.sort(key=lambda x: x["entry_ts"])
    return merged


def run_sim(signals, specs, start_ms, end_ms, init_cap=60.0, wd_step=10.0,
            max_slots=3, alt_base_usd=ALT_BASE_USD, funding_per_8h=0.0001,
            slippage_taker=0.0002, use_vault_wd=False):
    eq, peak, max_dd = init_cap, init_cap, 0.0
    vault = 0.0
    trades_log, ret_fracs, exec_trades = [], [], []
    day_pnl, day_sl_count, day_start_eq = {}, {}, {}
    active_exits = []
    outcomes = {"TP_L1": 0, "TP_L2": 0, "TP_L3": 0, "SL": 0, "TIME_8H": 0}

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        active_exits = [ex for ex in active_exits if ex > ts]
        if len(active_exits) >= max_slots:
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
        if sym in BLUECHIPS:
            base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            target_notional = max(sp["min_notional"], alt_base_usd)
            base_qty = max(sp["min_qty"], round_step_ceil(target_notional / px, sp["qty_step"]))

        total_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
        notional = total_qty * px
        eff_lev = min(LEVERAGE_F3, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = sig["base_fee_rt"] + (sig["taker_sides"] * slippage_taker)
        fund_cost_usd = notional * funding_per_8h * sig["fund_events"]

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
            while eq >= (init_cap + wd_step):
                eq -= wd_step
                vault += wd_step
                peak = min(peak, eq)

        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        trades_log.append(pnl_usd)
        oc = sig.get("outcome", "TIME_8H")
        if oc in outcomes:
            outcomes[oc] += 1
        if "timeline" in sig:
            exec_trades.append((sig, pnl_usd, notional))

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - init_cap) / init_cap * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)
    days_2sl = sum(1 for c in day_sl_count.values() if c >= 2)
    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "max_dd": max_dd, "eq": eq, "vault": vault, "wealth": wealth,
        "growth": growth, "ret_fracs": ret_fracs, "days_2sl": days_2sl,
        "worst_day_pct": worst_day_pct, "outcomes": outcomes, "exec_trades": exec_trades,
    }


def run_mc(ret_fracs, init_cap=60.0, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = init_cap, init_cap, 0.0
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_pos = 0
    for _ in range(n_runs):
        eq = init_cap
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(0.01, eq * (1.0 + r))
        if eq > init_cap:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_row(label, signals, specs, start_ms, mid_ms, end_ms, init_cap, wd_step,
             max_slots, f_rate=0.0001, slip=0.0002):
    day_ms = 86_400_000
    n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    y1 = run_sim(signals, specs, start_ms, mid_ms, init_cap, wd_step, max_slots, ALT_BASE_USD, f_rate, slip, False)
    y2 = run_sim(signals, specs, mid_ms, end_ms, init_cap, wd_step, max_slots, ALT_BASE_USD, f_rate, slip, False)
    r = run_sim(signals, specs, start_ms, end_ms, init_cap, wd_step, max_slots, ALT_BASE_USD, f_rate, slip, False)
    rw = run_sim(signals, specs, start_ms, end_ms, init_cap, wd_step, max_slots, ALT_BASE_USD, f_rate, slip, True)

    wf_pos = sum(
        1 for m in range(n_m)
        if run_sim(signals, specs, start_ms + m * 30 * day_ms, min(end_ms, start_ms + (m + 1) * 30 * day_ms),
                   init_cap, wd_step, max_slots, ALT_BASE_USD, f_rate, slip)["growth"] > 0
    )
    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim(signals, specs, rs, min(end_ms, rs + roll_win * day_ms),
                     init_cap, wd_step, max_slots, ALT_BASE_USD, f_rate, slip)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], init_cap, MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    if both_pos and r["pf"] >= 1.20 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] <= 2.0 and r["max_dd"] <= 35.0:
        verdict = "🏆 **GO+**"
    elif r["growth"] > 0 and r["pf"] >= 1.15 and mc["bt_prob"] >= 80.0 and mc["sh_dd50"] <= 5.0 and r["max_dd"] <= 45.0:
        verdict = "✅ **GO**"
    elif r["growth"] > 0 and r["pf"] >= 1.05:
        verdict = "⚠️ **RISKY**"
    else:
        verdict = "❌ **NO-GO**"

    row = (
        f"| **{label}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**${r['eq']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"WD `${rw['vault']:.0f}` → **${rw['wealth']:.2f} (`{rw['growth']:+.1f}%`)** | "
        f"{r['tot']} (`{r['trd_day']:.2f}/hr`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['days_2sl']} hr` / `{r['worst_day_pct']:+.1f}%` | "
        f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / `{mc['sh_dd50']:.1f}%` | {verdict} |"
    )
    return row, r


def format_sample_traces(exec_trades):
    buckets = {"TP_L2": [], "TP_L3": [], "SL": [], "TIME_8H": [], "TP_L1": []}
    for item in exec_trades:
        oc = item[0].get("outcome", "TIME_8H")
        if oc in buckets and len(buckets[oc]) < 2:
            buckets[oc].append(item)

    picks = (
        buckets["TP_L2"][:2]
        + buckets["TP_L3"][:2]
        + buckets["SL"][:1]
        + buckets["TIME_8H"][:1]
    )
    if not picks:
        picks = buckets["TP_L1"][:2]

    out = []
    for idx, (sig, pnl_usd, notional) in enumerate(picks, 1):
        steps = " → ".join(
            f"`{fmt_dt(ts)[11:]}` **{ev}** @{px:.4g} (avg {avg:.4g}, {u:.0f}x)"
            for ev, ts, px, avg, u in sig["timeline"]
        )
        out.append(
            f"{idx}. **{sig['sym']} {sig['dir']}** (`{fmt_date(sig['entry_ts'])}` | "
            f"Durasi `{sig['dur_min']} mnt` | Hasil: **{sig['outcome']}** | "
            f"Notional `${notional:.1f}` | Net PnL **`${pnl_usd:+.2f}`**): {steps}"
        )
    return out


def build_report(sig15_by_sym, sig1m_by_sym, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    p8_15 = merge_pool(sig15_by_sym, P8_SYMBOLS)
    p6_15 = merge_pool(sig15_by_sym, P6_SYMBOLS)
    p8_1m = merge_pool(sig1m_by_sym, P8_SYMBOLS)
    p6_1m = merge_pool(sig1m_by_sym, P6_SYMBOLS)

    hdr = (
        "| Konfigurasi & Resolusi | Thn 1 / Thn 2 | Compound (`Growth`) | Auto-WD (`WD / Wealth`) | "
        "Trd (`Trd/Hr`) | WR / PF / MaxDD | Hari ≥2x SL / Worst Day | WF 30H | Roll 12x90H (`Pos / WorstDD`) | "
        "MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## ⏱️ AUDIT RESOLUSI 1-MENIT (730 HARI): `15m` vs `1m KRONOLOGIS KETAT`",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Alt Lot:** `$10` | **Aturan 1m:** Anti-Phantom TP (TP avg baru aktif menit m+1) & SL Menang Jika Bentrok",
        "",
        "### 🔬 BAGIAN 1: Head-to-Head `15m` vs `1m` (S1 Realistis: Fund `0.01%/8j`, Slip `0.02%`)",
        hdr, sep,
    ]

    cases = [
        ("E3+ ($60, 3S) P8 (8 Koin)", p8_15, p8_1m, 60.0, 10.0, 3),
        ("E3+ ($60, 3S) P6 (6 Koin)", p6_15, p6_1m, 60.0, 10.0, 3),
        ("E3 ($60, 2S) P8 (8 Koin)", p8_15, p8_1m, 60.0, 10.0, 2),
        ("E6 ($90, 3S) P8 (8 Koin)", p8_15, p8_1m, 90.0, 15.0, 3),
        ("E6 ($90, 3S) P6 (6 Koin)", p6_15, p6_1m, 90.0, 15.0, 3),
    ]
    sample_res_1m = None
    for lbl, s15, s1m, cap, wd, sl in cases:
        row15, _ = eval_row(f"[15m] {lbl}", s15, specs, start_ms, mid_ms, end_ms, cap, wd, sl, 0.0001, 0.0002)
        row1m, r1m = eval_row(f"[1m REAL] {lbl}", s1m, specs, start_ms, mid_ms, end_ms, cap, wd, sl, 0.0001, 0.0002)
        lines.append(row15)
        lines.append(row1m)
        if sample_res_1m is None:
            sample_res_1m = r1m

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 3x (Fund `0.03%/8j`, Slip `0.05%`) Khusus Resolusi `1m REAL`",
        hdr, sep,
    ])
    for lbl, _, s1m, cap, wd, sl in cases:
        row_s2, _ = eval_row(f"[1m S2] {lbl}", s1m, specs, start_ms, mid_ms, end_ms, cap, wd, sl, 0.0003, 0.0005)
        lines.append(row_s2)

    # Bagian 3: Distribusi Lapisan & Jejak Kronologis Menit-per-Menit
    oc = sample_res_1m["outcomes"] if sample_res_1m else {}
    tot_oc = max(1, sum(oc.values()))
    lines.extend([
        "",
        "### 📜 BAGIAN 3: Distribusi Lapisan & Contoh Jejak Kronologis 1-Menit (`E3+ $60, 3S, P8`)",
        f"- **Distribusi Hasil 1m ({tot_oc} trade):** "
        f"`TP L1`: **{oc.get('TP_L1', 0)}** (`{oc.get('TP_L1', 0)/tot_oc*100:.1f}%`) | "
        f"`TP L2`: **{oc.get('TP_L2', 0)}** (`{oc.get('TP_L2', 0)/tot_oc*100:.1f}%`) | "
        f"`TP L3`: **{oc.get('TP_L3', 0)}** (`{oc.get('TP_L3', 0)/tot_oc*100:.1f}%`) | "
        f"`Hard SL`: **{oc.get('SL', 0)}** (`{oc.get('SL', 0)/tot_oc*100:.1f}%`) | "
        f"`Time-Exit 8J`: **{oc.get('TIME_8H', 0)}** (`{oc.get('TIME_8H', 0)/tot_oc*100:.1f}%`)",
        "",
    ])
    if sample_res_1m:
        lines.extend(format_sample_traces(sample_res_1m["exec_trades"]))

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"⏱️ AUDIT RESOLUSI 1-MENIT ({SCAN_DAYS} HARI) — F3 COMBO P8 & P6...")
    specs = fetch_specs(P8_SYMBOLS)
    features_by_sym = {}
    for idx, sym in enumerate(P8_SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline {SCAN_DAYS}H [{idx}/{len(P8_SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)

    sig15_by_sym, sig1m_by_sym = extract_15m_and_1m_signals(features_by_sym, start_ms, end_ms)
    tot15 = sum(len(v) for v in sig15_by_sym.values())
    tot1m = sum(len(v) for v in sig1m_by_sym.values())
    print(f"  🎯 Total trade tereksekusi per koin: 15m = {tot15} | 1m REAL = {tot1m}")

    report = build_report(sig15_by_sym, sig1m_by_sym, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
