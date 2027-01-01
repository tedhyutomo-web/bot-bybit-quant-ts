import os
import time
import math
import json
import bisect
import random
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# ==============================================================================
# UJI FINAL GABUNGAN (FASE 1 + FASE 2 + FASE 3) — 730 HARI 1-MENIT KRONOLOGIS:
#   1. MESIN 1 (MEAN-REVERSION): Blok Emas Kontinu 06:00–13:00 UTC (7 Jam)
#      + Sweet-Spot Fase 2 ($25/$30/$35 + ADX<15 Boost 1.35x/1.5x + WD $4 + DownScale)
#   2. MESIN 2 (FASE 3 US BREAKOUT): Donchian 4H Breakout 13:00–16:00 UTC
#      (Single-Entry, Zero Martingale, Risk-Parity 1.25%/trade, 2:1 R:R + Breakeven)
#   3. AUDIT ANTI-OVERFITTING PER JAM (THN 1 vs THN 2) UNTUK 06:00–12:00 UTC
# ==============================================================================
# Settlement 100% KRONOLOGIS MURNI (exit_ts <= ts, Zero Kill-Switch Look-Ahead).
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "8"))
FX_IDR = float(os.getenv("FX_IDR", "18495"))

P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

INIT_CAP = 60.0
HYBRID_SCALE_CAP = 3.0

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

# Parameter Mesin 1 (Mean-Reversion PL6)
ADX_4H_MAX = 22.0
ADX_BOOST_THRESH = 15.0
RSI_LONG = 38.0
RSI_SHORT = 62.0
STEP2 = 0.008
STEP3 = 0.016
TP_L1_PCT = 0.012
TP_AVG_PCT = 0.0065
FUND_VETO_S4 = 0.0005
OI_VETO_P2 = 0.008
OI_FLUSH_THRESH = -0.015

# Parameter Mesin 2 (Fase 3 US-Open Breakout 13:00-15:59 UTC)
BO_DONCHIAN_BARS = 16     # 16 x 15m = 4 Jam High/Low
BO_SL_ATR_MULT = 1.2
BO_TP_ATR_MULT = 2.4      # 2:1 Reward-to-Risk
BO_BE_ATR_MULT = 1.2      # Pindah SL ke Breakeven (+0.15%) setelah +1R
BO_RISK_PCT = 0.0125      # Risiko 1.25% equity per trade SL
BO_MAX_HOLD_MIN = 240     # Maks tahan 4 jam (tutup sebelum Late-US)

HRS_EU_OLD = set(range(7, 12))   # 07:00-11:59 UTC (5 jam)
HRS_GOLD_7H = set(range(6, 13))  # 06:00-12:59 UTC (7 jam kontinu)
HRS_US_BO = set(range(13, 16))   # 13:00-15:59 UTC (3 jam US Open)

# Matriks 13 Skenario Final:
# (label, mr_hours, alt_base_usd, wd_step, downscale, adx_boost, use_us_bo)
FINAL_CONFIGS = [
    ("Z0. Baseline PL6 (07-12 · $25 · WD $10)", HRS_EU_OLD, 25.0, 10.0, False, 1.0, False),
    ("Z1. Ablasi Jam: 06-13 UTC ($25 · WD $10)", HRS_GOLD_7H, 25.0, 10.0, True, 1.0, False),
    ("Z2. 06-13 UTC · $25 + ADX<15(1.5x) · WD $4", HRS_GOLD_7H, 25.0, 4.0, True, 1.5, False),
    ("Z3. 06-13 UTC · $30 + ADX<15(1.35x) · WD $4", HRS_GOLD_7H, 30.0, 4.0, True, 1.35, False),
    ("Z4. 06-13 UTC · $30 + ADX<15(1.5x) · WD $4", HRS_GOLD_7H, 30.0, 4.0, True, 1.5, False),
    ("Z5. 06-13 UTC · $35 Base (No Boost) · WD $4", HRS_GOLD_7H, 35.0, 4.0, True, 1.0, False),
    ("Z6. 06-13 UTC · $35 + ADX<15(1.35x) · WD $4", HRS_GOLD_7H, 35.0, 4.0, True, 1.35, False),
    ("Z7. 06-13 UTC · $35 + ADX<15(1.5x) · WD $4", HRS_GOLD_7H, 35.0, 4.0, True, 1.5, False),
    ("Z8. [Fase 3 Only] US Breakout 13-16 UTC", set(), 25.0, 4.0, True, 1.0, True),
    ("Z9. Dual-Engine: Z2 ($25+ADX1.5x) + US BO", HRS_GOLD_7H, 25.0, 4.0, True, 1.5, True),
    ("Z10. Dual-Engine: Z3 ($30+ADX1.35x) + US BO", HRS_GOLD_7H, 30.0, 4.0, True, 1.35, True),
    ("Z11. Dual-Engine: Z5 ($35 Base) + US BO", HRS_GOLD_7H, 35.0, 4.0, True, 1.0, True),
    ("Z12. Dual-Engine: Z6 ($35+ADX1.35x) + US BO", HRS_GOLD_7H, 35.0, 4.0, True, 1.35, True),
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_rp(usd_val):
    rp = usd_val * FX_IDR
    sign = "+" if rp > 0 else ("-" if rp < 0 else "")
    a = abs(rp)
    if a >= 1_000_000:
        return f"{sign}Rp{a / 1_000_000:.2f}jt"
    return f"{sign}Rp{a / 1_000:.0f}rb"


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3FinalDualEngine/1.0"}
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


def fetch_funding_history(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (200 * 8 * 3_600_000)) + 15
    for _ in range(max_pages):
        res = api_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            rate = float(r["fundingRate"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = rate
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "rate": [x[1] for x in sorted_items]}


def fetch_open_interest_1h(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (200 * 3_600_000)) + 15
    for _ in range(max_pages):
        res = api_get("/v5/market/open-interest", {
            "category": "linear", "symbol": symbol,
            "intervalTime": "1h", "limit": 200, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["timestamp"])
            val = float(r["openInterest"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = val
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "oi": [x[1] for x in sorted_items]}


def fetch_account_ratio_1h(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (500 * 3_600_000)) + 12
    for _ in range(max_pages):
        res = api_get("/v5/market/account-ratio", {
            "category": "linear", "symbol": symbol,
            "period": "1h", "limit": 500, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["timestamp"])
            buy_r = float(r["buyRatio"])
            if ts >= start_ms - 86_400_000:
                rows[ts] = buy_r
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - 86_400_000:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    sorted_items = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in sorted_items], "buy": [x[1] for x in sorted_items]}


def fetch_15m_klines(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (1000 * 900_000)) + 8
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
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_1m_block(symbol, block_start_ms, block_end_ms):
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
    time.sleep(0.025)
    return bars


def get_last_settled_funding(fund_series, entry_ts_ms):
    ts_list = fund_series.get("ts", [])
    if not ts_list:
        return 0.0001
    idx = bisect.bisect_left(ts_list, entry_ts_ms) - 1
    return fund_series["rate"][idx] if idx >= 0 else 0.0001


def calc_real_funding_cost_pct(fund_series, entry_ts_ms, exit_ts_ms, direction):
    ts_list = fund_series.get("ts", [])
    rates = fund_series.get("rate", [])
    if not ts_list:
        eight_h = 8 * 3_600_000
        first_s = ((entry_ts_ms // eight_h) + 1) * eight_h
        cnt = 0 if first_s > exit_ts_ms else int((exit_ts_ms - first_s) // eight_h) + 1
        return cnt * 0.0001 if direction == "LONG" else -cnt * 0.0001
    lo = bisect.bisect_right(ts_list, entry_ts_ms)
    hi = bisect.bisect_right(ts_list, exit_ts_ms)
    total_rate = 0.0
    for i in range(lo, hi):
        r = rates[i]
        total_rate += r if direction == "LONG" else -r
    return total_rate


def get_oi_chg_1h(oi_series, sig_close_ms):
    ts_list = oi_series.get("ts", [])
    vals = oi_series.get("oi", [])
    if len(ts_list) < 2:
        return None
    idx = bisect.bisect_right(ts_list, sig_close_ms) - 1
    if idx < 1:
        return None
    if (sig_close_ms - ts_list[idx]) > 2 * 3_600_000 or (ts_list[idx] - ts_list[idx - 1]) > 2 * 3_600_000:
        return None
    prev_oi = vals[idx - 1]
    return ((vals[idx] - prev_oi) / prev_oi) if prev_oi > 1e-12 else None


def get_ls_chg_1h(ls_series, sig_close_ms):
    ts_list = ls_series.get("ts", [])
    vals = ls_series.get("buy", [])
    if len(ts_list) < 2:
        return None
    idx = bisect.bisect_right(ts_list, sig_close_ms) - 1
    if idx < 1 or (sig_close_ms - ts_list[idx]) > 2 * 3_600_000:
        return None
    return vals[idx] - vals[idx - 1]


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
    tr, pdm, mdm = [0.0] * n, [0.0] * n, [0.0] * n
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
    bias_out, adx_out = [0] * n, [None] * n
    htf_idx, m_htf = -1, len(htf_t)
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
    c = kl["c"]
    ret1h = [0.0] * len(c)
    for i in range(4, len(c)):
        if c[i - 4] > 0:
            ret1h[i] = (c[i] - c[i - 4]) / c[i - 4]
    return {
        "t": kl["t"], "o": kl["o"], "h": kl["h"], "l": kl["l"], "c": c,
        "rsi14": calc_rsi_series(c, 14),
        "atr14": calc_atr_series(kl["h"], kl["l"], c, 14),
        "bias_1h": b1h, "adx_4h": adx4h, "ret_1h": ret1h,
    }


def is_weekday_utc(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).weekday() < 5


def merge_1m_windows(windows, max_span_ms=980 * 60_000):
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


def simulate_mr_dca_1m(entry_ts, p1, direction, bars_1m, fund_series, layer_mults):
    is_long = (direction == "LONG")
    p2 = p1 * (1.0 - STEP2) if is_long else p1 * (1.0 + STEP2)
    p3 = p1 * (1.0 - STEP3) if is_long else p1 * (1.0 + STEP3)
    layer_pxs = [p1, p2, p3]
    sl_px = p3 * (1.0 - 0.015) if is_long else p3 * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    max_hold_min = 480
    exit_ts = entry_ts + max_hold_min * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0

    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl

        if (lo <= sl_px) if is_long else (hi >= sl_px):
            while filled_layers < 3:
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
            break

        added_this_min = False
        while filled_layers < 3:
            nxt_px = layer_pxs[filled_layers]
            if (lo <= nxt_px) if is_long else (hi >= nxt_px):
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
                added_this_min = True
            else:
                break

        if not added_this_min:
            avg_entry = tot_cost / tot_units
            cur_tp_pct = TP_L1_PCT if filled_layers == 1 else TP_AVG_PCT
            tp_px = avg_entry * (1.0 + cur_tp_pct) if is_long else avg_entry * (1.0 - cur_tp_pct)
            if (hi >= tp_px) if is_long else (lo <= tp_px):
                exit_ts, exit_px = ts, tp_px
                exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                break
    else:
        exit_px = last_close

    avg_entry = tot_cost / tot_units
    gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
    return {
        "exit_ts": exit_ts,
        "entry_px": avg_entry,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_MAKER_SIDE + exit_fee,
        "taker_sides": exit_is_taker,
        "size_mult": tot_units,
        "sl_dist_pct": 0.031,
        "real_fund_cost_pct": calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction),
    }


def simulate_us_breakout_1m(entry_ts, p1, atr15_val, direction, bars_1m, fund_series):
    """Mesin 2 (Fase 3): Single-Entry Breakout pada 1-menit murni, Zero Martingale.
    Entry Taker di open menit pertama; SL = 1.2x ATR (clamp 0.7%-2.0%), TP = 2.4x ATR (2:1),
    Breakeven (+0.15%) aktif pada menit berikutnya setelah +1R tercapai."""
    is_long = (direction == "LONG")
    raw_sl_pct = (BO_SL_ATR_MULT * atr15_val / p1) if p1 > 0 else 0.01
    sl_pct = min(0.020, max(0.007, raw_sl_pct))
    tp_pct = sl_pct * (BO_TP_ATR_MULT / BO_SL_ATR_MULT)
    be_trig_pct = sl_pct * (BO_BE_ATR_MULT / BO_SL_ATR_MULT)

    sl_px = p1 * (1.0 - sl_pct) if is_long else p1 * (1.0 + sl_pct)
    tp_px = p1 * (1.0 + tp_pct) if is_long else p1 * (1.0 - tp_pct)
    be_trig_px = p1 * (1.0 + be_trig_pct) if is_long else p1 * (1.0 - be_trig_pct)
    be_sl_px = p1 * 1.0015 if is_long else p1 * 0.9985

    be_armed = False
    exit_ts = entry_ts + BO_MAX_HOLD_MIN * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_taker = FEE_TAKER_SIDE, 1.0

    for m in range(1, BO_MAX_HOLD_MIN + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl
        cur_sl = be_sl_px if be_armed else sl_px

        # Konservatif: cek SL lebih dulu jika dalam 1 menit kena SL dan TP sekaligus
        if (lo <= cur_sl) if is_long else (hi >= cur_sl):
            exit_ts, exit_px = ts, cur_sl
            exit_fee, exit_taker = FEE_TAKER_SIDE, 1.0
            break

        if (hi >= tp_px) if is_long else (lo <= tp_px):
            exit_ts, exit_px = ts, tp_px
            exit_fee, exit_taker = FEE_MAKER_SIDE, 0.0
            break

        if (not be_armed) and ((hi >= be_trig_px) if is_long else (lo <= be_trig_px)):
            be_armed = True
    else:
        exit_px = last_close

    gross_pct = ((exit_px - p1) / p1) if is_long else ((p1 - exit_px) / p1)
    return {
        "exit_ts": exit_ts,
        "entry_px": p1,
        "gross_pct": gross_pct,
        "base_fee_rt": FEE_TAKER_SIDE + exit_fee,
        "taker_sides": 1.0 + exit_taker,  # Entry taker + exit taker (jika SL/TimeExit)
        "size_mult": 1.0,
        "sl_dist_pct": sl_pct,
        "real_fund_cost_pct": calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction),
    }


def extract_dual_engine_signals(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms):
    mr_cands_by_sym = {}
    bo_cands_by_sym = {}
    all_blocks = []

    for sym, f in features_by_sym.items():
        t, h, l, c = f["t"], f["h"], f["l"], f["c"]
        rsi14, atr14 = f["rsi14"], f["atr14"]
        b1h, adx4h, ret1h = f["bias_1h"], f["adx_4h"], f["ret_1h"]
        mr_cands, bo_cands, wins = [], [], []

        for i in range(120, len(t) - 40):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_weekday_utc(t[i]) or rsi14[i] is None or atr14[i] is None:
                continue

            sig_close_ms = t[i] + 900_000
            sig_hr = datetime.fromtimestamp(t[i] / 1000.0, tz=timezone.utc).hour

            # 1) Kandidat Mesin 1 (Mean-Reversion: jam 06:00-12:59 UTC)
            if sig_hr in HRS_GOLD_7H:
                if adx4h[i] is None or adx4h[i] <= ADX_4H_MAX:
                    direction = None
                    if rsi14[i] <= RSI_LONG and b1h[i] >= 0:
                        direction = "LONG"
                    elif rsi14[i] >= RSI_SHORT and b1h[i] <= 0:
                        direction = "SHORT"
                    if direction:
                        mr_cands.append((sig_close_ms, c[i], atr14[i], adx4h[i], direction, ret1h[i], sig_hr))
                        wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))

            # 2) Kandidat Mesin 2 (US Breakout: jam 13:00-15:59 UTC, Donchian 4H)
            if sig_hr in HRS_US_BO:
                prev_hi = max(h[i - BO_DONCHIAN_BARS:i])
                prev_lo = min(l[i - BO_DONCHIAN_BARS:i])
                bo_dir = None
                if c[i] > prev_hi and b1h[i] >= 0 and ret1h[i] > 0:
                    bo_dir = "LONG"
                elif c[i] < prev_lo and b1h[i] <= 0 and ret1h[i] < 0:
                    bo_dir = "SHORT"
                if bo_dir:
                    bo_cands.append((sig_close_ms, atr14[i], bo_dir, ret1h[i], sig_hr))
                    wins.append((sig_close_ms, sig_close_ms + (BO_MAX_HOLD_MIN + 15) * 60_000))

        mr_cands_by_sym[sym] = mr_cands
        bo_cands_by_sym[sym] = bo_cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit untuk P6 Dual-Engine ({MAX_WORKERS} worker)...")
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

    merged = []
    for sym in features_by_sym:
        b1m = bars_1m_by_sym.get(sym, {})
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
        oiser = oi_by_sym.get(sym, {"ts": [], "oi": []})
        lsser = ls_by_sym.get(sym, {"ts": [], "buy": []})

        # Eksekusi 1m Mesin 1 (Mean-Reversion)
        for sig_close_ms, c15_val, atr15_val, adx_val, direction, ret_1h, sig_hr in mr_cands_by_sym.get(sym, []):
            is_long = (direction == "LONG")
            limit_px = (c15_val - 0.12 * atr15_val) if is_long else (c15_val + 0.12 * atr15_val)
            entry_ts, p1 = None, None
            for m in range(30):
                ts = sig_close_ms + m * 60_000
                bar = b1m.get(ts)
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
                continue

            oi_chg = get_oi_chg_1h(oiser, sig_close_ms)
            ls_chg = get_ls_chg_1h(lsser, sig_close_ms)
            last_fr = get_last_settled_funding(fser, entry_ts)
            is_oi_flush = False
            if oi_chg is not None and oi_chg <= OI_FLUSH_THRESH:
                if ls_chg is None or (is_long and ls_chg <= 0.0) or ((not is_long) and ls_chg >= 0.0):
                    is_oi_flush = True
            mults = [1.25, 2.0, 2.75] if is_oi_flush else [1.0, 2.0, 3.0]
            out = simulate_mr_dca_1m(entry_ts, p1, direction, b1m, fser, mults)

            merged.append({
                "engine": "MR", "sym": sym, "dir": direction,
                "entry_ts": entry_ts, "sig_hr": sig_hr, "adx_4h": adx_val,
                "last_fund_rate": last_fr, "oi_chg_1h": oi_chg, "ret_1h": ret_1h,
                "out": out,
            })

        # Eksekusi 1m Mesin 2 (US Breakout)
        for sig_close_ms, atr15_val, direction, ret_1h, sig_hr in bo_cands_by_sym.get(sym, []):
            bar0 = b1m.get(sig_close_ms)
            if not bar0:
                continue
            p1 = bar0[0]  # Open candle 1-menit tepat setelah sinyal 15m close
            oi_chg = get_oi_chg_1h(oiser, sig_close_ms)
            if oi_chg is not None and oi_chg < -0.005:
                continue  # Hindari breakout palsu saat OI justru anjlok
            last_fr = get_last_settled_funding(fser, sig_close_ms)
            out = simulate_us_breakout_1m(sig_close_ms, p1, atr15_val, direction, b1m, fser)
            merged.append({
                "engine": "BO", "sym": sym, "dir": direction,
                "entry_ts": sig_close_ms, "sig_hr": sig_hr, "adx_4h": None,
                "last_fund_rate": last_fr, "oi_chg_1h": oi_chg, "ret_1h": ret_1h,
                "out": out,
            })

    merged.sort(key=lambda x: (x["entry_ts"], x["sym"], x["engine"]))
    return merged


# ==============================================================================
# MESIN SIMULASI FINAL DUAL-ENGINE (KRONOLOGIS MURNI exit_ts <= ts)
# ==============================================================================
def run_sim_final(signals, specs, start_ms, end_ms,
                  mr_hours=HRS_GOLD_7H, alt_base_usd=25.0, wd_step=10.0,
                  downscale=True, adx_boost=1.0, use_us_bo=False,
                  fund_mult=1.0, slippage_taker=0.0002):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    base_cap = INIT_CAP
    vault = 0.0
    trades_log, ret_fracs = [], []
    day_pnl, day_start_eq = {}, {}
    active_pos = []
    sym_busy_until = {}
    coin_loss_streak = {}
    eng_stats = {
        "MR": {"n": 0, "w": 0, "net": 0.0, "gw": 0.0, "gl": 0.0},
        "BO": {"n": 0, "w": 0, "net": 0.0, "gw": 0.0, "gl": 0.0},
    }

    def flush_closed_until(cur_ts):
        nonlocal eq, peak, max_dd, base_cap, vault
        still_open, closing_now = [], []
        for pos in active_pos:
            if pos["exit_ts"] <= cur_ts:
                closing_now.append(pos)
            else:
                still_open.append(pos)
        closing_now.sort(key=lambda p: p["exit_ts"])
        for pos in closing_now:
            pnl_usd = max(-eq * 0.95, pos["raw_pnl"])
            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            ret_fracs.append(max(-0.95, pnl_usd / eq_before))

            dk = fmt_date(pos["exit_ts"])
            if dk not in day_start_eq:
                day_start_eq[dk] = eq_before
                day_pnl[dk] = 0.0
            day_pnl[dk] += pnl_usd

            es = eng_stats[pos["engine"]]
            es["n"] += 1
            es["net"] += pnl_usd
            if pnl_usd > 0.0:
                es["w"] += 1
                es["gw"] += pnl_usd
                if pos["engine"] == "MR":
                    coin_loss_streak[pos["sym"]] = 0
            else:
                es["gl"] += abs(pnl_usd)
                if pos["engine"] == "MR":
                    coin_loss_streak[pos["sym"]] = coin_loss_streak.get(pos["sym"], 0) + 1

            while eq >= (base_cap + wd_step):
                half = wd_step * 0.5
                eq -= half
                vault += half
                base_cap += half
                peak = min(peak, eq)

            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            trades_log.append(pnl_usd)
        active_pos[:] = still_open

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue

        flush_closed_until(ts)
        if eq < 1.5:
            break

        eng = sig["engine"]
        if eng == "MR" and (sig["sig_hr"] not in mr_hours):
            continue
        if eng == "BO" and (not use_us_bo):
            continue

        sym = sig["sym"]
        if sym_busy_until.get(sym, 0) > ts:
            continue
        if len(active_pos) >= 3:
            continue

        direction = sig["dir"]
        if sum(1 for p in active_pos if p["dir"] == direction) >= 2:
            continue

        last_fr = sig["last_fund_rate"]
        paying_rate = last_fr if direction == "LONG" else -last_fr
        if paying_rate >= FUND_VETO_S4:
            continue

        if eng == "MR" and sig["oi_chg_1h"] is not None:
            is_knife = (
                (direction == "LONG" and sig["ret_1h"] < 0 and sig["oi_chg_1h"] > OI_VETO_P2)
                or (direction == "SHORT" and sig["ret_1h"] > 0 and sig["oi_chg_1h"] > OI_VETO_P2)
            )
            if is_knife:
                continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        out = sig["out"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = out["entry_px"]

        if eng == "MR":
            if downscale:
                cap_scale = min(HYBRID_SCALE_CAP, max(0.35, min(base_cap, eq) / INIT_CAP))
            else:
                cap_scale = min(HYBRID_SCALE_CAP, max(1.0, base_cap / INIT_CAP))
            streak = coin_loss_streak.get(sym, 0)
            m2_mult = 0.50 if streak >= 2 else (0.70 if streak == 1 else 1.0)
            adx_mult = adx_boost if (sig["adx_4h"] is not None and sig["adx_4h"] < ADX_BOOST_THRESH) else 1.0
            scale = cap_scale * m2_mult * adx_mult

            if sym in BLUECHIPS:
                eth_scale = scale * (alt_base_usd / 25.0)
                base_qty = max(sp["min_qty"], round_step_floor(sp["min_qty"] * eth_scale, sp["qty_step"]))
                if base_qty * px < sp["min_notional"]:
                    base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
            else:
                target_notional = max(sp["min_notional"], alt_base_usd * scale)
                base_qty = max(sp["min_qty"], round_step_ceil(target_notional / px, sp["qty_step"]))
            total_qty = round_step_floor(base_qty * out["size_mult"], sp["qty_step"])
        else:
            # Mesin 2 (US Breakout): Risk-Parity Sizing (risiko 1.25% equity per SL)
            ref_eq = min(base_cap * HYBRID_SCALE_CAP, min(base_cap, eq))
            risk_usd = max(0.35, ref_eq * BO_RISK_PCT)
            target_notional = max(sp["min_notional"], risk_usd / max(0.007, out["sl_dist_pct"]))
            total_qty = max(sp["min_qty"], round_step_floor(target_notional / px, sp["qty_step"]))

        notional = total_qty * px
        eff_lev = min(LEVERAGE_F3, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * slippage_taker)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        raw_pnl = notional * (out["gross_pct"] - fee_cost_pct - eff_fc)

        active_pos.append({
            "engine": eng, "sym": sym, "dir": direction, "exit_ts": out["exit_ts"], "raw_pnl": raw_pnl,
        })
        sym_busy_until[sym] = out["exit_ts"]

    flush_closed_until(end_ms + 30 * 86_400_000)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    months = max(1.0, (end_ms - start_ms) / (30.4375 * 86_400_000.0))
    worst_day_pct = min(
        ((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0),
        default=0.0,
    )

    return {
        "tot": tot, "wr": wr, "pf": pf, "max_dd": max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct,
        "eng_stats": eng_stats,
    }


def audit_gold_hours_y1_y2(signals, specs, start_ms, mid_ms, end_ms):
    """Audit stabilitas Thn 1 vs Thn 2 untuk setiap jam di blok emas 06:00-12:59 UTC (Fixed $25)."""
    out = {}
    for hr in range(6, 13):
        hr_res = {}
        for tag, s_ms, e_ms in [("Y1", start_ms, mid_ms), ("Y2", mid_ms, end_ms)]:
            busy, act = {}, []
            n, w, gw, gl, net = 0, 0, 0.0, 0.0, 0.0
            for sig in signals:
                if sig["engine"] != "MR" or sig["sig_hr"] != hr:
                    continue
                ts = sig["entry_ts"]
                if ts < s_ms or ts > e_ms:
                    continue
                act = [p for p in act if p["exit_ts"] > ts]
                sym = sig["sym"]
                if busy.get(sym, 0) > ts or len(act) >= 3:
                    continue
                d = sig["dir"]
                if sum(1 for p in act if p["dir"] == d) >= 2:
                    continue
                if (sig["last_fund_rate"] if d == "LONG" else -sig["last_fund_rate"]) >= FUND_VETO_S4:
                    continue
                if sig["oi_chg_1h"] is not None:
                    if ((d == "LONG" and sig["ret_1h"] < 0 and sig["oi_chg_1h"] > OI_VETO_P2)
                            or (d == "SHORT" and sig["ret_1h"] > 0 and sig["oi_chg_1h"] > OI_VETO_P2)):
                        continue
                o = sig["out"]
                sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
                px = o["entry_px"]
                if sym in BLUECHIPS:
                    bq = sp["min_qty"]
                    if bq * px < sp["min_notional"]:
                        bq = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
                else:
                    bq = max(sp["min_qty"], round_step_ceil(max(sp["min_notional"], 25.0) / px, sp["qty_step"]))
                notional = round_step_floor(bq * o["size_mult"], sp["qty_step"]) * px
                pnl = notional * (o["gross_pct"] - o["base_fee_rt"] - o["taker_sides"] * 0.0002 - o["real_fund_cost_pct"])
                n += 1; net += pnl
                if pnl > 0:
                    w += 1; gw += pnl
                else:
                    gl += abs(pnl)
                act.append({"dir": d, "exit_ts": o["exit_ts"]})
                busy[sym] = o["exit_ts"]
            pf = (gw / gl) if gl > 1e-9 else (9.9 if gw > 0 else 0.0)
            hr_res[tag] = {"n": n, "pf": pf, "net": net}
        out[hr] = hr_res
    return out


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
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
    bt_pos = 0
    for _ in range(n_runs):
        eq = INIT_CAP
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(0.01, eq * (1.0 + r))
        if eq > INIT_CAP:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_row(cfg, signals, specs, start_ms, mid_ms, end_ms, fund_mult=1.0, slip=0.0002, prefix=""):
    lbl, mr_hrs, base_u, wd_s, dscale, adx_b, use_bo = cfg
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    kw = dict(mr_hours=mr_hrs, alt_base_usd=base_u, wd_step=wd_s,
              downscale=dscale, adx_boost=adx_b, use_us_bo=use_bo,
              fund_mult=fund_mult, slippage_taker=slip)
    y1 = run_sim_final(signals, specs, start_ms, mid_ms, **kw)
    y2 = run_sim_final(signals, specs, mid_ms, end_ms, **kw)
    r = run_sim_final(signals, specs, start_ms, end_ms, **kw)

    r_pos, r_wdd = 0, 0.0
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim_final(signals, specs, rs, min(end_ms, rs + roll_win * day_ms), **kw)
        if rr["growth"] > 0:
            r_pos += 1
        r_wdd = max(r_wdd, rr["max_dd"])
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["max_dd"] <= 40.0
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if (both_pos and r["pf"] >= 1.10) else "❌ **NO-GO**")

    mr_n, bo_n = r["eng_stats"]["MR"]["n"], r["eng_stats"]["BO"]["n"]
    trd_str = f"`{mr_n}+{bo_n}`" if use_bo else f"`{r['tot']}`"

    row = (
        f"| **{prefix}{lbl}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`{fmt_rp(r['avg_usd_mo'])}`) | "
        f"WD `${r['vault']:.0f}` + Cap `${r['base_cap']:.0f}` → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"{trd_str} | **{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, mc, is_go


def build_report(signals, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Skenario Final (`P6`, Modal `$60`) | Thn 1 / Thn 2 | Avg Profit/Bln (`Rp`) | "
        "WD + Modal Kerja → Total Wealth | Trd (`MR+BO`) | WR / PF / MaxDD | Worst Day | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🏆 UJI FINAL GABUNGAN — BLOK EMAS 06–13 UTC + COMBO FASE 2 + FASE 3 US BREAKOUT ({SCAN_DAYS} HARI 1-MENIT)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Kurs:** `Rp {FX_IDR:,.0f}/USD` | **Settlement:** 100% `exit_ts <= ts`.",
        f"- **Mesin 1 (MR):** `P6 · 06-13 UTC · ADX<=22 · DCA [1/2/3] · M2 · OI Veto +0.8%` | **Mesin 2 (BO):** `US 13-16 UTC · Donchian 4H · 2:1 R:R + Breakeven · Risk 1.25%`.",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Funding Riil Bybit + Slip `0.02%`) — 13 Skenario Final",
        hdr, sep,
    ]

    s1_map = {}
    for cfg in FINAL_CONFIGS:
        row, r, mc, ok = eval_row(cfg, signals, specs, start_ms, mid_ms, end_ms, 1.0, 0.0002)
        lines.append(row)
        s1_map[cfg[0]] = (r, mc, ok)

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip `0.05%`) — Seluruh 13 Skenario",
        hdr, sep,
    ])
    s2_map = {}
    for cfg in FINAL_CONFIGS:
        row2, r2, mc2, ok2 = eval_row(cfg, signals, specs, start_ms, mid_ms, end_ms, 2.0, 0.0005, prefix="[S2] ")
        lines.append(row2)
        s2_map[cfg[0]] = (r2, mc2, ok2)

    # BAGIAN 3: Audit Stabilitas Thn 1 vs Thn 2 pada 7 Jam Emas (06:00-12:59 UTC)
    hr_audit = audit_gold_hours_y1_y2(signals, specs, start_ms, mid_ms, end_ms)
    lines.extend([
        "",
        "### 🔬 BAGIAN 3: Audit Anti-Overfitting Thn 1 vs Thn 2 per Jam (`06:00–12:59 UTC`, Fixed `$25`)",
        "| Jam UTC (WITA) | Thn 1 (`Trd / PF / Net`) | Thn 2 (`Trd / PF / Net`) | Stabil 2 Thn? |",
        "| :--- | :---: | :---: | :--- |",
    ])
    for hr in range(6, 13):
        y1h, y2h = hr_audit[hr]["Y1"], hr_audit[hr]["Y2"]
        wita = (hr + 8) % 24
        ok_both = (y1h["net"] > 0 and y2h["net"] > 0)
        st_lbl = "✅ Positif 2 Thn" if ok_both else ("⚠️ 1 Thn Negatif" if (y1h["net"] + y2h["net"] > 0) else "❌ Negatif")
        lines.append(
            f"| `{hr:02d}:00` (`{wita:02d}:00 WITA`) | `{y1h['n']}` / PF **{y1h['pf']:.2f}** / `${y1h['net']:+.2f}` | "
            f"`{y2h['n']}` / PF **{y2h['pf']:.2f}** / `${y2h['net']:+.2f}` | {st_lbl} |"
        )

    # BAGIAN 4: Rekap Pemenang GO S1 & S2
    winners = []
    for cfg in FINAL_CONFIGS:
        lbl = cfg[0]
        if s1_map[lbl][2] and s2_map[lbl][2]:
            r1, mc1, _ = s1_map[lbl]
            r2, mc2, _ = s2_map[lbl]
            winners.append((r2["avg_usd_mo"], lbl, r1, r2, mc1, mc2))
    winners.sort(reverse=True)

    lines.extend(["", "### 🏆 BAGIAN 4: Rekap Juara Lulus `✅ GO` di S1 & S2 (Diurutkan Profit Stress S2)"])
    for _, lbl, r1, r2, mc1, mc2 in winners:
        lines.append(
            f"- ✅ **`{lbl}`** → S1 `${r1['avg_usd_mo']:+.2f}/bln` ({fmt_rp(r1['avg_usd_mo'])}, `PF {r1['pf']:.2f}`, `MaxDD -{r1['max_dd']:.1f}%`, `MC {mc1['sh_dd50']:.1f}%`) | "
            f"S2 `${r2['avg_usd_mo']:+.2f}/bln` ({fmt_rp(r2['avg_usd_mo'])}, `PF {r2['pf']:.2f}`, `MaxDD -{r2['max_dd']:.1f}%`, `MC {mc2['sh_dd50']:.1f}%`)"
        )

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🏆 UJI FINAL GABUNGAN — 06-13 UTC + COMBO FASE 2 + FASE 3 US BREAKOUT ({SCAN_DAYS} HARI 1-MENIT)...")
    specs = fetch_specs(P6_SYMBOLS)
    avail_syms = [s for s in P6_SYMBOLS if s in specs]
    print(f"  📋 Koin P6 aktif di Bybit: {len(avail_syms)}/{len(P6_SYMBOLS)}")

    features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym = {}, {}, {}, {}
    for idx, sym in enumerate(avail_syms, 1):
        print(f"  ⬇️ Fetch 15m Kline, Funding, OI 1H & LS [{idx}/{len(avail_syms)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)
            funding_by_sym[sym] = fetch_funding_history(sym, start_ms, end_ms)
            oi_by_sym[sym] = fetch_open_interest_1h(sym, warmup_start_ms, end_ms)
            ls_by_sym[sym] = fetch_account_ratio_1h(sym, warmup_start_ms, end_ms)

    signals = extract_dual_engine_signals(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms)
    mr_cnt = sum(1 for s in signals if s["engine"] == "MR")
    bo_cnt = sum(1 for s in signals if s["engine"] == "BO")
    print(f"  🎯 Total kandidat 1m: MR={mr_cnt} | US-BO={bo_cnt} (Total={len(signals)})")

    report = build_report(signals, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
