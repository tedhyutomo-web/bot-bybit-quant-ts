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
# UJI TEROBOSAN ALPHA — BTC LEAD-LAG VETO + MAKER TIME-EXIT DI ATAS K10
# (730 HARI 1-MENIT KRONOLOGIS MURNI · ZERO LOOK-AHEAD)
# ==============================================================================
# Hipotesis:
#   BTCUSDT bergerak 10-60 detik lebih dulu sebelum altcoin P6 (ETH/SOL/XRP/
#   DOGE/BNB/AVAX). Jika tepat sebelum fill (candle 1m BTC yang SUDAH TUTUP
#   sebelum entry_ts) BTC sedang jatuh/lonjak tajam berlawanan arah entry,
#   veto transaksi tersebut untuk memangkas SL Lapis 3 & menurunkan MaxDD,
#   lalu uji apakah ruang DD yang terbuka memungkinkan $45/$55 Base lulus GO.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "8"))
FX_IDR = float(os.getenv("FX_IDR", "18495"))

P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BTC_SYMBOL = "BTCUSDT"
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

INIT_CAP = 60.0
HYBRID_SCALE_CAP = 3.0
WD_STEP_K10 = 4.0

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

# Matriks 12 Skenario BTC Lead-Lag Veto di atas K10:
# (label, alt_base_usd, veto_5m, veto_15m, shock_15m, adx_boost, maker_time_exit)
BTC_VETO_CONFIGS = [
    ("B0. Kontrol K10 ($35 · WD $4 · No BTC Veto)", 35.0, None, None, None, 1.0, False),
    ("B1. Kontrol K10 ($45 · WD $4 · No BTC Veto)", 45.0, None, None, None, 1.0, False),
    ("B2. Kontrol K10 ($55 · WD $4 · No BTC Veto)", 55.0, None, None, None, 1.0, False),
    ("B3. K10 $35 + BTC 5m Veto (0.30%)", 35.0, 0.0030, None, None, 1.0, False),
    ("B4. K10 $35 + BTC 5m Veto (0.45%)", 35.0, 0.0045, None, None, 1.0, False),
    ("B5. K10 $35 + BTC 15m Veto (0.50%)", 35.0, None, 0.0050, None, 1.0, False),
    ("B6. K10 $35 + BTC 15m Veto (0.75%)", 35.0, None, 0.0075, None, 1.0, False),
    ("B7. K10 $35 + BTC Shock Veto (|15m|>=0.80%)", 35.0, None, None, 0.0080, 1.0, False),
    ("B8. K10 $35 + BTC Combo (5m 0.35%/15m 0.60%) + Maker TE", 35.0, 0.0035, 0.0060, None, 1.0, True),
    ("B9. K10 $45 + BTC Combo (5m 0.35%/15m 0.60%)", 45.0, 0.0035, 0.0060, None, 1.0, False),
    ("B10. K10 $55 + BTC Combo (5m 0.35%/15m 0.60%)", 55.0, 0.0035, 0.0060, None, 1.0, False),
    ("B11. K10 $45 + BTC Combo + ADX<15(1.35x) + Maker TE", 45.0, 0.0035, 0.0060, None, 1.35, True),
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_ym(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m")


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
    h = {"Accept": "application/json", "User-Agent": "ApexF3BtcLeadLagVeto/1.0"}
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
    is_time_exit = True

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
            is_time_exit = False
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
                is_time_exit = False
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
        "is_time_exit": is_time_exit,
        "size_mult": tot_units,
        "real_fund_cost_pct": calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction),
    }


def calc_btc_lead_returns(btc_1m, entry_ts):
    """Hitung return BTCUSDT 5-menit & 15-menit STRICTLY dari candle 1-menit yang SUDAH TUTUP
    sebelum entry_ts (entry_ts - 60s ke belakang) -> 100% Zero Look-Ahead."""
    last_closed_ts = entry_ts - 60_000
    b_last = btc_1m.get(last_closed_ts)
    if not b_last:
        return None, None
    c_last = b_last[3]

    b_5m = btc_1m.get(entry_ts - 5 * 60_000)
    ret_5m = ((c_last - b_5m[0]) / b_5m[0]) if (b_5m and b_5m[0] > 0) else None

    b_15m = btc_1m.get(entry_ts - 15 * 60_000)
    ret_15m = ((c_last - b_15m[0]) / b_15m[0]) if (b_15m and b_15m[0] > 0) else None
    return ret_5m, ret_15m


def extract_signals_with_btc_lead(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms):
    cands_by_sym = {}
    all_blocks = []
    btc_windows = []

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
            btc_windows.append((sig_close_ms - 20 * 60_000, sig_close_ms + 32 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    for bs, be in merge_1m_windows(btc_windows):
        all_blocks.append((BTC_SYMBOL, bs, be))

    bars_1m_by_sym = {sym: {} for sym in list(features_by_sym.keys()) + [BTC_SYMBOL]}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit (P6 + BTCUSDT Lead-Lag, {MAX_WORKERS} worker)...")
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

    btc_1m = bars_1m_by_sym.get(BTC_SYMBOL, {})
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
            btc_r5, btc_r15 = calc_btc_lead_returns(btc_1m, entry_ts)

            merged.append({
                "sym": sym, "dir": direction, "entry_ts": entry_ts,
                "adx_4h": adx_val, "last_fund_rate": last_fr,
                "oi_chg_1h": oi_chg, "ret_1h": ret_1h,
                "btc_ret_5m": btc_r5, "btc_ret_15m": btc_r15,
                "out": out,
            })

    merged.sort(key=lambda x: (x["entry_ts"], x["sym"]))
    return merged


def is_btc_vetoed(sig, veto_5m, veto_15m, shock_15m):
    d = sig["dir"]
    r5 = sig["btc_ret_5m"]
    r15 = sig["btc_ret_15m"]
    if veto_5m is not None and r5 is not None:
        if (d == "LONG" and r5 <= -veto_5m) or (d == "SHORT" and r5 >= veto_5m):
            return True
    if veto_15m is not None and r15 is not None:
        if (d == "LONG" and r15 <= -veto_15m) or (d == "SHORT" and r15 >= veto_15m):
            return True
    if shock_15m is not None and r15 is not None:
        if abs(r15) >= shock_15m:
            return True
    return False


# ==============================================================================
# MESIN SIMULASI K10 + BTC LEAD-LAG VETO (KRONOLOGIS MURNI exit_ts <= ts)
# ==============================================================================
def run_sim_btc_veto(signals, specs, start_ms, end_ms,
                     alt_base_usd=35.0, veto_5m=None, veto_15m=None, shock_15m=None,
                     adx_boost=1.0, maker_time_exit=False,
                     fund_mult=1.0, slippage_taker=0.0002):
    eq, peak, max_dd, max_dd_usd, max_dd_peak = INIT_CAP, INIT_CAP, 0.0, 0.0, INIT_CAP
    base_cap = INIT_CAP
    vault = 0.0
    trades_log, ret_fracs = [], []
    day_pnl, day_start_eq = {}, {}
    month_stats = {}
    active_pos = []
    sym_busy_until = {}
    coin_loss_streak = {}
    vetoed_count = 0

    cur_loss_streak, max_loss_streak = 0, 0
    cur_loss_usd, max_loss_usd = 0.0, 0.0
    cur_loss_start_eq, max_loss_pct = INIT_CAP, 0.0
    cur_loss_start_dt, max_loss_period = "", "-"
    cur_sl_streak, max_sl_streak = 0, 0
    cur_sl_usd, max_sl_usd = 0.0, 0.0
    cur_sl_start_eq, max_sl_pct = INIT_CAP, 0.0

    def flush_closed_until(cur_ts):
        nonlocal eq, peak, max_dd, max_dd_usd, max_dd_peak, base_cap, vault
        nonlocal cur_loss_streak, max_loss_streak, cur_loss_usd, max_loss_usd
        nonlocal cur_loss_start_eq, max_loss_pct, cur_loss_start_dt, max_loss_period
        nonlocal cur_sl_streak, max_sl_streak, cur_sl_usd, max_sl_usd
        nonlocal cur_sl_start_eq, max_sl_pct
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

            ym = fmt_ym(pos["exit_ts"])
            if ym not in month_stats:
                month_stats[ym] = {"pnl": 0.0, "trd": 0, "win": 0, "wd": 0.0, "start_eq": eq_before, "end_eq": eq}
            ms = month_stats[ym]
            ms["pnl"] += pnl_usd
            ms["trd"] += 1
            if pnl_usd > 0.0:
                ms["win"] += 1

            if pnl_usd > 0.0:
                coin_loss_streak[pos["sym"]] = 0
                cur_loss_streak, cur_loss_usd, cur_loss_start_dt = 0, 0.0, ""
                cur_sl_streak, cur_sl_usd = 0, 0.0
            else:
                coin_loss_streak[pos["sym"]] = coin_loss_streak.get(pos["sym"], 0) + 1
                if cur_loss_streak == 0:
                    cur_loss_start_eq = eq_before
                    cur_loss_start_dt = dk
                cur_loss_streak += 1
                cur_loss_usd += pnl_usd
                cur_pct = (abs(cur_loss_usd) / cur_loss_start_eq * 100.0) if cur_loss_start_eq > 0 else 0.0
                if (cur_loss_streak > max_loss_streak) or (cur_loss_streak == max_loss_streak and abs(cur_loss_usd) > abs(max_loss_usd)):
                    max_loss_streak = cur_loss_streak
                    max_loss_usd = cur_loss_usd
                    max_loss_pct = cur_pct
                    max_loss_period = f"{cur_loss_start_dt} s/d {dk}"

                if pos.get("is_sl", False):
                    if cur_sl_streak == 0:
                        cur_sl_start_eq = eq_before
                    cur_sl_streak += 1
                    cur_sl_usd += pnl_usd
                    cur_sl_p = (abs(cur_sl_usd) / cur_sl_start_eq * 100.0) if cur_sl_start_eq > 0 else 0.0
                    if (cur_sl_streak > max_sl_streak) or (cur_sl_streak == max_sl_streak and abs(cur_sl_usd) > abs(max_sl_usd)):
                        max_sl_streak = cur_sl_streak
                        max_sl_usd = cur_sl_usd
                        max_sl_pct = cur_sl_p
                else:
                    cur_sl_streak, cur_sl_usd = 0, 0.0

            while eq >= (base_cap + WD_STEP_K10):
                half = WD_STEP_K10 * 0.5
                eq -= half
                vault += half
                base_cap += half
                ms["wd"] += half
                peak = min(peak, eq)

            ms["end_eq"] = eq
            peak = max(peak, eq)
            dd_pct = (peak - eq) / peak * 100.0
            if dd_pct > max_dd:
                max_dd = dd_pct
                max_dd_usd = peak - eq
                max_dd_peak = peak
            trades_log.append(pnl_usd)
        active_pos[:] = still_open

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue

        flush_closed_until(ts)
        if eq < 1.5:
            break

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

        # Filter BTC Lead-Lag Veto (100% closed 1m bars before entry_ts)
        if is_btc_vetoed(sig, veto_5m, veto_15m, shock_15m):
            vetoed_count += 1
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        cap_scale = min(HYBRID_SCALE_CAP, max(0.35, min(base_cap, eq) / INIT_CAP))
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

        if maker_time_exit and out["is_time_exit"]:
            fee_cost_pct = 2.0 * FEE_MAKER_SIDE
        else:
            fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * slippage_taker)

        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        raw_pnl = notional * (out["gross_pct"] - fee_cost_pct - eff_fc)

        active_pos.append({
            "sym": sym, "dir": direction, "exit_ts": out["exit_ts"], "raw_pnl": raw_pnl,
            "is_sl": (not out["is_time_exit"]) and (out["gross_pct"] < 0.0),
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

    worst_day_usd = min(day_pnl.values(), default=0.0)
    return {
        "tot": tot, "vetoed": vetoed_count, "wr": wr, "pf": pf,
        "max_dd": max_dd, "max_dd_usd": max_dd_usd, "max_dd_peak": max_dd_peak,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct, "worst_day_usd": worst_day_usd,
        "max_loss_streak": max_loss_streak, "max_loss_usd": max_loss_usd,
        "max_loss_pct": max_loss_pct, "max_loss_period": max_loss_period,
        "max_sl_streak": max_sl_streak, "max_sl_usd": max_sl_usd, "max_sl_pct": max_sl_pct,
        "month_stats": month_stats,
    }


def audit_vetoed_vs_passed(signals, specs, start_ms, end_ms, veto_5m=0.0035, veto_15m=0.0060):
    """Forensik kualitas trade yang diblokir BTC Combo Veto vs yang lolos (Fixed $35)."""
    buckets = {"BLOCKED": [], "PASSED": []}
    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        d = sig["dir"]
        if (sig["last_fund_rate"] if d == "LONG" else -sig["last_fund_rate"]) >= FUND_VETO_S4:
            continue
        if sig["oi_chg_1h"] is not None:
            if ((d == "LONG" and sig["ret_1h"] < 0 and sig["oi_chg_1h"] > OI_VETO_P2)
                    or (d == "SHORT" and sig["ret_1h"] > 0 and sig["oi_chg_1h"] > OI_VETO_P2)):
                continue
        o = sig["out"]
        sym = sig["sym"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = o["entry_px"]
        if sym in BLUECHIPS:
            bq = max(sp["min_qty"], round_step_floor(sp["min_qty"] * (35.0 / 25.0), sp["qty_step"]))
            if bq * px < sp["min_notional"]:
                bq = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            bq = max(sp["min_qty"], round_step_ceil(max(sp["min_notional"], 35.0) / px, sp["qty_step"]))
        notional = round_step_floor(bq * o["size_mult"], sp["qty_step"]) * px
        pnl = notional * (o["gross_pct"] - o["base_fee_rt"] - o["taker_sides"] * 0.0002 - o["real_fund_cost_pct"])
        key = "BLOCKED" if is_btc_vetoed(sig, veto_5m, veto_15m, None) else "PASSED"
        buckets[key].append(pnl)

    out = {}
    for k, arr in buckets.items():
        n = len(arr)
        w = sum(1 for x in arr if x > 0)
        gw = sum(x for x in arr if x > 0)
        gl = abs(sum(x for x in arr if x <= 0))
        out[k] = {
            "n": n, "wr": (w / n * 100.0) if n > 0 else 0.0,
            "pf": (gw / gl) if gl > 1e-9 else (9.9 if gw > 0 else 0.0),
            "net": sum(arr),
        }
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
    lbl, base_u, v5, v15, s15, adx_b, mte = cfg
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    kw = dict(alt_base_usd=base_u, veto_5m=v5, veto_15m=v15, shock_15m=s15,
              adx_boost=adx_b, maker_time_exit=mte, fund_mult=fund_mult, slippage_taker=slip)
    y1 = run_sim_btc_veto(signals, specs, start_ms, mid_ms, **kw)
    y2 = run_sim_btc_veto(signals, specs, mid_ms, end_ms, **kw)
    r = run_sim_btc_veto(signals, specs, start_ms, end_ms, **kw)

    r_pos, r_wdd = 0, 0.0
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim_btc_veto(signals, specs, rs, min(end_ms, rs + roll_win * day_ms), **kw)
        if rr["growth"] > 0:
            r_pos += 1
        r_wdd = max(r_wdd, rr["max_dd"])
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["max_dd"] <= 40.0
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if (both_pos and r["pf"] >= 1.10) else "❌ **NO-GO**")

    row = (
        f"| **{prefix}{lbl}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`{fmt_rp(r['avg_usd_mo'])}`) | "
        f"WD `${r['vault']:.0f}` + Cap `${r['base_cap']:.0f}` → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"`{r['tot']}` (`V:{r['vetoed']}`) | **{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, mc, is_go


def build_report(signals, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Skenario `K10` + BTC Lead-Lag Veto (`P6 · EU 07-12`, Modal `$60`) | Thn 1 / Thn 2 | Avg Profit/Bln (`Rp`) | "
        "WD + Modal Kerja → Total Wealth | Trd (`Veto`) | WR / PF / MaxDD | Worst Day | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🧲 UJI BTC LEAD-LAG VETO + MAKER TIME-EXIT DI ATAS `K10` ({SCAN_DAYS} HARI 1-MENIT KRONOLOGIS MURNI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Kurs:** `Rp {FX_IDR:,.0f}/USD` | **Settlement:** 100% `exit_ts <= ts`.",
        f"- **Zero Look-Ahead BTC:** Return BTC 5m & 15m HANYA membaca candle 1-menit `BTCUSDT` yang sudah tutup sebelum `entry_ts` (`entry_ts - 60s`).",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Funding Riil Bybit + Slip `0.02%`) — 12 Skenario",
        hdr, sep,
    ]

    s1_map = {}
    for cfg in BTC_VETO_CONFIGS:
        row, r, mc, ok = eval_row(cfg, signals, specs, start_ms, mid_ms, end_ms, 1.0, 0.0002)
        lines.append(row)
        s1_map[cfg[0]] = (r, mc, ok)

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip `0.05%`) — Seluruh 12 Skenario",
        hdr, sep,
    ])
    s2_map = {}
    for cfg in BTC_VETO_CONFIGS:
        row2, r2, mc2, ok2 = eval_row(cfg, signals, specs, start_ms, mid_ms, end_ms, 2.0, 0.0005, prefix="[S2] ")
        lines.append(row2)
        s2_map[cfg[0]] = (r2, mc2, ok2)

    # BAGIAN 3: Forensik Trade Diblokir vs Lolos (BTC Combo 5m 0.35% / 15m 0.60%)
    aud = audit_vetoed_vs_passed(signals, specs, start_ms, end_ms, 0.0035, 0.0060)
    lines.extend([
        "",
        "### 🔬 BAGIAN 3: Forensik Kualitas Trade yang Diblokir BTC Veto (`5m 0.35% / 15m 0.60%`, Fixed `$35`)",
        "| Kelompok Sinyal | Jumlah Trade | Win Rate | Profit Factor | Total Net USD (2 Thn) | Kesimpulan |",
        "| :--- | :---: | :---: | :---: | :---: | :--- |",
        f"| **Diblokir BTC Veto** | `{aud['BLOCKED']['n']}` | `{aud['BLOCKED']['wr']:.1f}%` | **{aud['BLOCKED']['pf']:.2f}** | `${aud['BLOCKED']['net']:+.2f}` | {'✅ Berhasil blokir racun!' if aud['BLOCKED']['net'] < 0 else '⚠️ Ikut memblokir profit'} |",
        f"| **Lolos BTC Veto** | `{aud['PASSED']['n']}` | `{aud['PASSED']['wr']:.1f}%` | **{aud['PASSED']['pf']:.2f}** | `${aud['PASSED']['net']:+.2f}` | Sinyal bersih |",
    ])

    # BAGIAN 4: Rekap Pemenang GO S1 & S2
    winners = []
    for cfg in BTC_VETO_CONFIGS:
        lbl = cfg[0]
        if s1_map[lbl][2] and s2_map[lbl][2]:
            r1, mc1, _ = s1_map[lbl]
            r2, mc2, _ = s2_map[lbl]
            winners.append((r2["avg_usd_mo"], lbl, r1, r2, mc1, mc2))
    winners.sort(reverse=True)

    lines.extend(["", "### 🏆 BAGIAN 4: Rekap Kandidat Lulus `✅ GO` di S1 & S2 (Diurutkan Profit Stress S2)"])
    for _, lbl, r1, r2, mc1, mc2 in winners:
        lines.append(
            f"- ✅ **`{lbl}`** → S1 `${r1['avg_usd_mo']:+.2f}/bln` ({fmt_rp(r1['avg_usd_mo'])}, `PF {r1['pf']:.2f}`, `MaxDD -{r1['max_dd']:.1f}%`, `MaxLossStreak {r1['max_loss_streak']}x`, `MC {mc1['sh_dd50']:.1f}%`) | "
            f"S2 `${r2['avg_usd_mo']:+.2f}/bln` ({fmt_rp(r2['avg_usd_mo'])}, `PF {r2['pf']:.2f}`, `MaxDD -{r2['max_dd']:.1f}%`, `MaxLossStreak {r2['max_loss_streak']}x`, `MC {mc2['sh_dd50']:.1f}%`)"
        )

    # BAGIAN 5: Audit Pasti SL Beruntun Terburuk & Kerugian Dolar (B0 vs B6, S1 & S2)
    def pctile(vals, p):
        if not vals:
            return 0.0
        sv = sorted(vals)
        idx = max(0, min(len(sv) - 1, int(round((len(sv) - 1) * p))))
        return sv[idx]

    def list_months(s_ms, e_ms):
        cur = datetime.fromtimestamp(s_ms / 1000.0, tz=timezone.utc)
        end_dt = datetime.fromtimestamp(e_ms / 1000.0, tz=timezone.utc)
        y, m = cur.year, cur.month
        out_m = []
        while (y, m) <= (end_dt.year, end_dt.month):
            out_m.append(f"{y:04d}-{m:02d}")
            m += 1
            if m > 12:
                m = 1
                y += 1
        return out_m

    focus_labels = [
        ("K10 Murni (B0)", BTC_VETO_CONFIGS[0][0]),
        ("K10 + B6 (BTC 15m 0.75%)", BTC_VETO_CONFIGS[6][0]),
    ]

    lines.extend([
        "",
        "### 📉 BAGIAN 5: Audit Pasti SL/Rugi Beruntun Terburuk (`Max Consecutive Losses` — Kronologis Murni)",
        "| Skenario & Mode | Rugi Beruntun Terburuk (Semua Loss) | Total Rugi Streak (`$` / `%`) | Periode Streak | SL Penuh Beruntun | MaxDD Puncak (`%` / `$`) | Worst Day (`%` / `$`) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for short_name, full_lbl in focus_labels:
        for mode_lbl, mp in [("S1 Realistis", s1_map), ("S2 Stress", s2_map)]:
            rr = mp[full_lbl][0]
            lines.append(
                f"| **{short_name} · {mode_lbl}** | **`{rr['max_loss_streak']}x`** | "
                f"`${rr['max_loss_usd']:+.2f}` ({fmt_rp(rr['max_loss_usd'])}) / `-{rr['max_loss_pct']:.1f}%` | "
                f"`{rr['max_loss_period']}` | `{rr['max_sl_streak']}x` (`${rr['max_sl_usd']:+.2f}`) | "
                f"`-{rr['max_dd']:.1f}%` (`-${rr['max_dd_usd']:.2f}` dr `${rr['max_dd_peak']:.0f}`) | "
                f"`{rr['worst_day_pct']:+.1f}%` (`${rr['worst_day_usd']:+.2f}`) |"
            )

    # BAGIAN 6: Distribusi Bulanan 3 Bulan Pertama (Historis M1-M3 + Rolling Start Kapan Saja)
    all_yms = list_months(start_ms, end_ms)
    first3 = all_yms[:3]
    lines.extend([
        "",
        "### 📅 BAGIAN 6A: Realisasi 3 Bulan Pertama Historis (Modal Awal `$60`, Tanpa Top-Up)",
        "| Skenario & Mode | Bulan 1 (`" + (first3[0] if len(first3) > 0 else "-") + "`) | Bulan 2 (`" + (first3[1] if len(first3) > 1 else "-") + "`) | Bulan 3 (`" + (first3[2] if len(first3) > 2 else "-") + "`) | Total 3 Bln Pertama | Rata-Rata/Bln (3 Bln) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for short_name, full_lbl in focus_labels:
        for mode_lbl, mp in [("S1 Realistis", s1_map), ("S2 Stress", s2_map)]:
            ms_map = mp[full_lbl][0]["month_stats"]
            cells = []
            tot3 = 0.0
            for ym in first3:
                m = ms_map.get(ym, {"pnl": 0.0, "trd": 0, "win": 0, "wd": 0.0})
                tot3 += m["pnl"]
                wr_m = (m["win"] / m["trd"] * 100.0) if m["trd"] > 0 else 0.0
                cells.append(f"`${m['pnl']:+.2f}` ({fmt_rp(m['pnl'])}, `{m['trd']}t/{wr_m:.0f}%`)")
            while len(cells) < 3:
                cells.append("-")
            avg3 = tot3 / max(1, len(first3))
            lines.append(
                f"| **{short_name} · {mode_lbl}** | {cells[0]} | {cells[1]} | {cells[2]} | "
                f"**`${tot3:+.2f}`** ({fmt_rp(tot3)}) | **`${avg3:+.2f}/bln`** ({fmt_rp(avg3)}) |"
            )

    lines.extend([
        "",
        "### 🎲 BAGIAN 6B: Distribusi 'Mulai di Bulan Mana Saja' — Rata-Rata Profit/Bln Selama 3 Bulan Pertama",
        "*(Menghitung seluruh blok 3-bulanan bergeser sepanjang 730 hari dengan modal awal `$60` untuk melihat skenario terburuk, normal, hingga terbaik jika Anda mulai hari ini.)*",
        "| Skenario & Mode | Blok 3-Bln Profit | Terburuk (Min/Bln) | Konservatif (P25/Bln) | Normal (Median/Bln) | Terbaik (Max/Bln) | Avg Trade/Hari Kerja |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    workdays = max(1.0, SCAN_DAYS * (5.0 / 7.0))
    for short_name, full_lbl in focus_labels:
        cfg_obj = BTC_VETO_CONFIGS[0] if short_name.startswith("K10 Murni") else BTC_VETO_CONFIGS[6]
        _, base_u, v5, v15, s15, adx_b, mte = cfg_obj
        for mode_lbl, f_mult, slp in [("S1 Realistis", 1.0, 0.0002), ("S2 Stress", 2.0, 0.0005)]:
            kw = dict(alt_base_usd=base_u, veto_5m=v5, veto_15m=v15, shock_15m=s15,
                      adx_boost=adx_b, maker_time_exit=mte, fund_mult=f_mult, slippage_taker=slp)
            day_ms = 86_400_000
            win_90 = 90 * day_ms
            step_30 = 30 * day_ms
            roll3_avg_mo = []
            cur_s = start_ms
            while cur_s + win_90 <= end_ms:
                rr3 = run_sim_btc_veto(signals, specs, cur_s, cur_s + win_90, **kw)
                roll3_avg_mo.append((rr3["wealth"] - INIT_CAP) / 3.0)
                cur_s += step_30
            pos_cnt = sum(1 for x in roll3_avg_mo if x > 0)
            tot_blk = len(roll3_avg_mo)
            full_r = (s1_map if mode_lbl.startswith("S1") else s2_map)[full_lbl][0]
            trd_day = full_r["tot"] / workdays
            lines.append(
                f"| **{short_name} · {mode_lbl}** | `{pos_cnt}/{tot_blk}` (`{pos_cnt/max(1,tot_blk)*100:.0f}%`) | "
                f"`${min(roll3_avg_mo, default=0.0):+.2f}/bln` ({fmt_rp(min(roll3_avg_mo, default=0.0))}) | "
                f"`${pctile(roll3_avg_mo, 0.25):+.2f}/bln` ({fmt_rp(pctile(roll3_avg_mo, 0.25))}) | "
                f"**`${pctile(roll3_avg_mo, 0.50):+.2f}/bln`** ({fmt_rp(pctile(roll3_avg_mo, 0.50))}) | "
                f"`${max(roll3_avg_mo, default=0.0):+.2f}/bln` ({fmt_rp(max(roll3_avg_mo, default=0.0))}) | "
                f"`{trd_day:.2f} trd/hari` |"
            )

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🧲 UJI BTC LEAD-LAG VETO DI ATAS K10 ({SCAN_DAYS} HARI 1-MENIT)...")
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

    signals = extract_signals_with_btc_lead(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms)
    print(f"  🎯 Total kandidat entry 1m P6 EU 07-12 UTC (+BTC Lead-Lag): {len(signals)}")

    report = build_report(signals, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
