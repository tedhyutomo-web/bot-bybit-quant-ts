import os
import time
import math
import json
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST AUTO-SCANNER ALPHA SCALPER (RAW) vs SAFE ATR+TRAIL — TOP 80 BYBIT
# ==============================================================================
# Arsitektur 2-Tahap Ultra-Cepat (Pure Stdlib, Siap GitHub Actions + Relay):
#   Tahap 1: Ambil Top 80 koin Linear USDT paling likuid (Turnover 24H >= $5M)
#            + BTCUSDT 1H, lalu scan momen Momentum Pump 1H selama 180 Hari
#            (Ret 24H +8% s/d +60%, Breakout High 20H, Volume >= 1.8x SMA20).
#   Tahap 2: Hanya fetch jendela candle 15m (120 bar: 20 bar pra-entry untuk
#            ATR14/EMA9 + 100 bar pasca-entry = 25 jam hold) tepat di sekitar
#            momen breakout untuk simulasi presisi Zero Look-Ahead.
#
# 5 Varian Strategi yang Diadu (Modal $100 | Max 5 Slot):
#   A1. Alpha Raw Iso 20x   : Margin 2%, Lev 20x Isolated (simulasi LIKUIDASI
#                             riil ~ -4.5% sebelum SL -6.5%), TP 2.3/5.8/12.5%.
#   A2. Alpha Raw Cross 20x : Margin 2%, Lev 20x Cross (SL -6.5% penuh = -130%
#                             margin), TP 2.3/5.8/12.5% (bobot sama rata Cornix).
#   B1. Safe ATR+Trail 5x   : Entry sama persis dengan A1/A2 (uji murni exit),
#                             Risk 2% ekuitas, SL 1.8x ATR, Partial 50%@1.2R +
#                             BE + Trailing 2.2x ATR + DD Throttle.
#   B2. Safe + BTC Veto     : B1 + Filter BTC 1H (di atas EMA50 & tidak dump) +
#                             Anti-FOMO (jarak dari EMA9 <= 2.5%, Ret24H <= 35%).
#   B3. Safe Pure Runner 5x : B2 tanpa partial TP, murni Trailing Stop 2.5x ATR.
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
RISK_PCT_SAFE = 0.02     # 2% risk ke SL untuk varian Safe
MARGIN_PCT_RAW = 0.02    # 2% margin per trade (sesuai teks sinyal Alpha Scalper)
LEV_RAW = 20
LEV_SAFE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0

FEE_MAKER_PCT = 0.00020  # 0.020% per sisi (limit TP)
FEE_TAKER_PCT = 0.00055  # 0.055% per sisi (market entry / SL)
SLIP_TAKER = 0.00040     # 0.040% slippage per sisi pada altcoin volatil
FUNDING_8H = 0.00010     # 0.010% per 8 jam untuk posisi Long
MMR_ISO = 0.005          # 0.5% Maintenance Margin Rate tier awal Bybit

VARIANTS = [
    {"id": "A1", "label": "A1. Alpha Raw 20x Iso (SL -6.5%, Liq ~-4.5%)", "mode": "alpha_iso",   "veto": False, "antifomo": False},
    {"id": "A2", "label": "A2. Alpha Raw 20x Cross (SL -6.5% Penuh)",      "mode": "alpha_cross", "veto": False, "antifomo": False},
    {"id": "B1", "label": "B1. Safe ATR+Trail 5x (Entry Sama / No Veto)",  "mode": "safe_atr",    "veto": False, "antifomo": False},
    {"id": "B2", "label": "B2. Safe ATR+Trail 5x (+BTC Veto & Anti-FOMO)", "mode": "safe_atr",    "veto": True,  "antifomo": True},
    {"id": "B3", "label": "B3. Safe Pure Runner 5x (Trail 2.5x + Veto)",   "mode": "safe_runner", "veto": True,  "antifomo": True},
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
    h = {"Accept": "application/json", "User-Agent": "AlphaMomentumScanner/1.0"}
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
    """Fetch riwayat 1H selama SCAN_DAYS (maks 5–6 panggilan API per koin)."""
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


def fetch_15m_window(symbol, sig_ts_ms):
    """Fetch 120 candle 15m (20 bar sebelum + 100 bar sesudah = 25 jam hold)."""
    end_ms = sig_ts_ms + 100 * 900_000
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


def calc_atr14_at(h, l, c, idx):
    if idx < 14:
        return None
    trs = []
    for k in range(idx - 13, idx + 1):
        trs.append(max(h[k] - l[k], abs(h[k] - c[k - 1]), abs(l[k] - c[k - 1])))
    return sum(trs) / 14.0


def build_btc_veto_map(btc_1h):
    """True jika BTC 1H >= EMA50*0.995 dan tidak sedang dump > -2% dalam 4 jam."""
    if not btc_1h:
        return {}
    t, c = btc_1h["t"], btc_1h["c"]
    ema50 = calc_ema_series(c, 50)
    veto = {}
    for i in range(len(t)):
        ret_4h = (c[i] / c[i - 4] - 1.0) if i >= 4 and c[i - 4] > 0 else 0.0
        veto[t[i]] = (c[i] >= ema50[i] * 0.995) and (ret_4h > -0.02)
    return veto


def detect_momentum_events_1h(sym, kl_1h, btc_veto, start_ms, end_ms):
    """Deteksi event momentum breakout 1H (Zero Look-Ahead, cooldown 12 jam per koin)."""
    t, h, c, v = kl_1h["t"], kl_1h["h"], kl_1h["c"], kl_1h["v"]
    ema9 = calc_ema_series(c, 9)
    ema20 = calc_ema_series(c, 20)
    events = []
    last_ev_ts = 0

    for i in range(25, len(t) - 2):
        ts = t[i]
        if ts < start_ms or ts > end_ms:
            continue
        if ts - last_ev_ts < 12 * 3_600_000:
            continue

        ret_24h = (c[i] / c[i - 24] - 1.0) if c[i - 24] > 0 else 0.0
        if ret_24h < 0.08 or ret_24h > 0.60:
            continue

        prev_hi20 = max(h[i - 20:i])
        vol_sma20 = sum(v[i - 20:i]) / 20.0
        if vol_sma20 <= 0:
            continue
        vol_ratio = v[i] / vol_sma20

        # Trigger breakout momentum (ala sinyal Alpha Scalper)
        if c[i] > prev_hi20 and vol_ratio >= 1.8:
            dist_ema9 = (c[i] - ema9[i]) / ema9[i] if ema9[i] > 0 else 0.0
            pass_antifomo = (ret_24h <= 0.35) and (dist_ema9 <= 0.025) and (ema9[i] > ema20[i])
            # Entry di jam berikutnya (ts + 1H) = Zero Look-Ahead
            entry_ts = ts + 3_600_000
            events.append({
                "ts": entry_ts,
                "sym": sym,
                "ret_24h": ret_24h,
                "vol_ratio": vol_ratio,
                "btc_ok": bool(btc_veto.get(ts, True)),
                "antifomo_ok": pass_antifomo,
            })
            last_ev_ts = ts

    # Batasi event per koin agar tidak boros API saat fetch jendela 15m
    if len(events) > MAX_EVENTS_PER_COIN:
        step = len(events) / float(MAX_EVENTS_PER_COIN)
        events = [events[int(k * step)] for k in range(MAX_EVENTS_PER_COIN)]
    return events


def evaluate_window_all_modes(kl_15m, entry_ts_ms):
    """
    Hitung outcome seluruh mode exit pada jendela 15m secara Zero Look-Ahead:
      - Entry = Open candle 15m tepat di `entry_ts_ms` (setelah candle sinyal 1H tutup).
      - Mengembalikan outcome untuk: alpha_iso, alpha_cross, safe_atr, safe_runner.
    """
    t, o, h, l, c = kl_15m["t"], kl_15m["o"], kl_15m["h"], kl_15m["l"], kl_15m["c"]
    # Cari indeks bar pertama >= entry_ts_ms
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

    raw_entry = o[i_entry]
    entry = raw_entry * (1.0 + SLIP_TAKER)
    max_end = min(len(t), i_entry + 96)  # Maksimal hold 24 jam (96 bar x 15m)

    # --- 1) ALPHA RAW (ISO 20x & CROSS 20x) ---
    tp1_p = entry * 1.023
    tp2_p = entry * 1.058
    tp3_p = entry * 1.125
    sl_p = entry * 0.935
    liq_p = entry * (1.0 - (1.0 / float(LEV_RAW)) + MMR_ISO)

    def sim_alpha(is_iso):
        rem = 1.0
        pnl_notional_pct = -FEE_TAKER_PCT  # biaya entry pada 100% notional
        tp1 = tp2 = tp3 = False
        liq = False
        for k in range(i_entry, max_end):
            bars = k - i_entry
            if bars > 0 and bars % 32 == 0:
                pnl_notional_pct -= rem * FUNDING_8H

            # Cek likuidasi Isolated (~ -4.5%) sebelum SL (-6.5%)
            if is_iso and l[k] <= liq_p:
                # Seluruh sisa margin hangus = -(1/LEV_RAW) * rem terhadap notional
                pnl_notional_pct -= rem * (1.0 / float(LEV_RAW))
                rem = 0.0
                liq = True
                break

            if l[k] <= sl_p:
                ex = sl_p * (1.0 - SLIP_TAKER)
                pnl_notional_pct += rem * ((ex - entry) / entry - FEE_TAKER_PCT)
                rem = 0.0
                break

            if (not tp1) and h[k] >= tp1_p:
                w = 1.0 / 3.0
                pnl_notional_pct += w * ((tp1_p - entry) / entry - FEE_MAKER_PCT)
                rem -= w
                tp1 = True
            if (not tp2) and h[k] >= tp2_p:
                w = 1.0 / 3.0
                pnl_notional_pct += w * ((tp2_p - entry) / entry - FEE_MAKER_PCT)
                rem -= w
                tp2 = True
            if (not tp3) and h[k] >= tp3_p:
                pnl_notional_pct += rem * ((tp3_p - entry) / entry - FEE_MAKER_PCT)
                rem = 0.0
                tp3 = True
                break

        if rem > 1e-6:
            ex = c[max_end - 1] * (1.0 - SLIP_TAKER)
            pnl_notional_pct += rem * ((ex - entry) / entry - FEE_TAKER_PCT)

        return {"pnl_not_pct": pnl_notional_pct, "liq": liq}

    # --- 2) SAFE ATR + PARTIAL TP1 50%@1.2R + BE + TRAIL 2.2x ATR ---
    sl_dist_pct = min(0.035, max(0.018, (1.8 * atr) / entry))

    def sim_safe(use_partial):
        sl_now = entry * (1.0 - sl_dist_pct)
        tp1_safe = entry * (1.0 + 1.2 * sl_dist_pct)
        trail_mult = 2.2 if use_partial else 2.5
        rem = 1.0
        pnl_notional_pct = -FEE_TAKER_PCT
        tp1_done = False
        hi_seen = entry

        for k in range(i_entry, max_end):
            bars = k - i_entry
            if bars > 0 and bars % 32 == 0:
                pnl_notional_pct -= rem * FUNDING_8H

            if l[k] <= sl_now:
                ex = sl_now * (1.0 - SLIP_TAKER)
                pnl_notional_pct += rem * ((ex - entry) / entry - FEE_TAKER_PCT)
                rem = 0.0
                break

            if use_partial and (not tp1_done) and h[k] >= tp1_safe:
                w = 0.50
                pnl_notional_pct += w * ((tp1_safe - entry) / entry - FEE_MAKER_PCT)
                rem -= w
                tp1_done = True
                sl_now = max(sl_now, entry * 1.002)

            if h[k] > hi_seen:
                hi_seen = h[k]

            bar_atr = calc_atr14_at(h, l, c, k) or atr
            if (not use_partial) or tp1_done:
                if hi_seen >= entry * (1.0 + 0.8 * sl_dist_pct):
                    sl_now = max(sl_now, hi_seen - trail_mult * bar_atr)

        if rem > 1e-6:
            ex = c[max_end - 1] * (1.0 - SLIP_TAKER)
            pnl_notional_pct += rem * ((ex - entry) / entry - FEE_TAKER_PCT)

        return {"pnl_not_pct": pnl_notional_pct, "liq": False}

    return {
        "entry": entry,
        "sl_dist_pct": sl_dist_pct,
        "alpha_iso": sim_alpha(is_iso=True),
        "alpha_cross": sim_alpha(is_iso=False),
        "safe_atr": sim_safe(use_partial=True),
        "safe_runner": sim_safe(use_partial=False),
    }


def run_sim_variant(events_by_ts, specs, start_ms, end_ms, var_cfg):
    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl, liq_cnt = 0, 0, 0
    trades_log, ret_fracs = [], []

    mode = var_cfg["mode"]
    is_raw = mode in ("alpha_iso", "alpha_cross")

    for ts in sorted(events_by_ts.keys()):
        if ts < start_ms or ts > end_ms:
            continue
        if eq < 2.0:
            break

        cands = []
        for ev in events_by_ts[ts]:
            if var_cfg["veto"] and not ev["btc_ok"]:
                continue
            if var_cfg["antifomo"] and not ev["antifomo_ok"]:
                continue
            cands.append(ev)
        if not cands:
            continue

        # Urutkan dari volume surge tertinggi
        cands.sort(key=lambda x: -x["vol_ratio"])

        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (4 if eq >= 50.0 else (3 if eq >= 30.0 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots

        # DD Throttle hanya aktif di varian Safe (Alpha Raw pakai aturan tetap grup)
        if not is_raw:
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
            coin_min = max(sp["min_notional"], sp["min_qty"] * entry)

            if is_raw:
                eff_lev = min(LEV_RAW, sp["max_lev"])
                used_margin = eq_snap * MARGIN_PCT_RAW
                notional = used_margin * float(eff_lev)
                if notional < coin_min:
                    notional = coin_min
                    used_margin = notional / float(eff_lev)
                raw_pnl = notional * out["pnl_not_pct"]
                pnl_usd = max(-used_margin, raw_pnl) if mode == "alpha_iso" else max(-eq, raw_pnl)
            else:
                eff_lev = min(LEV_SAFE, sp["max_lev"])
                max_not = (eq_snap / float(base_slots)) * 0.95 * float(eff_lev)
                if max_not < coin_min:
                    continue
                sl_pct = max(ev["outcomes"]["sl_dist_pct"], 0.015)
                notional = max(coin_min, min((eq_snap * RISK_PCT_SAFE * risk_mult) / sl_pct, max_not))
                used_margin = notional / float(eff_lev)
                pnl_usd = max(-used_margin, notional * out["pnl_not_pct"])

            if out["liq"]:
                liq_cnt += 1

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
        "max_sl": max_sl, "max_dd": max_dd, "liq": liq_cnt,
        "eq": eq, "growth": growth, "ret_fracs": ret_fracs,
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


def build_synthetic_events(start_ms, end_ms, seed=42):
    """Generator data sintetis offline (SYNTHETIC=1) untuk uji skrip tanpa internet."""
    rng = random.Random(seed)
    syms = ["SYN_BANK", "SYN_ICNT", "SYN_IDOL", "SYN_CLO", "SYN_MAGMA"]
    specs = {s: {"min_qty": 0.0, "min_notional": 5.0, "max_lev": 50} for s in syms}
    events_by_ts = {}
    cur = start_ms + 24 * 3_600_000
    while cur < end_ms - 30 * 3_600_000:
        sym = rng.choice(syms)
        btc_ok = rng.random() < 0.65
        antifomo_ok = rng.random() < 0.60
        # Buat 120 bar 15m di sekitar cur
        t, o, h, l, c, v = [], [], [], [], [], []
        px = 1.0
        # Peluang lanjut pump lebih tinggi jika BTC ok & tidak FOMO
        p_pump = 0.58 if (btc_ok and antifomo_ok) else (0.42 if btc_ok else 0.25)
        is_pump = rng.random() < p_pump
        for k in range(120):
            ts_k = cur + (k - 20) * 900_000
            if k < 20:
                ret = rng.gauss(0.001, 0.006)
            elif k < 32:
                ret = rng.gauss(0.006, 0.012) if is_pump else rng.gauss(-0.010, 0.016)
            else:
                ret = rng.gauss(0.0005, 0.008)
            op = px
            cl = max(0.1, op * math.exp(ret))
            w = abs(rng.gauss(0.005, 0.004))
            hi = max(op, cl) * (1.0 + w)
            lo = min(op, cl) * (1.0 - w)
            t.append(ts_k); o.append(op); h.append(hi); l.append(lo); c.append(cl); v.append(1000.0)
            px = cl
        kl = {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
        out = evaluate_window_all_modes(kl, cur)
        if out:
            events_by_ts.setdefault(cur, []).append({
                "ts": cur, "sym": sym, "vol_ratio": rng.uniform(1.8, 4.5),
                "btc_ok": btc_ok, "antifomo_ok": antifomo_ok, "outcomes": out,
            })
        cur += rng.randint(6, 20) * 3_600_000
    return syms, specs, events_by_ts


def main():
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - SCAN_DAYS * 86_400_000

    if SYNTHETIC_MODE:
        print(f"🧪 MODE SINTETIS OFFLINE ({SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")
        coins, specs, events_by_ts = build_synthetic_events(start_ms, end_ms)
        total_raw = sum(len(v) for v in events_by_ts.values())
    else:
        print(f"🔎 AUTO-SCANNER ALPHA SCALPER vs SAFE ATR (TOP {SCAN_TOP_N} KOIN BYBIT • {SCAN_DAYS} HARI • MODAL ${INIT_CAP:.2f})...")
        coins = fetch_top_liquid_coins(top_n=SCAN_TOP_N, min_turnover=5_000_000.0)
        print(f"  ✅ Ditemukan {len(coins)} koin likuid (Turnover 24H >= $5M).")
        specs = fetch_specs(coins)

        print("  📡 Mengambil BTCUSDT 1H untuk Filter Regime Veto...")
        btc_1h = fetch_1h_history("BTCUSDT", start_ms, end_ms)
        btc_veto = build_btc_veto_map(btc_1h)

        # Tahap 1: Scan momen Momentum Pump 1H di seluruh Top N koin
        raw_events = []
        for idx, sym in enumerate(coins, 1):
            if idx % 20 == 0 or idx == len(coins):
                print(f"  📡 Scan Momentum 1H [{idx}/{len(coins)}]...")
            kl_1h = fetch_1h_history(sym, start_ms, end_ms)
            if not kl_1h:
                continue
            evs = detect_momentum_events_1h(sym, kl_1h, btc_veto, start_ms, end_ms)
            raw_events.extend(evs)

        total_raw = len(raw_events)
        print(f"  🎯 Total momen Momentum Pump terdeteksi: {total_raw} event. Mengambil jendela 15m...")

        # Tahap 2: Fetch jendela 15m (120 bar) hanya untuk momen yang terdeteksi
        events_by_ts = {}
        for idx, ev in enumerate(raw_events, 1):
            if idx % 50 == 0 or idx == total_raw:
                print(f"  ⬇️ Evaluasi 15m Window [{idx}/{total_raw}]...")
            kl_15m = fetch_15m_window(ev["sym"], ev["ts"])
            if not kl_15m:
                continue
            out = evaluate_window_all_modes(kl_15m, ev["ts"])
            if out:
                ev["outcomes"] = out
                events_by_ts.setdefault(ev["ts"], []).append(ev)
            time.sleep(0.02)

    day_ms = 86_400_000
    mid_ms = start_ms + (end_ms - start_ms) // 2

    lines = [
        f"## 🔎 HASIL BACKTEST ALPHA SCALPER (RAW) vs SAFE ATR+TRAIL (TOP {len(coins)} KOIN BYBIT • {SCAN_DAYS} HARI)",
        f"- **Rentang Data:** `{fmt_date(start_ms)}` s/d `{fmt_date(end_ms)}` (`{SCAN_DAYS}` Hari) | **Modal Awal:** `${INIT_CAP:.2f}` | **Raw:** `20x / Margin 2%` | **Safe:** `5x / Risk 2%` | **Max Slot:** `{MAX_SLOTS_100}`",
        f"- **Total Event Terdeteksi:** `{total_raw}` momen momentum altcoin across `{len(coins)}` koin likuid.",
        "",
        "| Varian Strategi (15m) | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD (Liq) | WF 30H | Roll 12x60H (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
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
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% (`{rf['liq']}` liq) | "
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
