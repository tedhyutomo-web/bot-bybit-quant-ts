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
# UJI 1-MENIT 730 HARI — SENSITIVITAS SLIPPAGE & BATAS LIKUIDITAS (RP 50JT - 200JT)
# ==============================================================================
# Menguji daya tahan juara final F3 COMBO B5 + S4 + P2 saat modal kerja diteruskan
# ke Tahun ke-3 dan Tahun ke-4 (Rp 50jt / $2.703 s/d Rp 100jt / $5.407 & plafon
# Rp 200jt / $10.814, kurs live Rp 18.495/USD):
#
#   1. Dynamic Square-Root Market Impact pada menit riil SL/Time-Exit:
#        impact_pct = 0.25 * range_1m_pct * sqrt(notional / turnover_1m_usd)
#      menggunakan turnover USD 1-menit riil dari Bybit V5 (/v5/market/kline r[6]).
#   2. Progressive Taker Slippage Sweep (0.02% s/d 0.50%) untuk mencari titik
#      patah (breaking point) di mana PF turun < 1.15 atau < 1.00.
#   3. Simulasi Maker Queue / Partial-Fill Haircut (90%, 85%, 80%) saat order
#      Post-Only membesar ke $2.2K - $6.8K per layer.
#   4. Audit Orderbook L2 Live Bybit (/v5/market/orderbook?limit=50) + P10
#      Turnover 1-menit tiap koin P6 untuk menentukan kapasitas maksimum per koin.
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "6"))

USD_IDR = float(os.getenv("USD_IDR", "18495"))
CAP_50M_USD = 50_000_000.0 / USD_IDR     # ~$2,703.43
CAP_75M_USD = 75_000_000.0 / USD_IDR     # ~$4,055.15
CAP_100M_USD = 100_000_000.0 / USD_IDR   # ~$5,406.87
CAP_200M_USD = 200_000_000.0 / USD_IDR   # ~$10,813.73

P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

REF_INIT_CAP = 60.0
MAX_SLOTS = 4
ALT_BASE_USD = 25.0

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

# Parameter Final B5 + S4 + P2
ADX_4H_MAX = 25.0
RSI_LONG = 38.0
RSI_SHORT = 62.0
STEP2 = 0.008
STEP3 = 0.016
TP_L1_PCT = 0.012
TP_AVG_PCT = 0.0065
FUND_VETO_S4 = 0.0005
OI_VETO_P2 = 0.008
OI_FLUSH_THRESH = -0.015

# Matriks 10 Skenario Skala & Likuiditas (100% WD bulanan untuk mengukur arus kas bersih):
# (label, start_cap_usd, base_slip_taker, use_dyn_impact, maker_fill_rate, risk_mult, fund_mult)
SCALE_SCENARIOS = [
    ("L0. Rp 50jt ($2.703) · Ideal (Slip 0.02%)", CAP_50M_USD, 0.0002, False, 1.00, 1.00, 1.0),
    ("L1. Rp 50jt ($2.703) · Realistis Y3 (Slip 0.05% + DynImpact)", CAP_50M_USD, 0.0005, True, 0.95, 1.00, 1.0),
    ("L2. Rp 50jt ($2.703) · Stress Y3 (Slip 0.10% + Impact + Fill 90%)", CAP_50M_USD, 0.0010, True, 0.90, 1.00, 2.0),
    ("L3. Rp 75jt ($4.055) · Realistis Y3.5 (Slip 0.05% + DynImpact)", CAP_75M_USD, 0.0005, True, 0.95, 1.00, 1.0),
    ("L4. Rp 100jt ($5.407) · Realistis Y4 (Slip 0.05% + DynImpact)", CAP_100M_USD, 0.0005, True, 0.92, 1.00, 1.0),
    ("L5. Rp 100jt ($5.407) · Stress Y4 (Slip 0.10% + Impact + Fill 90%)", CAP_100M_USD, 0.0010, True, 0.90, 1.00, 2.0),
    ("L6. Rp 100jt ($5.407) · Heavy Stress (Slip 0.15% + Impact + Fill 85%)", CAP_100M_USD, 0.0015, True, 0.85, 1.00, 2.0),
    ("L7. Rp 100jt ($5.407) · Extreme Stress (Slip 0.25% + Impact + Fill 80%)", CAP_100M_USD, 0.0025, True, 0.80, 1.00, 2.0),
    ("L8. Rp 200jt ($10.814) · Plafon Uji (Slip 0.10% + Impact + Fill 85%)", CAP_200M_USD, 0.0010, True, 0.85, 1.00, 2.0),
    ("L9. Rp 100jt ($5.407) · Safe De-Risk 0.75x Lot (Slip 0.10% + Impact)", CAP_100M_USD, 0.0010, True, 0.92, 0.75, 2.0),
]

SLIP_SWEEP = [0.0002, 0.0005, 0.0010, 0.0015, 0.0020, 0.0030, 0.0040, 0.0050]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_rp(usd_val):
    rp = usd_val * USD_IDR
    sign = "-" if rp < 0 else ""
    a = abs(rp)
    if a >= 1_000_000:
        return f"{sign}Rp{a / 1_000_000:.2f}jt"
    return f"{sign}Rp{a / 1_000:.0f}rb"


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3P2LiqScale1m/1.0"}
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


def fetch_live_orderbook_depth(symbol):
    """Audit kedalaman orderbook L2 live Bybit V5 (limit 50) dalam ±0.05% dan ±0.10% dari mid."""
    res = api_get("/v5/market/orderbook", {"category": "linear", "symbol": symbol, "limit": 50})
    bids = [(float(p), float(q)) for p, q in res.get("b", [])]
    asks = [(float(p), float(q)) for p, q in res.get("a", [])]
    if not bids or not asks:
        return {"mid": 0.0, "d05": 0.0, "d10": 0.0, "spread_bp": 0.0}
    best_b, best_a = bids[0][0], asks[0][0]
    mid = (best_b + best_a) / 2.0
    spread_bp = ((best_a - best_b) / mid * 10_000.0) if mid > 0 else 0.0

    def side_depth(levels, pct, is_bid):
        tot = 0.0
        for p, q in levels:
            dist = ((mid - p) / mid) if is_bid else ((p - mid) / mid)
            if dist <= pct:
                tot += p * q
        return tot

    d05 = min(side_depth(bids, 0.0005, True), side_depth(asks, 0.0005, False))
    d10 = min(side_depth(bids, 0.0010, True), side_depth(asks, 0.0010, False))
    return {"mid": mid, "d05": d05, "d10": d10, "spread_bp": spread_bp}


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
        time.sleep(0.025)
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
        time.sleep(0.025)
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
        time.sleep(0.025)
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
        time.sleep(0.025)
    rows = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_1m_block(symbol, block_start_ms, block_end_ms):
    """Tarik bar 1-menit termasuk turnover USD (r[6]) untuk model market impact riil."""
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
            turn_usd = float(r[6]) if len(r) > 6 else 0.0
            bars[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]), turn_usd)
    time.sleep(0.03)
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


def is_liquid_session(ts_ms):
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    return (dt.weekday() < 5) and (7 <= dt.hour < 16)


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


def simulate_m5_1m_with_liq(entry_ts, p1, direction, bars_1m, fund_series, layer_mults):
    """Simulasi 1-menit kronologis sekaligus merekam turnover USD & range 1m saat exit."""
    is_long = (direction == "LONG")
    layer_pxs = [
        p1,
        p1 * (1.0 - STEP2) if is_long else p1 * (1.0 + STEP2),
        p1 * (1.0 - STEP3) if is_long else p1 * (1.0 + STEP3),
    ]
    sl_px = layer_pxs[-1] * (1.0 - 0.015) if is_long else layer_pxs[-1] * (1.0 + 0.015)

    filled_layers = 1
    tot_units = layer_mults[0]
    tot_cost = layer_mults[0] * p1
    max_hold_min = 480
    exit_ts = entry_ts + max_hold_min * 60_000
    last_close = p1
    exit_px = p1
    exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
    exit_turn_usd = 100_000.0
    exit_range_pct = 0.002

    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl, turn_usd = bar
        last_close = cl
        b_range = (hi - lo) / max(cl, 1e-9)
        if turn_usd > 0:
            exit_turn_usd = turn_usd
            exit_range_pct = max(0.0005, b_range)

        if (lo <= sl_px) if is_long else (hi >= sl_px):
            while filled_layers < len(layer_mults):
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
            break

        added_this_min = False
        while filled_layers < len(layer_mults):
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
        "exit_turn_usd": max(1_000.0, exit_turn_usd),
        "exit_range_pct": exit_range_pct,
    }


def extract_p2_signals_and_vol(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms):
    cands_by_sym = {}
    all_blocks = []
    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h, ret1h = f["bias_1h"], f["adx_4h"], f["ret_1h"]
        cands, wins = [], []
        for i in range(120, len(t) - 40):
            if t[i] < start_ms - 86_400_000 or t[i] > end_ms:
                continue
            if not is_liquid_session(t[i]) or rsi14[i] is None or atr14[i] is None:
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
            cands.append((sig_close_ms, c[i], atr14[i], direction, ret1h[i]))
            wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit + turnover USD ({MAX_WORKERS} worker)...")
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

    # Statistik turnover 1-menit per koin
    vol_stats = {}
    for sym, bmap in bars_1m_by_sym.items():
        turns = sorted(v[4] for v in bmap.values() if v[4] > 0)
        if turns:
            vol_stats[sym] = {
                "p10": turns[int(len(turns) * 0.10)],
                "med": turns[len(turns) // 2],
            }
        else:
            vol_stats[sym] = {"p10": 0.0, "med": 0.0}

    merged = []
    for sym, cands in cands_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
        oiser = oi_by_sym.get(sym, {"ts": [], "oi": []})
        lsser = ls_by_sym.get(sym, {"ts": [], "buy": []})

        for sig_close_ms, c15_val, atr15_val, direction, ret_1h in cands:
            is_long = (direction == "LONG")
            limit_px = (c15_val - 0.12 * atr15_val) if is_long else (c15_val + 0.12 * atr15_val)
            entry_ts, p1 = None, None
            for m in range(30):
                ts = sig_close_ms + m * 60_000
                bar = b1m.get(ts)
                if not bar:
                    continue
                op, hi, lo, cl, _ = bar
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

            paying_rate = last_fr if is_long else -last_fr
            if paying_rate >= FUND_VETO_S4:
                continue
            if oi_chg is not None:
                if (is_long and ret_1h < 0 and oi_chg > OI_VETO_P2) or ((not is_long) and ret_1h > 0 and oi_chg > OI_VETO_P2):
                    continue

            is_oi_flush = False
            if oi_chg is not None and oi_chg <= OI_FLUSH_THRESH:
                if ls_chg is None or (is_long and ls_chg <= 0.0) or ((not is_long) and ls_chg >= 0.0):
                    is_oi_flush = True

            mults = [1.25, 2.0, 2.75] if is_oi_flush else [1.0, 2.0, 3.0]
            out = simulate_m5_1m_with_liq(entry_ts, p1, direction, b1m, fser, mults)
            merged.append({"sym": sym, "dir": direction, "entry_ts": entry_ts, "out": out})

    merged.sort(key=lambda x: (x["entry_ts"], x["sym"]))
    return merged, vol_stats


def calc_dynamic_impact_pct(notional_usd, turn_1m_usd, range_1m_pct):
    """Square-root market impact model: k * sigma_1m * sqrt(Q / V_1m), cap 1.5%."""
    part = max(0.0, notional_usd / max(1_000.0, turn_1m_usd))
    return min(0.015, 0.25 * range_1m_pct * math.sqrt(part))


def run_liq_sim(signals, specs, start_ms, end_ms,
                start_cap_usd=CAP_100M_USD, base_slip_taker=0.0005,
                use_dyn_impact=True, maker_fill_rate=1.0,
                risk_mult=1.0, fund_mult=1.0):
    """
    Simulasi modal kerja tetap (100% WD bulanan) pada skala besar (Rp 50jt - Rp 200jt)
    untuk mengukur dampak slippage, market impact riil, dan maker queue partial-fill.
    """
    eq = start_cap_usd
    base_cap = start_cap_usd
    wd_step = max(10.0, start_cap_usd * 0.05)  # Sweep profit per 5% dari modal kerja
    vault = 0.0

    nav, nav_peak, twrr_max_dd = 1.0, 1.0, 0.0
    trades_log, ret_fracs = [], []
    day_pnl, day_start_eq = {}, {}
    active_pos = []
    sym_busy_until = {}
    impact_bps_list = []

    rng_fill = random.Random(101)

    for sig in signals:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < start_cap_usd * 0.05:
            break

        sym = sig["sym"]
        if sym_busy_until.get(sym, 0) > ts:
            continue

        active_pos = [ex for ex in active_pos if ex > ts]
        if len(active_pos) >= MAX_SLOTS:
            continue

        # Simulasi Maker Queue Miss (hanya terjadi saat order Post-Only sangat besar)
        if maker_fill_rate < 1.0 and rng_fill.random() > maker_fill_rate:
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        scale = max(1.0, (base_cap / REF_INIT_CAP) * risk_mult)
        out = sig["out"]
        sp = specs.get(sym, {"min_qty": 0.001, "qty_step": 0.001, "min_notional": MIN_ORDER_USD, "max_lev": 50})
        px = out["entry_px"]
        if sym in BLUECHIPS:
            base_qty = max(sp["min_qty"], round_step_floor(sp["min_qty"] * scale, sp["qty_step"]))
            if base_qty * px < sp["min_notional"]:
                base_qty = max(sp["min_qty"], round_step_ceil(sp["min_notional"] / px, sp["qty_step"]))
        else:
            target_notional = max(sp["min_notional"], ALT_BASE_USD * scale)
            base_qty = max(sp["min_qty"], round_step_ceil(target_notional / px, sp["qty_step"]))

        total_qty = round_step_floor(base_qty * out["size_mult"], sp["qty_step"])
        notional = total_qty * px
        eff_lev = min(LEVERAGE_F3, sp["max_lev"])
        if notional / float(eff_lev) > eq * 0.85:
            continue

        dyn_imp = 0.0
        if use_dyn_impact and out["taker_sides"] > 0:
            dyn_imp = calc_dynamic_impact_pct(notional, out["exit_turn_usd"], out["exit_range_pct"])
            impact_bps_list.append(dyn_imp * 10_000.0)

        eff_slip = base_slip_taker + dyn_imp
        fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * eff_slip)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc

        raw_pnl = (notional * out["gross_pct"]) - (notional * fee_cost_pct) - (notional * eff_fc)
        pnl_usd = max(-eq * 0.95, raw_pnl)

        eq_before = max(0.01, eq)
        ret_f = max(-0.95, pnl_usd / eq_before)
        eq = max(0.01, eq + pnl_usd)

        nav = max(1e-6, nav * (1.0 + ret_f))
        nav_peak = max(nav_peak, nav)
        twrr_max_dd = max(twrr_max_dd, (nav_peak - nav) / nav_peak * 100.0)

        ret_fracs.append(ret_f)
        day_pnl[day_key] += pnl_usd
        active_pos.append(out["exit_ts"])
        sym_busy_until[sym] = out["exit_ts"]

        while eq >= (base_cap + wd_step):
            eq -= wd_step
            vault += wd_step

        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)

    net_profit = (eq + vault) - start_cap_usd
    months = max(1.0, (end_ms - start_ms) / (30.4375 * 86_400_000.0))
    avg_mo = net_profit / months
    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)
    worst_day_usd = min(day_pnl.values(), default=0.0)
    avg_imp_bp = (sum(impact_bps_list) / len(impact_bps_list)) if impact_bps_list else 0.0

    return {
        "tot": tot, "wr": wr, "pf": pf, "twrr_dd": twrr_max_dd,
        "net_profit": net_profit, "avg_mo": avg_mo,
        "roi_yr": (net_profit / start_cap_usd * 100.0) / max(0.5, months / 12.0),
        "worst_day_pct": worst_day_pct, "worst_day_usd": worst_day_usd,
        "avg_imp_bp": avg_imp_bp, "ret_fracs": ret_fracs,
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
            eq = max(1e-6, eq * (1.0 + r))
            if eq > pk:
                pk = eq
            mdd = max(mdd, (pk - eq) / pk * 100.0)
        sh_dds.append(mdd)
    k_half = max(1, len(ret_fracs) // 2)
    bt_pos = 0
    for _ in range(n_runs):
        eq = 1.0
        for r in rng.choices(ret_fracs, k=k_half):
            eq = max(1e-6, eq * (1.0 + r))
        if eq > 1.0:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
    }


def eval_scale_row(label, signals, specs, start_ms, mid_ms, end_ms,
                   cap_usd, slip, dyn_imp, fill_r, r_mult, f_mult):
    y1 = run_liq_sim(signals, specs, start_ms, mid_ms, cap_usd, slip, dyn_imp, fill_r, r_mult, f_mult)
    y2 = run_liq_sim(signals, specs, mid_ms, end_ms, cap_usd, slip, dyn_imp, fill_r, r_mult, f_mult)
    r = run_liq_sim(signals, specs, start_ms, end_ms, cap_usd, slip, dyn_imp, fill_r, r_mult, f_mult)
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["net_profit"] > 0 and y2["net_profit"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["twrr_dd"] <= 35.0
    verdict = "✅ **GO**" if is_go else ("⚠️ **BATAS**" if (both_pos and r["pf"] >= 1.08) else "❌ **NO-GO**")

    return (
        f"| **{label}** | **`${r['avg_mo']:+.2f}/bln`** (`{fmt_rp(r['avg_mo'])}`) | "
        f"`${r['net_profit']:+.0f}` (`{fmt_rp(r['net_profit'])}`) | `{r['roi_yr']:+.1f}%/thn` | "
        f"`{r['tot']}` (`+{r['avg_imp_bp']:.1f}bp`) | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['twrr_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` (`{fmt_rp(r['worst_day_usd'])}`) | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    print(f"🏦 UJI LIKUIDITAS & SLIPPAGE SKALA RP 50JT - RP 200JT (F3 B5+S4+P2 | Kurs Rp {USD_IDR:,.0f}/USD)...")
    specs = fetch_specs(P6_SYMBOLS)

    features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, ob_live = {}, {}, {}, {}, {}
    for idx, sym in enumerate(P6_SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m, Funding, OI 1H, LS Ratio & Live L2 Book [{idx}/{len(P6_SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl)
        funding_by_sym[sym] = fetch_funding_history(sym, start_ms, end_ms)
        oi_by_sym[sym] = fetch_open_interest_1h(sym, warmup_start_ms, end_ms)
        ls_by_sym[sym] = fetch_account_ratio_1h(sym, warmup_start_ms, end_ms)
        ob_live[sym] = fetch_live_orderbook_depth(sym)

    signals, vol_stats = extract_p2_signals_and_vol(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms)
    print(f"  🎯 Total kandidat valid B5+S4+P2: {len(signals)}")

    hdr = (
        "| Skenario Skala Modal & Friksi Eksekusi (`B5+S4+P2`) | Avg Profit/Bln (`USD / Rp`) | "
        "Net Profit 2 Thn | ROI/Thn | Trd (`Avg DynImp`) | WR / PF / TWRR MaxDD | "
        "Worst Day (`% / Rp`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🏦 UJI SENSITIVITAS SLIPPAGE & BATAS LIKUIDITAS SKALA RP 50JT – RP 200JT (`B5+S4+P2`)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Kurs:** `Rp {USD_IDR:,.0f}/USD` (`Rp50jt = ${CAP_50M_USD:,.0f}` · `Rp100jt = ${CAP_100M_USD:,.0f}` · `Rp200jt = ${CAP_200M_USD:,.0f}`)",
        "- **Model Impact:** `DynImp` menghitung *square-root market impact* pada menit riil SL/Time-Exit memakai *turnover USD 1-menit* asli Bybit V5.",
        "",
        "### 💎 BAGIAN 1: Matriks Ketahanan Skala Modal Tahun ke-3 & ke-4 (10 Skenario)",
        hdr, sep,
    ]

    for lbl, cap_u, slp, dimp, fr, rm, fm in SCALE_SCENARIOS:
        lines.append(eval_scale_row(lbl, signals, specs, start_ms, mid_ms, end_ms, cap_u, slp, dimp, fr, rm, fm))

    lines.extend([
        "",
        "### 📉 BAGIAN 2: Titik Patah (*Breaking Point*) Slippage Taker pada Modal Rp 100jt (`$5.407`, +DynImpact +Fill 92%)",
        "| Slippage Taker Dasar | Avg Profit/Bln (`Rp`) | Net Profit 2 Thn (`Rp`) | PF | TWRR MaxDD | MC `DD>=50%` | Status |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for slp in SLIP_SWEEP:
        r = run_liq_sim(signals, specs, start_ms, end_ms, CAP_100M_USD, slp, True, 0.92, 1.0, 1.0)
        mc = run_mc(r["ret_fracs"], MC_RUNS)
        st = "✅ **GO**" if (r["pf"] >= 1.15 and mc["sh_dd50"] < 5.0) else ("⚠️ **BATAS**" if r["pf"] >= 1.05 else "❌ **PATAH**")
        lines.append(
            f"| **`{slp*100:.2f}%`** | `${r['avg_mo']:+.2f}` (`{fmt_rp(r['avg_mo'])}`) | "
            f"`${r['net_profit']:+.0f}` (`{fmt_rp(r['net_profit'])}`) | **{r['pf']:.2f}** | "
            f"`-{r['twrr_dd']:.1f}%` | `{mc['sh_dd50']:.1f}%` | {st} |"
        )

    # BAGIAN 3: Audit Orderbook L2 Live & Volume 1m Riil per Koin pada Skala Rp 100jt
    max_alt_l3_100m = (CAP_100M_USD / REF_INIT_CAP) * ALT_BASE_USD * 6.0  # ~$13,517 max L1+L2+L3
    lines.extend([
        "",
        f"### 📊 BAGIAN 3: Audit Kapasitas Likuiditas `P6` pada Modal Rp 100jt (Max Posisi L3 Alt ≈ `${max_alt_l3_100m:,.0f}`/slot)",
        "| Koin | Spread Live | Depth L2 `±0.05%` | Depth L2 `±0.10%` | P10 Turnover 1m | Median Turnover 1m | Rasio Max L3 vs P10 1m | Status Kapasitas Rp 100jt |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for sym in P6_SYMBOLS:
        ob = ob_live.get(sym, {"d05": 0.0, "d10": 0.0, "spread_bp": 0.0})
        vs = vol_stats.get(sym, {"p10": 0.0, "med": 0.0})
        sp = specs.get(sym, {"min_qty": 0.01})
        # Estimasi posisi L3 riil pada Rp 100jt
        if sym in BLUECHIPS:
            max_pos = max(1000.0, (CAP_100M_USD / REF_INIT_CAP) * sp["min_qty"] * max(1.0, ob["mid"]) * 6.0)
        else:
            max_pos = max_alt_l3_100m
        ratio_p10 = (max_pos / vs["p10"] * 100.0) if vs["p10"] > 0 else 999.0
        if ratio_p10 <= 15.0 and ob["d10"] >= max_pos * 2.0:
            cap_st = "✅ **SANGAT AMAN**"
        elif ratio_p10 <= 35.0 and ob["d10"] >= max_pos:
            cap_st = "⚠️ **AMAN (PANTAU)**"
        else:
            cap_st = "🚨 **TIPIS (POTONG LOT)**"
        lines.append(
            f"| **{sym}** | `{ob['spread_bp']:.2f}bp` | `${ob['d05']:,.0f}` | `${ob['d10']:,.0f}` | "
            f"`${vs['p10']:,.0f}/m` | `${vs['med']:,.0f}/m` | `{ratio_p10:.1f}%` | {cap_st} |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
