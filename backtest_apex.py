import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST UJI FINAL 730 HARI (2 TAHUN) — FINALIS INTRADAY 15m + UJI SLIPPAGE
# ==============================================================================
# Menguji 4 finalis terbaik dari V2 selama 730 Hari (2 Tahun penuh, melewati
# berbagai regime bull/bear/crash) dengan validasi 4-lapis + uji sensitivitas
# slippage pada eksekusi SL / Time-Exit:
#
#   F1. A3 (M4_SAFE 3L + Sesi 07-16 UTC, ETH/BTC)
#   F2. B2 (M4_ALT5 3L + Sesi 07-16 UTC, SOL/XRP/DOGE/SUI — Min $5)
#   F3. COMBO A3 + B2 (ETH/BTC + Alts Min $5, Sesi 07-16 UTC)
#   F4. C2 (M2_PRO: PB_QUICK_TP 15m + ADX1H>=20 & CHOP1H<=55 + Sesi, 6 Koin)
#
# Uji Sensitivitas Slippage (Taker SL / Time-Exit):
#   - Base    : 0.02% slippage
#   - Stress  : 0.05% slippage
#   - Extreme : 0.10% slippage
#
# Kriteria Lulus (GO / NO-GO) sebelum Live:
#   OOS (Thn 1) > 0%  AND  IS (Thn 2) > 0%  AND  PF >= 1.10
#   AND  MC Prob >= 65%  AND  MC DD>=50% < 5.0%  AND  Stress Slip 0.05% > 0%
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

DEFAULT_SYMBOLS = "ETHUSDT,BTCUSDT,SOLUSDT,XRPUSDT,DOGEUSDT,SUIUSDT"
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", DEFAULT_SYMBOLS).split(",") if s.strip()]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}
ALT5_COINS = {"SOLUSDT", "XRPUSDT", "DOGEUSDT", "SUIUSDT"}

CAP_SCENARIOS = [
    {"id": "CAP60", "label": "Modal $60.00 (~Rp1 Juta • Auto-WD Step $10)", "cap": 60.0, "wd_step": 10.0},
    {"id": "CAP15", "label": "Modal $15.00 (~Rp275 Ribu • Auto-WD Step $3)", "cap": 15.0, "wd_step": 3.0},
]

# Biaya Dasar Bybit Non-VIP (Per Sisi)
FEE_MAKER_SIDE = 0.0002    # 0.02% Post-Only Limit
FEE_TAKER_SIDE = 0.00055   # 0.055% Market / SL / Time-Exit
BASE_SLIPPAGE = 0.0002     # 0.02% slippage default
SLIPPAGE_LEVELS = [
    ("Base (0.02%)", 0.0002),
    ("Stress (0.05%)", 0.0005),
    ("Extreme (0.10%)", 0.0010),
]

LEVERAGE_STD = 10
LEVERAGE_DEXTAR = 150
RISK_PCT_STD = 0.02
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

FINALISTS = [
    {"id": "F1_A3",    "label": "F1. A3 — M4_SAFE 3L + Sesi (ETH/BTC)"},
    {"id": "F2_B2",    "label": "F2. B2 — M4_ALT5 3L + Sesi (Min $5 Alts)"},
    {"id": "F3_COMBO", "label": "F3. COMBO A3 + B2 (ETH/BTC + Alts, Sesi)"},
    {"id": "F4_C2",    "label": "F4. C2 — M2_PRO (ADX1H>=20 & CHOP<=55, 6 Koin)"},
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
    h = {"Accept": "application/json", "User-Agent": "ApexIntradayFinal730d/1.0"}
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
    """Paginasi mundur 1000 bar 15m (~10.4 hari/page, ~72 page untuk 730 hari)."""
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
                all_rows[ts] = (
                    ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                )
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
        "v": [x[5] for x in rows],
    }


# ==============================================================================
# INDIKATOR & AGREGASI HTF (100% ZERO LOOK-AHEAD)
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


def calc_chop_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    tr = [0.0] * n
    tr[0] = h[0] - l[0]
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    log_p = math.log10(float(period))
    for i in range(period, n):
        tr_sum = sum(tr[i - period + 1:i + 1])
        hh = max(h[i - period + 1:i + 1])
        ll = min(l[i - period + 1:i + 1])
        rng = hh - ll
        out[i] = (100.0 * math.log10(tr_sum / rng) / log_p) if (rng > 1e-12 and tr_sum > 1e-12) else 50.0
    return out


def aggregate_htf_closed_features(kl_15m, tf_ms):
    t, h, l, c = kl_15m["t"], kl_15m["h"], kl_15m["l"], kl_15m["c"]
    n = len(t)
    htf_t, htf_h, htf_l, htf_c = [], [], [], []
    cur_b = None
    ch, cl, cc = None, None, None
    for i in range(n):
        b = (t[i] // tf_ms) * tf_ms
        if cur_b is None:
            cur_b, ch, cl, cc = b, h[i], l[i], c[i]
        elif b != cur_b:
            htf_t.append(cur_b)
            htf_h.append(ch)
            htf_l.append(cl)
            htf_c.append(cc)
            cur_b, ch, cl, cc = b, h[i], l[i], c[i]
        else:
            if h[i] > ch:
                ch = h[i]
            if l[i] < cl:
                cl = l[i]
            cc = c[i]
    if cur_b is not None:
        htf_t.append(cur_b)
        htf_h.append(ch)
        htf_l.append(cl)
        htf_c.append(cc)

    ema20 = calc_ema_series(htf_c, 20)
    ema50 = calc_ema_series(htf_c, 50)
    adx14 = calc_adx_series(htf_h, htf_l, htf_c, 14)
    chop14 = calc_chop_series(htf_h, htf_l, htf_c, 14)

    bias_out = [0] * n
    adx_out = [None] * n
    chop_out = [None] * n
    htf_idx = -1
    m_htf = len(htf_t)
    for i in range(n):
        cur_b = (t[i] // tf_ms) * tf_ms
        while (htf_idx + 1) < m_htf and htf_t[htf_idx + 1] < cur_b:
            htf_idx += 1
        if htf_idx >= 0:
            adx_out[i] = adx14[htf_idx]
            chop_out[i] = chop14[htf_idx]
            if htf_idx >= 50 and ema20[htf_idx] is not None and ema50[htf_idx] is not None:
                if htf_c[htf_idx] > ema20[htf_idx] and ema20[htf_idx] > ema50[htf_idx]:
                    bias_out[i] = 1
                elif htf_c[htf_idx] < ema20[htf_idx] and ema20[htf_idx] < ema50[htf_idx]:
                    bias_out[i] = -1
    return bias_out, adx_out, chop_out


def prepare_symbol_features(kl):
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    ema20 = calc_ema_series(c, 20)
    rsi14 = calc_rsi_series(c, 14)
    atr14 = calc_atr_series(h, l, c, 14)
    b1h, adx1h, chop1h = aggregate_htf_closed_features(kl, 3_600_000)
    b4h, adx4h, chop4h = aggregate_htf_closed_features(kl, 14_400_000)
    return {
        "t": t, "o": o, "h": h, "l": l, "c": c, "v": v,
        "ema20": ema20, "rsi14": rsi14, "atr14": atr14,
        "bias_1h": b1h, "adx_1h": adx1h, "chop_1h": chop1h,
        "bias_4h": b4h, "adx_4h": adx4h, "chop_4h": chop4h,
    }


def is_liquid_session(ts_ms):
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


# ==============================================================================
# SIMULASI EKSEKUSI PER TRADE (DENGAN TRACKING `taker_sides` U/ UJI SLIPPAGE)
# ==============================================================================

def simulate_m2_pro_trade(feat, idx, direction):
    t, o, h, l, c, atr14 = feat["t"], feat["o"], feat["h"], feat["l"], feat["c"], feat["atr14"]
    n = len(t)
    if idx + 2 >= n or atr14[idx] is None or atr14[idx] <= 1e-12:
        return None
    atr = atr14[idx]
    is_long = (direction == "LONG")

    entry_bar, entry_px = None, None
    limit_px = (c[idx] - 0.15 * atr) if is_long else (c[idx] + 0.15 * atr)
    for k in range(idx + 1, min(n, idx + 3)):
        if is_long and l[k] < limit_px and o[k] >= limit_px:
            entry_bar, entry_px = k, limit_px
            break
        if (not is_long) and h[k] > limit_px and o[k] <= limit_px:
            entry_bar, entry_px = k, limit_px
            break
    if entry_bar is None:
        return None

    tp_dist = max(entry_px * 0.012, 1.5 * atr)
    sl_dist = max(entry_px * 0.008, 1.1 * atr)
    tp_px = (entry_px + tp_dist) if is_long else (entry_px - tp_dist)
    sl_px = (entry_px - sl_dist) if is_long else (entry_px + sl_dist)

    max_hold_bars = 24
    exit_bar = min(n - 1, entry_bar + max_hold_bars)
    exit_px = c[exit_bar]
    exit_fee = FEE_TAKER_SIDE
    exit_is_taker = 1.0  # Time-exit = Taker

    for k in range(entry_bar + 1, min(n, entry_bar + max_hold_bars + 1)):
        hit_sl = (l[k] <= sl_px) if is_long else (h[k] >= sl_px)
        hit_tp = (not hit_sl) and ((h[k] >= tp_px) if is_long else (l[k] <= tp_px))
        if hit_sl:
            exit_bar, exit_px = k, sl_px
            exit_fee = FEE_TAKER_SIDE
            exit_is_taker = 1.0
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee = FEE_MAKER_SIDE
            exit_is_taker = 0.0
            break

    gross_pct = ((exit_px - entry_px) / entry_px) if is_long else ((entry_px - exit_px) / entry_px)
    return {
        "entry_ts": t[entry_bar],
        "exit_ts": t[exit_bar],
        "entry_px": entry_px,
        "sl_pct": sl_dist / entry_px,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker,
        "size_mult": 1.0,
        "mode": "M2",
    }


def simulate_m4_safe_trade(feat, idx, direction):
    """M4_SAFE 3 Lapis (1x-2x-3x), Maker Post-Only di semua entry & TP, Taker di SL/Time-Exit."""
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
    layer_pxs = [p1]
    for st in step_pcts:
        layer_pxs.append(p1 * (1.0 - st) if is_long else p1 * (1.0 + st))

    last_px = layer_pxs[-1]
    sl_px = last_px * (1.0 - 0.015) if is_long else last_px * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1

    max_hold_bars = 32
    exit_bar = min(n - 1, entry_bar + max_hold_bars)
    exit_px = c[exit_bar]
    exit_fee = FEE_TAKER_SIDE
    exit_is_taker = 1.0

    for k in range(entry_bar + 1, min(n, entry_bar + max_hold_bars + 1)):
        while filled_layers < len(layer_mults):
            nxt_px = layer_pxs[filled_layers]
            touched = (l[k] <= nxt_px) if is_long else (h[k] >= nxt_px)
            if touched:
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
            exit_fee = FEE_TAKER_SIDE
            exit_is_taker = 1.0
            break
        if hit_tp:
            exit_bar, exit_px = k, tp_px
            exit_fee = FEE_MAKER_SIDE
            exit_is_taker = 0.0
            break

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    full_units = sum(layer_mults)
    full_avg = sum(u * px for u, px in zip(layer_mults, layer_pxs)) / full_units
    full_sl_pct = abs(full_avg - sl_px) / full_avg

    return {
        "entry_ts": t[entry_bar],
        "exit_ts": t[exit_bar],
        "entry_px": avg_entry,
        "sl_pct": max(full_sl_pct, 0.005),
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker,
        "size_mult": tot_units,
        "mode": "M4",
    }


def extract_finalist_signals(features_by_sym):
    sig_a3, sig_b2, sig_c2 = [], [], []

    for sym, f in features_by_sym.items():
        t, h, l, c = f["t"], f["h"], f["l"], f["c"]
        ema20, rsi14, atr14 = f["ema20"], f["rsi14"], f["atr14"]
        b1h, adx1h, chop1h = f["bias_1h"], f["adx_1h"], f["chop_1h"]
        b4h, adx4h = f["bias_4h"], f["adx_4h"]
        n = len(t)

        # 1. Ekstrak M4_SAFE 3L + Sesi (A3 untuk ETH/BTC, B2 untuk Alts Min $5)
        cd_m4 = 0
        for i in range(120, n - 40):
            if t[i] < cd_m4 or not is_liquid_session(t[i]):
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
                    sig_a3.append(out)
                elif sym in ALT5_COINS:
                    sig_b2.append(out)
                cd_m4 = out["exit_ts"]

        # 2. Ekstrak C2 (M2_PRO: PB_QUICK_TP + ADX1H>=20 & CHOP1H<=55 + Sesi)
        cd_m2 = 0
        for i in range(120, n - 30):
            if t[i] < cd_m2 or not is_liquid_session(t[i]):
                continue
            if ema20[i] is None or rsi14[i] is None or atr14[i] is None:
                continue
            if adx1h[i] is None or chop1h[i] is None:
                continue
            if adx1h[i] < 20.0 or chop1h[i] > 55.0:
                continue
            direction = None
            if b4h[i] == 1 and b1h[i] == 1:
                if l[i] <= ema20[i] * 1.0015 and c[i] > ema20[i] * 0.997 and (35.0 <= rsi14[i] <= 58.0):
                    direction = "LONG"
            elif b4h[i] == -1 and b1h[i] == -1:
                if h[i] >= ema20[i] * 0.9985 and c[i] < ema20[i] * 1.003 and (42.0 <= rsi14[i] <= 65.0):
                    direction = "SHORT"
            if not direction:
                continue
            out = simulate_m2_pro_trade(f, i, direction)
            if out:
                out["sym"] = sym
                out["dir"] = direction
                sig_c2.append(out)
                cd_m2 = out["exit_ts"]

    sig_a3.sort(key=lambda x: x["entry_ts"])
    sig_b2.sort(key=lambda x: x["entry_ts"])
    sig_combo = sorted(sig_a3 + sig_b2, key=lambda x: x["entry_ts"])
    sig_c2.sort(key=lambda x: x["entry_ts"])

    return {
        "F1_A3": sig_a3,
        "F2_B2": sig_b2,
        "F3_COMBO": sig_combo,
        "F4_C2": sig_c2,
    }


# ==============================================================================
# ENGINE SIMULASI PORTOFOLIO (COMPOUND, AUTO-WD VAULT, SLIPPAGE SENSITIVITY)
# ==============================================================================

def run_portfolio_sim(strat_id, signals, specs, start_ms, end_ms, init_cap,
                      slippage_taker=BASE_SLIPPAGE, wd_step=0.0, use_vault_wd=False):
    eq, peak, max_dd = init_cap, init_cap, 0.0
    vault = 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    max_concurrent = 1 if init_cap < 35.0 else 2
    active_exits = []
    day_loss_tracker = {}
    day_start_eq = {}

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        active_exits = [ex for ex in active_exits if ex > ts]
        if len(active_exits) >= max_concurrent:
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_loss_tracker[day_key] = 0.0
        if day_loss_tracker[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = sig["entry_px"]
        total_cost_pct = sig["base_fee_rt"] + (sig["taker_sides"] * slippage_taker)

        if sig["mode"] == "M4":
            base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
            total_qty = round_step_floor(base_qty * sig["size_mult"], sp["qty_step"])
            notional = total_qty * px
            eff_lev = min(LEVERAGE_DEXTAR, sp["max_lev"])
            if notional / float(eff_lev) > eq * 0.85:
                continue
            pnl_usd = (notional * sig["gross_pct"]) - (notional * total_cost_pct)
            pnl_usd = max(-eq * 0.95, pnl_usd)
        else:
            eff_lev = min(LEVERAGE_STD, sp["max_lev"])
            risk_usd = eq * RISK_PCT_STD
            target_notional = risk_usd / max(sig["sl_pct"], 0.005)
            max_allowed = (eq / float(max_concurrent)) * 0.90 * float(eff_lev)
            notional = min(target_notional, max_allowed)
            coin_min = max(sp["min_notional"], sp["min_qty"] * px)
            if notional < coin_min:
                forced_risk_pct = (coin_min * sig["sl_pct"]) / eq
                if forced_risk_pct > 0.045 or coin_min > max_allowed:
                    continue
                notional = coin_min
            qty = round_step_floor(notional / px, sp["qty_step"])
            if qty < sp["min_qty"]:
                continue
            notional = qty * px
            used_margin = notional / float(eff_lev)
            pnl_usd = max(-used_margin, (notional * sig["gross_pct"]) - (notional * total_cost_pct))

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        day_loss_tracker[day_key] += pnl_usd
        active_exits.append(sig["exit_ts"])

        if use_vault_wd and wd_step > 0.0:
            while eq >= (init_cap + wd_step):
                eq -= wd_step
                vault += wd_step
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
    total_wealth = eq + vault
    growth = (total_wealth - init_cap) / init_cap * 100.0
    days_span = max(1.0, (end_ms - start_ms) / 86_400_000.0)

    return {
        "tot": tot, "trd_day": tot / days_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "vault": vault,
        "wealth": total_wealth, "growth": growth, "ret_fracs": ret_fracs,
    }


def run_mc_full(ret_fracs, init_cap, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0}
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
    }


def evaluate_final_730d(signals_by_finalist, specs, start_ms, end_ms):
    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2
    roll_win_days = 90 if SCAN_DAYS >= 365 else 60

    lines = [
        f"## 🏆 UJI FINAL {SCAN_DAYS} HARI (2 TAHUN) — 4 FINALIS INTRADAY 15m + SENSITIVITAS SLIPPAGE",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Koin:** `{', '.join(SYMBOLS)}`",
        f"- **Fee Dasar:** Maker `0.02%`/sisi | Taker `0.055%`/sisi | **Base Slippage:** `0.02%` | **Kill-Switch:** `-4%/hari`",
        "",
    ]

    for cap_cfg in CAP_SCENARIOS:
        init_cap = cap_cfg["cap"]
        wd_step = cap_cfg["wd_step"]
        lines.append(f"### 💰 {cap_cfg['label']}")
        lines.append(
            f"| Finalis ({SCAN_DAYS}H) | Thn 1 OOS / Thn 2 IS | Compound (`Growth`) | Auto-WD Vault (`WD / Wealth`) | Trd (`Trd/Hr`) | WR / PF / MaxDD | WF 30H | Roll 12x{roll_win_days}H (`Pos / Med / WorstDD`) | MC 2000x (`Prob / P5 / DD>=50%`) | Verdict |"
        )
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

        slip_rows = []
        for fn in FINALISTS:
            fid = fn["id"]
            sigs = signals_by_finalist.get(fid, [])
            r1 = run_portfolio_sim(fid, sigs, specs, start_ms, mid_ms, init_cap, BASE_SLIPPAGE)
            r2 = run_portfolio_sim(fid, sigs, specs, mid_ms, end_ms, init_cap, BASE_SLIPPAGE)
            rf = run_portfolio_sim(fid, sigs, specs, start_ms, end_ms, init_cap, BASE_SLIPPAGE)
            rw = run_portfolio_sim(fid, sigs, specs, start_ms, end_ms, init_cap, BASE_SLIPPAGE,
                                   wd_step=wd_step, use_vault_wd=True)

            n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
            wf_pos = 0
            for m in range(n_m):
                qs = start_ms + m * 30 * day_ms
                qe = min(end_ms, qs + 30 * day_ms)
                if run_portfolio_sim(fid, sigs, specs, qs, qe, init_cap, BASE_SLIPPAGE)["growth"] > 0:
                    wf_pos += 1

            span_roll = max(1, (end_ms - roll_win_days * day_ms) - start_ms)
            r_gs, r_dds = [], []
            for k in range(12):
                rs = start_ms + int(span_roll * k / 11.0)
                re = min(end_ms, rs + roll_win_days * day_ms)
                rr = run_portfolio_sim(fid, sigs, specs, rs, re, init_cap, BASE_SLIPPAGE)
                r_gs.append(rr["growth"])
                r_dds.append(rr["max_dd"])
            r_gs.sort()
            r_pos = sum(1 for g in r_gs if g > 0)
            r_med = percentile(r_gs, 50)
            r_wdd = max(r_dds) if r_dds else 0.0

            mc = run_mc_full(rf["ret_fracs"], init_cap=init_cap, n_runs=MC_RUNS)

            # Uji sensitivitas slippage (Base 0.02% / Stress 0.05% / Extreme 0.10%)
            s_res = {}
            for s_lbl, s_val in SLIPPAGE_LEVELS:
                s_res[s_lbl] = run_portfolio_sim(fid, sigs, specs, start_ms, end_ms, init_cap, s_val)
            stress_growth = s_res["Stress (0.05%)"]["growth"]

            passed = (
                r1["growth"] > 0.0
                and r2["growth"] > 0.0
                and rf["pf"] >= 1.10
                and mc["bt_prob"] >= 65.0
                and mc["sh_dd50"] < 5.0
                and stress_growth > 0.0
            )
            verdict = "✅ **GO**" if passed else "❌ NO-GO"

            lines.append(
                f"| **{fn['label']}** | `{r1['growth']:+.1f}%` / `{r2['growth']:+.1f}%` | "
                f"**${rf['eq']:.2f} (`{rf['growth']:+.1f}%`)** | "
                f"WD `${rw['vault']:.0f}` → **${rw['wealth']:.2f} (`{rw['growth']:+.1f}%`)** | "
                f"{rf['tot']} (`{rf['trd_day']:.2f}/hr`) | "
                f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / `-{rf['max_dd']:.1f}%` | "
                f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
                f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['sh_dd50']:.1f}%` | {verdict} |"
            )

            slip_rows.append(
                f"| **{fn['label']}** | "
                f"`{s_res['Base (0.02%)']['growth']:+.1f}%` (PF {s_res['Base (0.02%)']['pf']:.2f}) | "
                f"`{s_res['Stress (0.05%)']['growth']:+.1f}%` (PF {s_res['Stress (0.05%)']['pf']:.2f}) | "
                f"`{s_res['Extreme (0.10%)']['growth']:+.1f}%` (PF {s_res['Extreme (0.10%)']['pf']:.2f}) |"
            )

        lines.append("")
        lines.append(f"#### 🎯 Uji Sensitivitas Slippage Taker ({cap_cfg['id']})")
        lines.append("| Finalis | Base Slippage `0.02%` | Stress Slippage `0.05%` | Extreme Slippage `0.10%` |")
        lines.append("| :--- | :---: | :---: | :---: |")
        lines.extend(slip_rows)
        lines.append("")

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🏆 UJI FINAL {SCAN_DAYS} HARI ({len(SYMBOLS)} KOIN • MODAL $60 vs $15 • SLIPPAGE STRESS TEST)...")
    specs = fetch_specs(SYMBOLS)
    print(f"  ✅ Spesifikasi instrumen dimuat untuk {len(specs)}/{len(SYMBOLS)} koin.")

    features_by_sym = {}
    for idx, sym in enumerate(SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline {SCAN_DAYS}H [{idx}/{len(SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) < 1000:
            print(f"  ⚠️ Data {sym} terlalu pendek ({len(kl['t'])} bar), dilewati.")
            continue
        features_by_sym[sym] = prepare_symbol_features(kl)

    if not features_by_sym:
        print("❌ Tidak ada data kline yang berhasil dimuat.")
        return

    signals_by_finalist = extract_finalist_signals(features_by_sym)
    for fn in FINALISTS:
        fid = fn["id"]
        print(f"  🎯 {fid}: {len(signals_by_finalist[fid])} kandidat sinyal 2 tahun terdeteksi.")

    report = evaluate_final_730d(signals_by_finalist, specs, start_ms, end_ms)
    print("\n" + report)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
