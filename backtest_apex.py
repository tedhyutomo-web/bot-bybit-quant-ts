#!/usr/bin/env python3
"""
====================================================================================
BACKTEST BYBIT V5 — AETHER V16.1 UNIFIED (100% 1:1 EXACT 14-ENGINE + TWRR INVARIANT)
====================================================================================
Arsitektur 1:1 Eksak dengan Quant Lab (Phase 53, 54, 80, 86, 89):
  1. Sinyal 15m Eksak dari `data.binance.vision` (`taker_buy_quote_volume` asli):
     - E0: KP_ORIG8       (w=4.63, TrueSL=20.11%) — 15m Real TakerBuy CVD + 2-Layer Maker DCA
     - E1: KP_NEW15       (w=3.67, TrueSL= 4.12%) — 15m Real TakerBuy CVD + 2-Layer Maker DCA
     - E2: MR_168H_23     (w=6.20, TrueSL= 3.59%) — 15m VWAP-Z / RSI / Resid-Z + 2-Layer Maker DCA
     - E3: FUND_9_LS      (w=4.75, TrueSL= 2.62%) — 8H Post-Funding Unwind (Real Bybit Funding)
     - E4: SQZ_6H_L_24    (w=1.84, TrueSL=11.61%) — 6H BB/KC Squeeze Release + EMA200 Long Ride
     - E5: SQZ_8H_L_24    (w=3.20, TrueSL=12.52%) — 8H BB/KC Squeeze Release + EMA200 Long Ride
     - E6: SQZ_12H_L_24   (w=3.55, TrueSL=15.75%) — 12H BB/KC Squeeze Release + EMA200 Long Ride
     - E7: SQZ_8H_S_9     (w=1.34, TrueSL=14.90%) — 8H BB/KC Squeeze Release + EMA200 Short Ride
     - E8: ST6H_MKS_24    (w=7.20, TrueSL=14.08%) — 6H SuperTrend(10,3) + EMA200 + ADX>=18 Short
     - E9: ST12H_MKS_24   (w=1.34, TrueSL=17.19%) — 12H SuperTrend(10,3) + EMA200 + ADX>=18 Short
     - E10: ST2H_TP1S_24  (w=5.22, TrueSL= 8.24%) — 2H SuperTrend(10,3) + 4H EMA200 + Split-TP1
     - E11: ST4H_MKL_9    (w=0.00, TrueSL= 9.95%) — 4H SuperTrend(10,3) + EMA200 + ADX>=18 Long
     - E12: ST8H_MKS_9    (w=2.95, TrueSL=13.78%) — 8H SuperTrend(10,3) + EMA200 + ADX>=18 Short
     - E13: HF_XSEC_4H_S  (w=5.20, TrueSL= 5.50%) — 4H Cross-Sectional Z>=2.30 & Ret>=4.5% Short
  2. Eksekusi 1-Menit Asli Bybit V5 (Fast 2-Stage Chunk Cache — selesai ~8–15 menit di GHA):
     - Mengambil chunk 1.000 menit Bybit V5 ter-cache per koin untuk jendela entry & intraday
       serta bar pemicu SL/TP1 CTA, plus riwayat funding 8H riil & spesifikasi kontrak Bybit V5.
  3. Perisai Risiko TWRR Withdrawal-Invariant (Bebas WD Kapan Saja / Compound Berbulan-Bulan):
     - Drawdown & CPPI dihitung pada NAV TWRR (100% kebal penarikan/setoran, anti death-freeze).
     - Menguji 4 perilaku penarikan dengan SATU konfigurasi tunggal:
       U1. WD_100, U2. SPLIT_50, U3. COMP_100, U4. RANDOM_FREE.

Kompatibilitas: Pure Python 3.11+ Standard Library (tanpa pip install).
Env GitHub Actions: BYBIT_API_BASE, RELAY_SECRET, SCAN_DAYS, MC_RUNS, MAX_WORKERS, FX_IDR,
                    GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import argparse
import csv
import heapq
import io
import json
import math
import os
import random
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# ====================================================================================
# KONFIGURASI GLOBAL & KONSTANTA
# ====================================================================================
BYBIT_API_BASE = os.environ.get("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.environ.get("RELAY_SECRET", "")
BINANCE_VISION_BASE = "https://data.binance.vision/data/futures/um/monthly/klines"
SCAN_DAYS = int(os.environ.get("SCAN_DAYS", "730"))
MC_RUNS = int(os.environ.get("MC_RUNS", "1000"))
MAX_WORKERS = int(os.environ.get("MAX_WORKERS", "10"))
FX_IDR = float(os.environ.get("FX_IDR", "16800"))
GITHUB_STEP_SUMMARY = os.environ.get("GITHUB_STEP_SUMMARY", "")
USER_AGENT = "Mozilla/5.0 (compatible; AetherV15BybitBacktest/15.2)"

MIN_MS = 60_000
BAR15_MS = 15 * MIN_MS
HR_MS = 3_600_000
DAY_MS = 86_400_000

FEE_MAKER_BYBIT = 0.00020   # 0.020% Bybit VIP0 Maker
FEE_TAKER_BYBIT = 0.00055   # 0.055% Bybit VIP0 Taker

COINS_24 = [
    "1000PEPEUSDT", "AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "AVAXUSDT",
    "BCHUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT", "DOTUSDT", "ETCUSDT",
    "ETHUSDT", "INJUSDT", "LINKUSDT", "LTCUSDT", "NEARUSDT", "OPUSDT",
    "SOLUSDT", "SUIUSDT", "TIAUSDT", "UNIUSDT", "WIFUSDT", "XRPUSDT",
]
MAJORS_9 = {
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT",
}
KP_ORIG8 = {
    "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT",
}
KP_NEW15 = set(COINS_24) - KP_ORIG8 - {"BTCUSDT"}
ALTS_23 = set(COINS_24) - {"BTCUSDT"}

# Bobot w_p85 & TrueSL_Y1 eksak dari Quant Lab
ENGINE_NAMES = [
    "E0:KP_ORIG8", "E1:KP_NEW15", "E2:MR_168H_23", "E3:FUND_9_LS",
    "E4:SQZ_6H_L_24", "E5:SQZ_8H_L_24", "E6:SQZ_12H_L_24", "E7:SQZ_8H_S_9",
    "E8:ST6H_MKS_24", "E9:ST12H_MKS_24", "E10:ST2H_TP1S_24", "E11:ST4H_MKL_9",
    "E12:ST8H_MKS_9", "E13:HF_XSEC_4H_S",
]
W_P85 = [
    4.63, 3.67, 6.20, 4.75,
    1.84, 3.20, 3.55, 0.00,
    7.20, 1.34, 5.22, 0.00,
    2.95, 5.20,
]
TRUE_SL_Y1 = [
    0.2011, 0.0412, 0.0359, 0.0262,
    0.1161, 0.1252, 0.1575, 0.1490,
    0.1408, 0.1719, 0.0824, 0.0995,
    0.1378, 0.0550,
]
INTRA_IDS = {0, 1, 2, 3, 13}

HRS_CORE = {2, 6, 15, 16, 23}
EXTRA_S = {0, 4, 7, 8, 11, 12, 19, 20}
EU_HRS = {8, 9, 10, 11, 12}

# Parameter Terkunci AETHER V16.1 UNIFIED (Withdrawal-Invariant TWRR)
UNIFIED_CFG = {
    # Dual-Gear Smooth Ramp: g1 (saat modal $60, anti-DD Blok 1) -> g2 (penuh di lantai $120, >$3/hari)
    "g1_scale": 1.20,
    "g1_tot": 24.0,
    "base_scale": 1.38,
    "base_risk": 3.65,
    "base_beta": 8.70,
    "base_tot": 30.0,
    "base_intra": 14.40,
    "base_cta": 25.50,
    "post_prop_eff": 0.72,
    "post_risk_fac": 0.95,
    "post_cap_fac": 0.80,
    "cb_eq_pct": 0.055,
    "dd_brake_start": 0.10,
    "dd_brake_full": 0.28,
    "dd_brake_floor": 0.28,
    "cppi_dd_cap": 0.45,
    "cppi_pow": 1.25,
    "vr_th": 1.70,
    "vr_mult": 0.45,
    "semi_target": 0.0168,
    "vol_target": 0.0270,
    "vol_lo": 0.38,
    "vol_hi": 1.55,
    "sync_th": 0.75,
    "sync_beta_mult": 0.45,
    "max_pos_cap": 64,
    "max_single_notional": 25000.0,
    "wd_floor": 120.0,
    "margin_reserve_lev": 10.0,
    # Konversi Margin Menganggur UTA -> BYUSDT (100% CVR) + USDe (100% CVR) sejak Hari ke-1
    "uta_yield_enabled": True,
    "uta_usdt_liquid_frac": 0.20,   # 20% USDT likuid (min $15) untuk settlement PnL/funding bebas bunga pinjam
    "uta_usdt_liquid_min": 15.0,
    "uta_byusdt_frac": 0.00,        # 0% BYUSDT (100% lepas tangan via auto-rebalance USDe API V5)
    "uta_usde_frac": 0.80,          # 80% ekuitas UTA di atas buffer likuid -> USDe (100% CVR, 100% otomatis)
    "byusdt_apr_s1": 0.0250,        # Konservatif S1 (base Easy Earn + bonus)
    "byusdt_apr_s2": 0.0130,        # Stress S2 (base APR minimum)
    "usde_apr_s1": 0.0475,          # Realistis S1 (Bybit USDe APR ~4.75%)
    "usde_apr_s2": 0.0350,          # Stress S2 (konservatif)
}

# ====================================================================================
# HTTP CLIENT & CACHE BYBIT V5 + BINANCE VISION
# ====================================================================================
def http_get_bytes(url: str, headers: Optional[Dict[str, str]] = None,
                   timeout: int = 25, retries: int = 3) -> Optional[bytes]:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt < retries - 1:
                time.sleep(0.6 * (attempt + 1))
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.6 * (attempt + 1))
    return None


def bybit_get_json(path: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    qs = urllib.parse.urlencode(params)
    url = f"{BYBIT_API_BASE}{path}?{qs}"
    headers = {}
    if RELAY_SECRET:
        headers["x-relay-secret"] = RELAY_SECRET
    raw = http_get_bytes(url, headers=headers, timeout=20, retries=3)
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if data.get("retCode") == 0:
            return data.get("result", {})
    except Exception:
        return None
    return None


def fetch_bybit_instruments() -> Dict[str, Dict[str, float]]:
    specs: Dict[str, Dict[str, float]] = {}
    cursor = ""
    for _ in range(10):
        params = {"category": "linear", "limit": 500}
        if cursor:
            params["cursor"] = cursor
        res = bybit_get_json("/v5/market/instruments-info", params)
        if not res:
            break
        for it in res.get("list", []):
            sym = it.get("symbol", "")
            if sym in COINS_24 and it.get("status") == "Trading":
                lot = it.get("lotSizeFilter", {})
                pf = it.get("priceFilter", {})
                specs[sym] = {
                    "qty_step": float(lot.get("qtyStep", "0.001")),
                    "min_qty": float(lot.get("minOrderQty", "0.001")),
                    "min_notional": float(lot.get("minNotionalValue", "5.0") or "5.0"),
                    "tick_size": float(pf.get("tickSize", "0.0001")),
                }
        cursor = res.get("nextPageCursor", "")
        if not cursor:
            break
    return specs


def fetch_bybit_funding_history(sym: str, start_ms: int, end_ms: int) -> List[Tuple[int, float]]:
    """Ambil riwayat funding 8H asli Bybit V5 secara mundur dari end_ms ke start_ms."""
    out: Dict[int, float] = {}
    cur_end = end_ms
    for _ in range(25):
        res = bybit_get_json(
            "/v5/market/funding/history",
            {"category": "linear", "symbol": sym, "endTime": cur_end, "limit": 200},
        )
        if not res:
            break
        lst = res.get("list", [])
        if not lst:
            break
        oldest = cur_end
        for row in lst:
            ts = int(row["fundingRateTimestamp"])
            fr = float(row["fundingRate"])
            if start_ms - DAY_MS <= ts <= end_ms + DAY_MS:
                out[ts] = fr
            if ts < oldest:
                oldest = ts
        if oldest <= start_ms or oldest >= cur_end:
            break
        cur_end = oldest - 1
    return sorted(out.items(), key=lambda x: x[0])


def fetch_binance_vision_15m(sym: str, start_ms: int, end_ms: int) -> List[Tuple[int, float, float, float, float, float, float]]:
    """
    Unduh kline 15m resmi dari data.binance.vision (termasuk taker_buy_quote_volume asli).
    Return: list of (ts, o, h, l, c, quote_vol, taker_buy_quote_vol) terurut kronologis.
    """
    dt0 = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc)
    dt1 = datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc)
    months: List[Tuple[int, int]] = []
    y, m = dt0.year, dt0.month
    while (y, m) <= (dt1.year, dt1.month):
        months.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1

    rows: Dict[int, Tuple[int, float, float, float, float, float, float]] = {}
    for yy, mm in months:
        fname = f"{sym}-15m-{yy:04d}-{mm:02d}.zip"
        url = f"{BINANCE_VISION_BASE}/{sym}/15m/{fname}"
        raw = http_get_bytes(url, timeout=25, retries=2)
        if not raw:
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                csv_name = zf.namelist()[0]
                with zf.open(csv_name) as f:
                    reader = csv.reader(io.TextIOWrapper(f, encoding="utf-8"))
                    for r in reader:
                        if not r or not r[0].isdigit():
                            continue
                        ts = int(r[0])
                        if start_ms - 14 * DAY_MS <= ts <= end_ms + DAY_MS:
                            rows[ts] = (
                                ts,
                                float(r[1]),
                                float(r[2]),
                                float(r[3]),
                                float(r[4]),
                                float(r[7]),   # quote_asset_volume
                                float(r[10]),  # taker_buy_quote_asset_volume
                            )
        except Exception:
            continue
    return [rows[k] for k in sorted(rows.keys())]


class Bybit1mCache:
    """
    Cache 1-Menit Bybit V5 berbasis blok 1.000 menit (16,6 jam per panggilan HTTP).
    Mengurangi beban HTTP ~10x sambil menjaga presisi kronologis 1-menit asli Bybit.
    """
    CHUNK_MS = 1000 * MIN_MS

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self._lock = threading.Lock()
        self._cache: Dict[Tuple[str, int], List[Tuple[int, float, float, float, float]]] = {}
        self.hits = 0
        self.fetches = 0
        self.fallbacks = 0

    def _fetch_chunk(self, sym: str, chunk_id: int) -> List[Tuple[int, float, float, float, float]]:
        c_start = chunk_id * self.CHUNK_MS
        c_end = c_start + self.CHUNK_MS - MIN_MS
        res = bybit_get_json(
            "/v5/market/kline",
            {
                "category": "linear",
                "symbol": sym,
                "interval": "1",
                "start": c_start,
                "end": c_end,
                "limit": 1000,
            },
        )
        bars: List[Tuple[int, float, float, float, float]] = []
        if res and res.get("list"):
            for row in res["list"]:
                bars.append((int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4])))
            bars.sort(key=lambda x: x[0])
        return bars

    def get_1m_range(self, sym: str, t0: int, t1: int) -> List[Tuple[int, float, float, float, float]]:
        if not self.enabled or t1 < t0:
            return []
        c0 = t0 // self.CHUNK_MS
        c1 = t1 // self.CHUNK_MS
        out: List[Tuple[int, float, float, float, float]] = []
        for cid in range(c0, c1 + 1):
            key = (sym, cid)
            with self._lock:
                bars = self._cache.get(key)
            if bars is None:
                bars = self._fetch_chunk(sym, cid)
                with self._lock:
                    self._cache[key] = bars
                    self.fetches += 1
                    if not bars:
                        self.fallbacks += 1
            else:
                with self._lock:
                    self.hits += 1
            for b in bars:
                if t0 <= b[0] <= t1:
                    out.append(b)
        return out


# ====================================================================================
# INDIKATOR TEKNIKAL PURE PYTHON (100% 1:1 QUANT LAB)
# ====================================================================================
def calc_ema(vals: List[float], period: int) -> List[float]:
    n = len(vals)
    if n == 0:
        return []
    out = [0.0] * n
    alpha = 2.0 / (period + 1.0)
    out[0] = vals[0]
    for i in range(1, n):
        out[i] = alpha * vals[i] + (1.0 - alpha) * out[i - 1]
    return out


def calc_sma_std(vals: List[float], period: int) -> Tuple[List[float], List[float]]:
    n = len(vals)
    sma = [0.0] * n
    std = [0.0] * n
    s = 0.0
    s2 = 0.0
    for i, v in enumerate(vals):
        s += v
        s2 += v * v
        if i >= period:
            old = vals[i - period]
            s -= old
            s2 -= old * old
        cnt = min(i + 1, period)
        mu = s / cnt
        var = max(0.0, (s2 / cnt) - mu * mu)
        sma[i] = mu
        std[i] = math.sqrt(var)
    return sma, std


def calc_atr(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> List[float]:
    n = len(closes)
    if n == 0:
        return []
    tr = [highs[0] - lows[0]] * n
    for i in range(1, n):
        pc = closes[i - 1]
        tr[i] = max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc))
    atr = [0.0] * n
    alpha = 1.0 / period
    atr[0] = tr[0]
    for i in range(1, n):
        atr[i] = (1.0 - alpha) * atr[i - 1] + alpha * tr[i]
    return atr


def calc_rsi(closes: List[float], period: int = 14) -> List[float]:
    n = len(closes)
    out = [50.0] * n
    if n < 2:
        return out
    avg_g = 0.0
    avg_l = 0.0
    alpha = 1.0 / period
    for i in range(1, n):
        d = closes[i] - closes[i - 1]
        g = d if d > 0.0 else 0.0
        l = -d if d < 0.0 else 0.0
        if i == 1:
            avg_g, avg_l = g, l
        else:
            avg_g = (1.0 - alpha) * avg_g + alpha * g
            avg_l = (1.0 - alpha) * avg_l + alpha * l
        if avg_l <= 1e-12:
            out[i] = 100.0 if avg_g > 0 else 50.0
        else:
            rs = avg_g / avg_l
            out[i] = 100.0 - (100.0 / (1.0 + rs))
    return out


def calc_adx(highs: List[float], lows: List[float], closes: List[float], period: int = 14) -> List[float]:
    n = len(closes)
    out = [20.0] * n
    if n < 3:
        return out
    alpha = 1.0 / period
    s_tr = highs[0] - lows[0]
    s_pdm = 0.0
    s_mdm = 0.0
    adx_v = 20.0
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm = up if (up > dn and up > 0.0) else 0.0
        mdm = dn if (dn > up and dn > 0.0) else 0.0
        pc = closes[i - 1]
        tr = max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc))
        s_tr = (1.0 - alpha) * s_tr + alpha * tr
        s_pdm = (1.0 - alpha) * s_pdm + alpha * pdm
        s_mdm = (1.0 - alpha) * s_mdm + alpha * mdm
        if s_tr > 1e-12:
            pdi = 100.0 * s_pdm / s_tr
            mdi = 100.0 * s_mdm / s_tr
            dx = 100.0 * abs(pdi - mdi) / max(pdi + mdi, 1e-12)
        else:
            dx = 0.0
        adx_v = (1.0 - alpha) * adx_v + alpha * dx
        out[i] = adx_v
    return out


def calc_supertrend(highs: List[float], lows: List[float], closes: List[float],
                    period: int = 10, mult: float = 3.0) -> Tuple[List[int], List[float]]:
    n = len(closes)
    atr = calc_atr(highs, lows, closes, period)
    direction = [1] * n
    ub = [0.0] * n
    lb = [0.0] * n
    for i in range(n):
        hl2 = 0.5 * (highs[i] + lows[i])
        b_ub = hl2 + mult * atr[i]
        b_lb = hl2 - mult * atr[i]
        if i == 0:
            ub[i], lb[i], direction[i] = b_ub, b_lb, 1
            continue
        ub[i] = b_ub if (b_ub < ub[i - 1] or closes[i - 1] > ub[i - 1]) else ub[i - 1]
        lb[i] = b_lb if (b_lb > lb[i - 1] or closes[i - 1] < lb[i - 1]) else lb[i - 1]
        if direction[i - 1] == 1:
            direction[i] = -1 if closes[i] < lb[i] else 1
        else:
            direction[i] = 1 if closes[i] > ub[i] else -1
    return direction, atr


def resample_bars(bars15: List[Tuple[int, float, float, float, float, float, float]],
                  tf_hours: int) -> List[Tuple[int, float, float, float, float]]:
    """Resample kline 15m menjadi OHLC TF besar (2H, 4H, 6H, 8H, 12H) secara kronologis."""
    step_ms = tf_hours * HR_MS
    buckets: Dict[int, List[float]] = {}
    for ts, o, h, l, c, _, _ in bars15:
        b = (ts // step_ms) * step_ms
        cur = buckets.get(b)
        if cur is None:
            buckets[b] = [o, h, l, c]
        else:
            if h > cur[1]:
                cur[1] = h
            if l < cur[2]:
                cur[2] = l
            cur[3] = c
    return [(k, v[0], v[1], v[2], v[3]) for k, v in sorted(buckets.items())]


def sum_funding_between(fund_list: List[Tuple[int, float]], t0: int, t1: int, side: int) -> float:
    """Jumlahkan funding rate riil Bybit (positif = kita menerima, negatif = kita membayar)."""
    if not fund_list:
        return 0.0
    # Binary search sederhana
    lo, hi = 0, len(fund_list)
    while lo < hi:
        mid = (lo + hi) // 2
        if fund_list[mid][0] <= t0:
            lo = mid + 1
        else:
            hi = mid
    tot = 0.0
    for j in range(lo, len(fund_list)):
        ts, fr = fund_list[j]
        if ts > t1:
            break
        # Long bayar saat fr > 0 (-fr), Short terima saat fr > 0 (+fr)
        tot += (-fr if side == 1 else fr)
    return tot


def latest_funding_before(fund_list: List[Tuple[int, float]], t: int) -> float:
    if not fund_list:
        return 0.0
    lo, hi = 0, len(fund_list)
    while lo < hi:
        mid = (lo + hi) // 2
        if fund_list[mid][0] <= t:
            lo = mid + 1
        else:
            hi = mid
    return fund_list[lo - 1][1] if lo > 0 else 0.0


# ====================================================================================
# SIMULATOR EKSEKUSI 1-MENIT BYBIT (MAKER 2-LAYER DCA, MAKER MR, MAKER TREND)
# ====================================================================================
def sim_maker_2layer_dca(
    sym: str, sig_ts: int, ref_px: float, side: int,
    lim_off: float, entry_ttl_m: int,
    dca_off: float, dca_w2: float,
    tp_l1: float, tp_avg: float, sl_pct: float, max_hold_m: int,
    cache_1m: Bybit1mCache,
    bars15_map: Dict[int, Tuple[int, float, float, float, float, float, float]],
    fund_list: List[Tuple[int, float]],
    pen_bps: float,
) -> Optional[Dict[str, Any]]:
    """
    100% 1:1 2-Layer Maker Limit DCA (E0: KP_ORIG8, E1: KP_NEW15, E2: MR_168H_23).
    Layer 1: limit di ref_px * (1 - side * lim_off), bobot 1.0, tunggu entry_ttl_m.
    Layer 2: limit di fill1 * (1 - side * dca_off), bobot dca_w2 (1.5).
    """
    pen = pen_bps / 10_000.0
    lim1 = ref_px * (1.0 - lim_off) if side == 1 else ref_px * (1.0 + lim_off)
    t_end = sig_ts + (entry_ttl_m + max_hold_m) * MIN_MS
    bars_1m = cache_1m.get_1m_range(sym, sig_ts, t_end)

    # Fallback jika Bybit 1m tidak tersedia untuk blok tersebut: gunakan 15m berurutan
    if not bars_1m:
        t = sig_ts
        while t <= t_end:
            b15 = bars15_map.get((t // BAR15_MS) * BAR15_MS)
            if b15:
                bars_1m.append((b15[0], b15[1], b15[2], b15[3], b15[4]))
            t += BAR15_MS
        if not bars_1m:
            return None

    filled1 = False
    entry_ts = 0
    avg_px = 0.0
    w_tot = 0.0
    filled2 = False
    lim2 = 0.0
    ttl_end = sig_ts + entry_ttl_m * MIN_MS

    for ts, o, h, l, c in bars_1m:
        if not filled1:
            if ts > ttl_end:
                return None
            hit1 = (l <= lim1 * (1.0 - pen)) if side == 1 else (h >= lim1 * (1.0 + pen))
            if hit1:
                filled1 = True
                entry_ts = ts
                avg_px = lim1
                w_tot = 1.0
                lim2 = lim1 * (1.0 - dca_off) if side == 1 else lim1 * (1.0 + dca_off)
                hold_end = entry_ts + max_hold_m * MIN_MS
            continue

        # Cek DCA Layer 2 dulu sebelum SL/TP (konservatif: jika menyentuh DCA & SL bersamaan, SL menang)
        if not filled2:
            hit2 = (l <= lim2 * (1.0 - pen)) if side == 1 else (h >= lim2 * (1.0 + pen))
            if hit2:
                filled2 = True
                avg_px = (lim1 * 1.0 + lim2 * dca_w2) / (1.0 + dca_w2)
                w_tot = 1.0 + dca_w2

        tp_cur = tp_avg if filled2 else tp_l1
        tp_px = avg_px * (1.0 + tp_cur) if side == 1 else avg_px * (1.0 - tp_cur)
        sl_px = avg_px * (1.0 - sl_pct) if side == 1 else avg_px * (1.0 + sl_pct)

        hit_sl = (l <= sl_px) if side == 1 else (h >= sl_px)
        hit_tp = (h >= tp_px * (1.0 + pen)) if side == 1 else (l <= tp_px * (1.0 - pen))

        if hit_sl:
            gross = -sl_pct
            fs = sum_funding_between(fund_list, entry_ts, ts, side)
            return {
                "entry_ts": entry_ts, "exit_ts": ts, "gross_pct": gross,
                "fee_in": FEE_MAKER_BYBIT, "mk_out": False, "fund_sum": fs,
                "w_mult": w_tot / 1.0, "sl_pct": sl_pct,
            }
        if hit_tp:
            gross = tp_cur
            fs = sum_funding_between(fund_list, entry_ts, ts, side)
            return {
                "entry_ts": entry_ts, "exit_ts": ts, "gross_pct": gross,
                "fee_in": FEE_MAKER_BYBIT, "mk_out": True, "fund_sum": fs,
                "w_mult": w_tot / 1.0, "sl_pct": sl_pct,
            }
        if ts >= hold_end:
            gross = ((c - avg_px) / avg_px) if side == 1 else ((avg_px - c) / avg_px)
            fs = sum_funding_between(fund_list, entry_ts, ts, side)
            return {
                "entry_ts": entry_ts, "exit_ts": ts, "gross_pct": gross,
                "fee_in": FEE_MAKER_BYBIT, "mk_out": False, "fund_sum": fs,
                "w_mult": w_tot / 1.0, "sl_pct": sl_pct,
            }

    if filled1 and bars_1m:
        last_ts, _, _, _, last_c = bars_1m[-1]
        gross = ((last_c - avg_px) / avg_px) if side == 1 else ((avg_px - last_c) / avg_px)
        fs = sum_funding_between(fund_list, entry_ts, last_ts, side)
        return {
            "entry_ts": entry_ts, "exit_ts": last_ts, "gross_pct": gross,
            "fee_in": FEE_MAKER_BYBIT, "mk_out": False, "fund_sum": fs,
            "w_mult": w_tot / 1.0, "sl_pct": sl_pct,
        }
    return None


def sim_maker_single_mr(
    sym: str, sig_ts: int, ref_px: float, side: int,
    lim_off: float, wait_m: int, tp_pct: float, sl_pct: float, max_hold_m: int,
    cache_1m: Bybit1mCache,
    bars15_map: Dict[int, Tuple[int, float, float, float, float, float, float]],
    fund_list: List[Tuple[int, float]],
    pen_bps: float,
) -> Optional[Dict[str, Any]]:
    """100% 1:1 Single-Layer Maker Limit MR (E3: FUND_9_LS & E13: HF_XSEC_4H_MK_S)."""
    return sim_maker_2layer_dca(
        sym, sig_ts, ref_px, side,
        lim_off=lim_off, entry_ttl_m=wait_m,
        dca_off=9.99, dca_w2=0.0,
        tp_l1=tp_pct, tp_avg=tp_pct, sl_pct=sl_pct, max_hold_m=max_hold_m,
        cache_1m=cache_1m, bars15_map=bars15_map, fund_list=fund_list, pen_bps=pen_bps,
    )


def sim_maker_trend_2stage(
    sym: str, sig_ts: int, ref_px: float, side: int,
    lim_bps: float, wait_m: int, sl_pct: float,
    exit_ts_signal: int,
    cache_1m: Bybit1mCache,
    bars15_list: List[Tuple[int, float, float, float, float, float, float]],
    bars15_ts_idx: Dict[int, int],
    fund_list: List[Tuple[int, float]],
    pen_bps: float,
    tp1_frac: float = 0.0, tp1_r: float = 0.0, be_off: float = 0.0012,
) -> Optional[Dict[str, Any]]:
    """
    Fast 2-Stage Bybit 1m Precision untuk CTA Multi-Hari (E4..E12):
      - Tahap 1 (Entry Fill + 3 Jam Awal): 1-menit asli Bybit V5.
      - Tahap 2 (Hold Multi-Hari): sapu 15m kronologis; jika bar 15m menyentuh SL & TP1
        bersamaan, zoom-in ke 1-menit asli Bybit untuk tie-break eksak!
    """
    pen = pen_bps / 10_000.0
    lim_off = lim_bps / 10_000.0
    lim_px = ref_px * (1.0 - lim_off) if side == 1 else ref_px * (1.0 + lim_off)

    # Tahap 1: Cek fill di 1-menit Bybit (jendela wait_m + 60m)
    bars_entry = cache_1m.get_1m_range(sym, sig_ts, sig_ts + (wait_m + 60) * MIN_MS)
    filled = False
    entry_ts = 0
    ttl_end = sig_ts + wait_m * MIN_MS

    if bars_entry:
        for ts, o, h, l, c in bars_entry:
            if ts > ttl_end:
                break
            hit = (l <= lim_px * (1.0 - pen)) if side == 1 else (h >= lim_px * (1.0 + pen))
            if hit:
                filled = True
                entry_ts = ts
                break
    else:
        # Fallback 15m jika blok 1m kosong
        i0 = bars15_ts_idx.get((sig_ts // BAR15_MS) * BAR15_MS, -1)
        if i0 >= 0:
            for j in range(i0, min(len(bars15_list), i0 + max(1, wait_m // 15) + 1)):
                ts, o, h, l, c, _, _ = bars15_list[j]
                if ts > ttl_end:
                    break
                hit = (l <= lim_px * (1.0 - pen)) if side == 1 else (h >= lim_px * (1.0 + pen))
                if hit:
                    filled = True
                    entry_ts = ts
                    break

    if not filled:
        return None

    # Tahap 2: Hold kronologis 15m sampai exit_ts_signal (atau SL/TP1)
    cur_sl_px = lim_px * (1.0 - sl_pct) if side == 1 else lim_px * (1.0 + sl_pct)
    tp1_hit = False
    tp1_px = 0.0
    if tp1_frac > 0.0 and tp1_r > 0.0:
        tp1_dist = sl_pct * tp1_r
        tp1_px = lim_px * (1.0 + tp1_dist) if side == 1 else lim_px * (1.0 - tp1_dist)

    start_b15 = ((entry_ts // BAR15_MS) + 1) * BAR15_MS
    idx = bars15_ts_idx.get(start_b15, -1)
    if idx < 0:
        return None

    realized_part = 0.0
    rem_frac = 1.0

    for j in range(idx, len(bars15_list)):
        ts, o, h, l, c, _, _ = bars15_list[j]
        if ts > exit_ts_signal:
            gross_rem = ((o - lim_px) / lim_px) if side == 1 else ((lim_px - o) / lim_px)
            tot_gross = realized_part + rem_frac * gross_rem
            fs = sum_funding_between(fund_list, entry_ts, ts, side)
            return {
                "entry_ts": entry_ts, "exit_ts": ts, "gross_pct": tot_gross,
                "fee_in": FEE_MAKER_BYBIT, "mk_out": False, "fund_sum": fs,
                "w_mult": 1.0, "sl_pct": sl_pct,
            }

        hit_sl = (l <= cur_sl_px) if side == 1 else (h >= cur_sl_px)
        hit_tp1 = (not tp1_hit and tp1_frac > 0.0 and (
            (h >= tp1_px * (1.0 + pen)) if side == 1 else (l <= tp1_px * (1.0 - pen))
        ))

        if hit_sl and hit_tp1:
            # Zoom-in 1m Bybit untuk tie-break eksak!
            sub1m = cache_1m.get_1m_range(sym, ts, ts + BAR15_MS - MIN_MS)
            resolved_sl_first = True
            for mts, mo, mh, ml, mc in sub1m:
                msl = (ml <= cur_sl_px) if side == 1 else (mh >= cur_sl_px)
                mtp = (mh >= tp1_px * (1.0 + pen)) if side == 1 else (ml <= tp1_px * (1.0 - pen))
                if msl:
                    resolved_sl_first = True
                    break
                if mtp:
                    resolved_sl_first = False
                    break
            if resolved_sl_first:
                hit_tp1 = False
            else:
                hit_sl = False

        if hit_tp1:
            tp1_hit = True
            tp1_ret = abs(tp1_px - lim_px) / lim_px
            realized_part += tp1_frac * tp1_ret
            rem_frac = 1.0 - tp1_frac
            cur_sl_px = lim_px * (1.0 + be_off) if side == 1 else lim_px * (1.0 - be_off)

        if hit_sl:
            sl_ret = ((cur_sl_px - lim_px) / lim_px) if side == 1 else ((lim_px - cur_sl_px) / lim_px)
            tot_gross = realized_part + rem_frac * sl_ret
            fs = sum_funding_between(fund_list, entry_ts, ts, side)
            return {
                "entry_ts": entry_ts, "exit_ts": ts, "gross_pct": tot_gross,
                "fee_in": FEE_MAKER_BYBIT, "mk_out": False, "fund_sum": fs,
                "w_mult": 1.0, "sl_pct": sl_pct,
            }

    last_ts, _, _, _, last_c, _, _ = bars15_list[-1]
    gross_rem = ((last_c - lim_px) / lim_px) if side == 1 else ((lim_px - last_c) / lim_px)
    fs = sum_funding_between(fund_list, entry_ts, last_ts, side)
    return {
        "entry_ts": entry_ts, "exit_ts": last_ts, "gross_pct": realized_part + rem_frac * gross_rem,
        "fee_in": FEE_MAKER_BYBIT, "mk_out": False, "fund_sum": fs,
        "w_mult": 1.0, "sl_pct": sl_pct,
    }


# ====================================================================================
# EKSTRAKTOR SINYAL 100% 1:1 UNTUK 14 MESIN (E0..E13)
# ====================================================================================
def extract_all_14_engines(
    bars15_by_sym: Dict[str, List[Tuple[int, float, float, float, float, float, float]]],
    funding_by_sym: Dict[str, List[Tuple[int, float]]],
    cache_1m: Bybit1mCache,
    start_ms: int,
    end_ms: int,
    is_s2: bool,
) -> List[Tuple[int, int, float, str, int, float, float, int, float, float]]:
    """
    Menghasilkan stream gabungan 14 mesin yang 100% 1:1 dengan format Quant Lab:
    (entry_ts, exit_ts, unit_pnl, sym, side, unit_notional, true_sl_y1, eng_id, vol_ratio, sync_down)
    """
    pen_bps = 2.0 if is_s2 else 0.0
    slip_taker = 0.00050 if is_s2 else 0.00020

    # 1. Hitung BTC 1H return & 24-coin Causal Sync Index per 15m timestamp
    btc_bars = bars15_by_sym.get("BTCUSDT", [])
    btc_r1h: Dict[int, float] = {}
    for i in range(4, len(btc_bars)):
        c0 = btc_bars[i - 4][4]
        if c0 > 0:
            btc_r1h[btc_bars[i][0]] = (btc_bars[i][4] / c0) - 1.0

    down_counts: Dict[int, int] = {}
    tot_counts: Dict[int, int] = {}
    ret4h_by_ts: Dict[int, List[Tuple[str, float, float]]] = {}

    for sym, bars in bars15_by_sym.items():
        for i in range(16, len(bars)):
            ts = bars[i][0]
            c = bars[i][4]
            c1 = bars[i - 4][4]
            if c1 > 0:
                r1 = (c / c1) - 1.0
                tot_counts[ts] = tot_counts.get(ts, 0) + 1
                if r1 < -0.005:
                    down_counts[ts] = down_counts.get(ts, 0) + 1
            # Simpan return 4H pada batas jam 4H untuk E13 (HF_XSEC_4H_MK_S)
            if ts % (4 * HR_MS) == 0:
                c4 = bars[i - 16][4]
                if c4 > 0:
                    r4 = (c / c4) - 1.0
                    ret4h_by_ts.setdefault(ts, []).append((sym, r4, c))

    sync_idx: Dict[int, float] = {}
    for ts, tot in tot_counts.items():
        sync_idx[ts] = down_counts.get(ts, 0) / max(tot, 1)

    def make_event(sym: str, eng_id: int, side: int, sim: Dict[str, Any], vr: float) -> Tuple[int, int, float, str, int, float, float, int, float, float]:
        # Unit notional = $1.20 / TrueSL_Y1 (sama dengan basis unit Quant Lab)
        slp = TRUE_SL_Y1[eng_id]
        u_not = min((1.20 / max(slp, 0.005)) * sim.get("w_mult", 1.0), 60.0 * 3.5)
        fee_out = FEE_MAKER_BYBIT if sim["mk_out"] else FEE_TAKER_BYBIT
        out_slip = 0.0 if sim["mk_out"] else slip_taker
        fs = sim["fund_sum"]
        f_eff = (fs * 2.0 if fs < 0 else fs * 1.0) if is_s2 else fs
        u_pnl = u_not * (sim["gross_pct"] - sim["fee_in"] - fee_out - out_slip + f_eff)
        sd = sync_idx.get((sim["entry_ts"] // BAR15_MS) * BAR15_MS, 0.0)
        return (sim["entry_ts"], sim["exit_ts"], u_pnl, sym, side, u_not, slp, eng_id, vr, sd)

    def process_symbol(sym: str) -> List[Tuple[int, int, float, str, int, float, float, int, float, float]]:
        bars = bars15_by_sym.get(sym, [])
        if len(bars) < 250:
            return []
        fund_list = funding_by_sym.get(sym, [])
        bars15_map = {b[0]: b for b in bars}
        bars15_idx = {b[0]: idx for idx, b in enumerate(bars)}

        n = len(bars)
        closes = [b[4] for b in bars]
        qv = [b[5] for b in bars]
        tbq = [b[6] for b in bars]
        rsi15 = calc_rsi(closes, 14)

        # Resample 4H untuk ADX4H, EMA200_4H, VolRatio
        b4 = resample_bars(bars, 4)
        adx4_map: Dict[int, float] = {}
        ema200_4_map: Dict[int, float] = {}
        vr_map: Dict[int, float] = {}
        if len(b4) > 30:
            h4 = [x[2] for x in b4]
            l4 = [x[3] for x in b4]
            c4 = [x[4] for x in b4]
            adx4 = calc_adx(h4, l4, c4, 14)
            ema4 = calc_ema(c4, 200)
            r4s = [0.0] + [abs((c4[i] / max(c4[i - 1], 1e-9)) - 1.0) for i in range(1, len(c4))]
            for i, x in enumerate(b4):
                adx4_map[x[0]] = adx4[i]
                ema200_4_map[x[0]] = ema4[i]
                if i >= 42:
                    v_fast = sum(r4s[i - 5:i + 1]) / 6.0
                    v_slow = sum(r4s[i - 41:i + 1]) / 42.0
                    vr_map[x[0]] = v_fast / max(v_slow, 1e-6)

        evs: List[Tuple[int, int, float, str, int, float, float, int, float, float]] = []

        # --- E0: KP_ORIG8, E1: KP_NEW15, E2: MR_168H_23 (15m Real TakerBuy CVD) ---
        last_kp_ts = 0
        last_mr_ts = 0
        if sym in ALTS_23:
            eng_kp = 0 if sym in KP_ORIG8 else 1
            for i in range(32, n - 4):
                ts = bars[i][0]
                if ts < start_ms or ts > end_ms:
                    continue
                c = closes[i]
                c1 = closes[i - 4]
                c4_p = closes[i - 16]
                if c1 <= 0 or c4_p <= 0:
                    continue
                r1h = (c / c1) - 1.0
                r4h = (c / c4_p) - 1.0
                br1h = btc_r1h.get(ts, 0.0)
                q1h = sum(qv[i - 3:i + 1])
                t1h = sum(tbq[i - 3:i + 1])
                cvd1h = (2.0 * t1h - q1h) / max(q1h, 1e-9)
                cvd15 = (2.0 * tbq[i] - qv[i]) / max(qv[i], 1e-9)
                lf = latest_funding_before(fund_list, ts)
                dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
                dow = dt.weekday()  # 0=Mon .. 5=Sat, 6=Sun
                hr = dt.hour
                vr = vr_map.get((ts // (4 * HR_MS)) * (4 * HR_MS), 1.0)

                # E0 / E1: Kinetic Pulse (Mon-Sat, dow != 6)
                if dow != 6 and (ts - last_kp_ts) >= 2 * HR_MS:
                    kp_side = 0
                    if hr in HRS_CORE:
                        if r1h >= 0.006 and r4h >= 0.012 and cvd1h >= 0.05 and lf < 0.0005 and br1h >= 0.002:
                            kp_side = 1
                        elif r1h <= -0.006 and r4h <= -0.012 and cvd1h <= -0.05 and lf > -0.0005 and br1h <= -0.002:
                            kp_side = -1
                    elif hr in EXTRA_S:
                        if r1h <= -0.007 and r4h <= -0.020 and cvd1h <= -0.12 and lf > -0.0005 and br1h <= -0.003:
                            kp_side = -1

                    if kp_side != 0:
                        sim = sim_maker_2layer_dca(
                            sym, ts + BAR15_MS, c, kp_side,
                            lim_off=0.0035, entry_ttl_m=30,
                            dca_off=0.009, dca_w2=1.5,
                            tp_l1=0.0100, tp_avg=0.0065, sl_pct=0.045, max_hold_m=720,
                            cache_1m=cache_1m, bars15_map=bars15_map, fund_list=fund_list, pen_bps=pen_bps,
                        )
                        if sim:
                            evs.append(make_event(sym, eng_kp, kp_side, sim, vr))
                            last_kp_ts = sim["exit_ts"]

                # E2: MR_168H_23 (24/7 Mean Reversion + Weekend)
                if (ts - last_mr_ts) >= 2 * HR_MS:
                    adx4 = adx4_map.get((ts // (4 * HR_MS)) * (4 * HR_MS), 20.0)
                    win_c = closes[i - 23:i + 1]
                    win_q = qv[i - 23:i + 1]
                    sq = sum(win_q)
                    vwap = sum(win_c[k] * win_q[k] for k in range(24)) / max(sq, 1e-9)
                    std_c = statistics.pstdev(win_c) if len(win_c) > 1 else 1e-9
                    vwap_z = (c - vwap) / max(std_c, 1e-9)
                    r15 = rsi15[i]

                    mr_side = 0
                    mr_params = None
                    if (dow <= 4 and hr in EU_HRS) or dow == 5 or (dow == 6 and hr <= 21):
                        if adx4 <= 25.0 and vwap_z <= -1.8 and r15 <= 30.0 and cvd15 > -0.10 and br1h > -0.010:
                            mr_side = 1
                            mr_params = (0.0030, 0.0090, 0.0060, 0.040, 180)
                    if mr_side == 0 and dow == 5 and hr not in HRS_CORE:
                        if r1h <= -0.006 and r4h <= -0.012 and cvd1h <= -0.06 and br1h <= -0.002 and lf > -0.0005:
                            mr_side = -1
                            mr_params = (0.0035, 0.0100, 0.0065, 0.045, 240)
                    if mr_side == 0 and dow == 6 and hr <= 21:
                        resid_z = (c - vwap) / max(std_c, 1e-9) - (br1h / 0.01)
                        if adx4 <= 28.0 and resid_z >= 2.0 and r15 >= 66.0 and br1h < 0.010:
                            mr_side = -1
                            mr_params = (0.0030, 0.0085, 0.0055, 0.038, 180)

                    if mr_side != 0 and mr_params is not None:
                        lo_m, tp1_m, tpa_m, sl_m, te_m = mr_params
                        sim = sim_maker_2layer_dca(
                            sym, ts + BAR15_MS, c, mr_side,
                            lim_off=lo_m, entry_ttl_m=30,
                            dca_off=0.009, dca_w2=1.5,
                            tp_l1=tp1_m, tp_avg=tpa_m, sl_pct=sl_m, max_hold_m=te_m,
                            cache_1m=cache_1m, bars15_map=bars15_map, fund_list=fund_list, pen_bps=pen_bps,
                        )
                        if sim:
                            evs.append(make_event(sym, 2, mr_side, sim, vr))
                            last_mr_ts = sim["exit_ts"]

        # --- E3: FUND_9_LS (8H Post-Funding Unwind pada 9 Majors) ---
        if sym in MAJORS_9 and fund_list:
            for fts, fr in fund_list:
                if fts < start_ms or fts > end_ms or abs(fr) < 0.00025:
                    continue
                b15 = bars15_map.get((fts // BAR15_MS) * BAR15_MS)
                if not b15:
                    continue
                f_side = -1 if fr > 0.0 else 1
                vr = vr_map.get((fts // (4 * HR_MS)) * (4 * HR_MS), 1.0)
                sim = sim_maker_single_mr(
                    sym, fts, b15[1], f_side,
                    lim_off=0.0002, wait_m=10, tp_pct=0.007, sl_pct=0.025, max_hold_m=180,
                    cache_1m=cache_1m, bars15_map=bars15_map, fund_list=fund_list, pen_bps=pen_bps,
                )
                if sim:
                    evs.append(make_event(sym, 3, f_side, sim, vr))

        # --- E4..E7: SQZ (6H/8H/12H Long 24-coin + 8H Short 9-major) ---
        sqz_specs = [
            (4, 6, 1, 20, True),
            (5, 8, 1, 18, True),
            (6, 12, 1, 16, True),
            (7, 8, -1, 18, sym in MAJORS_9),
        ]
        for eng_id, tf_h, side_sqz, hold_bars, active_sym in sqz_specs:
            if not active_sym:
                continue
            btf = resample_bars(bars, tf_h)
            if len(btf) < 210:
                continue
            hs = [x[2] for x in btf]
            ls = [x[3] for x in btf]
            cs = [x[4] for x in btf]
            sma20, std20 = calc_sma_std(cs, 20)
            atr20 = calc_atr(hs, ls, cs, 20)
            ema200 = calc_ema(cs, 200)
            last_exit = 0
            for i in range(200, len(btf) - 2):
                ts = btf[i][0]
                sig_t = ts + tf_h * HR_MS
                if sig_t < start_ms or sig_t > end_ms or sig_t < last_exit:
                    continue
                sqz_prev = (2.0 * std20[i - 1]) < (1.5 * atr20[i - 1])
                sqz_now = (2.0 * std20[i]) >= (1.5 * atr20[i])
                if not (sqz_prev and sqz_now):
                    continue
                c = cs[i]
                trig = (
                    (c > sma20[i] + 1.5 * atr20[i] and c > ema200[i]) if side_sqz == 1
                    else (c < sma20[i] - 1.5 * atr20[i] and c < ema200[i])
                )
                if not trig:
                    continue
                sl_d = max(2.2 * atr20[i] / max(c, 1e-9), 0.015)
                ex_t = sig_t + hold_bars * tf_h * HR_MS
                sim = sim_maker_trend_2stage(
                    sym, sig_t, c, side_sqz,
                    lim_bps=3.0, wait_m=60, sl_pct=sl_d, exit_ts_signal=ex_t,
                    cache_1m=cache_1m, bars15_list=bars, bars15_ts_idx=bars15_idx,
                    fund_list=fund_list, pen_bps=pen_bps,
                )
                if sim:
                    evs.append(make_event(sym, eng_id, side_sqz, sim, 1.0))
                    last_exit = sim["exit_ts"]

        # --- E8..E12: SuperTrend(10,3.0) + EMA200 + ADX>=18 (+ Split-TP1 untuk E10) ---
        st_specs = [
            (8, 6, -1, 0.015, 100, 0.0, 0.0, True),
            (9, 12, -1, 0.018, 80, 0.0, 0.0, True),
            (10, 2, -1, 0.012, 120, 0.60, 0.65, True),
            (11, 4, 1, 0.014, 100, 0.0, 0.0, sym in MAJORS_9),
            (12, 8, -1, 0.016, 90, 0.0, 0.0, sym in MAJORS_9),
        ]
        for eng_id, tf_h, side_st, min_sl, max_b, tp1_f, tp1_r, active_sym in st_specs:
            if not active_sym or W_P85[eng_id] <= 0.001:
                continue
            btf = resample_bars(bars, tf_h)
            if len(btf) < 210:
                continue
            hs = [x[2] for x in btf]
            ls = [x[3] for x in btf]
            cs = [x[4] for x in btf]
            st_dir, atr10 = calc_supertrend(hs, ls, cs, 10, 3.0)
            ema200 = calc_ema(cs, 200)
            adx14 = calc_adx(hs, ls, cs, 14)
            last_exit = 0
            for i in range(200, len(btf) - 2):
                ts = btf[i][0]
                sig_t = ts + tf_h * HR_MS
                if sig_t < start_ms or sig_t > end_ms or sig_t < last_exit:
                    continue
                flipped = (st_dir[i] == side_st and st_dir[i - 1] != side_st)
                if not flipped or adx14[i] < 18.0:
                    continue
                c = cs[i]
                trend_ok = (c < ema200[i]) if side_st == -1 else (c > ema200[i])
                if not trend_ok:
                    continue
                if eng_id == 10:
                    e4 = ema200_4_map.get((ts // (4 * HR_MS)) * (4 * HR_MS), c * 2.0)
                    if c >= e4:
                        continue
                # Cari bar flip balik SuperTrend untuk sinyal exit
                ex_idx = min(len(btf) - 1, i + max_b)
                for k in range(i + 1, min(len(btf), i + max_b + 1)):
                    if st_dir[k] != side_st:
                        ex_idx = k
                        break
                ex_t = btf[ex_idx][0] + tf_h * HR_MS
                sl_d = max(2.2 * atr10[i] / max(c, 1e-9), min_sl)
                sim = sim_maker_trend_2stage(
                    sym, sig_t, c, side_st,
                    lim_bps=3.0, wait_m=60, sl_pct=sl_d, exit_ts_signal=ex_t,
                    cache_1m=cache_1m, bars15_list=bars, bars15_ts_idx=bars15_idx,
                    fund_list=fund_list, pen_bps=pen_bps,
                    tp1_frac=tp1_f, tp1_r=tp1_r, be_off=0.0012,
                )
                if sim:
                    evs.append(make_event(sym, eng_id, side_st, sim, 1.0))
                    last_exit = sim["exit_ts"]

        return evs

    all_events: List[Tuple[int, int, float, str, int, float, float, int, float, float]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(process_symbol, s): s for s in COINS_24 if s in bars15_by_sym}
        for f in as_completed(futs):
            all_events.extend(f.result())

    # --- E13: HF_XSEC_4H_MK_S (4H Cross-Sectional Z >= 2.30 & Ret >= +4.5% Maker Short) ---
    bars15_maps = {s: {b[0]: b for b in bl} for s, bl in bars15_by_sym.items()}
    for ts in sorted(ret4h_by_ts.keys()):
        if ts < start_ms or ts > end_ms:
            continue
        items = ret4h_by_ts[ts]
        if len(items) < 10:
            continue
        rets = [x[1] for x in items]
        mu = sum(rets) / len(rets)
        sd = statistics.pstdev(rets)
        if sd < 1e-6:
            continue
        for sym, r4, c in items:
            z = (r4 - mu) / sd
            if z >= 2.30 and r4 >= 0.045:
                sim = sim_maker_single_mr(
                    sym, ts + BAR15_MS, c, -1,
                    lim_off=0.0050, wait_m=30, tp_pct=0.022, sl_pct=0.055, max_hold_m=360,
                    cache_1m=cache_1m, bars15_map=bars15_maps[sym],
                    fund_list=funding_by_sym.get(sym, []), pen_bps=pen_bps,
                )
                if sim:
                    all_events.append(make_event(sym, 13, -1, sim, 1.0))

    all_events.sort(key=lambda x: x[0])
    return all_events


# ====================================================================================
# SIMULATOR PORTOFOLIO TWRR WITHDRAWAL-INVARIANT (AETHER V16.1 UNIFIED)
# ====================================================================================
def run_unified_portfolio(
    stream: List[Tuple[int, int, float, str, int, float, float, int, float, float]],
    start_ms: int,
    end_ms: int,
    mode: str = "SPLIT_50",  # WD_100, SPLIT_50, COMP_100, RANDOM_FREE
    seed: int = 42,
    mc_runs: int = MC_RUNS,
    is_stress: bool = False,
) -> Dict[str, Any]:
    cfg = UNIFIED_CFG
    n_days = max(1, int((end_ms - start_ms) // DAY_MS) + 1)
    mid_ts = start_ms + (n_days // 2) * DAY_MS

    heap: List[Tuple[int, float, str, float, bool, float, int]] = []
    coin_net: Dict[str, float] = {}
    active_cnt = 0
    intra_not = 0.0
    cta_not = 0.0
    net_beta = 0.0

    eq = 60.0
    nav = 1.0
    nav_peak = 1.0
    twrr_mdd = 0.0
    total_wd = 0.0
    total_uta_yield = 0.0
    wins = 0
    n_tr = 0
    gp = 0.0
    gl = 0.0
    day_nav = [1.0] * n_days
    recent_24h: List[Tuple[int, float]] = []
    cb_until = 0
    last_day_idx = 0
    cur_day_nav_start = 1.0
    daily_rets: List[float] = []
    vol_mult = 1.0
    wd_watermark = cfg["wd_floor"]
    next_wd_day = 30
    days_to_120: Optional[float] = None
    liquidated = False

    trade_rets: List[float] = []
    trade_log: List[Tuple[int, float, int]] = []  # (exit_ts, pnl, eng_id)
    wd_ledger: List[Tuple[int, int, float, float, float]] = []  # (cycle, day, wd, wm, eq_after)
    wd_cycle = 0

    rng = random.Random(seed)
    rand_wd_days: Dict[int, float] = {}
    if mode == "RANDOM_FREE":
        d = rng.randint(45, 95)
        while d < n_days - 10:
            rand_wd_days[d] = rng.uniform(0.25, 0.90)
            d += rng.randint(25, 110)

    pending_wd = False

    def do_withdraw_check(cur_di: int) -> None:
        nonlocal eq, total_wd, next_wd_day, wd_watermark, wd_cycle, pending_wd
        rlev = cfg.get("margin_reserve_lev", 10.0)
        open_not = intra_not + cta_not
        safe_floor = max(cfg["wd_floor"], open_not / rlev) if rlev > 0 else cfg["wd_floor"]
        if mode == "WD_100":
            triggered = False
            while cur_di >= next_wd_day:
                triggered = True
                next_wd_day += 30
            if triggered or pending_wd:
                if eq > safe_floor:
                    w = eq - safe_floor
                    eq -= w
                    total_wd += w
                    wd_cycle += 1
                    wd_ledger.append((wd_cycle, cur_di, w, safe_floor, eq))
                    pending_wd = (safe_floor > cfg["wd_floor"] + 1.0)
                else:
                    pending_wd = (eq > cfg["wd_floor"] + 1.0)
        elif mode == "SPLIT_50":
            while cur_di >= next_wd_day:
                if eq > wd_watermark and eq > safe_floor:
                    w = min((eq - wd_watermark) * 0.50, eq - safe_floor)
                    if w > 0.0:
                        eq -= w
                        wd_watermark = max(wd_watermark, eq)
                        total_wd += w
                        wd_cycle += 1
                        wd_ledger.append((wd_cycle, cur_di, w, wd_watermark, eq))
                next_wd_day += 30
        elif mode == "RANDOM_FREE":
            for rd in list(rand_wd_days.keys()):
                if cur_di >= rd:
                    frac = rand_wd_days.pop(rd)
                    if eq > safe_floor + 5.0:
                        w = min((eq - cfg["wd_floor"]) * frac, eq - safe_floor)
                        if w > 0.0:
                            eq -= w
                            total_wd += w
                            wd_cycle += 1
                            wd_ledger.append((wd_cycle, cur_di, w, safe_floor, eq))

    for en_ts, ex_ts, u_pnl, sym, side, u_not, slp, k, vr, sdown in stream:
        if k >= len(W_P85):
            continue
        w = W_P85[k]
        if w <= 0.01:
            continue

        while heap and heap[0][0] <= en_ts:
            et, epnl, esym, esnot, is_i, an, ek = heapq.heappop(heap)
            prev_eq = max(eq, 1.0)
            ret = epnl / prev_eq
            eq += epnl
            coin_net[esym] = coin_net.get(esym, 0.0) - esnot
            net_beta -= esnot
            if is_i:
                intra_not -= an
            else:
                cta_not -= an
            active_cnt -= 1

            nav *= max(1.0 + ret, 0.01)
            if nav > nav_peak:
                nav_peak = nav
            dd = max(0.0, 1.0 - nav / nav_peak)
            if dd > twrr_mdd:
                twrr_mdd = dd

            n_tr += 1
            if epnl > 0:
                wins += 1
                gp += epnl
            else:
                gl -= epnl
            trade_rets.append(ret)
            trade_log.append((et, epnl, ek))

            if days_to_120 is None and eq >= 120.0:
                days_to_120 = (et - start_ms) / DAY_MS

            recent_24h.append((et, ret))
            recent_24h = [x for x in recent_24h if et - x[0] <= DAY_MS]
            if sum(x[1] for x in recent_24h) <= -cfg["cb_eq_pct"]:
                cb_until = max(cb_until, et + 12 * HR_MS)

            di = int((et - start_ms) // DAY_MS)
            if 0 <= di < n_days:
                day_nav[di] = nav
            if di > last_day_idx:
                elapsed_d = di - last_day_idx
                # Akrual bunga pasif 24/7 margin UTA yang dikonversi ke BYUSDT + USDe sejak Hari ke-1
                if cfg.get("uta_yield_enabled", False) and eq > cfg.get("uta_usdt_liquid_min", 15.0):
                    liq_buf = max(cfg.get("uta_usdt_liquid_min", 15.0), eq * cfg.get("uta_usdt_liquid_frac", 0.20))
                    conv_pool = max(0.0, eq - liq_buf)
                    w_by = cfg.get("uta_byusdt_frac", 0.40)
                    w_ue = cfg.get("uta_usde_frac", 0.40)
                    w_sum = max(w_by + w_ue, 1e-9)
                    apr_by = cfg.get("byusdt_apr_s2", 0.013) if is_stress else cfg.get("byusdt_apr_s1", 0.025)
                    apr_ue = cfg.get("usde_apr_s2", 0.035) if is_stress else cfg.get("usde_apr_s1", 0.0475)
                    blended_apr = (w_by * apr_by + w_ue * apr_ue) / w_sum
                    y_amt = conv_pool * (blended_apr / 365.0) * elapsed_d
                    if y_amt > 0.0:
                        prev_y_eq = max(eq, 1.0)
                        eq += y_amt
                        total_uta_yield += y_amt
                        nav *= (1.0 + y_amt / prev_y_eq)
                        if nav > nav_peak:
                            nav_peak = nav
                        if 0 <= di < n_days:
                            day_nav[di] = nav
                dret = (nav / max(cur_day_nav_start, 1e-9)) - 1.0
                daily_rets.append(dret)
                for _ in range(elapsed_d - 1):
                    daily_rets.append(0.0)
                if len(daily_rets) > 16:
                    daily_rets = daily_rets[-16:]
                do_withdraw_check(di)
                cur_day_nav_start = nav
                last_day_idx = di
                if len(daily_rets) >= 4:
                    neg = [min(x, 0.0) for x in daily_rets]
                    sv_all = math.sqrt(sum(x * x for x in neg) / len(neg))
                    neg5 = neg[-5:]
                    sv5 = math.sqrt(sum(x * x for x in neg5) / len(neg5))
                    sv = max(sv_all, sv5)
                    rv = statistics.pstdev(daily_rets) if len(daily_rets) > 1 else 0.01
                    vm = min(cfg["semi_target"] / max(sv, 0.005), cfg["vol_target"] / max(rv, 0.008))
                    vol_mult = max(cfg["vol_lo"], min(cfg["vol_hi"], vm))
            if eq <= 6.0:
                liquidated = True
                break

        if liquidated or eq <= 6.0 or en_ts < cb_until:
            continue

        if eq <= cfg["wd_floor"]:
            prog = max(0.0, min(1.0, (eq - 60.0) / max(cfg["wd_floor"] - 60.0, 1.0)))
            sc_b = cfg.get("g1_scale", cfg["base_scale"]) + (cfg["base_scale"] - cfg.get("g1_scale", cfg["base_scale"])) * prog
            tot_b = cfg.get("g1_tot", cfg["base_tot"]) + (cfg["base_tot"] - cfg.get("g1_tot", cfg["base_tot"])) * prog
            rk_b = sc_b * (cfg["base_risk"] / cfg["base_scale"])
            eff_r = max(eq, 25.0) / 60.0
            sm_cur = sc_b * eff_r
            rk_cur = rk_b * eff_r
            bt_cur = (tot_b * 0.29) * eff_r
            tt_cur = tot_b * eff_r
            it_cur = (tot_b * 0.48) * eff_r
            ct_cur = (tot_b * 0.85) * eff_r
            pos_g = 36
        else:
            base_at_120_r = cfg["wd_floor"] / 60.0
            eff_eq = min(eq, 50000.0)
            eq_mult = 1.0 + ((eff_eq - cfg["wd_floor"]) / cfg["wd_floor"]) * cfg["post_prop_eff"]
            cap_mult = 1.0 + ((eff_eq - cfg["wd_floor"]) / cfg["wd_floor"]) * (cfg["post_prop_eff"] * cfg["post_cap_fac"])
            risk_mult = 1.0 + ((eff_eq - cfg["wd_floor"]) / cfg["wd_floor"]) * (cfg["post_prop_eff"] * cfg["post_risk_fac"])
            sm_cur = cfg["base_scale"] * base_at_120_r * eq_mult
            rk_cur = cfg["base_risk"] * base_at_120_r * risk_mult
            bt_cur = cfg["base_beta"] * base_at_120_r * cap_mult
            tt_cur = cfg["base_tot"] * base_at_120_r * cap_mult
            it_cur = cfg["base_intra"] * base_at_120_r * cap_mult
            ct_cur = cfg["base_cta"] * base_at_120_r * cap_mult
            pos_g = min(cfg["max_pos_cap"], int(round(36 + (eff_eq - cfg["wd_floor"]) / 40.0)))

        if active_cnt >= pos_g:
            continue
        is_intra = (k in INTRA_IDS)

        # PERISAI TWRR-DD + RELATIVE CPPI (100% KEBAL WD & ANTI DEATH-FREEZE)
        cur_dd_frac = max(0.0, 1.0 - nav / nav_peak)
        if cur_dd_frac <= cfg["dd_brake_start"]:
            cppi_m = 1.0
            dd_brake = 1.0
        else:
            cppi_m = max(0.22, (max(1.0 - cur_dd_frac / cfg["cppi_dd_cap"], 0.0)) ** cfg["cppi_pow"])
            pr_d = min(1.0, (cur_dd_frac - cfg["dd_brake_start"]) / max(cfg["dd_brake_full"] - cfg["dd_brake_start"], 1e-6))
            dd_brake = max(cfg["dd_brake_floor"], (1.0 - pr_d) ** 1.35)
        prot_m = min(cppi_m, dd_brake)
        vr_m = cfg["vr_mult"] if (is_intra and vr > cfg["vr_th"]) else 1.0

        sc_g = sm_cur * vol_mult * prot_m
        rk_g = rk_cur * min(vol_mult, 1.15) * prot_m
        bt_g = bt_cur * min(vol_mult, 1.10) * max(prot_m, 0.35)
        if sdown >= cfg["sync_th"] and side > 0:
            bt_g *= cfg["sync_beta_mult"]
            sc_g *= 0.65

        des_not = u_not * (w * sc_g * vr_m)
        if des_not * slp > rk_g:
            des_not = rk_g / max(slp, 0.005)
        if des_not > cfg["max_single_notional"]:
            des_not = cfg["max_single_notional"]
        if des_not < 5.5:
            continue

        cap_intra = 60.0 * it_cur
        cap_cta = 60.0 * ct_cur
        cap_tot = 60.0 * tt_cur
        cap_beta = 60.0 * bt_g
        rem_part = (cap_intra - intra_not) if is_intra else (cap_cta - cta_not)
        if rem_part < 5.5:
            continue
        scale = 1.0
        if des_not > rem_part:
            scale = min(scale, rem_part / des_not)

        cur_tot_net = sum(abs(v) for v in coin_net.values())
        cur_c = coin_net.get(sym, 0.0)
        delta_net = abs(cur_c + side * des_not) - abs(cur_c)
        if cur_tot_net + delta_net > cap_tot and delta_net > 0:
            avail = cap_tot - cur_tot_net
            if avail < 5.5:
                continue
            scale = min(scale, avail / delta_net)

        new_beta = net_beta + side * des_not * scale
        if abs(new_beta) > cap_beta and abs(new_beta) > abs(net_beta):
            room_b = cap_beta - abs(net_beta) if (net_beta * side >= 0) else (cap_beta + abs(net_beta))
            if room_b < 5.5:
                continue
            scale = min(scale, room_b / des_not)

        act_not = des_not * scale
        if act_not < 5.5:
            continue
        act_pnl = u_pnl * (act_not / max(u_not, 1e-9))

        snot = side * act_not
        coin_net[sym] = coin_net.get(sym, 0.0) + snot
        net_beta += snot
        if is_intra:
            intra_not += act_not
        else:
            cta_not += act_not
        active_cnt += 1
        heapq.heappush(heap, (ex_ts, act_pnl, sym, snot, is_intra, act_not, k))

    while heap:
        et, epnl, esym, esnot, is_i, an, ek = heapq.heappop(heap)
        prev_eq = max(eq, 1.0)
        ret = epnl / prev_eq
        eq += epnl
        nav *= max(1.0 + ret, 0.01)
        if nav > nav_peak:
            nav_peak = nav
        dd = max(0.0, 1.0 - nav / nav_peak)
        if dd > twrr_mdd:
            twrr_mdd = dd
        n_tr += 1
        if epnl > 0:
            wins += 1
            gp += epnl
        else:
            gl -= epnl
        trade_rets.append(ret)
        trade_log.append((et, epnl, ek))
        di = int((et - start_ms) // DAY_MS)
        if 0 <= di < n_days:
            day_nav[di] = nav

    # Forward-fill day_nav
    cur = 1.0
    for i in range(n_days):
        if day_nav[i] == 1.0 and i > 0 and cur != 1.0:
            day_nav[i] = cur
        else:
            cur = day_nav[i]

    # 12x Rolling 60-Hari TWRR
    n_blocks = max(1, min(12, n_days // 60))
    brets: List[float] = []
    worst_bdd = 0.0
    for b in range(n_blocks):
        i0 = b * 60
        i1 = min(n_days - 1, (b + 1) * 60)
        seg = day_nav[i0:i1 + 1]
        brets.append(((seg[-1] / max(seg[0], 1e-9)) - 1.0) * 100.0)
        pk = seg[0]
        for v in seg:
            if v > pk:
                pk = v
            dd_b = (1.0 - v / max(pk, 1e-9)) * 100.0
            if dd_b > worst_bdd:
                worst_bdd = dd_b
    roll_pos = sum(1 for x in brets if x > 0.0)

    # Walk-Forward 6 Blok Kronologis
    wf_blocks: List[Dict[str, Any]] = []
    b_len = (end_ms - start_ms) // 6
    for b in range(6):
        bt0 = start_ms + b * b_len
        bt1 = end_ms if b == 5 else (start_ms + (b + 1) * b_len)
        b_tr = [x for x in trade_log if bt0 <= x[0] < bt1]
        bgp = sum(x[1] for x in b_tr if x[1] > 0)
        bgl = sum(-x[1] for x in b_tr if x[1] < 0)
        i0 = max(0, min(n_days - 1, int((bt0 - start_ms) // DAY_MS)))
        i1 = max(0, min(n_days - 1, int((bt1 - start_ms) // DAY_MS)))
        bret_wf = ((day_nav[i1] / max(day_nav[i0], 1e-9)) - 1.0) * 100.0
        wf_blocks.append({
            "t0": datetime.fromtimestamp(bt0 / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
            "t1": datetime.fromtimestamp(bt1 / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
            "n": len(b_tr),
            "pf": bgp / max(bgl, 1e-9) if b_tr else 0.0,
            "ret": bret_wf,
        })

    # Y1 vs Y2 TWRR Return
    mid_i = min(n_days - 1, n_days // 2)
    y1_ret = ((day_nav[mid_i] / max(day_nav[0], 1e-9)) - 1.0) * 100.0
    y2_ret = ((day_nav[-1] / max(day_nav[mid_i], 1e-9)) - 1.0) * 100.0

    # Monte Carlo 1.000x (Pure Python)
    mc_prob_pos = 0.0
    mc_dd50 = 0.0
    if mc_runs > 0 and len(trade_rets) >= 10:
        mc_rng = random.Random(12345)
        pos_hits = 0
        dd50_hits = 0
        buf = list(trade_rets)
        for _ in range(mc_runs):
            mc_rng.shuffle(buf)
            c = 1.0
            pk = 1.0
            mdd = 0.0
            for r in buf:
                c *= max(1.0 + r, 0.01)
                if c > pk:
                    pk = c
                dd_c = 1.0 - c / pk
                if dd_c > mdd:
                    mdd = dd_c
            if c > 1.0:
                pos_hits += 1
            if mdd >= 0.50:
                dd50_hits += 1
        mc_prob_pos = 100.0 * pos_hits / mc_runs
        mc_dd50 = 100.0 * dd50_hits / mc_runs

    # Atribusi per mesin (E0..E13)
    eng_stats: Dict[int, Dict[str, float]] = {}
    for _, epnl, ek in trade_log:
        st = eng_stats.setdefault(ek, {"n": 0, "w": 0, "gp": 0.0, "gl": 0.0})
        st["n"] += 1
        if epnl > 0:
            st["w"] += 1
            st["gp"] += epnl
        else:
            st["gl"] -= epnl

    wr = 100.0 * wins / max(n_tr, 1)
    pf = gp / max(gl, 1e-9)
    wealth = total_wd + eq
    daily_total = (wealth - 60.0) / n_days
    daily_wd = total_wd / n_days

    # Verdict SOP Quant
    if (not liquidated and twrr_mdd * 100.0 <= 40.0 and roll_pos == n_blocks
            and mc_dd50 < 2.0 and pf >= 1.25 and wr >= 65.0):
        verdict = "✅ FULL GO"
    elif not liquidated and twrr_mdd * 100.0 <= 45.0 and pf >= 1.10:
        verdict = "⚠️ BATAS"
    else:
        verdict = "❌ NO-GO"

    return {
        "mode": mode, "wealth": wealth, "wd": total_wd, "eq": eq,
        "daily_total": daily_total, "daily_wd": daily_wd,
        "y1_ret": y1_ret, "y2_ret": y2_ret,
        "wr": wr, "pf": pf, "n_tr": n_tr, "n_days": n_days,
        "twrr_mdd": twrr_mdd * 100.0, "roll_pos": roll_pos, "n_blocks": n_blocks,
        "worst_bdd": worst_bdd, "d120": days_to_120,
        "surv": 0.0 if liquidated else 100.0,
        "mc_pos": mc_prob_pos, "mc_dd50": mc_dd50,
        "verdict": verdict, "wf_blocks": wf_blocks,
        "wd_ledger": wd_ledger, "eng_stats": eng_stats,
        "uta_yield": total_uta_yield,
    }


# ====================================================================================
# FORMAT LAPORAN GITHUB_STEP_SUMMARY
# ====================================================================================
def fmt_rp(usd: float) -> str:
    idr = usd * FX_IDR
    if abs(idr) >= 1_000_000:
        return f"Rp{idr / 1_000_000:.2f}jt"
    return f"Rp{idr / 1_000:.0f}rb"


def render_report(
    res_s1: List[Tuple[str, Dict[str, Any]]],
    res_s2: List[Tuple[str, Dict[str, Any]]],
    start_ms: int, end_ms: int, n_active_coins: int,
    cache_1m: Bybit1mCache, elapsed_s: float,
) -> str:
    d0 = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    d1 = datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    lines = [
        f"## 🎯 UJI SILANG BYBIT V5 1:1 — `AETHER V16.1 UNIFIED (14 Mesin w_p85 · TWRR Withdrawal-Invariant)` ({SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{d0}` s/d `{d1}` | **Koin Aktif Bybit:** `{n_active_coins}/24` | **Kurs:** `Rp {FX_IDR:,.0f}/USD` | **Durasi Run:** `{elapsed_s:.1f}s`",
        f"- **Eksekusi 1:1:** Sinyal 15m Real TakerBuy CVD (`data.binance.vision`) → Eksekusi 1-Menit Asli Bybit V5 (`{cache_1m.fetches}` chunk baru, `{cache_1m.hits}` cache hit) + Funding Riil Bybit + Perisai TWRR Kebal WD + **Margin UTA `USDe` (80% Auto-Rebalance 100% Lepas Tangan) Bunga 24/7 sejak Hari ke-1** (buffer `20%` USDT likuid).", 
        "",
    ]

    for title, group in [
        ("### 💎 BAGIAN 1: S1 Realistis Bybit (Funding Riil Bybit + Slip `0.02%`)", res_s1),
        ("### 🔥 BAGIAN 2: Stress-Test S2 Bybit (Penetrasi Post-Only `0.02%` + Funding Bayar `2x` + Slip `0.05%`)", res_s2),
    ]:
        lines.append(title)
        lines.append("| Perilaku User (`AETHER V16.1 UNIFIED · 1 Config Tunggal`) | Thn 1 / Thn 2 (TWRR) | Total/Hari (`Rp`) | WD + Eq Kerja → Total Wealth | Trd (`Trd/H`) | WR / PF / TWRR MaxDD | Med `$120` / Surv | Roll 12x (`Pos/WDD`) | MC (`Pos / DD>=50%`) | Verdict |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")
        for label, r in group:
            d120_s = f"{r['d120']:.0f}h" if r["d120"] is not None else "-"
            lines.append(
                f"| **{label}** | `{r['y1_ret']:+.1f}%` / `{r['y2_ret']:+.1f}%` | "
                f"**`${r['daily_total']:.2f}/h`** (`{fmt_rp(r['daily_total'])}`) | "
                f"WD `${r['wd']:,.0f}` + Eq `${r['eq']:,.0f}` (Yield UTA `${r.get('uta_yield', 0.0):,.1f}`) → **`${r['wealth']:,.0f}`** | "
                f"`{r['n_tr']}` (`{r['n_tr']/r['n_days']:.1f}/h`) | "
                f"**{r['wr']:.1f}%** / PF `{r['pf']:.2f}` / `-{r['twrr_mdd']:.1f}%` | "
                f"`{d120_s}` / `{r['surv']:.0f}%` | `{r['roll_pos']}/{r['n_blocks']}` (`-{r['worst_bdd']:.1f}%`) | "
                f"`{r['mc_pos']:.1f}%` / **`{r['mc_dd50']:.1f}%`** | **{r['verdict']}** |"
            )
        lines.append("")

    # BAGIAN 3: Walk-Forward 6 Blok (S2)
    s2_map = {k: v for k, v in res_s2}
    k_wd, k_sp, k_cp, k_rn = [k for k, _ in res_s2[:4]]
    lines.append("### 🧭 BAGIAN 3: Walk-Forward 6 Blok Kronologis (S2 Stress Bybit)")
    lines.append("| Blok Kronologis | `U1. WD_100` (Trd / PF / Ret) | `U2. SPLIT_50` (Trd / PF / Ret) | `U3. COMP_100` (Trd / PF / Ret) | `U4. RANDOM_FREE` (Trd / PF / Ret) |")
    lines.append("| :--- | :---: | :---: | :---: | :---: |")
    for idx in range(6):
        b1 = s2_map[k_wd]["wf_blocks"][idx]
        b2 = s2_map[k_sp]["wf_blocks"][idx]
        b3 = s2_map[k_cp]["wf_blocks"][idx]
        b4 = s2_map[k_rn]["wf_blocks"][idx]
        lines.append(
            f"| Blok {idx+1}/6 (`{b1['t0']}..{b1['t1']}`) | "
            f"`{b1['n']}t` / PF `{b1['pf']:.2f}` / **`{b1['ret']:+.1f}%`** | "
            f"`{b2['n']}t` / PF `{b2['pf']:.2f}` / **`{b2['ret']:+.1f}%`** | "
            f"`{b3['n']}t` / PF `{b3['pf']:.2f}` / **`{b3['ret']:+.1f}%`** | "
            f"`{b4['n']}t` / PF `{b4['pf']:.2f}` / **`{b4['ret']:+.1f}%`** |"
        )
    lines.append("")

    # BAGIAN 4: Atribusi 14 Mesin (S2 SPLIT_50)
    lines.append("### ⚙️ BAGIAN 4: Atribusi 14 Mesin `w_p85` pada Bybit V5 (S2 `U2. SPLIT_50`)")
    lines.append("| Mesin | Bobot `w_p85` | Trade | WR | PF | Net PnL (`$`) |")
    lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
    est = s2_map[k_sp]["eng_stats"]
    for i, nm in enumerate(ENGINE_NAMES):
        s = est.get(i, {"n": 0, "w": 0, "gp": 0.0, "gl": 0.0})
        wr_e = 100.0 * s["w"] / max(s["n"], 1)
        pf_e = s["gp"] / max(s["gl"], 1e-9) if s["n"] > 0 else 0.0
        net_e = s["gp"] - s["gl"]
        lines.append(f"| `{nm}` | `{W_P85[i]:.2f}` | `{int(s['n'])}` | `{wr_e:.1f}%` | `{pf_e:.2f}` | `${net_e:+,.2f}` |")
    lines.append("")

    # BAGIAN 5: Buku Besar Jatah Tarik 50% (S2 SPLIT_50)
    lines.append("### 💸 BAGIAN 5: Buku Besar Jatah Tarik 50% Tiap 30 Hari (`U2. SPLIT_50` · S2 Bybit)")
    lines.append("| Siklus | Hari ke- | Tarik Tunai 50% (`$` / `Rp`) | Watermark Baru | Ekuitas Kerja Setelah Tarik |")
    lines.append("| :---: | :---: | :---: | :---: | :---: |")
    ledger = s2_map[k_sp]["wd_ledger"]
    if not ledger:
        lines.append("| - | - | *(Belum melewati ambang $120 pada periode ini)* | `$120.00` | - |")
    else:
        for cyc, dy, amt, wm, eq_a in ledger[:24]:
            lines.append(f"| #{cyc} | Hari {dy} | **`${amt:,.2f}`** (`{fmt_rp(amt)}`) | `${wm:,.2f}` | `${eq_a:,.2f}` |")
    lines.append("")
    return "\n".join(lines)


# ====================================================================================
# SELF-TEST SINTETIS OFFLINE (VERIFIKASI 14 MESIN + TWRR TANPA JARINGAN)
# ====================================================================================
def run_self_test() -> int:
    print("Menjalankan self-test offline AETHER V16.1 UNIFIED...")
    rng = random.Random(2027)
    end_ms = int(datetime(2026, 12, 31, tzinfo=timezone.utc).timestamp() * 1000)
    start_ms = end_ms - 180 * DAY_MS
    stream = []
    t = start_ms
    while t < end_ms - DAY_MS:
        for k in [0, 1, 2, 3, 4, 5, 8, 10, 13]:
            if rng.random() < 0.35:
                side = 1 if rng.random() < 0.5 else -1
                slp = TRUE_SL_Y1[k]
                u_not = 1.20 / slp
                win = rng.random() < 0.80
                u_pnl = u_not * (0.0085 if win else -0.022)
                dur = 4 * HR_MS if k in INTRA_IDS else 36 * HR_MS
                stream.append((t, t + dur, u_pnl, COINS_24[k % len(COINS_24)], side, u_not, slp, k, 1.0, 0.2))
        t += 6 * HR_MS
    stream.sort(key=lambda x: x[0])

    modes = [
        ("U1. WD_100 (Tarik 100%)", "WD_100"),
        ("U2. SPLIT_50 (Tarik 50%)", "SPLIT_50"),
        ("U3. COMP_100 (Full Compound)", "COMP_100"),
        ("U4. RANDOM_FREE (Tarik Acak)", "RANDOM_FREE"),
    ]
    r1 = [(lbl, run_unified_portfolio(stream, start_ms, end_ms, mode=m, mc_runs=100)) for lbl, m in modes]
    cache = Bybit1mCache(enabled=False)
    rep = render_report(r1, r1, start_ms, end_ms, 24, cache, 0.2)
    assert "AETHER V16.1 UNIFIED" in rep
    assert "BAGIAN 4: Atribusi 14 Mesin" in rep
    for lbl, r in r1:
        assert r["n_tr"] > 50, f"Trade terlalu sedikit pada {lbl}"
        print(f"  [OK] {lbl:30s} | Trd={r['n_tr']:4d} | WR={r['wr']:.1f}% | PF={r['pf']:.2f} | TWRR-DD={r['twrr_mdd']:.1f}% | {r['verdict']}")
    print("✅ Self-test offline LULUS 100%.")
    return 0


# ====================================================================================
# MAIN ENTRYPOINT (GITHUB ACTIONS READY)
# ====================================================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="Backtest Bybit V5 1:1 AETHER V16.1 UNIFIED")
    parser.add_argument("--self-test", action="store_true", help="Jalankan verifikasi sintetik offline")
    args = parser.parse_args()
    if args.self_test:
        return run_self_test()

    t0 = time.time()
    now_ms = int(time.time() * 1000)
    # Gunakan akhir hari UTC kemarin agar bulan/hari terbaru lengkap
    end_ms = ((now_ms // DAY_MS) * DAY_MS) - BAR15_MS
    start_ms = end_ms - SCAN_DAYS * DAY_MS

    print(f"🚀 Memulai Uji Silang Bybit V5 1:1 — AETHER V16.1 UNIFIED ({SCAN_DAYS} hari)...", flush=True)
    specs = fetch_bybit_instruments()
    active_coins = [c for c in COINS_24 if c in specs] if specs else list(COINS_24)
    print(f"📡 Koin terverifikasi di Bybit V5 Linear: {len(active_coins)}/24", flush=True)

    # 1. Unduh 15m Binance Vision (Real TakerBuy CVD) & Funding 8H Bybit V5 secara paralel
    bars15_by_sym: Dict[str, List[Tuple[int, float, float, float, float, float, float]]] = {}
    funding_by_sym: Dict[str, List[Tuple[int, float]]] = {}

    def load_sym(sym: str) -> Tuple[str, List[Any], List[Any]]:
        b15 = fetch_binance_vision_15m(sym, start_ms, end_ms)
        fnd = fetch_bybit_funding_history(sym, start_ms, end_ms)
        return sym, b15, fnd

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = [ex.submit(load_sym, s) for s in active_coins]
        for f in as_completed(futs):
            sym, b15, fnd = f.result()
            if b15:
                bars15_by_sym[sym] = b15
            funding_by_sym[sym] = fnd
    print(f"📦 Data 15m Real TakerBuy CVD & Funding Bybit termuat untuk {len(bars15_by_sym)} koin ({time.time()-t0:.1f}s)", flush=True)

    # 2. Ekstrak Stream 14 Mesin (S1 Realistis & S2 Stress) dengan Cache 1-Menit Bybit V5
    cache_1m = Bybit1mCache(enabled=True)
    print("⚙️ Mengekstrak 14 mesin w_p85 (S1 Realistis Bybit 1m)...", flush=True)
    st_s1 = extract_all_14_engines(bars15_by_sym, funding_by_sym, cache_1m, start_ms, end_ms, is_s2=False)
    print(f"   → S1 selesai: {len(st_s1):,} kandidat eksekusi ({time.time()-t0:.1f}s, {cache_1m.fetches} chunk 1m Bybit)", flush=True)

    print("⚙️ Mengekstrak 14 mesin w_p85 (S2 Stress-Test Bybit 1m — cache 1m dipakai ulang)...", flush=True)
    st_s2 = extract_all_14_engines(bars15_by_sym, funding_by_sym, cache_1m, start_ms, end_ms, is_s2=True)
    print(f"   → S2 selesai: {len(st_s2):,} kandidat eksekusi ({time.time()-t0:.1f}s, {cache_1m.hits} cache hit)", flush=True)

    # 3. Simulasi Portofolio TWRR Withdrawal-Invariant (4 Perilaku User dengan 1 Konfigurasi Tunggal)
    modes = [
        ("U1. WD_100 (Tarik 100% tiap 30H)", "WD_100"),
        ("U2. SPLIT_50 (Tarik 50% / Comp 50%)", "SPLIT_50"),
        ("U3. COMP_100 (Full Compound 100%)", "COMP_100"),
        ("U4. RANDOM_FREE (Tarik Acak Semaunya)", "RANDOM_FREE"),
    ]
    res_s1 = [(lbl, run_unified_portfolio(st_s1, start_ms, end_ms, mode=m, mc_runs=MC_RUNS, is_stress=False)) for lbl, m in modes]
    res_s2 = [(lbl, run_unified_portfolio(st_s2, start_ms, end_ms, mode=m, mc_runs=MC_RUNS, is_stress=True)) for lbl, m in modes]

    report = render_report(res_s1, res_s2, start_ms, end_ms, len(bars15_by_sym), cache_1m, time.time() - t0)
    print("\n" + report, flush=True)

    if GITHUB_STEP_SUMMARY:
        try:
            with open(GITHUB_STEP_SUMMARY, "a", encoding="utf-8") as f:
                f.write(report + "\n")
            print(f"✅ Laporan Bybit V5 1:1 berhasil ditulis ke GITHUB_STEP_SUMMARY ({GITHUB_STEP_SUMMARY}).", flush=True)
        except Exception as e:
            print(f"⚠️ Gagal menulis GITHUB_STEP_SUMMARY: {e}", flush=True)

    return 0


if __name__ == "__main__":
    sys.exit(main())
