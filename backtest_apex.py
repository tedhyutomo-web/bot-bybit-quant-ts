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
# UJI 1-MENIT 730 HARI — B5 + S4: UPGRADE LAPIS 4 (OI FLUSH, L1 RUNNER, RESIDUAL)
# ==============================================================================
# Menguji 3 upgrade alpha gratis dari REST API Publik Bybit V5 di atas juara
# B5 + S4 (P6, $60, 4 Slot, Alt $25, ADX 4H <= 25, Sesi 07:00-16:00 UTC,
# Exit 8J, Hybrid Auto-Compound 50/50, Post-Only Maker, Fund Veto >= 0.05%):
#
#   1. OI Flush vs Falling-Knife (/v5/market/open-interest 1h base-coin +
#      /v5/market/account-ratio 1h):
#      - Falling-Knife Veto: blokir LONG jika harga 1J turun & OI 1J naik > +0.5%
#        (atau +1.0%); blokir SHORT jika harga 1J naik & OI 1J naik > threshold.
#      - A+ OI Flush Front-Loading: jika OI 1J turun <= -1.5% (likuidasi massal)
#        & arah crowd washout cocok (dLS <= 0 utk LONG / dLS >= 0 utk SHORT),
#        ubah bobot DCA dari [1.0, 2.0, 3.0] -> [1.25, 2.0, 2.75] (total tetap 6.0x!).
#   2. 70/30 Partial-TP Runner Khusus L1:
#      - Jika posisi hanya terisi L1 dan menyentuh TP1 (+1.2% Maker), tutup 70%
#        sebagai Maker, pindahkan SL sisa 30% ke Breakeven (+0.08%), lalu biarkan
#        30% runner berjalan ke TP2 (+2.5% Maker) atau Trailing Stop 0.65% (cap +3.5%).
#      - L2 & L3 tetap 100% Fixed TP Avg 0.65% demi pemulihan modal cepat.
#   3. Beta-Residual Ranking terhadap BTC (ε_i = R_i(1H) - β_i * R_BTC(1H)):
#      - Menghitung rolling beta 24J (96 bar 15m) Zero Look-Ahead terhadap BTCUSDT.
#      - Memprioritaskan kandidat dengan overshoot idiosinkratik terbesar saat
#        slot terbatas, serta menguji filter ambang residual (>= 0.3% / >= 0.5%).
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "6"))

P6_SYMBOLS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT"]
BENCHMARK_SYM = "BTCUSDT"
BLUECHIPS = {"ETHUSDT", "BTCUSDT"}

INIT_CAP = 60.0
WD_STEP = 10.0
MAX_SLOTS = 4
ALT_BASE_USD = 25.0
HYBRID_SCALE_CAP = 3.0

FEE_MAKER_SIDE = 0.0002
FEE_TAKER_SIDE = 0.00055
LEVERAGE_F3 = 100
DAILY_LOSS_KILL = 0.04
MIN_ORDER_USD = 5.0

# Parameter Final B5 + S4
ADX_4H_MAX = 25.0
RSI_LONG = 38.0
RSI_SHORT = 62.0
STEP2 = 0.008
STEP3 = 0.016
TP_L1_PCT = 0.012
TP_AVG_PCT = 0.0065
FUND_VETO_S4 = 0.0005

# Parameter Upgrade Lapis 4
OI_FLUSH_THRESH = -0.015       # -1.5% base-coin OI drop dalam 1 jam
RUNNER_BE_BUF = 0.0008         # +0.08% di atas entry (aman tutup fee Maker+Taker)
RUNNER_FIXED_TP2 = 0.025       # +2.5% Maker target untuk 30% runner
RUNNER_TRAIL_DIST = 0.0065     # 0.65% trailing distance dari puncak 1m
RUNNER_TRAIL_CAP = 0.035       # +3.5% hard Maker cap untuk trailing runner
BETA_WINDOW_15M = 96           # 24 jam rolling beta terhadap BTC

# Matriks Ablasi 12 Konfigurasi:
# (label, oi_veto_pct, oi_frontload, runner_mode, rank_by_resid, min_resid_pct)
# runner_mode: "none" | "fixed_25" | "trail_065" | "flush_only_25"
TEST_CONFIGS = [
    ("L0. Baseline B5+S4 (No Lapis 4)", None, False, "none", False, None),
    ("L1. OI Veto Knife (dOI > +0.5%)", 0.005, False, "none", False, None),
    ("L2. OI Veto Knife (dOI > +1.0%)", 0.010, False, "none", False, None),
    ("L3. OI Flush Front-Load [1.25/2/2.75]", None, True, "none", False, None),
    ("L4. OI Combo (Veto +0.5% + Front-Load)", 0.005, True, "none", False, None),
    ("L5. L1 Runner 70/30 (BE + TP2 2.5%)", None, False, "fixed_25", False, None),
    ("L6. L1 Runner 70/30 (BE + Trail 0.65%)", None, False, "trail_065", False, None),
    ("L7. L1 Runner 70/30 Khusus A+ OI Flush", None, True, "flush_only_25", False, None),
    ("L8. Beta-Residual Priority Rank Only", None, False, "none", True, None),
    ("L9. Beta-Residual Rank + Filter >= 0.3%", None, False, "none", True, 0.003),
    ("L10. Full Lapis 4 (OI Combo + Run 2.5% + Resid)", 0.005, True, "fixed_25", True, None),
    ("L11. Full Lapis 4 Selective (OI+Trail+Resid>=0.3%)", 0.005, True, "trail_065", True, 0.003),
]


def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def round_step_floor(val, step):
    return val if step <= 0 else math.floor((val + 1e-12) / step) * step


def round_step_ceil(val, step):
    return val if step <= 0 else math.ceil((val - 1e-12) / step) * step


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexF3B5Layer4Alpha1m/1.0"}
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
    """Tarik riwayat funding rate asli Bybit V5 (limit 200 per halaman)."""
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
    """Tarik riwayat Open Interest 1H Bybit V5 dalam unit base-coin (bebas distorsi harga)."""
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
    """Tarik riwayat Long/Short Account Ratio 1H Bybit V5 (buyRatio)."""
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
    """Zero Look-Ahead: ambil perubahan OI 1H terbaru yang timestamp-nya <= sig_close_ms."""
    ts_list = oi_series.get("ts", [])
    vals = oi_series.get("oi", [])
    if len(ts_list) < 2:
        return None
    idx = bisect.bisect_right(ts_list, sig_close_ms) - 1
    if idx < 1:
        return None
    # Pastikan snapshot tidak basi (> 2 jam) dan pasangan bar tepat 1 jam
    if (sig_close_ms - ts_list[idx]) > 2 * 3_600_000:
        return None
    if (ts_list[idx] - ts_list[idx - 1]) > 2 * 3_600_000:
        return None
    prev_oi = vals[idx - 1]
    if prev_oi <= 1e-12:
        return None
    return (vals[idx] - prev_oi) / prev_oi


def get_ls_chg_1h(ls_series, sig_close_ms):
    """Zero Look-Ahead: ambil perubahan buyRatio 1H terbaru yang timestamp-nya <= sig_close_ms."""
    ts_list = ls_series.get("ts", [])
    vals = ls_series.get("buy", [])
    if len(ts_list) < 2:
        return None
    idx = bisect.bisect_right(ts_list, sig_close_ms) - 1
    if idx < 1:
        return None
    if (sig_close_ms - ts_list[idx]) > 2 * 3_600_000:
        return None
    return vals[idx] - vals[idx - 1]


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


def calc_rolling_beta_residual(kl_sym, btc_close_map, window=BETA_WINDOW_15M):
    """
    Hitung rolling beta 24J (96 bar 15m) terhadap BTC dan residual return 1J:
        ε_i(1H) = R_i(1H) - β_i * R_BTC(1H)
    Strict Zero Look-Ahead: hanya memakai bar 15m yang sudah ditutup <= i.
    """
    t, c = kl_sym["t"], kl_sym["c"]
    n = len(t)
    beta_out = [1.0] * n
    resid_1h_out = [0.0] * n
    ret_1h_out = [0.0] * n

    # Pre-align 15m returns
    ri = [0.0] * n
    rb = [0.0] * n
    valid = [False] * n
    for i in range(1, n):
        bc_now = btc_close_map.get(t[i])
        bc_prev = btc_close_map.get(t[i - 1])
        if bc_now and bc_prev and bc_prev > 0 and c[i - 1] > 0:
            ri[i] = (c[i] - c[i - 1]) / c[i - 1]
            rb[i] = (bc_now - bc_prev) / bc_prev
            valid[i] = True

    # Running sums untuk O(N) rolling covariance & variance
    sum_b = 0.0
    sum_i = 0.0
    sum_bb = 0.0
    sum_bi = 0.0
    cnt = 0

    for i in range(1, n):
        if valid[i]:
            sum_b += rb[i]
            sum_i += ri[i]
            sum_bb += rb[i] * rb[i]
            sum_bi += rb[i] * ri[i]
            cnt += 1
        out_idx = i - window
        if out_idx >= 1 and valid[out_idx]:
            sum_b -= rb[out_idx]
            sum_i -= ri[out_idx]
            sum_bb -= rb[out_idx] * rb[out_idx]
            sum_bi -= rb[out_idx] * ri[out_idx]
            cnt -= 1

        if cnt >= 30:
            mean_b = sum_b / cnt
            mean_i = sum_i / cnt
            var_b = (sum_bb / cnt) - (mean_b * mean_b)
            cov_bi = (sum_bi / cnt) - (mean_b * mean_i)
            beta = (cov_bi / var_b) if var_b > 1e-12 else 1.0
            beta = max(0.2, min(3.0, beta))
        else:
            beta = 1.0
        beta_out[i] = beta

        if i >= 4 and c[i - 4] > 0:
            r_sym_1h = (c[i] - c[i - 4]) / c[i - 4]
            ret_1h_out[i] = r_sym_1h
            bc_now = btc_close_map.get(t[i])
            bc_4 = btc_close_map.get(t[i - 4])
            if bc_now and bc_4 and bc_4 > 0:
                r_btc_1h = (bc_now - bc_4) / bc_4
                resid_1h_out[i] = r_sym_1h - (beta * r_btc_1h)

    return beta_out, resid_1h_out, ret_1h_out


def prepare_symbol_features(kl, btc_close_map):
    b1h, _ = aggregate_htf_closed(kl, 3_600_000)
    _, adx4h = aggregate_htf_closed(kl, 14_400_000)
    beta24, resid1h, ret1h = calc_rolling_beta_residual(kl, btc_close_map)
    return {
        "t": kl["t"], "o": kl["o"], "h": kl["h"], "l": kl["l"], "c": kl["c"],
        "rsi14": calc_rsi_series(kl["c"], 14),
        "atr14": calc_atr_series(kl["h"], kl["l"], kl["c"], 14),
        "bias_1h": b1h, "adx_4h": adx4h,
        "beta_24h": beta24, "resid_1h": resid1h, "ret_1h": ret1h,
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


def simulate_trade_variant_1m(entry_ts, p1, direction, bars_1m, fund_series,
                              layer_mults, runner_mode="none"):
    """
    Simulasi eksekusi kronologis 1-menit untuk 1 kombinasi (layer_mults, runner_mode).
    - runner_mode == 'none': 100% Fixed TP (1.2% L1, 0.65% L2/L3).
    - runner_mode == 'fixed_25': khusus L1, tutup 70% di +1.2% Maker, sisa 30%
      SL pindah ke BE (+0.08%) dengan target TP2 +2.5% Maker.
    - runner_mode == 'trail_065': khusus L1, tutup 70% di +1.2% Maker, sisa 30%
      SL lantai BE (+0.08%), trailing 0.65% dari puncak, hard cap +3.5% Maker.
    """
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
    exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, False

    # State khusus 70/30 L1 Runner
    runner_active = False
    tp1_ts = None
    runner_be_px = p1 * (1.0 + RUNNER_BE_BUF) if is_long else p1 * (1.0 - RUNNER_BE_BUF)
    runner_tp2_px = p1 * (1.0 + RUNNER_FIXED_TP2) if is_long else p1 * (1.0 - RUNNER_FIXED_TP2)
    runner_cap_px = p1 * (1.0 + RUNNER_TRAIL_CAP) if is_long else p1 * (1.0 - RUNNER_TRAIL_CAP)
    runner_best_px = p1

    for m in range(1, max_hold_min + 1):
        ts = entry_ts + m * 60_000
        bar = bars_1m.get(ts)
        if not bar:
            continue
        op, hi, lo, cl = bar
        last_close = cl

        if runner_active:
            # Sisa 30% runner berjalan (konservatif: cek stop dulu sebelum TP)
            if runner_mode == "fixed_25":
                hit_be = (lo <= runner_be_px) if is_long else (hi >= runner_be_px)
                if hit_be:
                    exit_ts, exit_px = ts, runner_be_px
                    exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
                    break
                hit_tp2 = (hi >= runner_tp2_px) if is_long else (lo <= runner_tp2_px)
                if hit_tp2:
                    exit_ts, exit_px = ts, runner_tp2_px
                    exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                    break
            elif runner_mode == "trail_065":
                if is_long:
                    trail_sl = max(runner_be_px, runner_best_px * (1.0 - RUNNER_TRAIL_DIST))
                    if lo <= trail_sl:
                        exit_ts, exit_px = ts, trail_sl
                        exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
                        break
                    if hi >= runner_cap_px:
                        exit_ts, exit_px = ts, runner_cap_px
                        exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                        break
                    if hi > runner_best_px:
                        runner_best_px = hi
                else:
                    trail_sl = min(runner_be_px, runner_best_px * (1.0 + RUNNER_TRAIL_DIST))
                    if hi >= trail_sl:
                        exit_ts, exit_px = ts, trail_sl
                        exit_fee, exit_is_taker = FEE_TAKER_SIDE, 1.0
                        break
                    if lo <= runner_cap_px:
                        exit_ts, exit_px = ts, runner_cap_px
                        exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                        break
                    if lo < runner_best_px:
                        runner_best_px = lo
            continue

        # Fase normal (belum TP1 runner)
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            while filled_layers < len(layer_mults):
                nxt_px = layer_pxs[filled_layers]
                u = layer_mults[filled_layers]
                tot_units += u
                tot_cost += u * nxt_px
                filled_layers += 1
            exit_ts, exit_px = ts, sl_px
            exit_fee, exit_is_taker, is_sl_hit = FEE_TAKER_SIDE, 1.0, True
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
            hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
            if hit_tp:
                if filled_layers == 1 and runner_mode in ("fixed_25", "trail_065"):
                    runner_active = True
                    tp1_ts = ts
                    runner_best_px = hi if is_long else lo
                else:
                    exit_ts, exit_px = ts, tp_px
                    exit_fee, exit_is_taker = FEE_MAKER_SIDE, 0.0
                    break
    else:
        exit_px = last_close

    avg_entry = tot_cost / tot_units

    if runner_active:
        # Gabungan bobot 70% TP1 Maker + 30% Leg2 Runner
        leg1_gross = TP_L1_PCT
        leg2_gross = ((exit_px - p1) / p1) if is_long else ((p1 - exit_px) / p1)
        gross_pct = 0.70 * leg1_gross + 0.30 * leg2_gross
        base_fee_rt = FEE_MAKER_SIDE + (0.70 * FEE_MAKER_SIDE + 0.30 * exit_fee)
        taker_sides = 0.30 * exit_is_taker
        fc1 = calc_real_funding_cost_pct(fund_series, entry_ts, tp1_ts, direction)
        fc2 = calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction)
        real_fc = 0.70 * fc1 + 0.30 * fc2
    else:
        gross_pct = ((exit_px - avg_entry) / avg_entry) if is_long else ((avg_entry - exit_px) / avg_entry)
        base_fee_rt = FEE_MAKER_SIDE + exit_fee
        taker_sides = exit_is_taker
        real_fc = calc_real_funding_cost_pct(fund_series, entry_ts, exit_ts, direction)

    return {
        "exit_ts": exit_ts,
        "entry_px": avg_entry,
        "gross_pct": gross_pct,
        "base_fee_rt": base_fee_rt,
        "taker_sides": taker_sides,
        "size_mult": tot_units,
        "is_sl_hit": is_sl_hit,
        "real_fund_cost_pct": real_fc,
    }


def extract_layer4_1m_signals(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym,
                              start_ms, end_ms, custom_1m_map=None):
    cands_by_sym = {}
    all_blocks = []
    for sym, f in features_by_sym.items():
        t, rsi14, atr14, c = f["t"], f["rsi14"], f["atr14"], f["c"]
        b1h, adx4h = f["bias_1h"], f["adx_4h"]
        resid1h, ret1h = f["resid_1h"], f["ret_1h"]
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
            # Skor overshoot idiosinkratik positif = koin overshoot berlawanan arah BTC
            resid_score = (-resid1h[i]) if direction == "LONG" else resid1h[i]
            cands.append((sig_close_ms, c[i], atr14[i], direction, resid_score, ret1h[i]))
            wins.append((sig_close_ms, sig_close_ms + 515 * 60_000))
        cands_by_sym[sym] = cands
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in features_by_sym}
    if custom_1m_map is not None:
        bars_1m_by_sym = custom_1m_map
    else:
        print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit khusus B5 P6 ({MAX_WORKERS} worker)...")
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
    for sym, cands in cands_by_sym.items():
        b1m = bars_1m_by_sym.get(sym, {})
        fser = funding_by_sym.get(sym, {"ts": [], "rate": []})
        oiser = oi_by_sym.get(sym, {"ts": [], "oi": []})
        lsser = ls_by_sym.get(sym, {"ts": [], "buy": []})

        for sig_close_ms, c15_val, atr15_val, direction, resid_score, ret_1h in cands:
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

            # Deteksi A+ OI Flush (Zero Look-Ahead)
            is_oi_flush = False
            if oi_chg is not None and oi_chg <= OI_FLUSH_THRESH:
                if ls_chg is None:
                    is_oi_flush = True
                elif is_long and ls_chg <= 0.0:
                    is_oi_flush = True
                elif (not is_long) and ls_chg >= 0.0:
                    is_oi_flush = True

            # Pre-simulasi profil eksekusi (base vs frontload × none / fixed_25 / trail_065)
            outcomes = {
                ("base", "none"): simulate_trade_variant_1m(entry_ts, p1, direction, b1m, fser, [1.0, 2.0, 3.0], "none"),
                ("base", "fixed_25"): simulate_trade_variant_1m(entry_ts, p1, direction, b1m, fser, [1.0, 2.0, 3.0], "fixed_25"),
                ("base", "trail_065"): simulate_trade_variant_1m(entry_ts, p1, direction, b1m, fser, [1.0, 2.0, 3.0], "trail_065"),
            }
            if is_oi_flush:
                outcomes[("fl", "none")] = simulate_trade_variant_1m(entry_ts, p1, direction, b1m, fser, [1.25, 2.0, 2.75], "none")
                outcomes[("fl", "fixed_25")] = simulate_trade_variant_1m(entry_ts, p1, direction, b1m, fser, [1.25, 2.0, 2.75], "fixed_25")
                outcomes[("fl", "trail_065")] = simulate_trade_variant_1m(entry_ts, p1, direction, b1m, fser, [1.25, 2.0, 2.75], "trail_065")

            merged.append({
                "sym": sym, "dir": direction,
                "sig_close_ms": sig_close_ms, "entry_ts": entry_ts,
                "last_fund_rate": last_fr,
                "oi_chg_1h": oi_chg, "ls_chg_1h": ls_chg,
                "ret_1h": ret_1h, "is_oi_flush": is_oi_flush,
                "resid_score": resid_score,
                "outcomes": outcomes,
            })

    merged.sort(key=lambda x: (x["entry_ts"], x["sym"]))
    return merged


def run_sim_layer4(signals, specs, start_ms, end_ms,
                   oi_veto_pct=None, oi_frontload=False,
                   runner_mode="none", rank_by_resid=False,
                   min_resid_pct=None,
                   fund_mult=1.0, slippage_taker=0.0002):
    # Urutkan berdasarkan waktu entry; jika rank_by_resid aktif, prioritaskan
    # residual overshoot terbesar pada menit/bar yang sama.
    if rank_by_resid:
        ordered = sorted(signals, key=lambda x: (x["entry_ts"] // 900_000, -x["resid_score"], x["entry_ts"]))
    else:
        ordered = signals

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    base_cap = INIT_CAP
    vault = 0.0
    trades_log, ret_fracs = [], []
    day_pnl, day_start_eq = {}, {}
    active_pos = []       # list of (exit_ts, sym)
    sym_busy_until = {}   # per-symbol active position lock (pengganti cooldown statis)

    blocked_oi = 0
    blocked_resid = 0
    flush_boosted = 0

    for sig in ordered:
        ts = sig["entry_ts"]
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 1.5:
            break

        sym = sig["sym"]
        if sym_busy_until.get(sym, 0) > ts:
            continue

        active_pos = [(ex, s) for ex, s in active_pos if ex > ts]
        if len(active_pos) >= MAX_SLOTS:
            continue

        direction = sig["dir"]
        # S4 Baseline Safeguard: Fund Veto >= 0.05% (paying side only)
        last_fr = sig["last_fund_rate"]
        paying_rate = last_fr if direction == "LONG" else -last_fr
        if paying_rate >= FUND_VETO_S4:
            continue

        # Upgrade 1A: Falling-Knife OI Veto
        if oi_veto_pct is not None and sig["oi_chg_1h"] is not None:
            is_knife_long = (direction == "LONG" and sig["ret_1h"] < 0 and sig["oi_chg_1h"] > oi_veto_pct)
            is_knife_short = (direction == "SHORT" and sig["ret_1h"] > 0 and sig["oi_chg_1h"] > oi_veto_pct)
            if is_knife_long or is_knife_short:
                blocked_oi += 1
                continue

        # Upgrade 3B: Beta-Residual Filter
        if min_resid_pct is not None and sig["resid_score"] < min_resid_pct:
            blocked_resid += 1
            continue

        day_key = fmt_date(ts)
        if day_key not in day_start_eq:
            day_start_eq[day_key] = eq
            day_pnl[day_key] = 0.0
        if day_pnl[day_key] <= -(day_start_eq[day_key] * DAILY_LOSS_KILL):
            continue

        # Pilih profil eksekusi (Front-Load & Runner)
        use_fl = oi_frontload and sig["is_oi_flush"]
        size_key = "fl" if use_fl else "base"
        if runner_mode == "flush_only_25":
            run_key = "fixed_25" if sig["is_oi_flush"] else "none"
        else:
            run_key = runner_mode

        out = sig["outcomes"].get((size_key, run_key)) or sig["outcomes"][("base", "none")]
        if use_fl:
            flush_boosted += 1

        scale = min(HYBRID_SCALE_CAP, max(1.0, base_cap / INIT_CAP))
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

        fee_cost_pct = out["base_fee_rt"] + (out["taker_sides"] * slippage_taker)
        raw_fc = out["real_fund_cost_pct"]
        eff_fc = (raw_fc * fund_mult) if raw_fc > 0 else raw_fc
        fund_cost_usd = notional * eff_fc

        raw_pnl = (notional * out["gross_pct"]) - (notional * fee_cost_pct) - fund_cost_usd
        pnl_usd = max(-eq * 0.95, raw_pnl)

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))
        day_pnl[day_key] += pnl_usd
        active_pos.append((out["exit_ts"], sym))
        sym_busy_until[sym] = out["exit_ts"]

        # Hybrid Auto-Compound 50/50
        while eq >= (base_cap + WD_STEP):
            half = WD_STEP * 0.5
            eq -= half
            vault += half
            base_cap += half
            peak = min(peak, eq)

        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    wealth = eq + vault
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    months = max(1.0, (end_ms - start_ms) / (30.4375 * 86_400_000.0))
    worst_day_pct = min(((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0), default=0.0)

    return {
        "tot": tot, "wr": wr, "pf": pf, "max_dd": max_dd,
        "eq": eq, "base_cap": base_cap, "vault": vault, "wealth": wealth, "growth": growth,
        "avg_usd_mo": (wealth - INIT_CAP) / months,
        "wd_per_yr": vault / max(0.5, months / 12.0),
        "ret_fracs": ret_fracs, "worst_day_pct": worst_day_pct,
        "blocked_oi": blocked_oi, "blocked_resid": blocked_resid,
        "flush_boosted": flush_boosted,
    }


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


def eval_row(label, signals, specs, start_ms, mid_ms, end_ms,
             oi_veto, oi_fl, run_mode, rank_resid, min_resid,
             fund_mult=1.0, slip=0.0002):
    day_ms = 86_400_000
    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * day_ms) - start_ms)

    y1 = run_sim_layer4(signals, specs, start_ms, mid_ms, oi_veto, oi_fl, run_mode, rank_resid, min_resid, fund_mult, slip)
    y2 = run_sim_layer4(signals, specs, mid_ms, end_ms, oi_veto, oi_fl, run_mode, rank_resid, min_resid, fund_mult, slip)
    r = run_sim_layer4(signals, specs, start_ms, end_ms, oi_veto, oi_fl, run_mode, rank_resid, min_resid, fund_mult, slip)

    r_gs, r_dds = [], []
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_sim_layer4(signals, specs, rs, min(end_ms, rs + roll_win * day_ms),
                            oi_veto, oi_fl, run_mode, rank_resid, min_resid, fund_mult, slip)
        r_gs.append(rr["growth"])
        r_dds.append(rr["max_dd"])
    r_pos = sum(1 for g in r_gs if g > 0)
    r_wdd = max(r_dds) if r_dds else 0.0
    mc = run_mc(r["ret_fracs"], MC_RUNS)

    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = both_pos and r["pf"] >= 1.15 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and r["max_dd"] <= 40.0
    if is_go:
        verdict = "✅ **GO**"
    elif both_pos and r["pf"] >= 1.10 and mc["sh_dd50"] < 10.0:
        verdict = "⚠️ **BATAS**"
    else:
        verdict = "❌ **NO-GO**"

    info_tag = f"`{r['tot']}` (`-{r['blocked_oi']}OI/-{r['blocked_resid']}RS/+{r['flush_boosted']}FL`)"
    row = (
        f"| **{label}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['avg_usd_mo']:+.2f}/bln`** (`WD ${r['wd_per_yr']:.0f}/thn`) | "
        f"WD `${r['vault']:.0f}` + Cap `${r['base_cap']:.0f}` → **${r['wealth']:.2f} (`{r['growth']:+.1f}%`)** | "
        f"{info_tag} | "
        f"**{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{r['worst_day_pct']:+.1f}%` | `{r_pos}/12` / `-{r_wdd:.1f}%` | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, is_go


def build_report(signals, features_by_sym, oi_by_sym, ls_by_sym, specs, start_ms, end_ms):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Varian Upgrade Lapis 4 pada `B5+S4` (`P6`, $60) | Thn 1 / Thn 2 | Avg Profit/Bln (`WD/Thn`) | "
        "WD + Modal Kerja → Total Wealth | Trd (`-OI/-RS/+FL`) | WR / PF / MaxDD | Worst Day | "
        "Roll 12x90H (`Pos / WorstDD`) | MC 2000x (`Prob / DD>=50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🚀 UJI 1-MENIT {SCAN_DAYS} HARI — `B5+S4` UPGRADE LAPIS 4 (OI FLUSH · 70/30 RUNNER · BETA-RESIDUAL)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Data API V5:** 1m Kline, Funding Riil, OI 1H (Base-Coin), Account Ratio 1H, & BTC Benchmark (Zero Look-Ahead)",
        "",
        "### 💎 BAGIAN 1: S1 Realistis (Funding Riil + Slip `0.02%`) — Ablasi 12 Konfigurasi",
        hdr, sep,
    ]

    s1_results = []
    for idx, (lbl, oiv, oifl, rmode, rrank, mres) in enumerate(TEST_CONFIGS):
        row, res, is_go = eval_row(lbl, signals, specs, start_ms, mid_ms, end_ms, oiv, oifl, rmode, rrank, mres, 1.0, 0.0002)
        lines.append(row)
        s1_results.append((idx, lbl, oiv, oifl, rmode, rrank, mres, res, is_go))

    ranked = sorted(s1_results[1:], key=lambda x: (1 if x[8] else 0, x[7]["wealth"] - x[7]["max_dd"] * 1.5), reverse=True)
    s2_picks = [s1_results[0]] + ranked[:5]

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 (Funding Bayar 2× + Slip `0.05%`) — Baseline `L0` vs Top-5",
        hdr, sep,
    ])
    for _, lbl, oiv, oifl, rmode, rrank, mres, _, _ in s2_picks:
        row_s2, _, _ = eval_row(f"[S2] {lbl}", signals, specs, start_ms, mid_ms, end_ms, oiv, oifl, rmode, rrank, mres, 2.0, 0.0005)
        lines.append(row_s2)

    lines.extend([
        "",
        "### 📊 BAGIAN 3: Audit Kualitas Data OI 1H, Account Ratio 1H, & Beta-Residual (`P6` vs `BTCUSDT`)",
        "| Koin | Bar OI 1H | Bar LS 1H | Median Beta 24J | Sinyal Total | Sinyal A+ OI Flush (`<= -1.5%`) | Sinyal Knife (`dOI > +0.5%`) | Median Resid Score |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    for sym in P6_SYMBOLS:
        oi_cnt = len(oi_by_sym.get(sym, {}).get("ts", []))
        ls_cnt = len(ls_by_sym.get(sym, {}).get("ts", []))
        betas = features_by_sym.get(sym, {}).get("beta_24h", [])
        med_beta = sorted(betas)[len(betas) // 2] if betas else 1.0
        sym_sigs = [s for s in signals if s["sym"] == sym and start_ms <= s["entry_ts"] <= end_ms]
        fl_cnt = sum(1 for s in sym_sigs if s["is_oi_flush"])
        kn_cnt = sum(
            1 for s in sym_sigs
            if s["oi_chg_1h"] is not None and s["oi_chg_1h"] > 0.005
            and ((s["dir"] == "LONG" and s["ret_1h"] < 0) or (s["dir"] == "SHORT" and s["ret_1h"] > 0))
        )
        rscores = sorted(s["resid_score"] for s in sym_sigs)
        med_rs = (rscores[len(rscores) // 2] * 100.0) if rscores else 0.0
        lines.append(
            f"| **{sym}** | `{oi_cnt}` | `{ls_cnt}` | `{med_beta:.2f}` | `{len(sym_sigs)}` | "
            f"`{fl_cnt}` ({(fl_cnt/max(1,len(sym_sigs))*100):.1f}%) | "
            f"`{kn_cnt}` ({(kn_cnt/max(1,len(sym_sigs))*100):.1f}%) | `{med_rs:+.2f}%` |"
        )

    return "\n".join(lines)


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000
    warmup_start_ms = start_ms - 14 * 86_400_000

    print(f"🚀 UJI 1-MENIT {SCAN_DAYS} HARI — B5+S4 UPGRADE LAPIS 4 (OI FLUSH + L1 RUNNER + BETA-RESIDUAL)...")
    specs = fetch_specs(P6_SYMBOLS)

    print(f"  ⬇️ Fetch 15m Benchmark: {BENCHMARK_SYM}...")
    btc_kl = fetch_15m_klines(BENCHMARK_SYM, warmup_start_ms, end_ms)
    btc_close_map = dict(zip(btc_kl["t"], btc_kl["c"]))

    features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym = {}, {}, {}, {}
    for idx, sym in enumerate(P6_SYMBOLS, 1):
        print(f"  ⬇️ Fetch 15m Kline, Funding, OI 1H & LS Ratio [{idx}/{len(P6_SYMBOLS)}]: {sym}...")
        kl = fetch_15m_klines(sym, warmup_start_ms, end_ms)
        if len(kl["t"]) >= 1000:
            features_by_sym[sym] = prepare_symbol_features(kl, btc_close_map)
        funding_by_sym[sym] = fetch_funding_history(sym, start_ms, end_ms)
        oi_by_sym[sym] = fetch_open_interest_1h(sym, warmup_start_ms, end_ms)
        ls_by_sym[sym] = fetch_account_ratio_1h(sym, warmup_start_ms, end_ms)

    signals = extract_layer4_1m_signals(features_by_sym, funding_by_sym, oi_by_sym, ls_by_sym, start_ms, end_ms)
    print(f"  🎯 Total kandidat entry 1m B5+S4 P6 ditemukan: {len(signals)}")

    report = build_report(signals, features_by_sym, oi_by_sym, ls_by_sym, specs, start_ms, end_ms)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
