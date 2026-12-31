import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST AUTO-SCANNER SHORT FADE OVEREXTENDED (15m) — TOP 80 KOIN BYBIT
# ==============================================================================
# Arsitektur 2-Tahap Ultra-Cepat (Pure Stdlib, Siap GitHub Actions + Relay):
#   Tahap 1: Ambil Top 80 koin Linear USDT paling likuid (Turnover 24H >= $5M)
#            + BTCUSDT 1H, lalu scan momen Overextended Pump 1H selama 180 Hari:
#            (Ret 24H >= +15%, Jarak > EMA20 >= +5%, RSI14 >= 68, Vol >= 1.5x)
#            + KONFIRMASI REVERSAL / EXHAUSTION (Candle merah atau upper wick
#            >= 45% range) agar tidak "menangkap pisau terbang".
#   Tahap 2: Hanya fetch jendela candle 15m (120 bar: 20 bar pra-entry untuk
#            ATR14 + 100 bar pasca-entry = 25 jam hold) untuk simulasi presisi
#            Zero Look-Ahead (Entry = Open 15m setelah candle 1H konfirmasi).
#
# 5 Varian Short Fade yang Diadu (Modal $100 | Lev 5x | Risk 2% | Max 5 Slot):
#   F1. Fade Moderat (Ret>=15%, TP 1.5ATR / SL 1.5ATR)
#   F2. Fade Ekstrem (Ret>=25%, TP 2.0ATR / SL 1.5ATR)
#   F3. Fade Mean-Rev EMA20 1H (Ret>=15%, TP=EMA20 1H, SL 1.8ATR)
#   F4. Fade Ekstrem + Runner (Ret>=20%, BTC Veto, Partial 50%@1.2R + Trail 2xATR)
#   F5. Fade High-WR Ala F3 (Ret>=20%, TP 1.0ATR Maker / SL 2.0ATR, TimeExit 8h)
#
# 4 Metode Validasi Penuh (180 Hari):
#   1. OOS vs IS      : Paruh 1 OOS (90H) vs Paruh 2 IS (90H) vs Full 180H
#   2. Walk-Forward   : Per 30 Hari (6 Bulan)
#   3. Rolling 12x    : 12 Titik Start x 60 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
SCAN_DAYS = int(os.getenv("SCAN_DAYS", "180"))
SCAN_TOP_N = int(os.getenv("SCAN_TOP_N", "80"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))
MAX_EVENTS_PER_COIN = int(os.getenv("MAX_EVENTS_PER_COIN", "40"))
SYNTHETIC_MODE = os.getenv("SYNTHETIC", "0").strip() == "1"

INIT_CAP = 100.00
RISK_PCT = 0.02          # 2% risk ke SL per trade
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0

FEE_MAKER_PCT = 0.00020  # 0.020% per sisi (limit TP Post-Only)
FEE_TAKER_PCT = 0.00055  # 0.055% per sisi (market entry / SL)
SLIP_TAKER = 0.00040     # 0.040% slippage per sisi pada altcoin volatil
# Untuk SHORT pada koin overextended, funding rate biasanya positif (short menerima funding),
# tetapi kita buat konservatif 0.0% agar tidak menggelembungkan hasil backtest.
FUNDING_SHORT_8H = 0.0

VARIANTS = [
    {"id": "F1", "label": "F1. Fade Moderat (Ret>=15%, TP 1.5 / SL 1.5 ATR)",    "mode": "f1_mod",     "min_ret": 0.15, "btc_veto": False},
    {"id": "F2", "label": "F2. Fade Ekstrem (Ret>=25%, TP 2.0 / SL 1.5 ATR)",    "mode": "f2_ext",     "min_ret": 0.25, "btc_veto": False},
    {"id": "F3", "label": "F3. Fade Mean-Rev EMA20 1H (Ret>=15%, SL 1.8 ATR)",   "mode": "f3_ema20",   "min_ret": 0.15, "btc_veto": False},
    {"id": "F4", "label": "F4. Fade Ekstrem + Runner (Ret>=20%, BTC Veto)",      "mode": "f4_runner",  "min_ret": 0.20, "btc_veto": True},
    {"id": "F5", "label": "F5. Fade High-WR Ala F3 (Ret>=20%, TP1/SL2, 8h)",     "mode": "f5_highwr",  "min_ret": 0.20, "btc_veto": True},
]

EXCLUDE_SYMS = {
    "USDCUSDT", "USDEUSDT", "FDUSDUSDT", "DAIUSDT", "TUSDUSDT", "PYUSDUSDT",
    "BTCUSDT", "ETHUSDT",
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
    h = {"Accept": "application/json", "User-Agent": "ShortFadeScanner/1.0"}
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


def fetch_top_liquid_coins(top_n=80, min_turnover=5_000_000.0):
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


def fetch_1h_history(symbol, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    for _ in range(8):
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
            if ts >= start_ms - 48 * 3_600_000:
                all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms - 48 * 3_600_000:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.02)

    rows = sorted(all_rows.values(), key=lambda x: x[0])
    if len(rows) < 60:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }


def fetch_15m_window(symbol, entry_ts_ms):
    """Fetch 120 candle 15m (20 bar pra-entry + 100 bar pasca-entry = 25 jam)."""
    end_ms = entry_ts_ms + 100 * 900_000
    res = api_get("/v5/market/kline", {
        "category": "linear", "symbol": symbol,
        "interval": "15", "limit": 120, "end": end_ms,
    })
    raw = res.get("list", [])
    if len(raw) < 35:
        return None
    rows = sorted(
        [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in raw],
        key=lambda x: x[0],
    )
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows],
        "c": [x[4] for x in rows], "v": [x[5] for x in rows],
    }


def calc_ema_series(vals, period):
    if not vals:
        return []
    k = 2.0 / (period + 1.0)
    out = [vals[0]]
    for x in vals[1:]:
        out.append(x * k + out[-1] * (1.0 - k))
    return out


def calc_rsi14_series(closes):
    n = len(closes)
    if n < 15:
        return [50.0] * n
    rsi = [50.0] * n
    gains, losses = [], []
    for i in range(1, 15):
        d = closes[i] - closes[i - 1]
        gains.append(max(0.0, d))
        losses.append(max(0.0, -d))
    avg_g = sum(gains) / 14.0
    avg_l = sum(losses) / 14.0
    rsi[14] = 100.0 if avg_l == 0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    for i in range(15, n):
        d = closes[i] - closes[i - 1]
        g, l = max(0.0, d), max(0.0, -d)
        avg_g = (avg_g * 13.0 + g) / 14.0
        avg_l = (avg_l * 13.0 + l) / 14.0
        rsi[i] = 100.0 if avg_l == 0 else (100.0 - 100.0 / (1.0 + avg_g / avg_l))
    return rsi


def calc_atr14_at(h, l, c, idx):
    if idx < 14:
        return None
    trs = []
    for k in range(idx - 13, idx + 1):
        trs.append(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])))
    return sum(trs) / 14.0


def build_btc_short_veto_map(btc_1h):
    """True jika BTC TIDAK sedang pump parabolik (ret 4H < +1.8% & ret 1H < +1.0%)."""
    if not btc_1h:
        return {}
    t, c = btc_1h["t"], btc_1h["c"]
    veto = {}
    for i in range(len(t)):
        ret_4h = (c[i] / c[i - 4] - 1.0) if i >= 4 and c[i - 4] > 0 else 0.0
        ret_1h = (c[i] / c[i - 1] - 1.0) if i >= 1 and c[i - 1] > 0 else 0.0
        veto[t[i]] = (ret_4h < 0.018) and (ret_1h < 0.010)
    return veto


def detect_overextended_events_1h(sym, kl_1h, btc_short_ok, start_ms, end_ms):
    """
    Deteksi momen Overextended Pump + Exhaustion/Reversal 1H (Zero Look-Ahead):
      - Ret 24H >= +15%
      - Jarak harga di atas EMA20 1H >= +5%
      - RSI(14) 1H di bar ini atau bar sebelumnya >= 68
      - Volume bar ini/sebelumnya >= 1.5x SMA20
      - Konfirmasi Exhaustion: Candle 1H merah (c < o) ATAU upper wick >= 45% range
    """
    t, o, h, l, c, v = kl_1h["t"], kl_1h["o"], kl_1h["h"], kl_1h["l"], kl_1h["c"], kl_1h["v"]
    ema20 = calc_ema_series(c, 20)
    rsi14 = calc_rsi14_series(c)
    events = []
    last_ev_ts = 0

    for i in range(25, len(t) - 2):
        ts = t[i]
        if ts < start_ms or ts > end_ms:
            continue
        if ts - last_ev_ts < 12 * 3_600_000:
            continue

        ret_24h = (c[i] / c[i - 24] - 1.0) if c[i - 24] > 0 else 0.0
        if ret_24h < 0.15:
            continue

        dist_ema20 = (c[i] - ema20[i]) / ema20[i] if ema20[i] > 0 else 0.0
        if dist_ema20 < 0.05:
            continue

        peak_rsi = max(rsi14[i], rsi14[i - 1])
        if peak_rsi < 68.0:
            continue

        vol_sma20 = sum(v[i - 20:i]) / 20.0
        if vol_sma20 <= 0:
            continue
        vol_ratio = max(v[i], v[i - 1]) / vol_sma20
        if vol_ratio < 1.5:
            continue

        # Konfirmasi Exhaustion / Reversal 1H (hindari short saat candle hijau penuh)
        rng_bar = h[i] - l[i]
        upper_wick = h[i] - max(o[i], c[i])
        is_red = c[i] < o[i]
        is_wick_rej = (rng_bar > 0) and ((upper_wick / rng_bar) >= 0.45)
        if not (is_red or is_wick_rej):
            continue

        entry_ts = ts + 3_600_000  # Open jam berikutnya (Zero Look-Ahead)
        events.append({
            "ts": entry_ts,
            "sym": sym,
            "ret_24h": ret_24h,
            "dist_ema20": dist_ema20,
            "ema20_1h": ema20[i],
            "vol_ratio": vol_ratio,
            "btc_ok": bool(btc_short_ok.get(ts, True)),
        })
        last_ev_ts = ts

    if len(events) > MAX_EVENTS_PER_COIN:
        step = len(events) / float(MAX_EVENTS_PER_COIN)
        events = [events[int(k * step)] for k in range(MAX_EVENTS_PER_COIN)]
    return events


def evaluate_short_fade_window(kl_15m, entry_ts_ms, ema20_1h):
    """
    Simulasi SHORT (Zero Look-Ahead) pada jendela 15m untuk 5 mode exit:
      - Entry SHORT = Open candle 15m di `entry_ts_ms` * (1 - SLIP_TAKER).
      - SL dicek lebih dulu daripada TP pada bar yang sama (konservatif).
    """
    t, o, h, l, c = kl_15m["t"], kl_15m["o"], kl_15m["h"], kl_15m["l"], kl_15m["c"]
    i_entry = None
    for idx, ts in enumerate(t):
        if ts >= entry_ts_ms:
            i_entry = idx
            break
    if i_entry is None or i_entry < 15 or i_entry >= len(t) - 5:
        return None

    atr = calc_atr14_at(h, l, c, i_entry - 1)
    if atr is None or atr <= 1e-12:
        return None

    entry = o[i_entry] * (1.0 - SLIP_TAKER)
    max_end_24h = min(len(t), i_entry + 96)  # 24 jam
    max_end_8h = min(len(t), i_entry + 32)   # 8 jam (ala F3 COMBO)

    def sim_fixed(tp_atr, sl_atr, max_end, tp_override_px=None):
        sl_dist = max(sl_atr * atr, entry * 0.015)
        sl_px = entry + sl_dist
        if tp_override_px is not None:
            # Clamp target EMA20 1H antara 1.0 ATR s/d 3.5 ATR
            raw_tp_dist = max(1.0 * atr, min(3.5 * atr, entry - tp_override_px))
            tp_px = entry - raw_tp_dist
        else:
            tp_dist = max(tp_atr * atr, entry * 0.012)
            tp_px = entry - tp_dist

        pnl_not = -FEE_TAKER_PCT
        exited = False
        for k in range(i_entry, max_end):
            bars = k - i_entry
            if bars > 0 and bars % 32 == 0:
                pnl_not += FUNDING_SHORT_8H
            # Konservatif: cek SL (high >= sl_px) sebelum TP (low <= tp_px)
            if h[k] >= sl_px:
                ex = sl_px * (1.0 + SLIP_TAKER)
                pnl_not += (entry - ex) / entry - FEE_TAKER_PCT
                exited = True
                break
            if l[k] <= tp_px:
                pnl_not += (entry - tp_px) / entry - FEE_MAKER_PCT
                exited = True
                break
        if not exited:
            ex = c[max_end - 1] * (1.0 + SLIP_TAKER)
            pnl_not += (entry - ex) / entry - FEE_TAKER_PCT
        return {"pnl_not_pct": pnl_not, "sl_dist_pct": sl_dist / entry}

    def sim_runner():
        sl_dist = min(entry * 0.040, max(1.6 * atr, entry * 0.018))
        sl_now = entry + sl_dist
        tp1_px = entry - 1.2 * sl_dist
        rem = 1.0
        pnl_not = -FEE_TAKER_PCT
        tp1_done = False
        lo_seen = entry

        for k in range(i_entry, max_end_24h):
            bars = k - i_entry
            if bars > 0 and bars % 32 == 0:
                pnl_not += rem * FUNDING_SHORT_8H

            if h[k] >= sl_now:
                ex = sl_now * (1.0 + SLIP_TAKER)
                pnl_not += rem * ((entry - ex) / entry - FEE_TAKER_PCT)
                rem = 0.0
                break

            if (not tp1_done) and l[k] <= tp1_px:
                w = 0.50
                pnl_not += w * ((entry - tp1_px) / entry - FEE_MAKER_PCT)
                rem -= w
                tp1_done = True
                sl_now = min(sl_now, entry * 0.998)  # Breakeven + buffer fee

            if l[k] < lo_seen:
                lo_seen = l[k]
            if tp1_done:
                bar_atr = calc_atr14_at(h, l, c, k) or atr
                sl_now = min(sl_now, lo_seen + 2.0 * bar_atr)

        if rem > 1e-6:
            ex = c[max_end_24h - 1] * (1.0 + SLIP_TAKER)
            pnl_not += rem * ((entry - ex) / entry - FEE_TAKER_PCT)
        return {"pnl_not_pct": pnl_not, "sl_dist_pct": sl_dist / entry}

    return {
        "entry": entry,
        "f1_mod":    sim_fixed(1.5, 1.5, max_end_24h),
        "f2_ext":    sim_fixed(2.0, 1.5, max_end_24h),
        "f3_ema20":  sim_fixed(1.5, 1.8, max_end_24h, tp_override_px=ema20_1h),
        "f4_runner": sim_runner(),
        "f5_highwr": sim_fixed(1.0, 2.0, max_end_8h),
    }


def run_sim_variant(events_by_ts, specs, start_ms, end_ms, var_cfg):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    trades_log, ret_fracs = [], []

    mode = var_cfg["mode"]
    min_ret = var_cfg["min_ret"]
    need_btc = var_cfg["btc_veto"]

    for ts in sorted(events_by_ts.keys()):
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 2.0:
            break

        cands = []
        for ev in events_by_ts[ts]:
            if ev["ret_24h"] < min_ret:
                continue
            if need_btc and not ev["btc_ok"]:
                continue
            cands.append(ev)
        if not cands:
            continue

        # Prioritaskan koin yang paling overextended (Ret 24H tertinggi)
        cands.sort(key=lambda x: -x["ret_24h"])

        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (4 if eq >= 50.0 else (3 if eq >= 30.0 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        eq_snap = eq
        for ev in cands[:allow_slots]:
            sym = ev["sym"]
            sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
            out = ev["outcomes"][mode]
            entry = ev["outcomes"]["entry"]
            eff_lev = min(LEVERAGE, sp["max_lev"])
            max_not = (eq_snap / float(base_slots)) * 0.95 * float(eff_lev)
            coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
            if max_not < coin_min:
                continue

            sl_pct = max(out["sl_dist_pct"], 0.015)
            notional = max(coin_min, min((eq_snap * RISK_PCT * risk_mult) / sl_pct, max_not))
            used_margin = notional / float(eff_lev)
            pnl_usd = max(-used_margin, notional * out["pnl_not_pct"])

            eq_before = max(0.01, eq)
            eq = max(0.01, eq + pnl_usd)
            peak = max(peak, eq)
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)
            ret_fracs.append(max(-0.95, pnl_usd / eq_before))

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
    growth = (eq - INIT_CAP) / INIT_CAP * 100.0
    weeks_span = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))

    return {
        "tot": tot, "trd_wk": tot / weeks_span, "wr": wr, "pf": pf,
        "avg_pnl": (sum(trades_log) / tot) if tot > 0 else 0.0,
        "avg_w": (gw / len(wins)) if wins else 0.0,
        "avg_l": (gl / len(losses)) if losses else 0.0,
        "max_sl": max_sl, "max_dd": max_dd, "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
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


def build_synthetic_events(start_ms, end_ms, seed=99):
    rng = random.Random(seed)
    syms = ["SYN_BANK", "SYN_ICNT", "SYN_IDOL", "SYN_CLO", "SYN_MAGMA"]
    specs = {s: {"min_qty": 0.0, "min_notional": 5.0, "max_lev": 50} for s in syms}
    events_by_ts = {}
    cur = start_ms + 24 * 3_600_000
    while cur < end_ms - 30 * 3_600_000:
        sym = rng.choice(syms)
        ret_24h = rng.uniform(0.15, 0.45)
        btc_ok = rng.random() < 0.70
        t, o, h, l, c = [], [], [], [], []
        px = 1.0
        # Simulasi mean-reversion pasca exhaustion
        is_dump = rng.random() < (0.60 if btc_ok else 0.40)
        for k in range(120):
            ts_k = cur + (k - 20) * 900_000
            if k < 20:
                ret = rng.gauss(0.002, 0.006)
            elif k < 35:
                ret = rng.gauss(-0.004, 0.011) if is_dump else rng.gauss(0.004, 0.012)
            else:
                ret = rng.gauss(-0.0005, 0.007)
            op = px
            cl = max(0.1, op * math.exp(ret))
            w = abs(rng.gauss(0.005, 0.004))
            t.append(ts_k); o.append(op); h.append(max(op, cl) * (1.0 + w))
            l.append(min(op, cl) * (1.0 - w)); c.append(cl)
            px = cl
        kl = {"t": t, "o": o, "h": h, "l": l, "c": c}
        out = evaluate_short_fade_window(kl, cur, ema20_1h=o[20] * 0.93)
        if out:
            events_by_ts.setdefault(cur, []).append({
                "ts": cur, "sym": sym, "ret_24h": ret_24h,
                "btc_ok": btc_ok, "outcomes": out,
            })
        cur += rng.randint(8, 22) * 3_600_000
    return syms, specs, events_by_ts


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000

    if SYNTHETIC_MODE:
        print(f"🧪 MODE SINTETIS OFFLINE SHORT FADE ({SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")
        coins, specs, events_by_ts = build_synthetic_events(start_ms, end_ms)
        total_raw = sum(len(v) for v in events_by_ts.values())
    else:
        print(f"🔎 AUTO-SCANNER SHORT FADE OVEREXTENDED (TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")
        coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=5_000_000.0)
        print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $5M).")
        specs = fetch_specs(coins)

        print("  📡 Mengambil BTCUSDT 1H untuk Filter Anti-Parabolic Veto...")
        btc_1h = fetch_1h_history("BTCUSDT", start_ms, end_ms)
        btc_short_ok = build_btc_short_veto_map(btc_1h)

        raw_events = []
        for idx, sym in enumerate(coins, 1):
            if idx % 20 == 0 or idx == len(coins):
                print(f"  📡 Scan Overextended 1H [{idx}/{len(coins)}]...")
            kl_1h = fetch_1h_history(sym, start_ms, end_ms)
            if not kl_1h:
                continue
            evs = detect_overextended_events_1h(sym, kl_1h, btc_short_ok, start_ms, end_ms)
            raw_events.extend(evs)

        total_raw = len(raw_events)
        print(f"  🎯 Total momen Overextended + Exhaustion terdeteksi: {total_raw} event. Mengambil jendela 15m...")

        events_by_ts = {}
        for idx, ev in enumerate(raw_events, 1):
            if idx % 50 == 0 or idx == total_raw:
                print(f"  ⬇️ Evaluasi 15m Window [{idx}/{total_raw}]...")
            kl_15m = fetch_15m_window(ev["sym"], ev["ts"])
            if not kl_15m:
                continue
            out = evaluate_short_fade_window(kl_15m, ev["ts"], ev["ema20_1h"])
            if out:
                ev["outcomes"] = out
                events_by_ts.setdefault(ev["ts"], []).append(ev)
            time.sleep(0.02)

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🔎 HASIL BACKTEST SHORT FADE OVEREXTENDED (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Lev:** `{LEVERAGE}x` | **Risk:** `2%` | **Max Slot:** `{MAX_SLOTS_100}`",
        f"- **Total Event Terdeteksi:** `{total_raw}` momen pump overextended + exhaustion across `{len(coins)}` koin likuid.",
        "",
        "| Varian Short Fade (15m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for vr in VARIANTS:
        r1 = run_sim_variant(events_by_ts, specs, start_ms, mid_ms, vr)
        r2 = run_sim_variant(events_by_ts, specs, mid_ms, end_ms, vr)
        rf = run_sim_variant(events_by_ts, specs, start_ms, end_ms, vr)

        n_m = max(1, int((end_ms - start_ms) // (30 * day_ms)))
        wf_pos = 0
        for m in range(n_m):
            qs = start_ms + m * 30 * day_ms
            qe = min(end_ms, qs + 30 * day_ms)
            if run_sim_variant(events_by_ts, specs, qs, qe, vr)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (end_ms - 60 * day_ms) - start_ms)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = start_ms + int(span_roll * k / 11.0)
            re = min(end_ms, rs + 60 * day_ms)
            rr = run_sim_variant(events_by_ts, specs, rs, re, vr)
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

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
