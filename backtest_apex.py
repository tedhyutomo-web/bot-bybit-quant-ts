import os
import sys
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST DUAL-SIDE GRID FUTURES + 3-STATE REGIME SWITCHING (BYBIT HEDGE MODE)
# ==============================================================================
# Berbasis kerangka validasi 4-lapis dari backtest_apex (2).py (100% Pure Python):
#   - Data 1H Linear Perpetuals Bybit (+ bias tren 4H via EMA200 1H & Funding 8H asli)
#   - Hedge Mode realistis (Long & Short terpisah, Fee Maker/Taker penuh Entry+Exit,
#     Slippage SL, Min-Notional per koin, Hard Cap Effective Leverage <= 2x,
#     Safety Hard-SL anti-nyangkut, dan Worst-Case SL-first intra-bar)
#
# 4 Arsitektur yang Diadu Head-to-Head (Modal $100 | Lev 5x | Cap Eff Lev 2x):
#   G1. Dual-Grid + Immediate Cut-Loss : Breakout -> langsung market close kaki lawan
#   G2. Dual-Grid + Structural SL      : Breakout -> freeze + pasang SL struktur (tahan fakeout)
#   G3. 3-State Dual + SL + Runner     : Breakout -> freeze + SL struktur + Trend Runner (Trailing)
#   G4. Benchmark Directional + Dual   : Ikut bias tren 4H; Dual-Side hanya saat sideways murni
#
# 4 Metode Validasi Penuh:
#   1. OOS vs IS      : Paruh 1 OOS vs Paruh 2 IS vs Full Period
#   2. Walk-Forward   : Per 30 Hari
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
#
# Cara Jalankan:
#   Live Bybit : python3 backtest_dual_grid_regime.py
#   Custom Coin: CUSTOM_COINS="BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT" python3 backtest_dual_grid_regime.py
#   Dry-Run    : python3 backtest_dual_grid_regime.py --offline-test
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "365"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "10"))
CUSTOM_COINS = os.getenv("CUSTOM_COINS", "").strip()
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
LEVERAGE = 5
EFF_LEV_CAP = 2.0        # Batas keras total notional aktif <= 2.0x ekuitas (anti likuidasi)
MAX_ACTIVE_COINS = 3     # Maks koin aktif bersamaan agar margin tidak terpecah terlalu tipis
MAX_LAYERS_SIDE = 2      # Maks 2 layer per sisi (Long/Short) per koin
MIN_ORDER_USD = 5.0

FEE_MAKER_SIDE = 0.00020  # 0.02% per sisi (Limit fill / Limit TP)
FEE_TAKER_SIDE = 0.00055  # 0.055% per sisi (Market Cut-Loss / Stop-Loss / Runner Market)
SLIPPAGE_TAKER = 0.00050  # 0.05% slippage konservatif saat SL atau market cut-loss

# Parameter Grid & Regime (1H / 4H)
GRID_ATR_MULT = 1.0      # Jarak grid = max(1.0 * ATR_1H, 0.9% harga)
MIN_GRID_PCT = 0.009     # Minimal 0.9% spacing agar profit aman dari fee Non-VIP
DONCHIAN_LEN = 48        # Range struktural 48 jam (2 hari)
ADX_SIDEWAYS_MAX = 22.0  # Syarat masuk SIDEWAYS_GRID
CHOP_SIDEWAYS_MIN = 55.0 # Syarat Choppiness Index pasar datar
ADX_BREAKOUT_MIN = 20.0  # Konfirmasi awal tren saat tembus Donchian
STRUCT_SL_ATR = 0.65     # Buffer SL struktur kaki lawan di atas/bawah breakout candle
SAFETY_SL_PCT = 0.08     # Hard-SL darurat (8% dari entry) jika harga drift lambat tanpa trigger ADX
RUNNER_TRAIL_ATR = 2.5   # Trailing Stop untuk kaki Trend Runner
COOLDOWN_BARS = 12       # Jeda 12 jam pasca-tren sebelum menyalakan grid lagi

VARIANTS = [
    {"id": "G1", "label": "G1. Dual-Grid + Immediate Cut-Loss",     "mode": "IMMEDIATE_CL"},
    {"id": "G2", "label": "G2. Dual-Grid + Structural SL (No Run)", "mode": "STRUCT_SL"},
    {"id": "G3", "label": "G3. 3-State Dual + SL + Trend Runner",   "mode": "THREE_STATE_RUNNER"},
    {"id": "G4", "label": "G4. Benchmark Directional 4H + Dual",    "mode": "DIRECTIONAL_BENCH"},
]

EXCLUDE_SYMS = {
    "USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT",
    "1000PEPEUSDT", "1000BONKUSDT", "1000FLOKIUSDT", "1000SHIBUSDT",
}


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


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexDualGridTester/1.0"}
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


def fetch_top_liquid_coins(top_n=10, min_turnover=20_000_000.0):
    if CUSTOM_COINS:
        return [s.strip().upper() for s in CUSTOM_COINS.split(",") if s.strip()]
    res = api_get("/v5/market/tickers", {"category": "linear"})
    rows = []
    for it in res.get("list", []):
        sym = it.get("symbol", "")
        if (not sym.endswith("USDT")) or (sym in EXCLUDE_SYMS):
            continue
        t24 = float(it.get("turnover24h", 0.0) or 0.0)
        if t24 >= min_turnover:
            rows.append((t24, sym))
    rows.sort(key=lambda x: -x[0])
    return [s for _, s in rows[:top_n]]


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
                "min_qty": float(lot.get("minOrderQty", 0.0) or 0.0),
                "min_notional": float(lot.get("minNotionalValue", MIN_ORDER_USD) or MIN_ORDER_USD),
                "max_lev": int(float(lev.get("maxLeverage", 25) or 25)),
            }
    return specs


def fetch_1h_klines(symbol, start_ms, end_ms):
    """Fetch histori candle 1H secara paginasi mundur (maks 1000 bar per request)."""
    all_rows = {}
    cur_end = end_ms
    max_pages = max(2, int((end_ms - start_ms) / (1000 * 3_600_000)) + 3)
    for _ in range(max_pages):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": "60", "limit": 1000, "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if ts >= start_ms:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.03)
    rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(rows) < 120:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_funding_map(symbol, start_ms, end_ms):
    """Fetch histori funding rate 8H Bybit -> dict {ts_ms: rate}."""
    fmap = {}
    cur_end = end_ms
    max_pages = max(3, int((end_ms - start_ms) / (200 * 8 * 3_600_000)) + 3)
    for _ in range(max_pages):
        res = api_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            if ts >= start_ms:
                fmap[ts] = float(r["fundingRate"])
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)
    return fmap


# ==============================================================================
# INDIKATOR KUANTITATIF (ZERO LOOK-AHEAD — PURE PYTHON)
# ==============================================================================

def compute_indicators_1h(kl):
    """Hitung ATR(14), ADX(14), +DI, -DI, CHOP(14), Donchian(48), dan Bias 4H (EMA200 1H)."""
    t, o, h, l, c = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"]
    n = len(t)
    tr = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n

    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up = h[i] - h[i - 1]
        dn = l[i - 1] - l[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0.0) else 0.0

    period = 14
    atr = [None] * n
    adx = [None] * n
    pdi = [None] * n
    mdi = [None] * n
    chop = [None] * n
    dc_hi = [None] * n
    dc_lo = [None] * n

    if n > period * 2:
        sm_tr = sum(tr[1:period + 1])
        sm_pdm = sum(pdm[1:period + 1])
        sm_mdm = sum(mdm[1:period + 1])
        dx_vals = []

        for i in range(period, n):
            if i > period:
                sm_tr = sm_tr - (sm_tr / period) + tr[i]
                sm_pdm = sm_pdm - (sm_pdm / period) + pdm[i]
                sm_mdm = sm_mdm - (sm_mdm / period) + mdm[i]
            atr[i] = sm_tr / period
            if sm_tr > 1e-12:
                pi = 100.0 * (sm_pdm / sm_tr)
                mi = 100.0 * (sm_mdm / sm_tr)
            else:
                pi, mi = 0.0, 0.0
            pdi[i], mdi[i] = pi, mi
            denom = pi + mi
            dx = (100.0 * abs(pi - mi) / denom) if denom > 1e-12 else 0.0
            dx_vals.append(dx)
            if len(dx_vals) == period:
                adx[i] = sum(dx_vals) / period
            elif len(dx_vals) > period:
                adx[i] = (adx[i - 1] * (period - 1) + dx) / period

            sum_tr14 = sum(tr[i - period + 1:i + 1])
            hh14 = max(h[i - period + 1:i + 1])
            ll14 = min(l[i - period + 1:i + 1])
            rng14 = hh14 - ll14
            if rng14 > 1e-12 and sum_tr14 > 1e-12:
                chop[i] = 100.0 * math.log10(sum_tr14 / rng14) / math.log10(period)
            else:
                chop[i] = 50.0

    for i in range(DONCHIAN_LEN, n):
        dc_hi[i] = max(h[i - DONCHIAN_LEN:i])
        dc_lo[i] = min(l[i - DONCHIAN_LEN:i])

    # EMA 200 di 1H (~EMA 50 di 4H) untuk bias tren makro tanpa look-ahead
    ema200 = [None] * n
    alpha = 2.0 / (200.0 + 1.0)
    if n >= 200:
        e = sum(c[:200]) / 200.0
        ema200[199] = e
        for i in range(200, n):
            e = (c[i] - e) * alpha + e
            ema200[i] = e

    return {
        "atr": atr, "adx": adx, "pdi": pdi, "mdi": mdi,
        "chop": chop, "dc_hi": dc_hi, "dc_lo": dc_lo, "ema200": ema200,
    }


# ==============================================================================
# MESIN SIMULASI PORTFOLIO HEDGE MODE (3-STATE REGIME SWITCHING)
# ==============================================================================

def _calc_leg_close(side, entry, exit_px, notional, entry_fee, exit_is_taker):
    if side == "LONG":
        adj_exit = exit_px * (1.0 - SLIPPAGE_TAKER) if exit_is_taker else exit_px
        raw_pct = (adj_exit - entry) / entry
    else:
        adj_exit = exit_px * (1.0 + SLIPPAGE_TAKER) if exit_is_taker else exit_px
        raw_pct = (entry - adj_exit) / entry
    exit_fee = notional * (FEE_TAKER_SIDE if exit_is_taker else FEE_MAKER_SIDE)
    gross = notional * raw_pct
    # cash_delta mengubah ekuitas (entry_fee sudah dipotong saat buka posisi)
    # net_trade_pnl dipakai untuk metrik WR/PF/AvgPnL/Atribusi (entry + exit fee penuh)
    cash_delta = gross - exit_fee
    net_trade_pnl = gross - entry_fee - exit_fee
    return cash_delta, net_trade_pnl, exit_fee


def run_sim_variant(market_data, specs, start_ms, end_ms, mode):
    """
    Simulasi sinkron multi-koin di Hedge Mode (Zero Look-Ahead):
      - Keputusan state & order pada bar `i` HANYA membaca indikator bar `i - 1`.
      - Intra-bar bar `i` memproses secara berurutan:
          1) Exchange-native SL & Safety Hard-SL (worst-case SL selalu dicek sebelum TP)
          2) Limit TP & Trailing Stop Runner
          3) Fill Pending Limit Grid (hanya aktif saat fase SIDEWAYS_GRID)
          4) Funding Settlement 8H (00/08/16 UTC)
    """
    ts_set = set()
    sym_idx_map = {}
    for sym, data in market_data.items():
        kl = data["kl"]
        idx_map = {}
        for idx, ts in enumerate(kl["t"]):
            if start_ms <= ts <= end_ms:
                ts_set.add(ts)
            idx_map[ts] = idx
        sym_idx_map[sym] = idx_map

    timeline = sorted(ts_set)
    if not timeline:
        return _empty_result()

    eq = INIT_CAP
    peak = INIT_CAP
    max_dd = 0.0
    max_sl, cur_sl = 0, 0
    trades_log = []
    ret_fracs = []

    diag = {
        "sideways_pnl": 0.0,
        "runner_pnl": 0.0,
        "cutloss_pnl": 0.0,
        "fees_paid": 0.0,
        "funding_pnl": 0.0,
        "breakouts": 0,
        "fakeouts_saved": 0,
    }

    states = {}
    for sym in market_data.keys():
        states[sym] = {
            "phase": "IDLE",
            "bo_dir": None,
            "bo_level": 0.0,
            "cooldown": 0,
            "long_legs": [],
            "short_legs": [],
            "pend_longs": [],
            "pend_shorts": [],
        }

    def total_open_notional():
        tot = 0.0
        for st in states.values():
            for lg in st["long_legs"]:
                tot += lg["notional"]
            for sh in st["short_legs"]:
                tot += sh["notional"]
        return tot

    def active_coin_count():
        cnt = 0
        for st in states.values():
            if st["long_legs"] or st["short_legs"] or st["pend_longs"] or st["pend_shorts"]:
                cnt += 1
        return cnt

    def record_close(cash_delta, net_trade_pnl, exit_fee, bucket):
        nonlocal eq, peak, max_dd, cur_sl, max_sl
        eq_before = max(0.01, eq)
        eq = max(0.01, eq + cash_delta)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, net_trade_pnl / eq_before))
        trades_log.append(net_trade_pnl)
        diag["fees_paid"] += exit_fee
        diag[bucket] += net_trade_pnl
        if net_trade_pnl > 0:
            cur_sl = 0
        else:
            cur_sl += 1
            if cur_sl > max_sl:
                max_sl = cur_sl

    for ts in timeline:
        if eq < 2.0:
            break

        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        size_mult = 1.0
        if dd_now >= 0.20:
            size_mult = 0.40
        elif dd_now >= 0.12:
            size_mult = 0.70

        for sym, data in market_data.items():
            idx = sym_idx_map[sym].get(ts)
            if idx is None or idx < 205:
                continue

            kl = data["kl"]
            ind = data["ind"]
            fmap = data["fmap"]
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            st = states[sym]

            p = idx - 1
            o_i, h_i, l_i, c_i = kl["o"][idx], kl["h"][idx], kl["l"][idx], kl["c"][idx]
            c_p, h_p, l_p = kl["c"][p], kl["h"][p], kl["l"][p]
            atr_p = ind["atr"][p]
            adx_p = ind["adx"][p]
            pdi_p = ind["pdi"][p]
            mdi_p = ind["mdi"][p]
            chop_p = ind["chop"][p]
            dc_hi_p = ind["dc_hi"][p]
            dc_lo_p = ind["dc_lo"][p]
            ema200_p = ind["ema200"][p]

            if (atr_p is None) or (adx_p is None) or (dc_hi_p is None) or (ema200_p is None):
                continue

            # ------------------------------------------------------------------
            # 1) EVALUASI TRANSISI REGIME BERDASARKAN CLOSED BAR (p = i - 1)
            # ------------------------------------------------------------------
            if st["cooldown"] > 0:
                st["cooldown"] -= 1

            is_sideways = (adx_p < ADX_SIDEWAYS_MAX) and (chop_p >= CHOP_SIDEWAYS_MIN)
            breakout_long = (c_p > dc_hi_p) and (pdi_p > mdi_p) and (adx_p >= ADX_BREAKOUT_MIN)
            breakout_short = (c_p < dc_lo_p) and (mdi_p > pdi_p) and (adx_p >= ADX_BREAKOUT_MIN)

            if st["phase"] == "SIDEWAYS_GRID" and (breakout_long or breakout_short):
                bo_dir = "LONG" if breakout_long else "SHORT"
                diag["breakouts"] += 1
                # Cancel semua pending limit grid saat keluar dari SIDEWAYS_GRID
                st["pend_longs"].clear()
                st["pend_shorts"].clear()

                if mode == "IMMEDIATE_CL":
                    opp_key = "short_legs" if bo_dir == "LONG" else "long_legs"
                    opp_side = "SHORT" if bo_dir == "LONG" else "LONG"
                    for leg in st[opp_key]:
                        cd, npnl, ef = _calc_leg_close(opp_side, leg["entry"], o_i, leg["notional"], leg["entry_fee"], True)
                        record_close(cd, npnl, ef, "cutloss_pnl")
                    st[opp_key].clear()
                    st["phase"] = "COOLDOWN"
                    st["cooldown"] = COOLDOWN_BARS

                elif mode in ("STRUCT_SL", "THREE_STATE_RUNNER", "DIRECTIONAL_BENCH"):
                    st["phase"] = "BREAKOUT_ALERT"
                    st["bo_dir"] = bo_dir
                    st["bo_level"] = dc_hi_p if bo_dir == "LONG" else dc_lo_p

                    if bo_dir == "LONG":
                        sl_px = h_p + STRUCT_SL_ATR * atr_p
                        for sh in st["short_legs"]:
                            sh["sl"] = min(sh["sl"], sl_px) if sh["sl"] else sl_px
                        if mode == "THREE_STATE_RUNNER":
                            for lg in st["long_legs"]:
                                lg["is_runner"] = True
                                lg["tp"] = None
                                lg["extreme_px"] = max(lg["extreme_px"], o_i)
                                lg["sl"] = o_i - RUNNER_TRAIL_ATR * atr_p
                            if not st["long_legs"]:
                                cap_avail = (eq * EFF_LEV_CAP) - total_open_notional()
                                coin_min = max(sp["min_notional"], sp["min_qty"] * o_i)
                                req_not = max(coin_min, (eq * 0.25) * size_mult)
                                if cap_avail >= coin_min:
                                    notional = min(req_not, cap_avail)
                                    entry_fee = notional * FEE_TAKER_SIDE
                                    eq = max(0.01, eq - entry_fee)
                                    diag["fees_paid"] += entry_fee
                                    st["long_legs"].append({
                                        "entry": o_i * (1.0 + SLIPPAGE_TAKER),
                                        "tp": None,
                                        "sl": o_i - RUNNER_TRAIL_ATR * atr_p,
                                        "safety_sl": o_i * (1.0 - SAFETY_SL_PCT),
                                        "notional": notional,
                                        "entry_fee": entry_fee,
                                        "is_runner": True,
                                        "extreme_px": o_i,
                                    })
                    else:
                        sl_px = l_p - STRUCT_SL_ATR * atr_p
                        for lg in st["long_legs"]:
                            lg["sl"] = max(lg["sl"], sl_px) if lg["sl"] else sl_px
                        if mode == "THREE_STATE_RUNNER":
                            for sh in st["short_legs"]:
                                sh["is_runner"] = True
                                sh["tp"] = None
                                sh["extreme_px"] = min(sh["extreme_px"], o_i)
                                sh["sl"] = o_i + RUNNER_TRAIL_ATR * atr_p
                            if not st["short_legs"]:
                                cap_avail = (eq * EFF_LEV_CAP) - total_open_notional()
                                coin_min = max(sp["min_notional"], sp["min_qty"] * o_i)
                                req_not = max(coin_min, (eq * 0.25) * size_mult)
                                if cap_avail >= coin_min:
                                    notional = min(req_not, cap_avail)
                                    entry_fee = notional * FEE_TAKER_SIDE
                                    eq = max(0.01, eq - entry_fee)
                                    diag["fees_paid"] += entry_fee
                                    st["short_legs"].append({
                                        "entry": o_i * (1.0 - SLIPPAGE_TAKER),
                                        "tp": None,
                                        "sl": o_i + RUNNER_TRAIL_ATR * atr_p,
                                        "safety_sl": o_i * (1.0 + SAFETY_SL_PCT),
                                        "notional": notional,
                                        "entry_fee": entry_fee,
                                        "is_runner": True,
                                        "extreme_px": o_i,
                                    })

            # Cek apakah BREAKOUT_ALERT ternyata FAKEOUT (harga balik masuk ke range)
            if st["phase"] == "BREAKOUT_ALERT":
                if st["bo_dir"] == "LONG" and c_p < st["bo_level"] and st["short_legs"]:
                    diag["fakeouts_saved"] += 1
                    st["phase"] = "SIDEWAYS_GRID"
                    for sh in st["short_legs"]:
                        sh["sl"] = sh["safety_sl"]
                elif st["bo_dir"] == "SHORT" and c_p > st["bo_level"] and st["long_legs"]:
                    diag["fakeouts_saved"] += 1
                    st["phase"] = "SIDEWAYS_GRID"
                    for lg in st["long_legs"]:
                        lg["sl"] = lg["safety_sl"]

            if st["phase"] in ("IDLE", "COOLDOWN") and st["cooldown"] == 0:
                allow_dual = is_sideways if mode != "DIRECTIONAL_BENCH" else (adx_p < 18.0 and chop_p >= 58.0)
                allow_dir_long = (mode == "DIRECTIONAL_BENCH") and (c_p > ema200_p) and (adx_p >= 18.0) and (pdi_p > mdi_p)
                allow_dir_short = (mode == "DIRECTIONAL_BENCH") and (c_p < ema200_p) and (adx_p >= 18.0) and (mdi_p > pdi_p)

                if allow_dual or allow_dir_long or allow_dir_short:
                    is_already_active = bool(st["long_legs"] or st["short_legs"] or st["pend_longs"] or st["pend_shorts"])
                    if is_already_active or active_coin_count() < MAX_ACTIVE_COINS:
                        st["phase"] = "SIDEWAYS_GRID"

            if st["phase"] == "SIDEWAYS_GRID":
                step_pct = max(MIN_GRID_PCT, (atr_p * GRID_ATR_MULT) / c_p)
                coin_min = max(sp["min_notional"], sp["min_qty"] * o_i)
                base_notional = max(coin_min, (eq * 0.22) * size_mult)

                want_long = True
                want_short = True
                if mode == "DIRECTIONAL_BENCH":
                    pure_sw = (adx_p < 18.0 and chop_p >= 58.0)
                    if not pure_sw:
                        want_long = (c_p > ema200_p) and (pdi_p >= mdi_p)
                        want_short = (c_p < ema200_p) and (mdi_p > pdi_p)

                st["pend_longs"].clear()
                st["pend_shorts"].clear()
                if want_long and len(st["long_legs"]) < MAX_LAYERS_SIDE:
                    slots_l = MAX_LAYERS_SIDE - len(st["long_legs"])
                    for k in range(1, slots_l + 1):
                        px = o_i * (1.0 - step_pct * k)
                        st["pend_longs"].append({"price": px, "tp": px * (1.0 + step_pct), "notional": base_notional})
                if want_short and len(st["short_legs"]) < MAX_LAYERS_SIDE:
                    slots_s = MAX_LAYERS_SIDE - len(st["short_legs"])
                    for k in range(1, slots_s + 1):
                        px = o_i * (1.0 + step_pct * k)
                        st["pend_shorts"].append({"price": px, "tp": px * (1.0 - step_pct), "notional": base_notional})

            # ------------------------------------------------------------------
            # 2) EKSEKUSI INTRA-BAR PADA BAR `i` (WORST-CASE: SL SELALU DULUAN)
            # ------------------------------------------------------------------
            rem_longs = []
            for lg in st["long_legs"]:
                if lg["is_runner"]:
                    lg["extreme_px"] = max(lg["extreme_px"], h_i)
                    trail_sl = lg["extreme_px"] - RUNNER_TRAIL_ATR * atr_p
                    lg["sl"] = max(lg["sl"], trail_sl) if lg["sl"] else trail_sl
                eff_sl = lg["sl"] if lg["sl"] is not None else lg["safety_sl"]
                hit_sl = (eff_sl is not None) and (l_i <= eff_sl)
                hit_tp = (not hit_sl) and (lg["tp"] is not None) and (h_i >= lg["tp"])
                if hit_sl:
                    cd, npnl, ef = _calc_leg_close("LONG", lg["entry"], eff_sl, lg["notional"], lg["entry_fee"], True)
                    record_close(cd, npnl, ef, "runner_pnl" if lg["is_runner"] else "cutloss_pnl")
                elif hit_tp:
                    cd, npnl, ef = _calc_leg_close("LONG", lg["entry"], lg["tp"], lg["notional"], lg["entry_fee"], False)
                    record_close(cd, npnl, ef, "sideways_pnl")
                else:
                    rem_longs.append(lg)
            st["long_legs"] = rem_longs

            rem_shorts = []
            for sh in st["short_legs"]:
                if sh["is_runner"]:
                    sh["extreme_px"] = min(sh["extreme_px"], l_i)
                    trail_sl = sh["extreme_px"] + RUNNER_TRAIL_ATR * atr_p
                    sh["sl"] = min(sh["sl"], trail_sl) if sh["sl"] else trail_sl
                eff_sl = sh["sl"] if sh["sl"] is not None else sh["safety_sl"]
                hit_sl = (eff_sl is not None) and (h_i >= eff_sl)
                hit_tp = (not hit_sl) and (sh["tp"] is not None) and (l_i <= sh["tp"])
                if hit_sl:
                    cd, npnl, ef = _calc_leg_close("SHORT", sh["entry"], eff_sl, sh["notional"], sh["entry_fee"], True)
                    record_close(cd, npnl, ef, "runner_pnl" if sh["is_runner"] else "cutloss_pnl")
                elif hit_tp:
                    cd, npnl, ef = _calc_leg_close("SHORT", sh["entry"], sh["tp"], sh["notional"], sh["entry_fee"], False)
                    record_close(cd, npnl, ef, "sideways_pnl")
                else:
                    rem_shorts.append(sh)
            st["short_legs"] = rem_shorts

            if st["phase"] == "BREAKOUT_ALERT":
                opp_empty = (not st["short_legs"]) if st["bo_dir"] == "LONG" else (not st["long_legs"])
                if opp_empty:
                    has_runner = any(x["is_runner"] for x in (st["long_legs"] + st["short_legs"]))
                    st["phase"] = "TREND_RIDE" if has_runner else "COOLDOWN"
                    if not has_runner:
                        st["cooldown"] = COOLDOWN_BARS
            elif st["phase"] == "TREND_RIDE":
                if not st["long_legs"] and not st["short_legs"]:
                    st["phase"] = "COOLDOWN"
                    st["cooldown"] = COOLDOWN_BARS

            # Fill pending limit grid HANYA saat aktif di fase SIDEWAYS_GRID
            if st["phase"] == "SIDEWAYS_GRID":
                for pl in st["pend_longs"]:
                    if l_i <= pl["price"] and len(st["long_legs"]) < MAX_LAYERS_SIDE:
                        cap_avail = (eq * EFF_LEV_CAP) - total_open_notional()
                        coin_min = max(sp["min_notional"], sp["min_qty"] * pl["price"])
                        if cap_avail >= max(coin_min, pl["notional"] * 0.5):
                            notional = min(pl["notional"], cap_avail)
                            entry_fee = notional * FEE_MAKER_SIDE
                            eq = max(0.01, eq - entry_fee)
                            diag["fees_paid"] += entry_fee
                            safety = pl["price"] * (1.0 - SAFETY_SL_PCT)
                            st["long_legs"].append({
                                "entry": pl["price"], "tp": pl["tp"], "sl": safety,
                                "safety_sl": safety, "notional": notional,
                                "entry_fee": entry_fee, "is_runner": False, "extreme_px": pl["price"],
                            })

                for ps in st["pend_shorts"]:
                    if h_i >= ps["price"] and len(st["short_legs"]) < MAX_LAYERS_SIDE:
                        cap_avail = (eq * EFF_LEV_CAP) - total_open_notional()
                        coin_min = max(sp["min_notional"], sp["min_qty"] * ps["price"])
                        if cap_avail >= max(coin_min, ps["notional"] * 0.5):
                            notional = min(ps["notional"], cap_avail)
                            entry_fee = notional * FEE_MAKER_SIDE
                            eq = max(0.01, eq - entry_fee)
                            diag["fees_paid"] += entry_fee
                            safety = ps["price"] * (1.0 + SAFETY_SL_PCT)
                            st["short_legs"].append({
                                "entry": ps["price"], "tp": ps["tp"], "sl": safety,
                                "safety_sl": safety, "notional": notional,
                                "entry_fee": entry_fee, "is_runner": False, "extreme_px": ps["price"],
                            })

            fr = fmap.get(ts)
            if fr is not None:
                f_pnl = 0.0
                for lg in st["long_legs"]:
                    f_pnl -= lg["notional"] * fr
                for sh in st["short_legs"]:
                    f_pnl += sh["notional"] * fr
                if f_pnl != 0.0:
                    eq = max(0.01, eq + f_pnl)
                    peak = max(peak, eq)
                    max_dd = max(max_dd, (peak - eq) / peak * 100.0)
                    diag["funding_pnl"] += f_pnl

    # Mark-to-Market penutupan akhir periode
    last_ts = timeline[-1]
    for sym, st in states.items():
        idx = sym_idx_map[sym].get(last_ts)
        if idx is None:
            continue
        last_c = market_data[sym]["kl"]["c"][idx]
        for lg in st["long_legs"]:
            cd, npnl, ef = _calc_leg_close("LONG", lg["entry"], last_c, lg["notional"], lg["entry_fee"], True)
            record_close(cd, npnl, ef, "runner_pnl" if lg["is_runner"] else "cutloss_pnl")
        for sh in st["short_legs"]:
            cd, npnl, ef = _calc_leg_close("SHORT", sh["entry"], last_c, sh["notional"], sh["entry_fee"], True)
            record_close(cd, npnl, ef, "runner_pnl" if sh["is_runner"] else "cutloss_pnl")

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth,
        "ret_fracs": ret_fracs, "diag": diag,
    }


def _empty_result():
    return {
        "tot": 0, "trd_wk": 0.0, "wr": 0.0, "pf": 0.0,
        "avg_pnl": 0.0, "avg_w": 0.0, "avg_l": 0.0,
        "max_sl": 0, "max_dd": 0.0, "eq": INIT_CAP, "growth": 0.0, "ret_fracs": [],
        "diag": {
            "sideways_pnl": 0.0, "runner_pnl": 0.0, "cutloss_pnl": 0.0,
            "fees_paid": 0.0, "funding_pnl": 0.0, "breakouts": 0, "fakeouts_saved": 0,
        },
    }


def run_mc_full(ret_fracs, n_runs=2000, seed=42):
    if not ret_fracs:
        return {"sh_dd95": 0.0, "sh_dd50": 0.0, "bt_prob": 0.0, "bt_p5": 0.0, "bt_med": 0.0}
    rng = random.Random(seed)
    n = len(ret_fracs)
    sh_dds = []
    for _ in range(n_runs):
        seq = ret_fracs[:]
        rng.shuffle(seq)
        eq, pk, mdd = INIT_CAP, INIT_CAP, 0.0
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
        eq = INIT_CAP
        for r in seq:
            eq = max(0.01, eq * (1.0 + r))
        bt_gs.append((eq - INIT_CAP) / INIT_CAP * 100.0)
    bt_gs.sort()

    return {
        "sh_dd95": percentile(sh_dds, 95),
        "sh_dd50": sum(1 for d in sh_dds if d >= 50.0) / float(n_runs) * 100.0,
        "bt_prob": sum(1 for g in bt_gs if g > 0) / float(n_runs) * 100.0,
        "bt_p5": percentile(bt_gs, 5),
        "bt_med": percentile(bt_gs, 50),
    }


# ==============================================================================
# GENERATOR DATA SINTETIS (KHUSUS DRY-RUN / VERIFIKASI OFFLINE)
# ==============================================================================

def build_offline_synthetic_data(days=180, seed=7):
    """Bangun 3 koin sintetis bergantian antara fase Sideways, Fakeout, dan Breakout Trend."""
    rng = random.Random(seed)
    end_ms = int(time.time() * 1000)
    end_ms -= end_ms % 3_600_000
    total_bars = (days + 12) * 24
    start_fetch = end_ms - total_bars * 3_600_000

    market_data = {}
    specs = {}
    for sym, base_px in [("SYN_BTCUSDT", 60000.0), ("SYN_ETHUSDT", 3000.0), ("SYN_SOLUSDT", 150.0)]:
        t, o, h, l, c = [], [], [], [], []
        fmap = {}
        px = base_px
        anchor = base_px
        for b in range(total_bars):
            ts = start_fetch + b * 3_600_000
            cycle = (b // 168) % 4
            if cycle in (0, 1):
                drift = (anchor - px) / anchor * 0.12
                ret = drift + rng.gauss(0.0, 0.008)
            elif cycle == 2:
                ret = 0.0018 + rng.gauss(0.0, 0.010)
                anchor = px
            else:
                ret = -0.0016 + rng.gauss(0.0, 0.010)
                anchor = px
            op = px
            cl = max(base_px * 0.2, op * (1.0 + ret))
            wick_up = abs(rng.gauss(0.0, 0.005)) * max(op, cl)
            wick_dn = abs(rng.gauss(0.0, 0.005)) * min(op, cl)
            hi = max(op, cl) + wick_up
            lo = max(base_px * 0.1, min(op, cl) - wick_dn)
            t.append(ts); o.append(op); h.append(hi); l.append(lo); c.append(cl)
            px = cl
            dt_u = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
            if dt_u.hour in (0, 8, 16) and dt_u.minute == 0:
                fmap[ts] = 0.0001
        kl = {"t": t, "o": o, "h": h, "l": l, "c": c}
        market_data[sym] = {"kl": kl, "ind": compute_indicators_1h(kl), "fmap": fmap}
        specs[sym] = {"min_qty": 0.001, "min_notional": 5.0, "max_lev": 25}

    start_ms = end_ms - days * 86_400_000
    return market_data, specs, start_ms, end_ms


def main():
    offline = "--offline-test" in sys.argv
    if offline:
        print("🧪 MODE DRY-RUN OFFLINE (DATA SINTETIS MULTI-REGIME • 180 HARI)...")
        market_data, specs, start_ms, end_ms = build_offline_synthetic_data(days=180)
        span_days = 180
    else:
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - SCAN_DAYS * 86_400_000
        fetch_start_ms = start_ms - 12 * 86_400_000
        span_days = SCAN_DAYS
        print(f"🔎 BACKTEST DUAL-SIDE GRID + REGIME SWITCH (TOP {SCAN_TOP_N} BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")

        coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=20_000_000.0)
        print(f"  ✅ Ditemukan {len(coins)} koin likuid: {', '.join(coins)}")
        specs = fetch_specs(coins)

        market_data = {}
        for idx, sym in enumerate(coins, 1):
            print(f"  ⬇️ Fetch 1H Kline + Funding [{idx}/{len(coins)}] {sym}...")
            kl = fetch_1h_klines(sym, fetch_start_ms, end_ms)
            if not kl:
                continue
            fmap = fetch_funding_map(sym, start_ms, end_ms)
            market_data[sym] = {"kl": kl, "ind": compute_indicators_1h(kl), "fmap": fmap}

    if not market_data:
        print("❌ Tidak ada data koin yang berhasil dimuat.")
        return

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## ⚖️ HASIL BACKTEST DUAL-SIDE GRID + 3-STATE REGIME SWITCH ({len(market_data)} KOIN • {span_days} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{span_days}` Hari) | **Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` (Cap Eff Lev `{EFF_LEV_CAP}x`) | **Fee:** Maker `0.02%` / Taker `0.055%` + Slippage `0.05%`",
        f"- **Koin Diuji:** `{', '.join(market_data.keys())}`",
        "",
        "### 1. Validasi 4-Lapis (OOS/IS, Walk-Forward 30H, Rolling 12x60H, Monte Carlo)",
        "| Varian Arsitektur | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    diag_rows = [
        "",
        "### 2. Audit Atribusi PnL & Ketahanan Fakeout (Full Period)",
        "| Varian Arsitektur | Sideways Grid PnL | Trend Runner PnL | Cut-Loss / SL | Total Fee | Funding Net | Breakout | Fakeout Selamat |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for vr in VARIANTS:
        mode = vr["mode"]
        r1 = run_sim_variant(market_data, specs, start_ms, mid_ms, mode)
        r2 = run_sim_variant(market_data, specs, mid_ms, end_ms, mode)
        rf = run_sim_variant(market_data, specs, start_ms, end_ms, mode)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_variant(market_data, specs, qs, qe, mode)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_variant(market_data, specs, rs, re, mode)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{vr['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

        d = rf["diag"]
        diag_rows.append(
            f"| **{vr['label']}** | `${d['sideways_pnl']:+.2f}` | `${d['runner_pnl']:+.2f}` | "
            f"`${d['cutloss_pnl']:+.2f}` | `-${d['fees_paid']:.2f}` | `${d['funding_pnl']:+.2f}` | "
            f"`{d['breakouts']}` | `{d['fakeouts_saved']}` |"
        )

    report = "\n".join(lines + diag_rows)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
