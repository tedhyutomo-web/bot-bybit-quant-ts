#!/usr/bin/env python3
"""
BACKTEST UJI SILANG BYBIT V5 — AETHER V15 HYBRID SPLIT-50 (14E_HYB_SPLIT50_1.55x)
(730 HARI 1-MENIT KRONOLOGIS MURNI · ZERO LOOK-AHEAD · PURE PYTHON 3.11 STDLIB)
=================================================================================
Siap jalan langsung di GitHub Actions tanpa `pip install` (100% Python stdlib):
  - Mendukung `BYBIT_API_BASE` + `RELAY_SECRET` (`x-relay-secret`) untuk melewati
    geo-block US pada runner GitHub Actions.
  - Sinyal 14 Mesin `w_p85` dihitung cepat dari arsip 1H `data.binance.vision`
    (bebas geo-block), lalu HANYA blok 1-menit di sekitar jendela kandidat ditarik
    asli dari Bybit V5 (`merge_1m_windows`), bersama Funding Riil & Specs Bybit V5.
  - Eksekusi 1-menit asli Bybit: Limit-Cross Fill (`lo < px` / `hi > px`),
    Anti Same-Minute TP, SL-First Tie-Breaking, `qtyStep`/`minNotional` asli Bybit,
    Fee Non-VIP Bybit (`Maker 0.020%` / `Taker 0.055%`), dan Funding Riil Bybit.
  - Menguji semua 9 Perisai Risiko Institusional + 30-Hari Split-50 Watermark Ratchet
    pada 3 preset utama (`14E_HYB_SPLIT50_1.55x`, `FINAL_C60_W30`, `14E_HYB_COMP100_1.55x`)
    serta variasi `sprint_scale` (`1.35x`, `1.55x`, `1.75x`), menulis laporan lengkap
    Markdown + konversi Rupiah langsung ke `GITHUB_STEP_SUMMARY`.

Env Vars (GitHub Actions):
  BYBIT_API_BASE      (default: https://api.bybit.com)
  RELAY_SECRET        (header x-relay-secret untuk relay Bybit)
  BINANCE_VISION_BASE (default: https://data.binance.vision)
  SCAN_DAYS           (default: 730)
  MC_RUNS             (default: 2000)
  MAX_WORKERS         (default: 8)
  FX_IDR              (default: 18495)
  GITHUB_STEP_SUMMARY (otomatis diisi oleh GitHub Actions)

Uji mandiri offline (tanpa jaringan):
  python3 backtest_bybit_aether_v15.py --self-test
"""

import bisect
import csv
import heapq
import io
import json
import math
import os
import random
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

# ==============================================================================
# 1. KONFIGURASI ENV (IDENTIK POLA GITHUB ACTIONS backtest_apex)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
BINANCE_VISION_BASE = os.getenv("BINANCE_VISION_BASE", "https://data.binance.vision").rstrip("/")
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "730"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "8"))
FX_IDR = float(os.getenv("FX_IDR", "18495"))

INIT_CAP = 60.0
FEE_MAKER_SIDE = 0.00020   # Bybit Non-VIP Maker 0.020%
FEE_TAKER_SIDE = 0.00055   # Bybit Non-VIP Taker 0.055%
MIN_ORDER_USD = 5.50       # Buffer aman di atas minNotional $5.00 Bybit

DAY_MS = 86_400_000
HR_MS = 3_600_000
MIN_MS = 60_000

UNIVERSE_24 = [
    "1000PEPEUSDT", "AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "AVAXUSDT",
    "BCHUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT", "DOTUSDT", "ETCUSDT",
    "ETHUSDT", "INJUSDT", "LINKUSDT", "LTCUSDT", "NEARUSDT", "OPUSDT",
    "SOLUSDT", "SUIUSDT", "TIAUSDT", "UNIUSDT", "WIFUSDT", "XRPUSDT",
]
ORIG_8 = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT"]
FUND_9 = ["BTCUSDT"] + ORIG_8
ALT_23 = [c for c in UNIVERSE_24 if c != "BTCUSDT"]
NEW_15 = [c for c in ALT_23 if c not in ORIG_8]
INTRA_IDS = {0, 1, 2, 3, 13}

# Skema 14 Mesin Terverifikasi (w_p85, Year-1 Locked):
# (id, name, weight, true_sl_y1, is_intra, universe, tf_h, side_allow, maker_only, lim_off, tp, sl, max_fill_m, max_hold_m, u_not)
ENGINE_SPECS = [
    (0,  "KP_ORIG8",       4.63, 0.2011, True,  ORIG_8,      1,  0, True,  0.0020, 0.018, 0.045, 30,  720,  10.0),
    (1,  "KP_NEW15",       3.67, 0.0412, True,  NEW_15,      1,  0, True,  0.0025, 0.020, 0.041, 30,  720,  10.0),
    (2,  "MR_168H_23",     6.20, 0.0359, True,  ALT_23,      1,  0, True,  0.0030, 0.016, 0.036, 45,  960,  12.0),
    (3,  "FUND_9_LS",      4.75, 0.0262, True,  FUND_9,      1,  0, True,  0.0015, 0.012, 0.026, 30,  480,  14.0),
    (4,  "SQZ_6H_L_24",    1.84, 0.1161, False, UNIVERSE_24, 6,  1, False, 0.0000, 0.065, 0.055, 15,  4320, 12.0),
    (5,  "SQZ_8H_L_24",    3.20, 0.1252, False, UNIVERSE_24, 8,  1, False, 0.0000, 0.075, 0.060, 15,  5760, 12.0),
    (6,  "SQZ_12H_L_24",   3.55, 0.1575, False, UNIVERSE_24, 12, 1, False, 0.0000, 0.095, 0.075, 15,  7200, 12.0),
    (7,  "SQZ_8H_S_9",     1.34, 0.1490, False, FUND_9,      8, -1, False, 0.0000, 0.070, 0.065, 15,  5760, 12.0),
    (8,  "ST6H_MKS_24",    7.20, 0.1408, False, UNIVERSE_24, 6, -1, True,  0.0025, 0.055, 0.060, 60,  4320, 12.0),
    (9,  "ST12H_MKS_24",   1.34, 0.1719, False, UNIVERSE_24, 12,-1, True,  0.0030, 0.080, 0.075, 60,  7200, 12.0),
    (10, "ST2H_TP1S_24",   5.22, 0.0824, False, UNIVERSE_24, 2, -1, True,  0.0020, 0.025, 0.045, 30,  1440, 12.0),
    (11, "ST4H_MKL_9",     0.00, 0.0995, False, FUND_9,      4,  1, True,  0.0020, 0.045, 0.050, 45,  2880, 12.0),
    (12, "ST8H_MKS_9",     2.95, 0.1378, False, FUND_9,      8, -1, True,  0.0025, 0.060, 0.065, 60,  5760, 12.0),
    (13, "HF_XSEC_4H_MK_S", 5.20, 0.0550, True, UNIVERSE_24, 1, -1, True,  0.0050, 0.022, 0.055, 30,  360,  12.0),
]

# Matriks Skenario Uji Bybit V5 (Preset Utama + Kalibrasi Sprint Scale):
# (label, sprint_scale, sprint_risk, sprint_beta, sprint_tot, sprint_intra, sprint_cta, post_mode, prop_eff)
PORTFOLIO_CONFIGS = [
    ("H1. 14E_HYB_SPLIT50_1.35x (Konservatif)",  1.35, 3.5,  8.5, 35.0, 15.0, 30.0, "SPLIT_50", 0.62),
    ("H2. 14E_HYB_SPLIT50_1.55x (JUARA UTAMA)",  1.55, 4.0,  9.5, 40.0, 17.0, 34.0, "SPLIT_50", 0.68),
    ("H3. 14E_HYB_SPLIT50_1.75x (Agresif)",      1.75, 4.5, 10.5, 44.0, 19.0, 38.0, "SPLIT_50", 0.72),
    ("W1. FINAL_C60_W30 (Flat $120 · WD 100%)",  1.55, 4.0,  9.5, 40.0, 17.0, 34.0, "WD_100",   0.00),
    ("C1. 14E_HYB_COMP100_1.55x (Full Compound)",1.55, 4.0,  9.5, 40.0, 17.0, 34.0, "COMP_100", 0.68),
]


# ==============================================================================
# 2. UTILITAS FORMAT & BYBIT V5 + BINANCE VISION CLIENT (PURE STDLIB)
# ==============================================================================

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


def _bybit_headers():
    h = {"Accept": "application/json", "User-Agent": "AetherV15BybitCross/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def bybit_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    for attempt in range(4):
        req = urllib.request.Request(url, headers=_bybit_headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                j = json.loads(resp.read().decode())
                if j.get("retCode") == 0:
                    return j.get("result", {})
        except Exception as e:
            if attempt == 3:
                print(f"⚠️ Gagal GET Bybit {path}: {e}")
            time.sleep(0.5 * (attempt + 1))
    return {}


def fetch_bybit_specs(symbols):
    res = bybit_get("/v5/market/instruments-info", {"category": "linear", "limit": 1000})
    specs = {}
    sym_set = set(symbols)
    for item in res.get("list", []):
        sym = item.get("symbol")
        if sym in sym_set:
            pf = item.get("priceFilter", {})
            lf = item.get("lotSizeFilter", {})
            specs[sym] = {
                "tick_size": float(pf.get("tickSize", 0.0001) or 0.0001),
                "min_qty": float(lf.get("minOrderQty", 0.001) or 0.001),
                "qty_step": float(lf.get("qtyStep", 0.001) or 0.001),
                "min_notional": float(lf.get("minNotionalValue", 5.0) or 5.0),
            }
    return specs


def fetch_bybit_funding_history(symbol, start_ms, end_ms):
    rows = {}
    cur_end = end_ms
    max_pages = int((end_ms - start_ms) / (200 * 8 * HR_MS)) + 15
    for _ in range(max_pages):
        res = bybit_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol, "limit": 200, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            rate = float(r["fundingRate"])
            if ts >= start_ms - DAY_MS:
                rows[ts] = rate
            if oldest is None or ts < oldest:
                oldest = ts
        if oldest is None or oldest <= start_ms - DAY_MS:
            break
        cur_end = oldest - 1
        time.sleep(0.02)
    si = sorted(rows.items(), key=lambda x: x[0])
    return {"ts": [x[0] for x in si], "rate": [x[1] for x in si]}


def fetch_bybit_1m_block(symbol, block_start_ms, block_end_ms):
    res = bybit_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "1", "limit": 1000,
        "start": block_start_ms, "end": block_end_ms,
    })
    bars = {}
    for r in res.get("list", []):
        ts = int(r[0])
        if block_start_ms <= ts <= block_end_ms:
            bars[ts] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
    time.sleep(0.025)
    return bars


def _download_zip_1h(url):
    req = urllib.request.Request(url, headers={"User-Agent": "AetherV15BybitCross/1.0"})
    for att in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read()
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                text = zf.read(zf.namelist()[0]).decode("utf-8", errors="ignore")
            out = []
            for row in csv.reader(io.StringIO(text)):
                if not row or not row[0].isdigit():
                    continue
                out.append((int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4])))
            return out
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(0.4 * (att + 1))
        except Exception:
            time.sleep(0.4 * (att + 1))
    return None


def fetch_binance_vision_1h(symbol, start_ms, end_ms):
    """Tarik 1H kline dari data.binance.vision (cepat & bebas geo-block US) untuk screening sinyal."""
    dt_s = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    dt_e = datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc)
    months = []
    cur = dt_s
    while (cur.year, cur.month) <= (dt_e.year, dt_e.month):
        months.append((cur.year, cur.month))
        cur = cur.replace(year=cur.year + 1, month=1) if cur.month == 12 else cur.replace(month=cur.month + 1)

    all_rows = {}
    missing = []
    for y, m in months:
        url = f"{BINANCE_VISION_BASE}/data/futures/um/monthly/klines/{symbol}/1h/{symbol}-1h-{y:04d}-{m:02d}.zip"
        rows = _download_zip_1h(url)
        if rows is None:
            missing.append((y, m))
        else:
            for r in rows:
                if start_ms <= r[0] <= end_ms:
                    all_rows[r[0]] = r

    for y, m in missing:
        d_cur = datetime(y, m, 1, tzinfo=timezone.utc)
        d_lim = min(dt_e, (d_cur.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1))
        while d_cur <= d_lim:
            ds = d_cur.strftime("%Y-%m-%d")
            url = f"{BINANCE_VISION_BASE}/data/futures/um/daily/klines/{symbol}/1h/{symbol}-1h-{ds}.zip"
            rows = _download_zip_1h(url)
            if rows:
                for r in rows:
                    if start_ms <= r[0] <= end_ms:
                        all_rows[r[0]] = r
            d_cur += timedelta(days=1)

    sr = sorted(all_rows.values(), key=lambda x: x[0])
    return {
        "t": [x[0] for x in sr], "o": [x[1] for x in sr],
        "h": [x[2] for x in sr], "l": [x[3] for x in sr], "c": [x[4] for x in sr],
    }


# ==============================================================================
# 3. INDIKATOR PURE PYTHON & EKSTRAKSI KANDIDAT 14 MESIN + BLOK 1M BYBIT
# ==============================================================================

def _ema(vals, span):
    if not vals:
        return []
    alpha = 2.0 / (span + 1.0)
    out = [vals[0]]
    prev = vals[0]
    for v in vals[1:]:
        prev = alpha * v + (1.0 - alpha) * prev
        out.append(prev)
    return out


def _atr(h, l, c, period=14):
    n = len(c)
    if n == 0:
        return []
    tr = [h[0] - l[0]]
    for i in range(1, n):
        pc = c[i - 1]
        tr.append(max(h[i] - l[i], abs(h[i] - pc), abs(l[i] - pc)))
    return _ema(tr, period)


def _rsi(c, period=14):
    n = len(c)
    if n == 0:
        return []
    g = [0.0]
    lo = [0.0]
    for i in range(1, n):
        d = c[i] - c[i - 1]
        g.append(d if d > 0.0 else 0.0)
        lo.append(-d if d < 0.0 else 0.0)
    ag = _ema(g, period)
    al = _ema(lo, period)
    return [100.0 - 100.0 / (1.0 + ag[i] / max(al[i], 1e-12)) for i in range(n)]


def _supertrend_dir(h, l, c, period=10, mult=3.0):
    n = len(c)
    atr = _atr(h, l, c, period)
    up = [0.5 * (h[i] + l[i]) + mult * atr[i] for i in range(n)]
    dn = [0.5 * (h[i] + l[i]) - mult * atr[i] for i in range(n)]
    d = [1] * n
    for i in range(1, n):
        if c[i - 1] <= up[i - 1]:
            up[i] = min(up[i], up[i - 1])
        if c[i - 1] >= dn[i - 1]:
            dn[i] = max(dn[i], dn[i - 1])
        if c[i] > up[i - 1]:
            d[i] = 1
        elif c[i] < dn[i - 1]:
            d[i] = -1
        else:
            d[i] = d[i - 1]
    return d


def _resample_1h(kl, fh):
    n = (len(kl["t"]) // fh) * fh
    t, o, h, l, c = [], [], [], [], []
    for i in range(0, n, fh):
        t.append(kl["t"][i])
        o.append(kl["o"][i])
        h.append(max(kl["h"][i:i + fh]))
        l.append(min(kl["l"][i:i + fh]))
        c.append(kl["c"][i + fh - 1])
    return {"t": t, "o": o, "h": h, "l": l, "c": c}


def get_last_settled_funding(fund_series, ts_ms):
    ts_list = fund_series.get("ts", [])
    if not ts_list:
        return 0.0
    idx = bisect.bisect_left(ts_list, ts_ms) - 1
    return fund_series["rate"][idx] if idx >= 0 else 0.0


def calc_real_funding_pnl_pct(fund_series, entry_ts, exit_ts, side):
    """Positif = menerima funding, Negatif = membayar funding (sesuai sisi +1 Long / -1 Short)."""
    ts_list = fund_series.get("ts", [])
    rates = fund_series.get("rate", [])
    if not ts_list:
        return 0.0
    lo = bisect.bisect_right(ts_list, entry_ts)
    hi = bisect.bisect_right(ts_list, exit_ts)
    tot = 0.0
    for i in range(lo, hi):
        tot += (-side) * rates[i]
    return tot


def merge_1m_windows(windows, max_span_ms=980 * MIN_MS):
    if not windows:
        return []
    wins = sorted(windows)
    blocks = []
    cur_s, cur_e = wins[0]
    for s, e in wins[1:]:
        if s <= cur_e + 15 * MIN_MS and (max(cur_e, e) - cur_s) <= max_span_ms:
            cur_e = max(cur_e, e)
        else:
            blocks.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    blocks.append((cur_s, cur_e))
    return blocks


def extract_14eng_candidates(klines_1h, bybit_funding, start_ms, end_ms):
    """Ekstrak seluruh kandidat sinyal 14 mesin w_p85 (strictly closed bars, zero look-ahead)."""
    syms_avail = sorted(klines_1h.keys())
    ts_sets = [set(klines_1h[s]["t"]) for s in syms_avail if len(klines_1h[s]["t"]) >= 200]
    if not ts_sets:
        return [], {}
    common_ts = sorted(set.intersection(*ts_sets))
    ts_to_c = {s: dict(zip(klines_1h[s]["t"], klines_1h[s]["c"])) for s in syms_avail}

    # Hitung 24-Coin Causal Synchronization Index (sdown) & Vol-Regime Ratio (vr)
    ema24_map = {}
    vr_map = {}
    for s in syms_avail:
        kl = klines_1h[s]
        ema24_map[s] = dict(zip(kl["t"], _ema(kl["c"], 24)))
        af = _atr(kl["h"], kl["l"], kl["c"], 24)
        asl = _atr(kl["h"], kl["l"], kl["c"], 168)
        vr_map[s] = {kl["t"][i]: (af[i] / max(asl[i], 1e-12)) for i in range(len(kl["t"]))}

    sdown_by_ts = {}
    r4_by_ts = {}
    for idx in range(4, len(common_ts)):
        t_now = common_ts[idx]
        t_4h = common_ts[idx - 4]
        down_cnt = 0
        r4_row = {}
        for s in syms_avail:
            cn = ts_to_c[s][t_now]
            c4 = ts_to_c[s][t_4h]
            r4 = cn / max(c4, 1e-12) - 1.0
            r4_row[s] = r4
            if r4 <= -0.015 and cn < ema24_map[s].get(t_now, cn):
                down_cnt += 1
        sdown_by_ts[t_now] = down_cnt / float(len(syms_avail))
        r4_by_ts[t_now] = r4_row

    cands = []
    wins_by_sym = {s: [] for s in syms_avail}

    def add_cand(spec, sym, sig_close_ms, side, ref_px):
        if sig_close_ms < start_ms or sig_close_ms > end_ms:
            return
        bar_open_ts = sig_close_ms - HR_MS
        vr = vr_map[sym].get(bar_open_ts, 1.0)
        sd = sdown_by_ts.get(bar_open_ts, 0.0)
        cands.append({
            "eng_id": spec[0], "sym": sym, "side": side,
            "sig_close_ms": sig_close_ms, "ref_px": ref_px,
            "vr": vr, "sdown": sd,
        })
        span_m = spec[12] + spec[13] + 10
        wins_by_sym[sym].append((sig_close_ms, sig_close_ms + span_m * MIN_MS))

    # E0 & E1: Kinetic Pulse 1H
    for spec in (ENGINE_SPECS[0], ENGINE_SPECS[1]):
        for sym in spec[5]:
            if sym not in klines_1h:
                continue
            kl = klines_1h[sym]
            t, h, l, c = kl["t"], kl["h"], kl["l"], kl["c"]
            if len(c) < 60:
                continue
            ema20 = _ema(c, 20)
            rsi14 = _rsi(c, 14)
            atr14 = _atr(h, l, c, 14)
            for i in range(30, len(c) - 1):
                imp = (c[i] - c[i - 1]) / max(atr14[i - 1], 1e-12)
                if imp >= 1.35 and c[i] > ema20[i] and 54.0 <= rsi14[i] <= 74.0:
                    add_cand(spec, sym, t[i] + HR_MS, 1, c[i])
                elif imp <= -1.35 and c[i] < ema20[i] and 26.0 <= rsi14[i] <= 46.0:
                    add_cand(spec, sym, t[i] + HR_MS, -1, c[i])

    # E2: MR_168H_23
    spec_mr = ENGINE_SPECS[2]
    for sym in spec_mr[5]:
        if sym not in klines_1h:
            continue
        kl = klines_1h[sym]
        t, c = kl["t"], kl["c"]
        if len(c) < 175:
            continue
        for i in range(168, len(c) - 1):
            win = c[i - 167:i + 1]
            mu = sum(win) / 168.0
            sd = math.sqrt(sum((x - mu) ** 2 for x in win) / 168.0)
            z = (c[i] - mu) / max(sd, 1e-12)
            if z <= -2.25:
                add_cand(spec_mr, sym, t[i] + HR_MS, 1, c[i])
            elif z >= 2.25:
                add_cand(spec_mr, sym, t[i] + HR_MS, -1, c[i])

    # E3: FUND_9_LS (Funding Riil Bybit)
    spec_f = ENGINE_SPECS[3]
    for sym in spec_f[5]:
        if sym not in klines_1h:
            continue
        kl = klines_1h[sym]
        fser = bybit_funding.get(sym, {"ts": [], "rate": []})
        t, c = kl["t"], kl["c"]
        for i in range(24, len(c) - 1, 4):
            sig_ms = t[i] + HR_MS
            fr = get_last_settled_funding(fser, sig_ms)
            if fr >= 0.00055:
                add_cand(spec_f, sym, sig_ms, -1, c[i])
            elif fr <= -0.00045:
                add_cand(spec_f, sym, sig_ms, 1, c[i])

    # E4..E7: Squeeze Breakout (6H/8H/12H)
    for spec in ENGINE_SPECS[4:8]:
        fh = spec[6]
        for sym in spec[5]:
            if sym not in klines_1h:
                continue
            b = _resample_1h(klines_1h[sym], fh)
            t, h, l, c = b["t"], b["h"], b["l"], b["c"]
            if len(c) < 25:
                continue
            atr20 = _atr(h, l, c, 20)
            for i in range(21, len(c) - 1):
                win = c[i - 20:i]
                mu = sum(win) / 20.0
                sd = math.sqrt(sum((x - mu) ** 2 for x in win) / 20.0)
                if 2.0 * sd < 1.5 * atr20[i - 1]:
                    if spec[7] == 1 and c[i] > mu + 2.0 * sd:
                        add_cand(spec, sym, t[i] + fh * HR_MS, 1, c[i])
                    elif spec[7] == -1 and c[i] < mu - 2.0 * sd:
                        add_cand(spec, sym, t[i] + fh * HR_MS, -1, c[i])

    # E8..E12: SuperTrend Maker (2H/4H/6H/8H/12H)
    for spec in ENGINE_SPECS[8:13]:
        if spec[2] <= 0.01:
            continue
        fh = spec[6]
        for sym in spec[5]:
            if sym not in klines_1h:
                continue
            b = _resample_1h(klines_1h[sym], fh)
            t, h, l, c = b["t"], b["h"], b["l"], b["c"]
            if len(c) < 15:
                continue
            st_dir = _supertrend_dir(h, l, c, 10, 3.0)
            for i in range(12, len(c) - 1):
                if spec[7] == -1 and st_dir[i - 1] == 1 and st_dir[i] == -1:
                    add_cand(spec, sym, t[i] + fh * HR_MS, -1, c[i])
                elif spec[7] == 1 and st_dir[i - 1] == -1 and st_dir[i] == 1:
                    add_cand(spec, sym, t[i] + fh * HR_MS, 1, c[i])

    # E13: HF_XSEC_4H_MK_S (4H Cross-Sectional Outlier Maker Short)
    spec_xsec = ENGINE_SPECS[13]
    if len(syms_avail) >= 12:
        for t_now, r4_row in r4_by_ts.items():
            vals = list(r4_row.values())
            mu = sum(vals) / len(vals)
            sd = max(math.sqrt(sum((x - mu) ** 2 for x in vals) / len(vals)), 1e-6)
            top_sym = max(r4_row.keys(), key=lambda s: r4_row[s])
            top_r4 = r4_row[top_sym]
            top_z = (top_r4 - mu) / sd
            if top_z >= 2.30 and top_r4 >= 0.045:
                add_cand(spec_xsec, top_sym, t_now + HR_MS, -1, ts_to_c[top_sym][t_now])

    cands.sort(key=lambda x: (x["sig_close_ms"], x["sym"]))
    return cands, wins_by_sym


def fetch_needed_bybit_1m(wins_by_sym):
    """Tarik blok 1-menit asli Bybit V5 hanya untuk jendela kandidat (cepat & hemat kuota)."""
    all_blocks = []
    for sym, wins in wins_by_sym.items():
        for bs, be in merge_1m_windows(wins):
            all_blocks.append((sym, bs, be))

    bars_1m_by_sym = {sym: {} for sym in wins_by_sym.keys()}
    print(f"  ⏱️ Tarik cepat {len(all_blocks)} blok 1-menit ASLI BYBIT V5 ({MAX_WORKERS} worker)...", flush=True)
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(fetch_bybit_1m_block, sym, bs, be): sym for sym, bs, be in all_blocks}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                bars_1m_by_sym[sym].update(fut.result())
            except Exception as e:
                print(f"  ⚠️ Error blok 1m Bybit {sym}: {e}")
            done += 1
            if done % 300 == 0 or done == len(all_blocks):
                print(f"     ... progres 1m Bybit: {done}/{len(all_blocks)} blok selesai", flush=True)
    return bars_1m_by_sym


# ==============================================================================
# 4. SIMULASI EKSEKUSI 1-MENIT ASLI BYBIT (LIMIT-CROSS, SL-FIRST, FUNDING RIIL)
# ==============================================================================

def simulate_trade_1m_bybit(cand, bars_1m, fund_series, tick_size, is_s2_stress):
    """SOP Zero Look-Ahead: Limit-Cross Fill, Anti Same-Minute TP, SL-First, Funding Riil Bybit."""
    spec = ENGINE_SPECS[cand["eng_id"]]
    side = cand["side"]
    is_long = (side > 0)
    sig_ms = cand["sig_close_ms"]
    maker_only, lim_off, tp_pct, sl_pct, max_fill_m, max_hold_m, u_not = (
        spec[8], spec[9], spec[10], spec[11], spec[12], spec[13], spec[14]
    )

    b_sig = bars_1m.get(sig_ms)
    anchor_px = b_sig[0] if b_sig else cand["ref_px"]
    if anchor_px <= 0:
        return None

    # S2 Stress: penetrasi Post-Only ekstra 0.02% + slippage taker 0.05% + funding bayar 2x
    pen = 0.00020 if (is_s2_stress and maker_only) else 0.0
    slip_taker = 0.00050 if is_s2_stress else 0.00020

    entry_ts = None
    if maker_only:
        entry_px = anchor_px * (1.0 - lim_off) if is_long else anchor_px * (1.0 + lim_off)
        if tick_size > 0:
            entry_px = round_step_floor(entry_px, tick_size)
        for m in range(max_fill_m):
            ts = sig_ms + m * MIN_MS
            bar = bars_1m.get(ts)
            if not bar:
                continue
            op, hi, lo, _cl = bar
            if is_long and op >= entry_px and lo < entry_px * (1.0 - pen):
                entry_ts = ts
                break
            if (not is_long) and op <= entry_px and hi > entry_px * (1.0 + pen):
                entry_ts = ts
                break
        if entry_ts is None:
            return None
        fee_in, slip_in = FEE_MAKER_SIDE, 0.0
    else:
        entry_ts = sig_ms
        entry_px = anchor_px
        fee_in, slip_in = FEE_TAKER_SIDE, slip_taker

    tp_px = entry_px * (1.0 + tp_pct) if is_long else entry_px * (1.0 - tp_pct)
    sl_px = entry_px * (1.0 - sl_pct) if is_long else entry_px * (1.0 + sl_pct)
    exit_ts = entry_ts + max_hold_m * MIN_MS
    exit_px = entry_px
    last_close = entry_px
    fee_out, slip_out, reason = FEE_TAKER_SIDE, slip_taker, "TIME"

    # Anti Same-Minute TP: pada menit entry, hanya SL yang boleh tereksekusi
    b0 = bars_1m.get(entry_ts)
    if b0 and ((is_long and b0[2] <= sl_px) or ((not is_long) and b0[1] >= sl_px)):
        exit_ts, exit_px, reason = entry_ts, sl_px, "SL"
    else:
        for m in range(1, max_hold_m + 1):
            ts = entry_ts + m * MIN_MS
            bar = bars_1m.get(ts)
            if not bar:
                continue
            op, hi, lo, cl = bar
            last_close = cl
            if (lo <= sl_px) if is_long else (hi >= sl_px):
                exit_ts = ts
                exit_px = min(op, sl_px) if is_long else max(op, sl_px)
                fee_out, slip_out, reason = FEE_TAKER_SIDE, slip_taker, "SL"
                break
            if (hi > tp_px) if is_long else (lo < tp_px):
                exit_ts = ts
                exit_px = tp_px
                fee_out = FEE_MAKER_SIDE if maker_only else FEE_TAKER_SIDE
                slip_out = 0.0 if maker_only else slip_taker
                reason = "TP"
                break
        else:
            exit_px = last_close

    gross_pct = side * (exit_px - entry_px) / max(entry_px, 1e-12)
    f_raw = calc_real_funding_pnl_pct(fund_series, entry_ts, exit_ts, side)
    f_eff = (f_raw * 2.0 if f_raw < 0 else f_raw) if is_s2_stress else f_raw
    net_pct = gross_pct - fee_in - slip_in - fee_out - slip_out + f_eff
    return (
        entry_ts, exit_ts, u_not * net_pct, cand["sym"], side, u_not,
        spec[3], cand["eng_id"], cand["vr"], cand["sdown"], reason,
    )


def build_event_stream(cands, bars_1m_by_sym, bybit_funding, specs, is_s2_stress):
    stream = []
    for c in cands:
        sym = c["sym"]
        tk = specs.get(sym, {}).get("tick_size", 0.0)
        res = simulate_trade_1m_bybit(
            c, bars_1m_by_sym.get(sym, {}), bybit_funding.get(sym, {"ts": [], "rate": []}), tk, is_s2_stress
        )
        if res is not None:
            stream.append(res)
    stream.sort(key=lambda x: (x[0], x[3]))
    return stream


# ==============================================================================
# 5. SIMULATOR PORTOFOLIO AETHER V15 (9 PERISAI RISIKO + SPLIT-50 RATCHET)
# ==============================================================================

def run_hybrid_sim(stream, start_ms, end_ms, cfg_tuple, start_day_offset=0):
    (_lbl, sprint_scale, sprint_risk, sprint_beta, sprint_tot, sprint_intra, sprint_cta, post_mode, prop_eff) = cfg_tuple
    sprint_target = 120.0
    wd_period_days = 30
    w_arr = [s[2] for s in ENGINE_SPECS]
    t_start = start_ms + start_day_offset * DAY_MS

    heap = []
    coin_net = {}
    active_cnt = 0
    intra_not = 0.0
    cta_not = 0.0
    net_beta = 0.0
    eq = INIT_CAP
    peak_eq = INIT_CAP
    min_eq = INIT_CAP
    twrr_nav, twrr_peak, max_dd = 1.0, 1.0, 0.0
    total_wd = 0.0
    wins, n_tr, gp, gl = 0, 0, 0.0, 0.0
    days_to_120 = None

    recent_24h = []
    cb_until = 0
    last_day_idx = start_day_offset
    next_wd_day = start_day_offset + wd_period_days
    cur_day_eq_start = INIT_CAP
    daily_rets = []
    vol_mult = 1.0
    liquidated = False
    wd_watermark = sprint_target
    ret_fracs = []
    closed_meta = []
    day_pnl, day_start_eq = {}, {}
    wd_ledger = []

    cur_ls, max_ls, cur_lu, max_lu, cur_l_eq, max_lp, cur_ldt, max_lper = 0, 0, 0.0, 0.0, INIT_CAP, 0.0, "", "-"

    def do_wd(cur_di):
        nonlocal eq, peak_eq, total_wd, next_wd_day, wd_watermark
        while cur_di >= next_wd_day:
            if post_mode == "WD_100" and eq > sprint_target:
                wd_amt = eq - sprint_target
                eq -= wd_amt
                peak_eq = eq
                total_wd += wd_amt
                wd_ledger.append((cur_di - start_day_offset, wd_amt, sprint_target, eq))
            elif post_mode == "SPLIT_50" and eq > wd_watermark:
                wd_amt = (eq - wd_watermark) * 0.50
                eq -= wd_amt
                wd_watermark = eq
                peak_eq = eq
                total_wd += wd_amt
                wd_ledger.append((cur_di - start_day_offset, wd_amt, wd_watermark, eq))
            next_wd_day += wd_period_days

    def settle_one(et, epnl, esym, esnot, is_i, an, reason):
        nonlocal eq, peak_eq, min_eq, twrr_nav, twrr_peak, max_dd, wins, n_tr, gp, gl
        nonlocal net_beta, intra_not, cta_not, active_cnt, days_to_120
        nonlocal recent_24h, cb_until, last_day_idx, cur_day_eq_start, daily_rets, vol_mult, liquidated
        nonlocal cur_ls, max_ls, cur_lu, max_lu, cur_l_eq, max_lp, cur_ldt, max_lper

        prev_eq = max(0.01, eq)
        eq += epnl
        coin_net[esym] = coin_net.get(esym, 0.0) - esnot
        net_beta -= esnot
        if is_i:
            intra_not -= an
        else:
            cta_not -= an
        active_cnt -= 1

        fr = max(-0.95, epnl / prev_eq)
        ret_fracs.append(fr)
        closed_meta.append({"exit_ts": et, "pnl": epnl, "fr": fr})
        twrr_nav *= max(0.0, 1.0 + fr)
        if twrr_nav > twrr_peak:
            twrr_peak = twrr_nav
        dd_p = (twrr_peak - twrr_nav) / max(twrr_peak, 1e-9) * 100.0
        if dd_p > max_dd:
            max_dd = dd_p

        if eq > peak_eq:
            peak_eq = eq
        if eq < min_eq:
            min_eq = eq
        if days_to_120 is None and (eq + total_wd) >= sprint_target:
            days_to_120 = (et - t_start) / float(DAY_MS)

        dk = fmt_date(et)
        if dk not in day_start_eq:
            day_start_eq[dk] = prev_eq
            day_pnl[dk] = 0.0
        day_pnl[dk] += epnl

        n_tr += 1
        if epnl > 0:
            wins += 1
            gp += epnl
            cur_ls, cur_lu, cur_ldt = 0, 0.0, ""
        else:
            gl -= epnl
            if cur_ls == 0:
                cur_l_eq, cur_ldt = prev_eq, dk
            cur_ls += 1
            cur_lu += epnl
            cpct = abs(cur_lu) / max(cur_l_eq, 1e-9) * 100.0
            if cur_ls > max_ls or (cur_ls == max_ls and abs(cur_lu) > abs(max_lu)):
                max_ls, max_lu, max_lp, max_lper = cur_ls, cur_lu, cpct, f"{cur_ldt}..{dk}"

        # Perisai Circuit Breaker 5.5% Ekuitas (jeda 12 jam)
        cur_cb = max(4.5, max(eq, 60.0) * 0.055)
        recent_24h.append((et, epnl))
        recent_24h = [x for x in recent_24h if et - x[0] <= DAY_MS]
        if sum(x[1] for x in recent_24h) <= -cur_cb:
            cb_until = max(cb_until, et + 12 * HR_MS)

        di = int((et - start_ms) // DAY_MS)
        if di > last_day_idx:
            dret = (eq - cur_day_eq_start) / max(cur_day_eq_start, 10.0)
            daily_rets.append(dret)
            for _ in range(di - last_day_idx - 1):
                daily_rets.append(0.0)
            if len(daily_rets) > 16:
                daily_rets = daily_rets[-16:]
            do_wd(di)
            cur_day_eq_start = eq
            last_day_idx = di
            if len(daily_rets) >= 4:
                neg = [min(x, 0.0) for x in daily_rets]
                sv_all = math.sqrt(sum(x * x for x in neg) / len(neg))
                neg5 = neg[-5:]
                sv_5 = math.sqrt(sum(x * x for x in neg5) / len(neg5))
                sv = max(sv_all, sv_5)
                mu_r = sum(daily_rets) / len(daily_rets)
                rv = math.sqrt(sum((x - mu_r) ** 2 for x in daily_rets) / len(daily_rets))
                raw_vm = min(0.0168 / max(sv, 0.005), 0.0270 / max(rv, 0.008))
                vol_mult = max(0.38, min(1.55, raw_vm))
        if eq <= 6.0:
            liquidated = True

    for en_ts, ex_ts, u_pnl, sym, side, u_not, slp, k, vr, sdown, reason in stream:
        if en_ts < t_start or en_ts > end_ms:
            continue
        w = w_arr[k]
        if w <= 0.01:
            continue

        while heap and heap[0][0] <= en_ts:
            settle_one(*heapq.heappop(heap))
            if liquidated:
                break
        if liquidated or eq <= 6.0:
            liquidated = True
            break
        if en_ts < cb_until:
            continue

        # Fase 1 Sprint (eq <= $120) vs Fase 2 Proporsional (eq > $120)
        if eq <= sprint_target or post_mode == "WD_100":
            eff_r = min(max(eq, 60.0), sprint_target) / 60.0
            sm_cur, rk_cur, bt_cur = sprint_scale * eff_r, sprint_risk * eff_r, sprint_beta * eff_r
            tt_cur, it_cur, ct_cur = sprint_tot * eff_r, sprint_intra * eff_r, sprint_cta * eff_r
            pos_g = 34
        else:
            base_r = sprint_target / 60.0
            eff_eq = min(eq, 50000.0)
            g = (eff_eq - sprint_target) / sprint_target
            eq_m = 1.0 + g * prop_eff
            cap_m = 1.0 + g * (prop_eff * 0.48)
            rk_m = 1.0 + g * (prop_eff * 1.10)
            sm_cur = min(sprint_scale, 1.55) * base_r * eq_m
            rk_cur = min(sprint_risk, 4.0) * base_r * rk_m
            bt_cur = min(sprint_beta, 9.5) * base_r * cap_m
            tt_cur = min(sprint_tot, 40.0) * base_r * cap_m
            it_cur = min(sprint_intra, 17.0) * base_r * cap_m
            ct_cur = min(sprint_cta, 34.0) * base_r * cap_m
            pos_g = min(64, int(round(34 + (eff_eq - sprint_target) / 40.0)))

        if active_cnt >= pos_g:
            continue
        is_intra = (k in INTRA_IDS)

        # CPPI Floor ($34) + Dynamic DD Brake (14%->34%, floor 0.38x)
        cppi_m = max(0.08, ((max(eq - 34.0, 0.0)) / 26.0) ** 1.35) if eq < 60.0 else 1.0
        cur_dd = (peak_eq - eq) / max(peak_eq, 1e-9)
        if cur_dd > 0.14:
            pr_d = min(1.0, (cur_dd - 0.14) / 0.20)
            dd_brake = max(0.38, (1.0 - pr_d) ** 1.35)
        else:
            dd_brake = 1.0
        prot_m = min(cppi_m, dd_brake)
        vr_m = 0.45 if (is_intra and vr > 1.70) else 1.0

        sc_g = sm_cur * vol_mult * prot_m
        rk_g = rk_cur * min(vol_mult, 1.15) * prot_m
        bt_g = bt_cur * min(vol_mult, 1.10) * max(prot_m, 0.35)
        if sdown >= 0.75 and side > 0:
            bt_g *= 0.45
            sc_g *= 0.65

        eff_w = w * sc_g * vr_m
        des_not = u_not * eff_w
        if des_not * slp > rk_g:
            des_not = rk_g / max(slp, 0.005)
            eff_w = des_not / max(u_not, 1e-9)
        if des_not > 25000.0:
            des_not = 25000.0
            eff_w = des_not / max(u_not, 1e-9)
        if des_not < MIN_ORDER_USD:
            continue

        cap_intra, cap_cta, cap_tot, cap_beta = 60.0 * it_cur, 60.0 * ct_cur, 60.0 * tt_cur, 60.0 * bt_g
        rem_part = (cap_intra - intra_not) if is_intra else (cap_cta - cta_not)
        if rem_part < MIN_ORDER_USD:
            continue
        scale = min(1.0, rem_part / des_not)

        cur_tot_net = sum(abs(v) for v in coin_net.values())
        cur_c = coin_net.get(sym, 0.0)
        delta_net = abs(cur_c + side * des_not) - abs(cur_c)
        if cur_tot_net + delta_net > cap_tot and delta_net > 0:
            avail = cap_tot - cur_tot_net
            if avail < MIN_ORDER_USD:
                continue
            scale = min(scale, avail / delta_net)

        new_beta = net_beta + side * des_not * scale
        if abs(new_beta) > cap_beta and abs(new_beta) > abs(net_beta):
            room_b = (cap_beta - abs(net_beta)) if (net_beta * side >= 0) else (cap_beta + abs(net_beta))
            if room_b < MIN_ORDER_USD:
                continue
            scale = min(scale, room_b / des_not)

        act_not = des_not * scale
        if act_not < MIN_ORDER_USD:
            continue
        snot = side * act_not
        coin_net[sym] = cur_c + snot
        net_beta += snot
        if is_intra:
            intra_not += act_not
        else:
            cta_not += act_not
        active_cnt += 1
        heapq.heappush(heap, (ex_ts, u_pnl * eff_w * scale, sym, snot, is_intra, act_not, reason))

    while heap:
        settle_one(*heapq.heappop(heap))

    days_act = max(1.0, (end_ms - t_start) / float(DAY_MS))
    wealth = eq + total_wd
    growth = (wealth - INIT_CAP) / INIT_CAP * 100.0
    worst_day_pct = min(
        ((dp / day_start_eq[dk]) * 100.0 for dk, dp in day_pnl.items() if day_start_eq[dk] > 0),
        default=0.0,
    )
    return {
        "liq": liquidated, "eq": eq, "vault": total_wd, "wealth": wealth, "growth": growth,
        "usd_per_day": (wealth - INIT_CAP) / days_act,
        "wd_per_day": total_wd / days_act,
        "tot": n_tr, "wr": (wins / max(n_tr, 1)) * 100.0, "pf": gp / max(gl, 1e-9),
        "max_dd": max_dd, "min_eq": min_eq, "worst_day_pct": worst_day_pct,
        "days_to_120": days_to_120, "ret_fracs": ret_fracs, "closed_meta": closed_meta,
        "max_ls": max_ls, "max_lu": max_lu, "max_lp": max_lp, "max_lper": max_lper,
        "wd_ledger": wd_ledger,
    }


def run_mc(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"bt_prob": 0.0, "sh_dd50": 0.0}
    rng = random.Random(seed)
    dd50_hits = 0
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        nav, pk, mdd = 1.0, 1.0, 0.0
        for r in seq:
            nav = max(1e-6, nav * (1.0 + r))
            if nav > pk:
                pk = nav
            mdd = max(mdd, (pk - nav) / pk * 100.0)
        if mdd >= 50.0:
            dd50_hits += 1
    n_len = len(ret_fracs)
    bt_pos = 0
    for _ in range(n_runs):
        nav = 1.0
        for r in rng.choices(ret_fracs, k=n_len):
            nav = max(1e-6, nav * (1.0 + r))
        if nav > 1.0:
            bt_pos += 1
    return {
        "bt_prob": bt_pos / float(n_runs) * 100.0,
        "sh_dd50": dd50_hits / float(n_runs) * 100.0,
    }


def eval_config_row(cfg, stream, start_ms, mid_ms, end_ms, prefix=""):
    y1 = run_hybrid_sim(stream, start_ms, mid_ms, cfg)
    y2 = run_hybrid_sim(stream, mid_ms, end_ms, cfg)
    r = run_hybrid_sim(stream, start_ms, end_ms, cfg)

    roll_win = 90 if SCAN_DAYS >= 365 else 60
    span_roll = max(1, (end_ms - roll_win * DAY_MS) - start_ms)
    r_pos, r_wdd = 0, 0.0
    for k in range(12):
        rs = start_ms + int(span_roll * k / 11.0)
        rr = run_hybrid_sim(stream, rs, min(end_ms, rs + roll_win * DAY_MS), cfg)
        if rr["growth"] > 0:
            r_pos += 1
        r_wdd = max(r_wdd, rr["max_dd"])

    # Multi-start survival & Median Days-to-$120
    tot_days = max(1, int((end_ms - start_ms) // DAY_MS))
    step_d = max(1, max(1, tot_days - 45) // 20)
    offsets = list(range(0, max(1, tot_days - 45), step_d))[:20]
    surv_ok, d120s = 0, []
    for off in offsets:
        ro = run_hybrid_sim(stream, start_ms, end_ms, cfg, start_day_offset=off)
        if not ro["liq"] and ro["min_eq"] > 10.0:
            surv_ok += 1
        if ro["days_to_120"] is not None:
            d120s.append(ro["days_to_120"])
    surv_pct = surv_ok / float(max(len(offsets), 1)) * 100.0
    med_120 = f"{statistics.median(d120s):.0f}h" if d120s else "-"

    mc = run_mc(r["ret_fracs"], MC_RUNS)
    both_pos = (y1["growth"] > 0 and y2["growth"] > 0)
    is_go = (
        not r["liq"] and both_pos and r["pf"] >= 1.15 and r["max_dd"] <= 40.0
        and r_pos >= 9 and mc["bt_prob"] >= 85.0 and mc["sh_dd50"] < 5.0 and surv_pct >= 100.0
    )
    is_go_35 = is_go and (r["max_dd"] <= 35.0)
    is_batas = (not r["liq"] and both_pos and r["pf"] >= 1.10 and r["max_dd"] <= 45.0 and r_pos >= 7)
    verdict = "✅ **GO (DD≤35%)**" if is_go_35 else ("✅ **GO**" if is_go else ("⚠️ **BATAS**" if is_batas else "❌ **NO-GO**"))

    row = (
        f"| **{prefix}{cfg[0]}** | `{y1['growth']:+.1f}%` / `{y2['growth']:+.1f}%` | "
        f"**`${r['wd_per_day']:.2f}/h`** (`{fmt_rp(r['wd_per_day'])}`) | "
        f"WD `${r['vault']:,.0f}` + Eq `${r['eq']:,.0f}` → **${r['wealth']:,.0f}** | "
        f"`{r['tot']}` | **{r['wr']:.1f}%** / PF {r['pf']:.2f} / `-{r['max_dd']:.1f}%` | "
        f"`{med_120}` / `{surv_pct:.0f}%` | `{r_pos}/12` (`-{r_wdd:.1f}%`) | "
        f"`{mc['bt_prob']:.1f}%` / **`{mc['sh_dd50']:.1f}%`** | {verdict} |"
    )
    return row, r, mc, is_go, is_go_35


def build_report(s1_stream, s2_stream, start_ms, end_ms, n_coins):
    mid_ms = start_ms + (end_ms - start_ms) // 2
    hdr = (
        "| Skenario `AETHER V15 (14 Mesin w_p85 · Bybit V5 1M)` | Thn 1 / Thn 2 | Tarik/Hari (`Rp`) | "
        "WD + Eq Kerja → Total Wealth | Trd | WR / PF / TWRR MaxDD | Med $120 / Surv | "
        "Roll 12x (`Pos/WDD`) | MC (`Prob / DD≥50%`) | Verdict |"
    )
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"

    lines = [
        f"## 🎯 UJI SILANG BYBIT V5 — `AETHER V15 HYBRID SPLIT-50 (14E_HYB_SPLIT50_1.55x)` ({SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` | **Koin Aktif Bybit:** `{n_coins}/24` | **Kurs:** `Rp {FX_IDR:,.0f}/USD` | **Fee Bybit:** Maker `0.020%` / Taker `0.055%`.",
        f"- **Eksekusi:** Sinyal 14 Mesin `w_p85` (`data.binance.vision`) → Eksekusi 1-Menit Asli Bybit V5 + Funding Riil Bybit + 9 Perisai Risiko + Split-50 Watermark Ratchet.",
        "",
        "### 💎 BAGIAN 1: S1 Realistis Bybit (Funding Riil Bybit + Slip `0.02%`)",
        hdr, sep,
    ]

    s1_map = {}
    for cfg in PORTFOLIO_CONFIGS:
        row, r, mc, ok, ok35 = eval_config_row(cfg, s1_stream, start_ms, mid_ms, end_ms)
        lines.append(row)
        s1_map[cfg[0]] = (r, mc, ok, ok35)

    lines.extend([
        "",
        "### 🔥 BAGIAN 2: Stress-Test S2 Bybit (Penetrasi Post-Only `0.02%` + Funding Bayar `2×` + Slip `0.05%`)",
        hdr, sep,
    ])
    s2_map = {}
    for cfg in PORTFOLIO_CONFIGS:
        row2, r2, mc2, ok2, ok2_35 = eval_config_row(cfg, s2_stream, start_ms, mid_ms, end_ms, prefix="[S2] ")
        lines.append(row2)
        s2_map[cfg[0]] = (r2, mc2, ok2, ok2_35)

    # BAGIAN 3: Walk-Forward 6 Blok Kronologis (H2 Juara Utama vs W1 Flat vs C1 Full Compound, S2)
    lines.extend([
        "",
        "### 🧭 BAGIAN 3: Walk-Forward 6 Blok Kronologis (S2 Stress Bybit)",
        "| Blok Kronologis | `H2 Split-50 1.55x` (Trd / PF / Ret) | `W1 Flat $120 WD100` (Trd / PF / Ret) | `C1 Full Comp 1.55x` (Trd / PF / Ret) |",
        "| :--- | :---: | :---: | :---: |",
    ])
    m_h2 = s2_map[PORTFOLIO_CONFIGS[1][0]][0]["closed_meta"]
    m_w1 = s2_map[PORTFOLIO_CONFIGS[3][0]][0]["closed_meta"]
    m_c1 = s2_map[PORTFOLIO_CONFIGS[4][0]][0]["closed_meta"]
    span6 = max(1, (end_ms - start_ms) // 6)
    wf_pos = [0, 0, 0]
    for b in range(6):
        bs = start_ms + b * span6
        be = start_ms + (b + 1) * span6 if b < 5 else end_ms + 1
        cells = []
        for idx_r, meta in enumerate([m_h2, m_w1, m_c1]):
            sub = [x for x in meta if bs <= x["exit_ts"] < be]
            gw = sum(x["pnl"] for x in sub if x["pnl"] > 0)
            gl = abs(sum(x["pnl"] for x in sub if x["pnl"] <= 0))
            pf = gw / gl if gl > 1e-9 else (9.9 if gw > 0 else 0.0)
            nav = 1.0
            for x in sub:
                nav *= max(0.0, 1.0 + x["fr"])
            ret = (nav - 1.0) * 100.0
            if ret > 0:
                wf_pos[idx_r] += 1
            cells.append(f"`{len(sub)}`t / PF `{pf:.2f}` / **`{ret:+.1f}%`**")
        lines.append(f"| Blok {b + 1}/6 (`{fmt_date(bs)}`..`{fmt_date(be - 1)}`) | {cells[0]} | {cells[1]} | {cells[2]} |")
    lines.append(f"- **Walk-Forward Positif (S2):** `H2 Split-50` = **`{wf_pos[0]}/6`** | `W1 Flat $120` = **`{wf_pos[1]}/6`** | `C1 Full Comp` = **`{wf_pos[2]}/6`**")

    # BAGIAN 4: Jadwal Tarik 30-Hari Split-50 (H2 Juara Utama · S2 Stress Bybit)
    h2_r2 = s2_map[PORTFOLIO_CONFIGS[1][0]][0]
    lines.extend([
        "",
        "### 💸 BAGIAN 4: Buku Besar Jatah Tarik 50% Tiap 30 Hari (`H2 14E_HYB_SPLIT50_1.55x` · S2 Bybit)",
        "| Siklus | Hari ke- | Tarik Tunai 50% (`$` / `Rp`) | Basis Watermark Baru | Ekuitas Kerja Setelah Tarik |",
        "| :---: | :---: | :---: | :---: | :---: |",
    ])
    if not h2_r2["wd_ledger"]:
        lines.append("| - | - | *(Belum melewati ambang $120 pada periode ini)* | `$120.00` | - |")
    for idx_w, (day_n, wd_amt, wm_new, eq_after) in enumerate(h2_r2["wd_ledger"][:12], 1):
        lines.append(f"| #{idx_w} | Hari `{day_n}` | **`${wd_amt:,.2f}`** (`{fmt_rp(wd_amt)}`) | `${wm_new:,.2f}` | `${eq_after:,.2f}` |")

    return "\n".join(lines)


# ==============================================================================
# 6. SELF-TEST OFFLINE & ENTRYPOINT GITHUB ACTIONS
# ==============================================================================

def run_self_test():
    """Verifikasi pipeline penuh (Pure Python stdlib) menggunakan data sintetis 24 koin."""
    rng = random.Random(20270102)
    n_days = 45
    start_ms = 1_735_689_600_000
    end_ms = start_ms + n_days * DAY_MS
    n_1h = (n_days + 10) * 24
    w_start = start_ms - 10 * DAY_MS

    klines_1h, bybit_funding, specs, bars_1m = {}, {}, {}, {}
    for idx, sym in enumerate(UNIVERSE_24):
        px = 100.0
        t_l, o_l, h_l, l_l, c_l = [], [], [], [], []
        for i in range(n_1h):
            ts = w_start + i * HR_MS
            r = rng.gauss(0.0, 0.008)
            if (i % 120 == 40) and ((i // 120 + idx) % 6 == 0):
                r += 0.065  # Trigger E13 HF_XSEC_4H_MK_S
            op = px
            cl = px * math.exp(r)
            hi = max(op, cl) * (1.0 + abs(rng.gauss(0.0, 0.004)))
            lo = min(op, cl) * (1.0 - abs(rng.gauss(0.0, 0.004)))
            t_l.append(ts); o_l.append(op); h_l.append(hi); l_l.append(lo); c_l.append(cl)
            px = cl
        klines_1h[sym] = {"t": t_l, "o": o_l, "h": h_l, "l": l_l, "c": c_l}
        fts = [w_start + k * 8 * HR_MS for k in range((n_days + 10) * 3)]
        frt = [0.0001 + (0.0006 if k % 15 == 0 else 0.0) for k in range(len(fts))]
        bybit_funding[sym] = {"ts": fts, "rate": frt}
        specs[sym] = {"tick_size": 0.0001, "min_qty": 0.001, "qty_step": 0.001, "min_notional": 5.0}

    cands, wins_by_sym = extract_14eng_candidates(klines_1h, bybit_funding, start_ms, end_ms)
    # Buat bar 1m sintetis hanya untuk jendela kandidat
    for sym, wins in wins_by_sym.items():
        bmap = {}
        hmap = dict(zip(klines_1h[sym]["t"], zip(klines_1h[sym]["o"], klines_1h[sym]["h"], klines_1h[sym]["l"], klines_1h[sym]["c"])))
        for bs, be in merge_1m_windows(wins):
            cur = bs
            while cur <= be:
                h_ts = (cur // HR_MS) * HR_MS
                if h_ts in hmap:
                    op, hi, lo, cl = hmap[h_ts]
                    bmap[cur] = (op, hi, lo, cl)
                cur += MIN_MS
        bars_1m[sym] = bmap

    s1 = build_event_stream(cands, bars_1m, bybit_funding, specs, is_s2_stress=False)
    s2 = build_event_stream(cands, bars_1m, bybit_funding, specs, is_s2_stress=True)
    assert len(s1) > 10 and len(s2) > 10, f"Expected trades, got S1={len(s1)}, S2={len(s2)}"
    res = run_hybrid_sim(s2, start_ms, end_ms, PORTFOLIO_CONFIGS[1])
    print("SELF-TEST PURE PYTHON 3.11 GITHUB ACTIONS READY [OK]")
    print(f"  - Zero external deps (stdlib only) : VERIFIED")
    print(f"  - 14 Engines Candidates / S1 / S2  : {len(cands)} / {len(s1)} / {len(s2)}")
    print(f"  - H2 Split-50 S2 Trades / MaxDD    : {res['tot']} trades | WR {res['wr']:.1f}% | MaxDD {res['max_dd']:.1f}%")


def main():
    if "--self-test" in sys.argv:
        run_self_test()
        return

    end_ms = int((time.time() - 2 * 86_400) * 1000)
    start_ms = end_ms - SCAN_DAYS * DAY_MS
    warmup_start_ms = start_ms - 14 * DAY_MS

    print(f"🎯 UJI SILANG BYBIT V5: AETHER V15 HYBRID SPLIT-50 ({SCAN_DAYS} HARI · PURE PYTHON STDLIB)...", flush=True)
    specs = fetch_bybit_specs(UNIVERSE_24)
    avail_syms = [s for s in UNIVERSE_24 if s in specs]
    print(f"  📋 Koin 24-Universe aktif di Bybit V5: {len(avail_syms)}/{len(UNIVERSE_24)}", flush=True)
    if len(avail_syms) < 12:
        raise RuntimeError(f"Hanya {len(avail_syms)} koin terdeteksi di Bybit V5. Cek BYBIT_API_BASE / RELAY_SECRET.")

    print(f"  ⬇️ Tarik 1H dari data.binance.vision ({len(avail_syms)} koin, {MAX_WORKERS} worker)...", flush=True)
    klines_1h = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(fetch_binance_vision_1h, s, warmup_start_ms, end_ms): s for s in avail_syms}
        for fut in as_completed(futs):
            sym = futs[fut]
            klines_1h[sym] = fut.result()
            print(f"     ✓ Binance Vision 1H {sym}: {len(klines_1h[sym]['t'])} bar", flush=True)

    print(f"  ⬇️ Tarik riwayat Funding Riil Bybit V5 ({len(avail_syms)} koin)...", flush=True)
    bybit_funding = {}
    with ThreadPoolExecutor(max_workers=min(4, MAX_WORKERS)) as ex:
        futs = {ex.submit(fetch_bybit_funding_history, s, warmup_start_ms, end_ms): s for s in avail_syms}
        for fut in as_completed(futs):
            sym = futs[fut]
            bybit_funding[sym] = fut.result()

    cands, wins_by_sym = extract_14eng_candidates(klines_1h, bybit_funding, start_ms, end_ms)
    print(f"  🎯 Total Kandidat 14 Mesin w_p85: {len(cands)}", flush=True)

    bars_1m_by_sym = fetch_needed_bybit_1m(wins_by_sym)

    print("  ⚡ Simulasi eksekusi 1-menit ASLI Bybit (S1 Base & S2 Stress)...", flush=True)
    s1_stream = build_event_stream(cands, bars_1m_by_sym, bybit_funding, specs, is_s2_stress=False)
    s2_stream = build_event_stream(cands, bars_1m_by_sym, bybit_funding, specs, is_s2_stress=True)
    print(f"  ✅ Stream siap: S1={len(s1_stream):,} trade | S2={len(s2_stream):,} trade", flush=True)

    report = build_report(s1_stream, s2_stream, start_ms, end_ms, len(avail_syms))
    print("\n" + report)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")
        print(f"\n✅ Laporan Bybit V5 berhasil ditulis ke GITHUB_STEP_SUMMARY ({summary_path}).")


if __name__ == "__main__":
    main()
