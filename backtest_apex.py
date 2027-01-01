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
# UJI PERTUMBUHAN MODAL 730 HARI (1-MENIT KRONOLOGIS MURNI):
#   HEAD-TO-HEAD K6 ($25 + ADX<15 Boost 1.5x) vs K10 ($35 + Micro-WD $4)
#   DENGAN TOP-UP RP 500RB/BLN & RP 1JT/BLN (100% WD vs HYBRID 50/50)
# ==============================================================================
# Pondasi Terkunci: P6 · EU 07:00-12:00 UTC · ADX<=22 · DCA [1/2/3] · 3S SD<=2
#                    M2 Dampener · OI Veto +0.8% · Dynamic Down-Scale
# Akuntansi Murni:
#   - Settlement 100% exit_ts <= ts (Zero Kill-Switch Look-Ahead)
#   - Net Profit = (Equity Akhir + Total WD) - Total Setor (Top-Up BUKAN profit)
#   - TWRR MaxDD dihitung dari return fraksional tiap trade (bebas distorsi setor/tarik)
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
TOPUP_500K_USD = 500_000.0 / FX_IDR
TOPUP_1JT_USD = 1_000_000.0 / FX_IDR

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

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

HRS_EU = set(range(7, 12))  # 07:00-11:59 UTC (15:00-19:59 WITA)

# Matriks 10 Skenario Head-to-Head K6 vs K10:
# (label, engine_tag, alt_base_usd, adx_boost, wd_step, wd_ratio, topup_usd_mo)
GROWTH_CONFIGS = [
    ("G0. K6 ($25+ADX1.5x) · Hybrid 50/50 · No Top-Up", "K6", 25.0, 1.5, 10.0, 0.5, 0.0),
    ("G1. K10 ($35+WD$4) · Hybrid 50/50 · No Top-Up", "K10", 35.0, 1.0, 4.0, 0.5, 0.0),
    ("G2. K6 ($25+ADX1.5x) · 100% WD + Top-Up Rp 500rb/bln", "K6", 25.0, 1.5, 10.0, 1.0, TOPUP_500K_USD),
    ("G3. K10 ($35+WD$4) · 100% WD + Top-Up Rp 500rb/bln", "K10", 35.0, 1.0, 4.0, 1.0, TOPUP_500K_USD),
    ("G4. K6 ($25+ADX1.5x) · Hybrid 50/50 + Top-Up Rp 500rb/bln", "K6", 25.0, 1.5, 10.0, 0.5, TOPUP_500K_USD),
    ("G5. K10 ($35+WD$4) · Hybrid 50/50 + Top-Up Rp 500rb/bln", "K10", 35.0, 1.0, 4.0, 0.5, TOPUP_500K_USD),
    ("G6. K6 ($25+ADX1.5x) · 100% WD + Top-Up Rp 1jt/bln", "K6", 25.0, 1.5, 10.0, 1.0, TOPUP_1JT_USD),
    ("G7. K10 ($35+WD$4) · 100% WD + Top-Up Rp 1jt/bln", "K10", 35.0, 1.0, 4.0, 1.0, TOPUP_1JT_USD),
    ("G8. K6 ($25+ADX1.5x) · Hybrid 50/50 + Top-Up Rp 1jt/bln", "K6", 25.0, 1.5, 10.0, 0.5, TOPUP_1JT_USD),
    ("G9. K10 ($35+WD$4) · Hybrid 50/50 + Top-Up Rp 1jt/bln", "K10", 35.0, 1.0, 4.0, 0.5, TOPUP_1JT_USD),
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_ym(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m")


def fmt_rp(usd_val, signed=False):
    rp = usd_val * FX_IDR
    sign = ("+" if rp > 0 else ("-" if rp < 0 else "")) if signed else ("-" if rp < 0 else "")
    a = abs(rp)
    if a >= 1_000_000:
        return f"{sign}Rp{a / 1_000_000:.2f}jt"
    return f"{sign}Rp{a / 1_000:.0f}rb"


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3K10vsK6Growth/1.0"}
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


def simulate_dca_1m(entry_ts, p1, direction, bars_1m, fund_series, layer_mults):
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
        "real_fund_cost_pct": calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction),
    }


def extract_signals_eu(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms):
    cands_by_sym = {}
    all_blocks = []
    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h, ret1h = f["bias_1h"], f["adx_4h"], f["ret_1h"]
        cands, wins = [], []
        for i in range(120, len(t) - 40):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_weekday_utc(t[i]) or rsi14[i] is None or atr14[i] is None:
                continue
            sig_hr = datetime.fromtimestamp(t[i] / 1000.0, tz=timezone.utc).hour
            if sig_hr not in HRS_EU:
                continue
            if adx4h[i] is not None and adx4h[i] > ADX_4H_MAX:
                continue
            direction = None
            if rsi14[i] <= RSI_LONG and b1h[i] >= 0:
                direction = "LONG"
            elif rsi14[i] >= RSI_SHORT and b1h[i] <= 0:
                direction = "SHORT"
            if not direction:
                continue
            sig_close_ms = t[i] + 900_000
            cands.append((sig_close_ms, c[i], atr14[i], adx4h[i], direction, ret1h[i]))
            wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit untuk P6 EU 07-12 UTC ({MAX_WORKERS} worker)...")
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
            if done % 200 == 0 or done == len(all_blocks):
                print(f"     ... progres 1m: {done}/{len(all_blocks)} blok selesai")

    merged = []
    for sym, cands in cands_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
        oiser = oi_by_sym.get(sym, {"ts": [], "oi": []})
        lsser = ls_by_sym.get(sym, {"ts": [], "buy": []})

        for sig_close_ms, c15_val, atr15_val, adx_val, direction, ret_1h in cands:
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
            out = simulate_dca_1m(entry_ts, p1, direction, b1m, fser, mults)

            merged.append({
                "sym": sym, "dir": direction, "entry_ts": entry_ts,
                "adx_4h": adx_val, "last_fund_rate": last_fr,
                "oi_chg_1h": oi_chg, "ret_1h": ret_1h, "out": out,
            })

    merged.sort(key=lambda x: (x["entry_ts"], x["sym"]))
    return merged


# ==============================================================================
# MESIN SIMULASI PERTUMBUHAN MODAL KRONOLOGIS MURNI (TWRR + TOP-UP + WD)
# ==============================================================================
def run_growth_sim(signals, specs, start_ms, end_ms,
                   alt_base_usd=25.0, adx_boost=1.0, wd_step=10.0,
                   wd_ratio=0.5, topup_usd_mo=0.0,
                   fund_mult=1.0, slippage_taker=0.0002):
    eq = INIT_CAP
    base_cap = INIT_CAP
    vault = 0.0
    total_deposited = INIT_CAP
    topup_count = 0
    seen_months = set()

    twrr_nav = 1.0
    twrr_peak = 1.0
    twrr_max_dd = 0.0

    trades_log, ret_fracs = [], []
    last6m_start_ms = end_ms - 180 * 86_400_000
    last6m_pnl = 0.0

    day_pnl, day_start_eq = {}, {}
    active_pos = []
    sym_busy_until = {}
    coin_loss_streak = {}

    def flush_closed_until(cur_ts):
        nonlocal eq, base_cap, vault, twrr_nav, twrr_peak, twrr_max_dd, last6m_pnl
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
            r_frac = max(-0.95, pnl_usd / eq_before)
            ret_fracs.append(r_frac)

            twrr_nav = max(0.0001, twrr_nav * (1.0 + r_frac))
            twrr_peak = max(twrr_peak, twrr_nav)
            twrr_max_dd = max(twrr_max_dd, (twrr_peak - twrr_nav) / twrr_peak * 100.0)

            if pos["exit_ts"] >= last6m_start_ms:
                last6m_pnl += pnl_usd

            dk = fmt_date(pos["exit_ts"])
            if dk not in day_start_eq:
                day_start_eq[dk] = eq_before
                day_pnl[dk] = 0.0
            day_pnl[dk] += pnl_usd

            if pnl_usd > 0.0:
                coin_loss_streak[pos["sym"]] = 0
            else:
                coin_loss_streak[pos["sym"]] = coin_loss_streak.get(pos["sym"], 0) + 1

            while eq >= (base_cap + wd_step):
                wd_part = wd_step * wd_ratio
                reinv_part = wd_step - wd_part
                eq -= wd_part
                vault += wd_part
                base_cap += reinv_part

            trades_log.append(pnl_usd)
        active_pos[:] = still_open

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue

        flush_closed_until(ts)
        if eq < 1.5:
            break

        # Top-Up Bulanan Otomatis (bulan ke-2 dst, BUKAN profit)
        ym = fmt_ym(ts)
        if ym not in seen_months:
            if seen_months and topup_usd_mo > 0.0:
                eq += topup_usd_mo
                base_cap += topup_usd_mo
                total_deposited += topup_usd_mo
                topup_count += 1
            seen_months.add(ym)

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

        if sig["oi_chg_1h"] is not None:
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

        # Dynamic Down-Scale proporsional terhadap modal aktif (uncapped untuk Top-Up)
        cap_scale = max(0.35, min(base_cap, eq) / INIT_CAP)
        streak = coin_loss_streak.get(sym, 0)
        m2_mult = 0.50 if streak >= 2 else (0.70 if streak == 1 else 1.0)
        adx_mult = adx_boost if (sig["adx_4h"] is not None and sig["adx_4h"] < ADX_BOOST_THRESH) else 1.0
        scale = cap_scale * m2_mult * adx_mult

        out = sig["out"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = out["entry_px"]

        if sym in BLUECHIPS:
            eth_scale = scale * (alt_base_usd / 25.0)
            base_qty = max(sp["min_qty"], round_step_floor(sp["min_qty"] * eth_scale, sp["qty_step"]))
            if base_qty * px < sp["min_notional"]:
                base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            target_notional = max(sp["min_notional"], alt_base_usd * scale)
            base_qty = max(sp["min_qty"], round_step_ceil(target_notional / px, sp["qty_step"]))

        total_qty = round_step_floor(base_qty * out["size_mult"], sp["qty_step"])
        notional = total_qty * px
        eff_lev = min(LEVERAGE_F3, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * slippage_taker)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        raw_pnl = notional * (out["gross_pct"] - fee_cost_pct - eff_fc)

        active_pos.append({
            "sym": sym, "dir": direction, "exit_ts": out["exit_ts"], "raw_pnl": raw_pnl,
        })
        sym_busy_until[sym] = out["exit_ts"]

    flush_closed_until(end_ms + 30 * 86_400_000)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)

    total_wealth = eq + vault
    net_profit = total_wealth - total_deposited
    run_rate_6m = last6m_pnl / 6.0

    worst_day_pct = 0.0
    worst_day_usd = 0.0
    for dk, dp in day_pnl.items():
        if day_start_eq[dk] > 0:
            pct = (dp / day_start_eq[dk]) * 100.0
            if pct < worst_day_pct:
                worst_day_pct = pct
        if dp < worst_day_usd:
            worst_day_usd = dp

    return {
        "tot": tot, "wr": wr, "pf": pf, "twrr_dd": twrr_max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault,
        "deposited": total_deposited, "topup_cnt": topup_count,
        "total_wealth": total_wealth, "net_profit": net_profit,
        "run_rate_6m": run_rate_6m,
        "worst_day_pct": worst_day_pct, "worst_day_usd": worst_day_usd,
        "ret_fracs": ret_fracs, "twrr_growth": (twrr_nav - 1.0) * 100.0,
    }


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = 1.0, 1.0, 0.0
        for r in seq:
            eq = max(0.0001, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_pos = 0
    for _ in range(n_runs):
        eq = 1.0
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(0.0001, eq * (1.0 + r))
        if eq > 1.0:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_growth_row(cfg, signals, specs, start_ms, mid_ms, end_ms, fund_mult=1.0, slip=0.0002, prefix=""):
    lbl, etag, base_u, adx_b, wd_s, wd_r, topup_u = cfg
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    kw = dict(alt_base_usd=base_u, adx_boost=adx_b, wd_step=wd_s,
              wd_ratio=wd_r, topup_usd_mo=topup_u, fund_mult=fund_mult, slippage_taker=slip)
    y1 = run_growth_sim(signals, specs, start_ms, mid_ms, **kw)
    y2 = run_growth_sim(signals, specs, mid_ms, end_ms, **kw)
    r = run_growth_sim(signals, specs, start_ms, end_ms, **kw)

    r_pos, r_wdd = 0, 0.0
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_growth_sim(signals, specs, rs, min(end_ms, rs + roll_win * day_ms),
                            alt_base_usd=base_u, adx_boost=adx_b, wd_step=wd_s,
                            wd_ratio=wd_r, topup_usd_mo=0.0, fund_mult=fund_mult, slippage_taker=slip)
        if rr["twrr_growth"] > 0:
            r_pos += 1
        r_wdd = max(r_wdd, rr["twrr_dd"])
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["net_profit"] > 0 and y2["net_profit"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["twrr_dd"] <= 40.0
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if (both_pos and r["pf"] >= 1.10) else "❌ **NO-GO**")

    row = (
        f"| **{prefix}{lbl}** | `${r['deposited']:.0f}` (`{r['topup_cnt']}x`) → Cap `${r['base_cap']:.0f}` | "
        f"**`${r['net_profit']:+.2f}`** (`{fmt_rp(r['net_profit'], True)}`) | "
        f"WD `${r['vault']:.0f}` (`{fmt_rp(r['vault'])}`) | "
        f"**`${r['run_rate_6m']:+.2f}/bln`** (`{fmt_rp(r['run_rate_6m'], True)}`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['twrr_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` (`{fmt_rp(r['worst_day_usd'], True)}`) | "
        f"`{r_pos}/12` / `-{r_wdd:.1f}%` | `{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, mc, is_go


def build_report(signals, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Skenario Modal (`K6` vs `K10` · `P6 EU 07-12`) | Setor Total → Cap Kerja Akhir | "
        "Net Profit Trading Murni (2 Thn) | Total Profit Diambil (WD 2 Thn) | "
        "Run-Rate 6 Bln Terakhir | WR / PF / TWRR MaxDD | Worst Day (`% / Rp`) | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 💰 UJI PERTUMBUHAN MODAL 730 HARI — HEAD-TO-HEAD `K6` vs `K10` (KRONOLOGIS MURNI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Kurs:** `Rp {FX_IDR:,.0f}/USD` (`Rp 500rb = ${TOPUP_500K_USD:.2f}` · `Rp 1jt = ${TOPUP_1JT_USD:.2f}`).",
        f"- **`K6`:** `\$25 Base + ADX<15 Boost 1.5x + WD \$10 + DownScale` | **`K10`:** `\$35 Base + Micro-WD \$4 + DownScale` | **100% `exit_ts <= ts`**.",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Funding Riil Bybit + Slip `0.02%`) — 10 Skenario `K6` vs `K10`",
        hdr, sep,
    ]

    s1_res = {}
    for cfg in GROWTH_CONFIGS:
        row, r, mc, ok = eval_growth_row(cfg, signals, specs, start_ms, mid_ms, end_ms, 1.0, 0.0002)
        lines.append(row)
        s1_res[cfg[0]] = (r, mc, ok)

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip `0.05%`) — Seluruh 10 Skenario",
        hdr, sep,
    ])
    s2_res = {}
    for cfg in GROWTH_CONFIGS:
        row2, r2, mc2, ok2 = eval_growth_row(cfg, signals, specs, start_ms, mid_ms, end_ms, 2.0, 0.0005, prefix="[S2] ")
        lines.append(row2)
        s2_res[cfg[0]] = (r2, mc2, ok2)

    # BAGIAN 3: Duel Langsung K6 vs K10 pada Stress-Test S2
    pairs = [
        ("Tanpa Top-Up (Hybrid 50/50)", GROWTH_CONFIGS[0][0], GROWTH_CONFIGS[1][0]),
        ("Top-Up Rp 500rb/bln (100% WD)", GROWTH_CONFIGS[2][0], GROWTH_CONFIGS[3][0]),
        ("Top-Up Rp 500rb/bln (Hybrid 50/50)", GROWTH_CONFIGS[4][0], GROWTH_CONFIGS[5][0]),
        ("Top-Up Rp 1jt/bln (100% WD)", GROWTH_CONFIGS[6][0], GROWTH_CONFIGS[7][0]),
        ("Top-Up Rp 1jt/bln (Hybrid 50/50)", GROWTH_CONFIGS[8][0], GROWTH_CONFIGS[9][0]),
    ]
    lines.extend([
        "",
        "### ⚔️ BAGIAN 3: Duel Langsung `K6` vs `K10` pada Stress-Test S2 (Penentu Final Produksi)",
        "| Rencana Modal | `K6` Net Profit & Run-Rate (S2) | `K10` Net Profit & Run-Rate (S2) | `K6` MaxDD / WorstDay / MC | `K10` MaxDD / WorstDay / MC | Unggul |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for title, k6_lbl, k10_lbl in pairs:
        r6, mc6, ok6 = s2_res[k6_lbl]
        r10, mc10, ok10 = s2_res[k10_lbl]
        if ok10 and (not ok6):
            win = "**K10** (Lulus GO)"
        elif ok6 and (not ok10):
            win = "**K6** (Lulus GO)"
        elif r10["net_profit"] > r6["net_profit"] and r10["twrr_dd"] <= 35.0:
            win = "**K10** (Profit)"
        elif r6["pf"] > r10["pf"] and r6["twrr_dd"] < r10["twrr_dd"]:
            win = "**K6** (Aman/PF)"
        else:
            win = "**K10** (Profit)" if r10["net_profit"] > r6["net_profit"] else "**K6**"
        lines.append(
            f"| **{title}** | `{fmt_rp(r6['net_profit'], True)}` / `{fmt_rp(r6['run_rate_6m'], True)}/bln` | "
            f"`{fmt_rp(r10['net_profit'], True)}` / `{fmt_rp(r10['run_rate_6m'], True)}/bln` | "
            f"`-{r6['twrr_dd']:.1f}%` / `{fmt_rp(r6['worst_day_usd'], True)}` / `{mc6['sh_dd50']:.1f}%` | "
            f"`-{r10['twrr_dd']:.1f}%` / `{fmt_rp(r10['worst_day_usd'], True)}` / `{mc10['sh_dd50']:.1f}%` | {win} |"
        )

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"💰 UJI PERTUMBUHAN MODAL 730 HARI — K6 vs K10 ({SCAN_DAYS} HARI 1-MENIT)...")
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

    signals = extract_signals_eu(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms)
    print(f"  🎯 Total kandidat entry 1m P6 EU 07-12 UTC: {len(signals)}")

    report = build_report(signals, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
