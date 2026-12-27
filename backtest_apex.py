import os
import time
import math
import json
import bisect
import random
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ==============================================================================
# BACKTEST PERBAIKAN PARADIGMA V2:
#   - GRUP 1 (1H • 720 Hari / 2 Tahun): P1v2 (Pairs + Corr>=0.75 + Vol-Weight)
#                                       P2v2 (Funding Fade + Break EMA5 + 1.5/1.8 ATR)
#   - GRUP 2 (5m • 90 Hari • Anti-HFT): P3a  (BTC Lead-Lag 5m — Altcoin Tertinggal)
#                                       P3b  (BTC Impulse 5m  — Altcoin Terkuat/Leader)
#                                       P4v2 (Funding Settlement 5m — Exit Cepat <=90m)
#
# 4 Metode Validasi Penuh di Kedua Grup:
#   1. OOS vs IS      : Paruh 1 OOS vs Paruh 2 IS vs Full
#   2. Walk-Forward   : 1H per 90H (7-8 kuartal) | 5m per 15H (6 blok)
#   3. Rolling Window : 1H (12x 360H) | 5m (12x 30H)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
DAYS_1H = int(os.getenv("DAYS_1H", "720"))
DAYS_5M = int(os.getenv("DAYS_5M", "90"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_PCT = 0.04
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (PostOnly)
FEE_TAKER_PCT = 0.0011   # 0.11% round-trip (Market / SL / Time-Stop)

TOP_10 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT"]
PAIRS_LIST = [
    ("ETHUSDT", "BTCUSDT"),
    ("SOLUSDT", "ETHUSDT"),
    ("AVAXUSDT", "SOLUSDT"),
    ("LINKUSDT", "ETHUSDT"),
    ("NEARUSDT", "SOLUSDT"),
    ("ADAUSDT", "XRPUSDT"),
]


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
    h = {"Accept": "application/json", "User-Agent": "ApexParadigmV2/1.0"}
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


def fetch_klines(symbol, interval_min, start_ms, end_ms, max_pages=40):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(max_pages):
        res = api_get("/v5/market/kline", {
            "category": "linear", "symbol": symbol,
            "interval": str(interval_min), "limit": 1000, "end": cur_end
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r[0])
            all_rows[ts] = (ts, float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - step_ms
        time.sleep(0.025)

    rows = [all_rows[k] for k in sorted(all_rows.keys())]
    if len(rows) < 200:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_funding_history(symbol, start_ms, end_ms):
    all_f = {}
    cur_end = end_ms
    for _ in range(15):
        res = api_get("/v5/market/funding/history", {
            "category": "linear", "symbol": symbol,
            "limit": 200, "endTime": cur_end
        })
        raw = res.get("list", [])
        if not raw:
            break
        oldest_ts = None
        for r in raw:
            ts = int(r["fundingRateTimestamp"])
            all_f[ts] = float(r["fundingRate"])
            if oldest_ts is None or ts < oldest_ts:
                oldest_ts = ts
        if oldest_ts is None or oldest_ts <= start_ms:
            break
        cur_end = oldest_ts - 1
        time.sleep(0.025)
    ts_sorted = sorted(all_f.keys())
    return ts_sorted, [all_f[t] for t in ts_sorted]


# ==============================================================================
# INDIKATOR DASAR (EMA, ATR, RSI, CORRELATION)
# ==============================================================================
def ema_series(vals, period):
    n = len(vals)
    if n < period:
        return [None] * n
    k = 2.0 / (period + 1.0)
    out = [None] * (period - 1)
    ema = sum(vals[:period]) / float(period)
    out.append(ema)
    for v in vals[period:]:
        ema = v * k + ema * (1.0 - k)
        out.append(ema)
    return out


def wilder_rma(vals, period):
    n = len(vals)
    if n < period:
        return [None] * n
    out = [None] * (period - 1)
    rma = sum(vals[:period]) / float(period)
    out.append(rma)
    for v in vals[period:]:
        rma = ((rma * (period - 1)) + v) / float(period)
        out.append(rma)
    return out


def atr_series(h, l, c, period=14):
    tr = [h[0] - l[0]]
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    return wilder_rma(tr, period)


def rsi_series(c, period=14):
    n = len(c)
    out = [50.0] * n
    if n <= period:
        return out
    gains, losses = [0.0], [0.0]
    for i in range(1, n):
        d = c[i] - c[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag, al = wilder_rma(gains[1:], period), wilder_rma(losses[1:], period)
    for i in range(len(ag)):
        if ag[i] is None or al[i] is None:
            continue
        out[i + 1] = (100.0 if ag[i] > 0 else 50.0) if al[i] <= 1e-12 else 100.0 - (100.0 / (1.0 + ag[i] / al[i]))
    return out


def pearson_corr(xs, ys):
    n = len(xs)
    if n < 10:
        return 0.0
    mx = sum(xs) / float(n)
    my = sum(ys) / float(n)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    return num / (dx * dy)


def precompute_tf(kl, fund_ts, fund_vals):
    t, h, l, c = kl["t"], kl["h"], kl["l"], kl["c"]
    n = len(c)
    e5 = ema_series(c, 5)
    atr = atr_series(h, l, c, 14)
    rsi = rsi_series(c, 14)

    fr_arr = [0.0] * n
    jf, nf = 0, len(fund_ts)
    for i in range(n):
        while jf + 1 < nf and fund_ts[jf + 1] <= t[i]:
            jf += 1
        if nf > 0 and fund_ts[jf] <= t[i]:
            fr_arr[i] = fund_vals[jf]

    return {
        "kl": kl, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "e5": e5, "atr": atr, "rsi": rsi, "fr": fr_arr,
    }


def precompute_pairs_v2(precomp_1h, all_ts_1h):
    """Hitung Z-Score 48H + Rolling Correlation 48H secara Zero Look-Ahead."""
    pair_stats = {}
    for a, b in PAIRS_LIST:
        if a not in precomp_1h or b not in precomp_1h:
            continue
        pa, pb = precomp_1h[a], precomp_1h[b]
        ratios, ra_buf, rb_buf = [], [], []
        prev_ca, prev_cb = None, None
        s_map = {}
        for ts in all_ts_1h:
            ia, ib = pa["t_idx"].get(ts), pb["t_idx"].get(ts)
            if ia is None or ib is None:
                continue
            ca, cb = pa["kl"]["c"][ia], pb["kl"]["c"][ib]
            if ca > 0 and cb > 0:
                r = math.log(ca / cb)
                ratios.append(r)
                if prev_ca is not None and prev_cb is not None:
                    ra_buf.append(math.log(ca / prev_ca))
                    rb_buf.append(math.log(cb / prev_cb))
                prev_ca, prev_cb = ca, cb
                if len(ratios) >= 48 and len(ra_buf) >= 48:
                    win = ratios[-48:]
                    m = sum(win) / 48.0
                    sd = math.sqrt(sum((x - m) ** 2 for x in win) / 48.0)
                    z = ((r - m) / sd) if sd > 1e-12 else 0.0
                    corr = pearson_corr(ra_buf[-48:], rb_buf[-48:])
                    s_map[ts] = (z, corr)
        pair_stats[(a, b)] = s_map
    return pair_stats


# ==============================================================================
# SIMULATOR PERBAIKAN V2 (GRUP 1: 1H | GRUP 2: 5m)
# ==============================================================================
def run_sim_v2(precomp, pair_stats, specs, all_ts, start_ms, end_ms, sid):
    lo_i = bisect.bisect_left(all_ts, start_ms)
    hi_i = bisect.bisect_right(all_ts, end_ms)
    window_ts = all_ts[lo_i:hi_i]

    eq, peak, max_dd = INIT_CAP, INIT_CAP, 0.0
    max_sl, cur_sl = 0, 0
    open_pos = {}
    trades_log, ret_fracs = [], []

    def record_trade(pnl_usd):
        nonlocal eq, peak, max_dd, cur_sl, max_sl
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

    btc_pc = precomp.get("BTCUSDT")

    for idx_w, ts in enumerate(window_ts):
        # 1. KELOLA POSISI AKTIF
        if sid == "P1v2":
            for pk_key in list(open_pos.keys()):
                pos = open_pos[pk_key]
                a, b = pk_key
                ia, ib = precomp[a]["t_idx"].get(ts), precomp[b]["t_idx"].get(ts)
                if ia is None or ib is None:
                    continue
                pos["bars"] += 1
                st_now = pair_stats.get(pk_key, {}).get(ts)
                ca, cb = precomp[a]["kl"]["c"][ia], precomp[b]["kl"]["c"][ib]

                close_now = False
                if st_now is not None:
                    z_now, corr_now = st_now
                    if corr_now < 0.45:
                        close_now = True  # Korelasi putus -> cut lebih awal
                    elif pos["d"] == "SHORT_A_LONG_B" and (z_now <= 0.0 or z_now >= 3.8):
                        close_now = True
                    elif pos["d"] == "LONG_A_SHORT_B" and (z_now >= 0.0 or z_now <= -3.8):
                        close_now = True
                if pos["bars"] >= 48:
                    close_now = True

                if close_now:
                    ra = (ca - pos["ea"]) / pos["ea"]
                    rb = (cb - pos["eb"]) / pos["eb"]
                    if pos["d"] == "SHORT_A_LONG_B":
                        gross = (-pos["not_a"] * ra) + (pos["not_b"] * rb)
                    else:
                        gross = (pos["not_a"] * ra) + (-pos["not_b"] * rb)
                    tot_not = pos["not_a"] + pos["not_b"]
                    pnl_usd = gross - (tot_not * FEE_MAKER_PCT)
                    max_loss = -(tot_not / float(LEVERAGE))
                    record_trade(max(max_loss, pnl_usd))
                    del open_pos[pk_key]
        else:
            for sym in list(open_pos.keys()):
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None:
                    continue
                pos = open_pos[sym]
                pos["bars"] += 1
                h, l, c = pc["kl"]["h"][i], pc["kl"]["l"][i], pc["kl"]["c"][i]
                is_long = pos["d"] == "LONG"

                hit_sl = (l <= pos["sl"]) if is_long else (h >= pos["sl"])
                hit_tp = (not hit_sl) and ((h >= pos["tp"]) if is_long else (l <= pos["tp"]))
                hit_ts = (not hit_sl) and (not hit_tp) and (pos["bars"] >= pos["max_bars"])

                if hit_sl or hit_tp or hit_ts:
                    exit_px = pos["sl"] if hit_sl else (pos["tp"] if hit_tp else c)
                    fee_use = FEE_TAKER_PCT if (hit_sl or hit_ts) else FEE_MAKER_PCT
                    pnl_pct = ((exit_px - pos["entry"]) / pos["entry"]) if is_long else ((pos["entry"] - exit_px) / pos["entry"])
                    pnl_usd = (pos["notional"] * pnl_pct) - (pos["notional"] * fee_use)
                    used_margin = pos["notional"] / float(pos["lev"])
                    record_trade(max(-used_margin, pnl_usd))
                    del open_pos[sym]

        # 2. KAPASITAS SLOT + AUTO DD BRAKE
        base_slots = MAX_SLOTS_100 if eq >= 75.0 else (4 if eq >= 50.0 else (3 if eq >= 30.0 else 2))
        dd_now = (peak - eq) / peak if peak > 0 else 0.0
        risk_mult, allow_slots = 1.0, base_slots
        if dd_now >= 0.20:
            risk_mult, allow_slots = 0.35, 1
        elif dd_now >= 0.15:
            risk_mult, allow_slots = 0.50, min(base_slots, 2)
        elif dd_now >= 0.10:
            risk_mult = 0.70

        if eq < 2.0 or len(open_pos) >= allow_slots:
            continue

        # 3. SCAN ENTRY (ZERO LOOK-AHEAD: p = i - 1, ENTRY DI o[i])
        if sid == "P1v2":
            if idx_w == 0:
                continue
            prev_ts = window_ts[idx_w - 1]
            for a, b in PAIRS_LIST:
                if len(open_pos) >= allow_slots:
                    break
                if (a, b) in open_pos or (a, b) not in pair_stats:
                    continue
                st_prev = pair_stats[(a, b)].get(prev_ts)
                ia, ib = precomp[a]["t_idx"].get(ts), precomp[b]["t_idx"].get(ts)
                if st_prev is None or ia is None or ib is None or ia < 20 or ib < 20:
                    continue
                z_prev, corr_prev = st_prev
                if corr_prev < 0.75:
                    continue  # Filter Korelasi Dinamis >= 0.75

                d = "SHORT_A_LONG_B" if z_prev > 2.2 else ("LONG_A_SHORT_B" if z_prev < -2.2 else None)
                if not d:
                    continue
                atr_a, atr_b = precomp[a]["atr"][ia - 1], precomp[b]["atr"][ib - 1]
                ca_p, cb_p = precomp[a]["kl"]["c"][ia - 1], precomp[b]["kl"]["c"][ib - 1]
                if atr_a is None or atr_b is None or atr_a <= 0 or atr_b <= 0:
                    continue

                # Volatility-Weighted Sizing (invers ATR%)
                va, vb = atr_a / ca_p, atr_b / cb_p
                inv_a, inv_b = 1.0 / max(va, 1e-6), 1.0 / max(vb, 1e-6)
                wa, wb = inv_a / (inv_a + inv_b), inv_b / (inv_a + inv_b)
                tot_pair_not = (eq / float(base_slots)) * 0.90 * float(LEVERAGE) * risk_mult
                not_a, not_b = max(MIN_ORDER_USD, tot_pair_not * wa), max(MIN_ORDER_USD, tot_pair_not * wb)

                open_pos[(a, b)] = {
                    "d": d, "ea": precomp[a]["kl"]["o"][ia], "eb": precomp[b]["kl"]["o"][ib],
                    "not_a": not_a, "not_b": not_b, "bars": 0,
                }

        elif sid == "P2v2":
            # Funding Fade 1H + Konfirmasi Patah Momentum (Close menembus EMA 5) + TP 1.5 / SL 1.8 ATR
            cands = []
            for sym in TOP_10:
                if sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                fr, atr, e5 = pc["fr"][p], pc["atr"][p], pc["e5"][p]
                if atr is None or e5 is None or atr <= 1e-12:
                    continue
                o_p, c_p = pc["kl"]["o"][p], pc["kl"]["c"][p]
                rsi_prev = pc["rsi"][p - 1]

                d = None
                if fr >= 0.00035 and rsi_prev > 58.0 and c_p < e5 and c_p < o_p:
                    d = "SHORT"
                elif fr <= -0.00020 and rsi_prev < 42.0 and c_p > e5 and c_p > o_p:
                    d = "LONG"
                if d:
                    cands.append((abs(fr), sym, i, d, atr))

            cands.sort(key=lambda x: -x[0])
            for _, sym, i, d, atr in cands:
                if len(open_pos) >= allow_slots:
                    break
                entry = precomp[sym]["kl"]["o"][i]
                sl_dist = max(1.8 * atr, entry * 0.012)
                tp_dist = max(1.5 * atr, entry * 0.010)
                sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
                eff_lev = min(LEVERAGE, sp["max_lev"])
                max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
                coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
                if max_not < coin_min:
                    continue
                notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / max(sl_dist / entry, 0.005), max_not))
                open_pos[sym] = {
                    "d": d, "entry": entry,
                    "sl": (entry - sl_dist) if d == "LONG" else (entry + sl_dist),
                    "tp": (entry + tp_dist) if d == "LONG" else (entry - tp_dist),
                    "notional": notional, "lev": eff_lev, "bars": 0, "max_bars": 24,
                }

        elif sid in ("P3a", "P3b"):
            # Timeframe 5m: BTC Impulsif (>= 0.45% dalam 5 menit)
            if not btc_pc:
                continue
            bi = btc_pc["t_idx"].get(ts)
            if bi is None or bi < 2:
                continue
            bp = bi - 1
            btc_ret = (btc_pc["kl"]["c"][bp] - btc_pc["kl"]["o"][bp]) / max(btc_pc["kl"]["o"][bp], 1e-12)
            if abs(btc_ret) < 0.0045:
                continue
            btc_dir = "LONG" if btc_ret > 0 else "SHORT"
            cands = []
            for sym in TOP_10:
                if sym == "BTCUSDT" or sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                atr = pc["atr"][p]
                if atr is None or atr <= 1e-12:
                    continue
                alt_ret = (pc["kl"]["c"][p] - pc["kl"]["o"][p]) / max(pc["kl"]["o"][p], 1e-12)
                if sid == "P3a":
                    # Laggard Catch-Up (altcoin masih diam saat BTC meledak 5m)
                    lag = (btc_ret - alt_ret) if btc_dir == "LONG" else (alt_ret - btc_ret)
                    if lag >= 0.0025 and abs(alt_ret) < 0.0020:
                        cands.append((lag, sym, i, atr))
                else:
                    # Relative Strength Leader (altcoin terkuat yg searah BTC)
                    aligned = (alt_ret >= 0.8 * btc_ret) if btc_dir == "LONG" else (alt_ret <= 0.8 * btc_ret)
                    if aligned:
                        cands.append((abs(alt_ret), sym, i, atr))

            cands.sort(key=lambda x: -x[0])
            for _, sym, i, atr in cands[:2]:
                if len(open_pos) >= allow_slots:
                    break
                entry = precomp[sym]["kl"]["o"][i]
                sl_dist = max(1.5 * atr, entry * 0.005)
                tp_dist = max((1.2 if sid == "P3a" else 1.5) * atr, entry * 0.004)
                sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
                eff_lev = min(LEVERAGE, sp["max_lev"])
                max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
                coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
                if max_not < coin_min:
                    continue
                notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / max(sl_dist / entry, 0.003), max_not))
                open_pos[sym] = {
                    "d": btc_dir, "entry": entry,
                    "sl": (entry - sl_dist) if btc_dir == "LONG" else (entry + sl_dist),
                    "tp": (entry + tp_dist) if btc_dir == "LONG" else (entry - tp_dist),
                    "notional": notional, "lev": eff_lev, "bars": 0, "max_bars": 12,
                }

        elif sid == "P4v2":
            # Funding Settlement Fade 5m: tepat di 00:05, 08:05, 16:05 UTC (setelah candle 5m pertama konfirmasi balik)
            dt_u = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
            if not (dt_u.hour in (0, 8, 16) and dt_u.minute == 5):
                continue
            cands = []
            for sym in TOP_10:
                if sym not in precomp or sym in open_pos:
                    continue
                pc = precomp[sym]
                i = pc["t_idx"].get(ts)
                if i is None or i < 20:
                    continue
                p = i - 1
                fr, atr = pc["fr"][p], pc["atr"][p]
                if atr is None or atr <= 1e-12:
                    continue
                o_p, c_p = pc["kl"]["o"][p], pc["kl"]["c"][p]
                d = None
                if fr >= 0.00035 and c_p < o_p:
                    d = "SHORT"
                elif fr <= -0.00020 and c_p > o_p:
                    d = "LONG"
                if d:
                    cands.append((abs(fr), sym, i, d, atr))

            cands.sort(key=lambda x: -x[0])
            for _, sym, i, d, atr in cands:
                if len(open_pos) >= allow_slots:
                    break
                entry = precomp[sym]["kl"]["o"][i]
                sl_dist = max(1.5 * atr, entry * 0.005)
                tp_dist = max(1.2 * atr, entry * 0.004)
                sp = specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})
                eff_lev = min(LEVERAGE, sp["max_lev"])
                max_not = (eq / float(base_slots)) * 0.95 * float(eff_lev)
                coin_min = max(sp["min_notional"], sp["min_qty"] * entry)
                if max_not < coin_min:
                    continue
                notional = max(coin_min, min((eq * RISK_PCT * risk_mult) / max(sl_dist / entry, 0.003), max_not))
                open_pos[sym] = {
                    "d": d, "entry": entry,
                    "sl": (entry - sl_dist) if d == "LONG" else (entry + sl_dist),
                    "tp": (entry + tp_dist) if d == "LONG" else (entry - tp_dist),
                    "notional": notional, "lev": eff_lev, "bars": 0, "max_bars": 18,
                }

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


def eval_table(title, items, precomp, pair_stats, specs, all_ts, wf_days, roll_days):
    a_start, a_end = all_ts[0], all_ts[-1]
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2

    out = [
        f"### {title}",
        f"- **Rentang:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` | **WF:** per `{wf_days}H` | **Rolling:** `12x {roll_days}H`",
        "",
        "| Strategi Perbaikan V2 | Paruh 1 OOS | Paruh 2 IS | Full (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF | Roll 12x (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for it in items:
        sid = it["id"]
        r1 = run_sim_v2(precomp, pair_stats, specs, all_ts, a_start, mid_ms, sid)
        r2 = run_sim_v2(precomp, pair_stats, specs, all_ts, mid_ms, a_end, sid)
        rf = run_sim_v2(precomp, pair_stats, specs, all_ts, a_start, a_end, sid)

        n_q = max(1, int((a_end - a_start) // (wf_days * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * wf_days * day_ms
            qe = min(a_end, qs + wf_days * day_ms)
            if run_sim_v2(precomp, pair_stats, specs, all_ts, qs, qe, sid)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (a_end - roll_days * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + roll_days * day_ms)
            rr = run_sim_v2(precomp, pair_stats, specs, all_ts, rs, re, sid)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        out.append(
            f"| **{it['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_q}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )
    return out


def main():
    end_ms = int(time.time() * 1000)
    start_1h = end_ms - DAYS_1H * 86_400_000
    start_5m = end_ms - DAYS_5M * 86_400_000
    print(f"🧪 BACKTEST PERBAIKAN PARADIGMA V2 (1H: {DAYS_1H}H | 5m: {DAYS_5M}H | Modal ${INIT_CAP:.2f})...")

    specs = fetch_specs(TOP_10)
    precomp_1h, precomp_5m = {}, {}

    for sym in TOP_10:
        print(f"  ⬇️ Fetch Funding + 1H ({DAYS_1H}H) + 5m ({DAYS_5M}H) {sym}...")
        fts, fvals = fetch_funding_history(sym, start_1h - 30 * 86_400_000, end_ms)
        k1 = fetch_klines(sym, 60, start_1h - 100 * 3_600_000, end_ms, max_pages=25)
        k5 = fetch_klines(sym, 5, start_5m - 100 * 300_000, end_ms, max_pages=35)
        if k1:
            precomp_1h[sym] = precompute_tf(k1, fts, fvals)
        if k5:
            precomp_5m[sym] = precompute_tf(k5, fts, fvals)

    all_ts_1h = sorted({ts for pc in precomp_1h.values() for ts in pc["kl"]["t"] if ts >= start_1h})
    all_ts_5m = sorted({ts for pc in precomp_5m.values() for ts in pc["kl"]["t"] if ts >= start_5m})
    if not all_ts_1h or not all_ts_5m:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    print("  📐 Menghitung Z-Score & Rolling Correlation 48H (6 Pasangan)...")
    pair_stats = precompute_pairs_v2(precomp_1h, all_ts_1h)

    g1_items = [
        {"id": "P1v2", "label": "P1v2. Pairs Trading (Corr>=0.75 + ATR Vol-Weight)"},
        {"id": "P2v2", "label": "P2v2. Funding Fade (Break EMA5 + TP 1.5 / SL 1.8 ATR)"},
    ]
    g2_items = [
        {"id": "P3a",  "label": "P3a. BTC Lead-Lag 5m (Tangkap Altcoin Tertinggal)"},
        {"id": "P3b",  "label": "P3b. BTC Impulse 5m (Altcoin Relative Strength Leader)"},
        {"id": "P4v2", "label": "P4v2. Funding Settlement 5m (Konfirmasi 00:05/08:05/16:05 UTC)"},
    ]

    lines = [
        "## 🔧 HASIL BACKTEST PERBAIKAN PARADIGMA V2 (4 METODE UJI • MODAL $100)",
        f"- **Modal Awal:** `${INIT_CAP:.2f}` | **Pool:** `10 Koin` | **Lev:** `{LEVERAGE}x` | **Risk:** `4%` | **Max Slot:** `{MAX_SLOTS_100}` (Auto DD Brake)",
        "", "---",
    ]
    lines += eval_table(f"1. GRUP 1H ({DAYS_1H} Hari / 2 Tahun) — Perbaikan P1 & P2", g1_items, precomp_1h, pair_stats, specs, all_ts_1h, wf_days=90, roll_days=360)
    lines += ["", "---"]
    lines += eval_table(f"2. GRUP 5m ({DAYS_5M} Hari • Anti-HFT) — P3 & P4 Eksekusi Cepat", g2_items, precomp_5m, {}, specs, all_ts_5m, wf_days=15, roll_days=30)

    report = "\n".join(lines)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
