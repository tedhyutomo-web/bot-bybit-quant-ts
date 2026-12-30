import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

# ==============================================================================
# BACKTEST REKOMENDASI 2: LIQUIDITY SWEEP (PDH/PDL + ASIA RANGE + BYBIT OI DROP)
# ==============================================================================
# Arsitektur 2-Tahap Ultra-Cepat (Zero External Dependencies, Siap GAS -> GHA):
#   Tahap 1: Fetch kline 1D (untuk PDH/PDL) + kline 5m & 15m (Asia High/Low & VWAP),
#            lalu deteksi seluruh momen Liquidity Sweep (SFP) + Volume Absorption
#            di jam likuid Eropa (07:00-10:00 UTC) & AS (12:30-16:30 UTC).
#   Tahap 2: Hanya fetch historis `/v5/market/open-interest` tepat di sekitar
#            momen Sweep terdeteksi untuk memverifikasi penurunan OI (likuidasi).
#
# 4 Varian yang Diadu (Modal $100 | Lev 5x | Risk 4% | Daily Cap 3 Trd / 2W / 2L):
#   L1. 5m Sweep + Volume Absorption      : Market Entry | TP 1.5R (Maker)
#   L2. 5m Sweep + OI Drop Confirmation   : Market Entry | TP 1.5R + Filter OI Turun
#   L3. 15m Sweep + Volume Absorption     : Limit Retest | Scale-Out 60%@1.2R + 40%@2.2R
#   L4. 15m Sweep + OI Drop Confirmation  : Limit Retest | Scale-Out 60/40 + Filter OI Turun
#
# 4 Metode Validasi Penuh (Default 90 Hari):
#   1. OOS vs IS    : Paruh 1 OOS vs Paruh 2 IS vs Full
#   2. Walk-Forward : Per 30 Hari
#   3. Rolling 12x  : 12 Titik Start x 30 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo  : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "90"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "12"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
TZ_OFFSET_HOURS = int(os.getenv("TZ_OFFSET_HOURS", "8"))  # Default WITA (UTC+8)

INIT_CAP = 100.00
RISK_PCT = float(os.getenv("RISK_PCT", "0.04"))
LEVERAGE = int(os.getenv("LEVERAGE", "5"))
MAX_SLOTS_100 = 2
MIN_ORDER_USD = 5.0

FEE_MAKER_SIDE = 0.00020
FEE_TAKER_SIDE = 0.00055

MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "3"))
STOP_AFTER_CONSEC_WINS = int(os.getenv("STOP_AFTER_CONSEC_WINS", "2"))
STOP_AFTER_CONSEC_LOSSES = int(os.getenv("STOP_AFTER_CONSEC_LOSSES", "2"))

STRATEGIES = [
    {
        "id": "L1",
        "label": "L1. 5m Sweep + Absorption (Market | 1.5R)",
        "tf": "5",
        "oi_interval": "5min",
        "use_oi": False,
        "entry_type": "MARKET",
        "scale_out": False,
        "rrr": 1.5,
        "rvol_min": 1.5,
        "oi_drop_thr": -0.0010,
        "sl_min_pct": 0.0045,
        "sl_max_pct": 0.0180,
        "max_hold_bars": 24,
        "limit_ttl_bars": 2,
    },
    {
        "id": "L2",
        "label": "L2. 5m Sweep + OI Drop (Market | 1.5R)",
        "tf": "5",
        "oi_interval": "5min",
        "use_oi": True,
        "entry_type": "MARKET",
        "scale_out": False,
        "rrr": 1.5,
        "rvol_min": 1.5,
        "oi_drop_thr": -0.0010,
        "sl_min_pct": 0.0045,
        "sl_max_pct": 0.0180,
        "max_hold_bars": 24,
        "limit_ttl_bars": 2,
    },
    {
        "id": "L3",
        "label": "L3. 15m Sweep + Absorption (Limit | 60/40)",
        "tf": "15",
        "oi_interval": "15min",
        "use_oi": False,
        "entry_type": "LIMIT",
        "scale_out": True,
        "tp1_r": 1.2,
        "tp1_weight": 0.60,
        "rrr": 2.2,
        "rvol_min": 1.4,
        "oi_drop_thr": -0.0015,
        "sl_min_pct": 0.0050,
        "sl_max_pct": 0.0220,
        "max_hold_bars": 20,
        "limit_ttl_bars": 2,
    },
    {
        "id": "L4",
        "label": "L4. 15m Sweep + OI Drop (Limit | 60/40)",
        "tf": "15",
        "oi_interval": "15min",
        "use_oi": True,
        "entry_type": "LIMIT",
        "scale_out": True,
        "tp1_r": 1.2,
        "tp1_weight": 0.60,
        "rrr": 2.2,
        "rvol_min": 1.4,
        "oi_drop_thr": -0.0015,
        "sl_min_pct": 0.0050,
        "sl_max_pct": 0.0220,
        "max_hold_bars": 20,
        "limit_ttl_bars": 2,
    },
]

EXCLUDE_SYMS = {"USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT"}


# ------------------------------------------------------------------------------
# UTILITAS WAKTU, STATISTIK & API BYBIT
# ------------------------------------------------------------------------------

def fmt_date(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def local_day_key(ts_ms):
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=tz).strftime("%Y-%m-%d")


def is_liquid_session_utc(ts_ms):
    """Jam likuid Eropa (07:00-10:00 UTC) & AS (12:30-16:30 UTC)."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    mins = dt.hour * 60 + dt.minute
    return (7 * 60 <= mins < 10 * 60) or (12 * 60 + 30 <= mins < 16 * 60 + 30)


def percentile(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * (p / 100.0)
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def _headers():
    h = {"Accept": "application/json", "User-Agent": "ApexLiquiditySweepOI/1.0"}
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


def fetch_top_liquid_coins(top_n=12, min_turnover=25_000_000.0):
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
    coins = [s for _, s in rows[:top_n]]
    if "BTCUSDT" not in coins:
        coins.insert(0, "BTCUSDT")
    return coins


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


def fetch_klines_range(symbol, interval, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    for _ in range(40):
        res = api_get("/v5/market/kline", {
            "category": "linear",
            "symbol": symbol,
            "interval": str(interval),
            "limit": 1000,
            "end": cur_end,
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            if start_ms <= ts <= end_ms:
                all_rows[ts] = (
                    ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])
                )
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms or len(raw) < 2:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    ordered = sorted(all_rows.values(), key=lambda x: x[0])
    if not ordered:
        return None
    return {
        "t": [x[0] for x in ordered],
        "o": [x[1] for x in ordered],
        "h": [x[2] for x in ordered],
        "l": [x[3] for x in ordered],
        "c": [x[4] for x in ordered],
        "v": [x[5] for x in ordered],
    }


def fetch_oi_change_at(symbol, interval_time, candle_close_ms, oi_cache):
    """
    Ambil perubahan persentase Open Interest tepat di sekitar candle sweep.
    Return: float (mis. -0.0025 untuk -0.25% OI drop) atau None jika gagal.
    """
    key = (symbol, interval_time, candle_close_ms)
    if key in oi_cache:
        return oi_cache[key]

    res = api_get("/v5/market/open-interest", {
        "category": "linear",
        "symbol": symbol,
        "intervalTime": interval_time,
        "limit": 5,
        "endTime": candle_close_ms + 60_000,
    })
    raw = res.get("list", [])
    if len(raw) < 2:
        oi_cache[key] = None
        return None
    # Urutkan kronologis (lama -> baru)
    rows = sorted(
        [(int(r["timestamp"]), float(r["openInterest"])) for r in raw],
        key=lambda x: x[0],
    )
    oi_now = rows[-1][1]
    oi_prev = rows[-2][1]
    oi_prev2 = rows[-3][1] if len(rows) >= 3 else oi_prev
    if oi_prev <= 1e-12:
        oi_cache[key] = None
        return None
    chg_1 = (oi_now - oi_prev) / oi_prev
    chg_2 = (oi_now - oi_prev2) / oi_prev2 if oi_prev2 > 1e-12 else chg_1
    val = min(chg_1, chg_2)
    oi_cache[key] = val
    time.sleep(0.015)
    return val


# ------------------------------------------------------------------------------
# PETA LEVEL LIKUIDITAS (PDH/PDL, ASIA HIGH/LOW, VWAP) & INDIKATOR
# ------------------------------------------------------------------------------

def build_pdh_pdl_map(kl_1d):
    """Mapping utc_day_idx -> (PDH, PDL) dari candle 1D kemarin (Zero Look-Ahead)."""
    t, h, l = kl_1d["t"], kl_1d["h"], kl_1d["l"]
    out = {}
    for i in range(1, len(t)):
        day_idx = t[i] // 86_400_000
        out[day_idx] = (h[i - 1], l[i - 1])
    return out


def build_asia_range_map(kl):
    """Mapping utc_day_idx -> (AsiaHigh, AsiaLow) untuk sesi 00:00-07:00 UTC."""
    t, h, l = kl["t"], kl["h"], kl["l"]
    asia = {}
    for i in range(len(t)):
        dt = datetime.fromtimestamp(t[i] / 1000.0, tz=timezone.utc)
        if 0 <= dt.hour < 7:
            day_idx = t[i] // 86_400_000
            if day_idx not in asia:
                asia[day_idx] = [h[i], l[i]]
            else:
                if h[i] > asia[day_idx][0]:
                    asia[day_idx][0] = h[i]
                if l[i] < asia[day_idx][1]:
                    asia[day_idx][1] = l[i]
    return {k: (v[0], v[1]) for k, v in asia.items()}


def calc_atr_series(h, l, c, period=14):
    n = len(c)
    out = [None] * n
    if n <= period:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    atr = sum(trs[1:period + 1]) / float(period)
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + trs[i]) / float(period)
        out[i] = atr
    return out


def calc_rvol_series(v, period=20):
    n = len(v)
    out = [0.0] * n
    for i in range(period, n):
        avg_v = sum(v[i - period:i]) / float(period)
        out[i] = (v[i] / avg_v) if avg_v > 1e-12 else 0.0
    return out


def calc_session_vwap_series(t, h, l, c, v):
    n = len(c)
    out = [None] * n
    cum_pv, cum_v = 0.0, 0.0
    cur_day = None
    for i in range(n):
        day = t[i] // 86_400_000
        if day != cur_day:
            cur_day = day
            cum_pv, cum_v = 0.0, 0.0
        tp = (h[i] + l[i] + c[i]) / 3.0
        vol = max(0.0, v[i])
        cum_pv += tp * vol
        cum_v += vol
        out[i] = (cum_pv / cum_v) if cum_v > 1e-12 else tp
    return out


# ------------------------------------------------------------------------------
# SCANNER LIQUIDITY SWEEP (SFP) + OPTIONAL BYBIT OI DROP
# ------------------------------------------------------------------------------

def scan_liquidity_sweeps(sym, kl, pd_map, cfg, oi_cache, oi_fetcher=fetch_oi_change_at):
    t, o, h, l, c, v = kl["t"], kl["o"], kl["h"], kl["l"], kl["c"], kl["v"]
    n = len(t)
    if n < 60:
        return []

    bar_ms = 300_000 if cfg["tf"] == "5" else 900_000
    asia_map = build_asia_range_map(kl)
    atr14 = calc_atr_series(h, l, c, 14)
    rvol = calc_rvol_series(v, 20)
    vwap = calc_session_vwap_series(t, h, l, c, v)

    signals = []
    cooldown_until_idx = 0

    for i in range(25, n - 3):
        if i < cooldown_until_idx:
            continue
        if atr14[i] is None or vwap[i] is None:
            continue
        if not is_liquid_session_utc(t[i]):
            continue
        if rvol[i] < cfg["rvol_min"]:
            continue

        day_idx = t[i] // 86_400_000
        pd_lv = pd_map.get(day_idx)
        as_lv = asia_map.get(day_idx)
        if not pd_lv and not as_lv:
            continue

        hi_levels = []
        lo_levels = []
        if pd_lv:
            hi_levels.append(pd_lv[0])
            lo_levels.append(pd_lv[1])
        if as_lv:
            hi_levels.append(as_lv[0])
            lo_levels.append(as_lv[1])

        rng = max(1e-12, h[i] - l[i])
        close_pos_bull = (c[i] - l[i]) / rng
        close_pos_bear = (h[i] - c[i]) / rng

        # Deteksi Sweep Low (Bear Trap -> LONG) & Sweep High (Bull Trap -> SHORT)
        swept_low = any((l[i] < lv and c[i] > lv and o[i] >= lv * 0.997) for lv in lo_levels)
        swept_high = any((h[i] > lv and c[i] < lv and o[i] <= lv * 1.003) for lv in hi_levels)

        direction = None
        if swept_low and not swept_high and close_pos_bull >= 0.60:
            direction = "LONG"
        elif swept_high and not swept_low and close_pos_bear >= 0.60:
            direction = "SHORT"
        if direction is None:
            continue

        # Konfirmasi Open Interest Drop (khusus L2 & L4)
        oi_chg = None
        if cfg["use_oi"]:
            oi_chg = oi_fetcher(sym, cfg["oi_interval"], t[i] + bar_ms, oi_cache)
            if oi_chg is None or oi_chg > cfg["oi_drop_thr"]:
                continue

        is_long = (direction == "LONG")
        atr = atr14[i]

        # Entry: Market vs Limit Retest
        if cfg["entry_type"] == "MARKET":
            i_entry = i + 1
            entry = o[i_entry]
            entry_fee = FEE_TAKER_SIDE
        else:
            mid_px = (o[i] + c[i]) * 0.5
            open_next = o[i + 1]
            limit_px = min(mid_px, open_next * 0.9994) if is_long else max(mid_px, open_next * 1.0006)
            i_entry = None
            max_wait = min(n - 1, i + 1 + cfg["limit_ttl_bars"])
            for w in range(i + 1, max_wait):
                filled = (l[w] <= limit_px) if is_long else (h[w] >= limit_px)
                if filled:
                    i_entry = w
                    break
            if i_entry is None:
                continue
            entry = limit_px
            entry_fee = FEE_MAKER_SIDE

        if entry <= 0:
            continue

        # SL ketat di balik ujung wick sweep + buffer 0.2x ATR
        if is_long:
            raw_sl = l[i] - 0.20 * atr
            sl_dist = max(entry - raw_sl, entry * cfg["sl_min_pct"])
        else:
            raw_sl = h[i] + 0.20 * atr
            sl_dist = max(raw_sl - entry, entry * cfg["sl_min_pct"])

        if (sl_dist / entry) > cfg["sl_max_pct"]:
            continue

        sl_px = (entry - sl_dist) if is_long else (entry + sl_dist)
        tp_px = (entry + sl_dist * cfg["rrr"]) if is_long else (entry - sl_dist * cfg["rrr"])
        be_px = (entry * 1.0012) if is_long else (entry * 0.9988)

        # Target TP1 untuk Scale-Out 60/40: minimal 1.2R atau Session VWAP jika lebih dekat tapi >= 1.0R
        tp1_w = cfg.get("tp1_weight", 0.60) if cfg["scale_out"] else 0.0
        tp1_r = cfg.get("tp1_r", 1.2)
        tp1_px = (entry + sl_dist * tp1_r) if is_long else (entry - sl_dist * tp1_r)

        be_active = False
        tp1_hit = False
        rem_w = 1.0
        realized_pnl_pct = 0.0
        realized_fee_pct = 0.0
        exit_idx = i_entry
        exit_reason = "MAX_HOLD"

        max_end = min(n, i_entry + cfg["max_hold_bars"])
        for k in range(i_entry, max_end):
            is_fill_bar_limit = (cfg["entry_type"] == "LIMIT" and k == i_entry)
            cur_sl = be_px if be_active else sl_px

            hit_sl = (l[k] <= cur_sl) if is_long else (h[k] >= cur_sl)
            if hit_sl:
                leg_pnl = ((cur_sl - entry) / entry) if is_long else ((entry - cur_sl) / entry)
                realized_pnl_pct += rem_w * leg_pnl
                realized_fee_pct += rem_w * (entry_fee + FEE_TAKER_SIDE)
                rem_w = 0.0
                exit_idx = k
                exit_reason = "BE" if be_active else "SL"
                break

            if is_fill_bar_limit:
                continue

            if cfg["scale_out"] and not tp1_hit:
                hit_tp1 = (h[k] >= tp1_px) if is_long else (l[k] <= tp1_px)
                if hit_tp1:
                    leg1 = ((tp1_px - entry) / entry) if is_long else ((entry - tp1_px) / entry)
                    realized_pnl_pct += tp1_w * leg1
                    realized_fee_pct += tp1_w * (entry_fee + FEE_MAKER_SIDE)
                    rem_w -= tp1_w
                    tp1_hit = True
                    be_active = True

            hit_tp = (h[k] >= tp_px) if is_long else (l[k] <= tp_px)
            if hit_tp:
                leg = ((tp_px - entry) / entry) if is_long else ((entry - tp_px) / entry)
                realized_pnl_pct += rem_w * leg
                realized_fee_pct += rem_w * (entry_fee + FEE_MAKER_SIDE)
                rem_w = 0.0
                exit_idx = k
                exit_reason = "TP"
                break

        if rem_w > 1e-9:
            exit_idx = max_end - 1
            exit_px = c[exit_idx]
            leg = ((exit_px - entry) / entry) if is_long else ((entry - exit_px) / entry)
            realized_pnl_pct += rem_w * leg
            realized_fee_pct += rem_w * (entry_fee + FEE_TAKER_SIDE)
            exit_reason = "TP1+HOLD" if tp1_hit else "MAX_HOLD"

        score = rvol[i] * (close_pos_bull if is_long else close_pos_bear)
        if oi_chg is not None:
            score += abs(oi_chg) * 500.0

        signals.append({
            "entry_ts": t[i_entry],
            "exit_ts": t[exit_idx],
            "sym": sym,
            "dir": direction,
            "entry": entry,
            "sl_dist": sl_dist,
            "pnl_pct": realized_pnl_pct,
            "fee": realized_fee_pct,
            "reason": exit_reason,
            "score": score,
        })
        cooldown_until_idx = exit_idx + 2

    return signals


# ------------------------------------------------------------------------------
# SIMULATOR PORTOFOLIO (DAILY CIRCUIT BREAKER WITA) & MONTE CARLO
# ------------------------------------------------------------------------------

def run_sim_portfolio(all_signals, specs, start_ms, end_ms):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []
    exit_counts = {"TP": 0, "SL": 0, "BE": 0, "OTHER": 0}

    cands = [s for s in all_signals if start_ms <= s["entry_ts"] <= end_ms]
    cands.sort(key=lambda x: (x["entry_ts"], -x["score"]))

    active_exits = []
    day_state = {}

    for ev in cands:
        if eq < 2.0:
            break
        ts = ev["entry_ts"]
        day_k = local_day_key(ts)
        ds = day_state.setdefault(day_k, {"count": 0, "c_win": 0, "c_loss": 0, "pnl": 0.0})

        if ds["count"] >= MAX_TRADES_PER_DAY:
            continue
        if ds["c_win"] >= STOP_AFTER_CONSEC_WINS:
            continue
        if ds["c_loss"] >= STOP_AFTER_CONSEC_LOSSES:
            continue

        active_exits = [x for x in active_exits if x[0] > ts]
        if any(x[1] == ev["sym"] for x in active_exits):
            continue

        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, MAX_SLOTS_100
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, 1
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if len(active_exits) >= allow_slots:
            continue

        sp = specs.get(ev["sym"], {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
        eff_lev = min(LEVERAGE, sp["max_lev"])
        max_not = (eq / float(MAX_SLOTS_100)) * 0.95 * float(eff_lev)
        coin_min = max(sp["min_notional"], sp["min_qty"] * ev["entry"])
        if max_not < coin_min:
            continue

        sl_frac = max(ev["sl_dist"] / ev["entry"], 0.003)
        notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / sl_frac, max_not))
        used_margin = notional / float(eff_lev)
        pnl_usd = max(-used_margin, (notional * ev["pnl_pct"]) - (notional * ev["fee"]))

        eq_before = max(0.01, eq)
        eq = max(0.01, eq + pnl_usd)
        peak = max(peak, eq)
        max_dd = max(max_dd, (peak - eq) / peak * 100.0)
        ret_fracs.append(max(-0.95, pnl_usd / eq_before))

        active_exits.append((ev["exit_ts"], ev["sym"]))
        r_key = ev["reason"] if ev["reason"] in ("TP", "SL", "BE") else "OTHER"
        exit_counts[r_key] += 1

        ds["count"] += 1
        ds["pnl"] += pnl_usd
        if pnl_usd > 0:
            cur_sl = 0
            ds["c_win"] += 1
            ds["c_loss"] = 0
        else:
            cur_sl += 1
            ds["c_loss"] += 1
            ds["c_win"] = 0
            if cur_sl > max_sl:
                max_sl = cur_sl
        trades_log.append(pnl_usd)

    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    wr = (len(wins) / tot * 100.0) if tot > 0 else 0.0
    gw, gl = sum(wins), abs(sum(losses))
    pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    days_active = [d for d in day_state.values() if d["count"] > 0]
    green_days = sum(1 for d in days_active if d["pnl"] > 0)
    green_day_pct = (green_days / len(days_active) * 100.0) if days_active else 0.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot,
        "trd_wk": tot / weeks_span,
        "wr": wr,
        "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl,
        "max_dd": max_dd,
        "eq": eq,
        "growth": growth,
        "green_days": green_days,
        "active_days": len(days_active),
        "green_day_pct": green_day_pct,
        "exit_counts": exit_counts,
        "ret_fracs": ret_fracs,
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


def main():
    end_ms = int(time.time() * 1000)
    day_ms = 86_400_000
    start_ms = end_ms - SCAN_DAYS * day_ms

    print(
        f"🎯 BACKTEST LIQUIDITY SWEEP (PDH/PDL + ASIA + OI DROP • TOP {SCAN_TOP_N} KOIN • {SCAN_DAYS} HARI)..."
    )

    coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=25_000_000.0)
    print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $25M).")
    specs = fetch_specs(coins)

    signals_by_strat = {s["id"]: [] for s in STRATEGIES}
    oi_cache = {}

    for idx, sym in enumerate(coins, 1):
        print(f"  ⬇️ Scan Sweep & OI [{idx}/{len(coins)}] {sym}...")
        kl_1d = fetch_klines_range(sym, "D", start_ms - 5 * day_ms, end_ms)
        kl_5m = fetch_klines_range(sym, "5", start_ms - day_ms, end_ms)
        kl_15m = fetch_klines_range(sym, "15", start_ms - day_ms, end_ms)
        if not kl_1d or not kl_5m or not kl_15m:
            continue
        pd_map = build_pdh_pdl_map(kl_1d)
        for cfg in STRATEGIES:
            kl_use = kl_5m if cfg["tf"] == "5" else kl_15m
            sigs = scan_liquidity_sweeps(sym, kl_use, pd_map, cfg, oi_cache)
            signals_by_strat[cfg["id"]].extend(sigs)

    mid_ms = start_ms + (end_ms - start_ms) // 2
    roll_days = min(60, max(20, SCAN_DAYS // 3))

    lines = [
        f"## 🎯 HASIL BACKTEST LIQUIDITY SWEEP + OI DROP (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        (
            f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | "
            f"**Modal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `{RISK_PCT*100:.0f}%` | "
            f"**Daily Cap:** Max `{MAX_TRADES_PER_DAY}` Trd / Stop `{STOP_AFTER_CONSEC_WINS}W` atau `{STOP_AFTER_CONSEC_LOSSES}L` (UTC+{TZ_OFFSET_HOURS})"
        ),
        (
            f"- **Level & Filter:** PDH/PDL + Asia High/Low (`00:00-07:00 UTC`) | Eksekusi Eropa & AS | "
            f"Total Query OI Ter-cache: `{len(oi_cache)}` momen sweep"
        ),
        "",
        "| Varian Liquidity Sweep (5m vs 15m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Green Days | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | Exit (TP/SL/BE) | WF 30H | Roll 12x (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for cfg in STRATEGIES:
        sid = cfg["id"]
        sigs = signals_by_strat[sid]

        r1 = run_sim_portfolio(sigs, specs, start_ms, mid_ms)
        r2 = run_sim_portfolio(sigs, specs, mid_ms, end_ms)
        rf = run_sim_portfolio(sigs, specs, start_ms, end_ms)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_portfolio(sigs, specs, qs, qe)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - roll_days * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + roll_days * day_ms)
            rr = run_sim_portfolio(sigs, specs, rs, re)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        ec = rf["exit_counts"]

        lines.append(
            f"| **{cfg['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.1f}/mgg`) | "
            f"`{rf['green_days']}/{rf['active_days']}` (`{rf['green_day_pct']:.0f}%`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{ec['TP']}/{ec['SL']}/{ec['BE']}` | "
            f"`{wf_pos}/{n_m}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
