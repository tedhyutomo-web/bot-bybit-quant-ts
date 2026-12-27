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
# TURNAMEN 5 PARADIGMA BARU HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL $100)
# ==============================================================================
# Menguji 5 pendekatan non-konvensional (berbeda sumber data & mekanisme):
#   P1. Statistical Arbitrage / Pairs Trading (Market-Neutral 6 Pasangan Koin)
#   P2. Derivatives Microstructure (Anomali Funding Rate Bybit V5)
#   P3. Cross-Sectional Lead-Lag (BTC Impulsif -> Tangkap Altcoin Tertinggal)
#   P4. Time-of-Day Seasonality (Efek Funding Settlement 00/08/16 UTC)
#   P5. Regime-Gated Micro-Grid (Panen Fluktuasi saat ADX 4H < 20 + Circuit Breaker)
#
# 4 Metode Validasi Penuh (720 Hari / 2 Tahun):
#   1. OOS vs IS      : Thn 1 vs Thn 2 vs Full 2Thn
#   2. Walk-Forward   : Per Kuartal (90 Hari)
#   3. Rolling 12 Bln : 12 Titik Start x 360 Hari (Pos / Med / WorstDD)
#   4. Monte Carlo    : 2.000x (Order Shuffle + Bootstrap 1Thn + P5 + DD>=50%)
# ==============================================================================

BYBIT_BASE = os.getenv("BYBIT_API_BASE", "https://api.bybit.com").rstrip("/")
RELAY_SECRET = os.getenv("RELAY_SECRET", "").strip()
TEST_DAYS = int(os.getenv("PARADIGM_DAYS", "720"))
MC_RUNS = int(os.getenv("MC_RUNS", "2000"))

INIT_CAP = 100.00
RISK_PCT = 0.04
LEVERAGE = 5
MAX_SLOTS_100 = 5
MIN_ORDER_USD = 5.0
FEE_MAKER_PCT = 0.0004   # 0.04% round-trip (PostOnly)
FEE_TAKER_PCT = 0.0011   # 0.11% round-trip (Market)

TOP_10 = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "SUIUSDT", "BNBUSDT"]
PAIRS_LIST = [
    ("ETHUSDT", "BTCUSDT"),
    ("SOLUSDT", "ETHUSDT"),
    ("AVAXUSDT", "SOLUSDT"),
    ("LINKUSDT", "ETHUSDT"),
    ("NEARUSDT", "SOLUSDT"),
    ("ADAUSDT", "XRPUSDT"),
]

STRATEGIES = [
    {"id": "P1", "label": "P1. Pairs Trading / Stat-Arb (Market-Neutral 6 Pairs)"},
    {"id": "P2", "label": "P2. Funding Rate Anomaly Fade (Derivatives Bybit)"},
    {"id": "P3", "label": "P3. Cross-Sectional BTC Lead-Lag (Altcoin Catch-Up)"},
    {"id": "P4", "label": "P4. Session Seasonality (Funding Settlement 00/08/16 UTC)"},
    {"id": "P5", "label": "P5. Regime-Gated Micro-Grid (ADX 4H<20 + Circuit Breaker)"},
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
    h = {"Accept": "application/json", "User-Agent": "Apex5Paradigms/1.0"}
    if RELAY_SECRET:
        h["x-relay-secret"] = RELAY_SECRET
    return h


def api_get(path, params=None):
    qs = urllib.parse.urlencode(params or {})
    url = f"{BYBIT_BASE}{path}" + (f"?{qs}" if qs else "")
    err = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers=_headers(), method="GET")
            with urllib.request.urlopen(req, timeout=20) as resp:
                j = json.loads(resp.read().decode())
            if j.get("retCode") == 0:
                return j.get("result", {})
            err = j.get("retMsg")
        except Exception as e:
            err = e
        time.sleep(1.0 * (attempt + 1))
    # Data bolong membuat hasil backtest palsu, jadi hentikan.
    raise SystemExit(f"Gagal GET {path}: {err}")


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


def fetch_klines(symbol, interval_min, start_ms, end_ms):
    all_rows = {}
    cur_end = end_ms
    step_ms = interval_min * 60 * 1000
    for _ in range(25):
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
        time.sleep(0.03)

    now_ms = int(time.time() * 1000)
    rows = [all_rows[k] for k in sorted(all_rows) if k + step_ms <= now_ms]  # hanya candle tertutup
    if len(rows) < 500:
        return None
    return {
        "t": [x[0] for x in rows], "o": [x[1] for x in rows],
        "h": [x[2] for x in rows], "l": [x[3] for x in rows], "c": [x[4] for x in rows],
    }


def fetch_funding_history(symbol, start_ms, end_ms):
    """Ambil riwayat Funding Rate 8-jam Bybit V5 untuk 2 tahun."""
    all_f = {}
    cur_end = end_ms
    for _ in range(60):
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
        time.sleep(0.03)
    ts_sorted = sorted(all_f.keys())
    return ts_sorted, [all_f[t] for t in ts_sorted]


# ==============================================================================
# INDIKATOR DASAR (ATR, ADX, RSI)
# ==============================================================================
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


def adx_series(h, l, c, period=14):
    n = len(c)
    adx_o = [25.0] * n
    if n < period * 2 + 2:
        return adx_o
    tr_s, pdm_s, mdm_s = [], [], []
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm_s.append(up if (up > dn and up > 0) else 0.0)
        mdm_s.append(dn if (dn > up and dn > 0) else 0.0)
        tr_s.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    sm_tr, sm_p, sm_m = wilder_rma(tr_s, period), wilder_rma(pdm_s, period), wilder_rma(mdm_s, period)
    dx_vals, dx_idx = [], []
    for i, (tv, pv, mv) in enumerate(zip(sm_tr, sm_p, sm_m)):
        if tv is None or tv <= 1e-12:
            continue
        pdi, mdi = 100.0 * pv / tv, 100.0 * mv / tv
        den = pdi + mdi
        dx_vals.append(100.0 * abs(pdi - mdi) / den if den > 1e-12 else 0.0)
        dx_idx.append(i + 1)
    adx_s = wilder_rma(dx_vals, period)
    for idx, val in zip(dx_idx, adx_s):
        if val is not None:
            adx_o[idx] = val
    return adx_o


def precompute_coin(k1, k4, fund_ts, fund_vals):
    t, o, h, l, c = k1["t"], k1["o"], k1["h"], k1["l"], k1["c"]
    n = len(c)
    atr = atr_series(h, l, c, 14)
    rsi = rsi_series(c, 14)

    # ADX 4H dipetakan Zero Look-Ahead ke 1H
    t4 = k4["t"]
    adx4_raw = adx_series(k4["h"], k4["l"], k4["c"], 14)
    adx4 = [25.0] * n
    j4 = 0
    for i in range(n):
        while j4 + 1 < len(t4) and t4[j4 + 1] + 14_400_000 <= t[i] + 3_600_000:
            j4 += 1
        adx4[i] = adx4_raw[j4]

    # Funding Rate terbaru sebelum atau tepat di timestamp 1H
    fr_1h = [0.0] * n
    jf = 0
    nf = len(fund_ts)
    for i in range(n):
        while jf + 1 < nf and fund_ts[jf + 1] <= t[i]:
            jf += 1
        if nf > 0 and fund_ts[jf] <= t[i]:
            fr_1h[i] = fund_vals[jf]

    return {
        "kl": k1, "t_idx": {ts: idx for idx, ts in enumerate(t)},
        "atr": atr, "rsi": rsi, "adx4": adx4, "fr": fr_1h,
        "fund": dict(zip(fund_ts, fund_vals)),
    }


def precompute_pairs(precomp, all_ts):
    """Hitung Z-Score log-ratio 48H untuk 6 pasangan koin secara Zero Look-Ahead."""
    pair_z = {}
    for a, b in PAIRS_LIST:
        if a not in precomp or b not in precomp:
            continue
        pa, pb = precomp[a], precomp[b]
        ratios = []
        z_map = {}
        for ts in all_ts:
            ia, ib = pa["t_idx"].get(ts), pb["t_idx"].get(ts)
            if ia is None or ib is None:
                continue
            ca, cb = pa["kl"]["c"][ia], pb["kl"]["c"][ib]
            if ca > 0 and cb > 0:
                r = math.log(ca / cb)
                ratios.append(r)
                if len(ratios) >= 48:
                    win = ratios[-48:]
                    m = sum(win) / 48.0
                    sd = math.sqrt(sum((x - m) ** 2 for x in win) / 48.0)
                    z_map[ts] = ((r - m) / sd) if sd > 1e-12 else 0.0
        pair_z[(a, b)] = z_map
    return pair_z


# ==============================================================================
# SIMULATOR (urutan per candle: entry di OPEN -> kelola di candle yang sama)
# ==============================================================================
FEE_M = FEE_MAKER_PCT / 2.0   # per sisi
FEE_T = FEE_TAKER_PCT / 2.0   # per sisi
SLIP = 0.0002                 # asumsi slippage per order taker
HOUR = 3_600_000
BRAKE_ON = True      # rem drawdown & pengurangan slot
FUNDING_ON = True


def run_sim_paradigm(precomp, pair_z, specs, all_ts, start_ms, end_ms, pid):
    window_ts = all_ts[bisect.bisect_left(all_ts, start_ms):bisect.bisect_right(all_ts, end_ms)]
    st = {"cash": INIT_CAP, "peak": INIT_CAP, "dd": 0.0, "mtm": INIT_CAP, "cur_sl": 0, "max_sl": 0}
    open_pos, blocked = {}, set()
    trades_log, ret_fracs = [], []
    max_hold = {"P2": 24, "P3": 12, "P4": 8}.get(pid, 0)

    def bar(sym, ts):
        pc = precomp[sym]
        i = pc["t_idx"].get(ts)
        if i is None:
            return None
        k = pc["kl"]
        return i, k["o"][i], k["h"][i], k["l"][i], k["c"][i]

    def spec(sym):
        return specs.get(sym, {"min_qty": 0.0, "min_notional": MIN_ORDER_USD, "max_lev": 25})

    def min_not(sym, px):
        sp = spec(sym)
        return max(MIN_ORDER_USD, sp["min_notional"], sp["min_qty"] * px)

    def close_trade(key, pnl):
        # pnl = hasil bersih seluruh posisi (termasuk fee & funding)
        pos = open_pos.pop(key)
        if pid == "P5" and pnl == 0 and pos["acc"] == 0:
            return   # grid tanpa satu pun transaksi bukan trade
        total = pnl + pos["acc"]
        ret_fracs.append(max(-0.95, total / max(0.01, st["cash"])))
        st["cash"] = max(0.01, st["cash"] + total)
        trades_log.append(total)
        st["cur_sl"] = 0 if total > 0 else st["cur_sl"] + 1
        st["max_sl"] = max(st["max_sl"], st["cur_sl"])

    def funding(pos, sym, ts, signed_notional):
        rate = precomp[sym]["fund"].get(ts)
        if FUNDING_ON and rate is not None and ts > pos["ts"]:
            pos["acc"] -= rate * signed_notional   # long bayar jika rate positif

    def grid_fill(pos, level):
        px = pos["center"] + level * pos["step"]
        side = 1 if level < pos["level"] else -1   # harga turun = beli
        lots = pos["lots"]
        if lots and lots[-1][1] * side < 0:        # tutup lot terakhir
            epx, q = lots[-1]
            if q * (px - epx) > 1e-9:             # tutup hanya jika sudah untung 1 step
                lots.pop()
                pos["acc"] += q * (px - epx) - abs(q) * px * FEE_M
        elif len(lots) < 3:                        # buka lot baru
            q = side * pos["lot_not"] / px
            lots.append((px, q))
            pos["acc"] -= abs(q) * px * FEE_M
        pos["level"] = level

    def grid_walk(pos, price):
        # isi semua garis yang dilewati sampai 'price'
        while price <= pos["center"] + (pos["level"] - 1) * pos["step"]:
            grid_fill(pos, pos["level"] - 1)
        while price >= pos["center"] + (pos["level"] + 1) * pos["step"]:
            grid_fill(pos, pos["level"] + 1)

    def grid_close(key, px):
        lots = open_pos[key]["lots"]
        close_trade(key, sum(q * (px - e) - abs(q) * px * (FEE_T + SLIP) for e, q in lots))

    def manage(ts):
        for key in list(open_pos):
            pos = open_pos[key]
            if pid == "P1":
                a, b = key
                ba, bb = bar(a, ts), bar(b, ts)
                if ba is None or bb is None:
                    continue
                pos["bars"] += 1
                sign = 1 if pos["d"] == "LONG_A_SHORT_B" else -1
                funding(pos, a, ts, sign * pos["leg"])
                funding(pos, b, ts, -sign * pos["leg"])
                z = pair_z.get(key, {}).get(ts)
                stop = z is not None and abs(z) >= 4.0
                if stop or (z is not None and sign * z >= 0.0) or pos["bars"] >= 72:
                    ra = ba[4] / pos["ea"] - 1.0
                    rb = bb[4] / pos["eb"] - 1.0
                    if stop:
                        blocked.add(key)   # jangan langsung masuk lagi
                    close_trade(key, pos["leg"] * sign * (ra - rb) - 2.0 * pos["leg"] * (FEE_T + SLIP))
                continue

            br = bar(key, ts)
            if br is None:
                continue
            i, o, h, l, c = br
            pos["bars"] += 1

            if pid == "P5":
                funding(pos, key, ts, sum(q for _, q in pos["lots"]) * o)
                lo, hi = pos["center"] - pos["brk"], pos["center"] + pos["brk"]
                # perkiraan jalur harga di dalam candle: hijau O-L-H-C, merah O-H-L-C
                for point in ((l, h, c) if c >= o else (h, l, c)):
                    if point <= lo or point >= hi:
                        px = min(o, lo) if point <= lo else max(o, hi)
                        grid_walk(pos, px)
                        grid_close(key, px)
                        break
                    grid_walk(pos, point)
                else:
                    if precomp[key]["adx4"][i] >= 25.0 or pos["bars"] >= 96:
                        grid_close(key, c)
                continue

            sign = 1 if pos["d"] == "LONG" else -1
            funding(pos, key, ts, sign * pos["notional"])
            hit_sl = l <= pos["sl"] if sign > 0 else h >= pos["sl"]
            hit_tp = not hit_sl and (h >= pos["tp"] if sign > 0 else l <= pos["tp"])
            if not (hit_sl or hit_tp or pos["bars"] >= max_hold):
                continue
            if hit_sl:     # gap: terisi di harga lebih buruk
                px, cost = (min(o, pos["sl"]) if sign > 0 else max(o, pos["sl"])), FEE_T + SLIP
            elif hit_tp:
                px, cost = pos["tp"], FEE_M
            else:
                px, cost = c, FEE_T + SLIP
            pnl = pos["notional"] * sign * (px / pos["entry"] - 1.0) - pos["notional"] * cost
            close_trade(key, max(-pos["notional"] / pos["lev"], pnl))

    def mark(ts):
        total = st["cash"]
        for key, pos in open_pos.items():
            total += pos["acc"]
            if pid == "P1":
                a, b = key
                ba, bb = bar(a, ts), bar(b, ts)
                if ba and bb:
                    sign = 1 if pos["d"] == "LONG_A_SHORT_B" else -1
                    total += pos["leg"] * sign * ((ba[4] / pos["ea"]) - (bb[4] / pos["eb"]))
                continue
            br = bar(key, ts)
            if br is None:
                continue
            if pid == "P5":
                total += sum(q * (br[4] - e) for e, q in pos["lots"])
            else:
                sign = 1 if pos["d"] == "LONG" else -1
                total += pos["notional"] * sign * (br[4] / pos["entry"] - 1.0)
        return total

    def enter(idx_w, ts):
        eq = max(0.01, st["mtm"])
        base = MAX_SLOTS_100 if eq >= 75 or not BRAKE_ON else (4 if eq >= 50 else (3 if eq >= 30 else 2))
        dd_now = (st["peak"] - eq) / st["peak"] if BRAKE_ON else 0.0
        mult, slots = 1.0, base
        if dd_now >= 0.20:
            mult, slots = 0.35, 1
        elif dd_now >= 0.15:
            mult, slots = 0.50, min(base, 2)
        elif dd_now >= 0.10:
            mult = 0.70
        if eq < 2.0 or len(open_pos) >= slots:
            return

        if pid == "P1":
            if idx_w == 0:
                return
            prev = window_ts[idx_w - 1]
            for a, b in PAIRS_LIST:
                z = pair_z.get((a, b), {}).get(prev)
                if z is None:
                    continue
                if abs(z) <= 2.2:
                    blocked.discard((a, b))
                    continue
                ba, bb = bar(a, ts), bar(b, ts)
                if len(open_pos) >= slots or (a, b) in open_pos or (a, b) in blocked or not ba or not bb:
                    continue
                leg = (eq / base) * 0.45 * LEVERAGE * mult
                if leg < max(min_not(a, ba[1]), min_not(b, bb[1])):
                    continue
                open_pos[(a, b)] = {"d": "SHORT_A_LONG_B" if z > 0 else "LONG_A_SHORT_B",
                                    "ea": ba[1], "eb": bb[1], "leg": leg, "bars": 0, "ts": ts,
                                    "acc": 0.0}
            return

        btc_ret = 0.0
        if pid == "P3":
            br = bar("BTCUSDT", ts) if "BTCUSDT" in precomp else None
            if not br or br[0] < 2:
                return
            k = precomp["BTCUSDT"]["kl"]
            btc_ret = k["c"][br[0] - 1] / k["o"][br[0] - 1] - 1.0
            if abs(btc_ret) < 0.012:
                return
        if pid == "P4" and datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).hour not in (0, 8, 16):
            return

        cands = []
        for sym in TOP_10:
            if sym not in precomp or sym in open_pos:
                continue
            br = bar(sym, ts)
            if not br or br[0] < 20:
                continue
            i, p, pc = br[0], br[0] - 1, precomp[sym]
            atr = pc["atr"][p]
            if atr is None or atr <= 1e-12:
                continue
            fr = pc["fr"][i]   # funding yang sudah diketahui saat open candle i
            d, score = None, abs(fr)
            if pid == "P2":
                d = "SHORT" if fr >= 0.00035 and pc["rsi"][p] > 60 else ("LONG" if fr <= -0.0002 and pc["rsi"][p] < 40 else None)
            elif pid == "P3" and sym != "BTCUSDT":
                ret = pc["kl"]["c"][p] / pc["kl"]["o"][p] - 1.0
                s = 1 if btc_ret > 0 else -1
                score = s * (btc_ret - ret)
                if score >= 0.008 and s * ret < 0.004:
                    d = "LONG" if s > 0 else "SHORT"
            elif pid == "P4":
                d = "SHORT" if fr >= 0.00025 else ("LONG" if fr <= -0.0002 else None)
            elif pid == "P5" and pc["adx4"][p] < 20.0:
                d, score = "GRID", 0.0
            if d:
                cands.append((score, sym, br[1], d, atr))
        cands.sort(key=lambda x: -x[0])

        for _, sym, px, d, atr in (cands[:2] if pid == "P3" else cands):
            if len(open_pos) >= slots:
                break
            lev = min(LEVERAGE, spec(sym)["max_lev"])
            max_not = (eq / base) * 0.95 * lev
            if pid == "P5":
                lot = max_not * mult / 3.0
                if lot < min_not(sym, px):
                    continue
                open_pos[sym] = {"center": px, "step": 0.5 * atr, "brk": 2.2 * atr, "lot_not": lot,
                                 "lots": [], "level": 0, "bars": 0, "ts": ts, "acc": 0.0}
                continue
            sl_m, tp_m, sl_min, tp_min = (2.5, 1.2, 0.015, 0.008) if pid == "P2" else (2.2, 1.0, 0.012, 0.006)
            sl_dist, tp_dist = max(sl_m * atr, px * sl_min), max(tp_m * atr, px * tp_min)
            notional = min(eq * RISK_PCT * mult / (sl_dist / px), max_not)
            if notional < min_not(sym, px):   # jangan paksa naik ke min order
                continue
            s = 1 if d == "LONG" else -1
            open_pos[sym] = {"d": d, "entry": px * (1 + s * SLIP), "sl": px - s * sl_dist,
                             "tp": px + s * tp_dist, "notional": notional, "lev": lev, "bars": 0,
                             "ts": ts, "acc": -notional * FEE_T}

    def update_dd():
        st["peak"] = max(st["peak"], st["mtm"])
        st["dd"] = max(st["dd"], (st["peak"] - st["mtm"]) / st["peak"] * 100.0)

    for idx_w, ts in enumerate(window_ts):
        enter(idx_w, ts)
        manage(ts)
        st["mtm"] = mark(ts)   # drawdown termasuk rugi yang masih mengambang
        update_dd()

    # tutup paksa semua posisi tersisa supaya rugi mengambang tidak hilang
    for key in list(open_pos):
        pos = open_pos[key]
        if pid == "P1":
            a, b = key
            ca = precomp[a]["kl"]["c"][bisect.bisect_right(precomp[a]["kl"]["t"], window_ts[-1]) - 1]
            cb = precomp[b]["kl"]["c"][bisect.bisect_right(precomp[b]["kl"]["t"], window_ts[-1]) - 1]
            sign = 1 if pos["d"] == "LONG_A_SHORT_B" else -1
            close_trade(key, pos["leg"] * sign * (ca / pos["ea"] - cb / pos["eb"]) - 2 * pos["leg"] * (FEE_T + SLIP))
            continue
        k = precomp[key]["kl"]
        c = k["c"][bisect.bisect_right(k["t"], window_ts[-1]) - 1]
        if pid == "P5":
            grid_close(key, c)
        else:
            sign = 1 if pos["d"] == "LONG" else -1
            close_trade(key, pos["notional"] * (sign * (c / pos["entry"] - 1.0) - FEE_T - SLIP))
    st["mtm"] = st["cash"]
    update_dd()

    eq = st["cash"]
    tot = len(trades_log)
    wins = [x for x in trades_log if x > 0]
    losses = [x for x in trades_log if x <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    weeks = max(1.0 / 7.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))
    return {
        "tot": tot, "trd_wk": tot / weeks, "wr": len(wins) / tot * 100.0 if tot else 0.0,
        "pf": gw / gl if gl > 0 else (99.0 if gw > 0 else 0.0),
        "avg_pnl": sum(trades_log) / tot if tot else 0.0,
        "avg_w": gw / len(wins) if wins else 0.0, "avg_l": gl / len(losses) if losses else 0.0,
        "max_sl": st["max_sl"], "max_dd": st["dd"], "eq": eq,
        "growth": (eq - INIT_CAP) / INIT_CAP * 100.0, "ret_fracs": ret_fracs,
    }


def run_diagnosis(precomp, pair_z, specs, all_ts, a_start, mid_ms, a_end):
    """Pisahkan pengaruh sinyal, biaya, dan rem drawdown (P1-P4)."""
    global FEE_M, FEE_T, SLIP, FUNDING_ON, BRAKE_ON
    normal = (FEE_M, FEE_T, SLIP)
    modes = [("A. Normal", True, True), ("B. Tanpa rem", True, False),
             ("C. Tanpa biaya", False, True), ("D. Tanpa biaya & rem", False, False)]
    out = ["", "## Diagnosis (hanya untuk mencari penyebab, BUKAN hasil yang bisa dicapai)",
           "Tanpa biaya = tanpa fee, slippage, dan funding.", "",
           "| Strategi | Mode | Thn 1 | Thn 2 | Full | Trd | WR | PF |",
           "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    try:
        for pid in ("P1", "P2", "P3", "P4"):
            for name, cost, brake in modes:
                FEE_M, FEE_T, SLIP = normal if cost else (0.0, 0.0, 0.0)
                FUNDING_ON, BRAKE_ON = cost, brake
                r1, r2, rf = [run_sim_paradigm(precomp, pair_z, specs, all_ts, s, e, pid)
                              for s, e in ((a_start, mid_ms), (mid_ms, a_end), (a_start, a_end))]
                out.append(f"| {pid} | {name} | {r1['growth']:+.1f}% | {r2['growth']:+.1f}% | "
                           f"{rf['growth']:+.1f}% | {rf['tot']} | {rf['wr']:.1f}% | {rf['pf']:.2f} |")
    finally:
        FEE_M, FEE_T, SLIP = normal
        FUNDING_ON, BRAKE_ON = True, True
    return "\n".join(out)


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

    k1y = max(1, n // 2)
    bt_gs = []
    for _ in range(n_runs):
        seq = rng.choices(ret_fracs, k=k1y)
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
    start_ms = end_ms - TEST_DAYS * 86_400_000
    print(f"🧪 TURNAMEN 5 PARADIGMA BARU HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL ${INIT_CAP:.2f})...")

    specs = fetch_specs(TOP_10)
    precomp = {}
    for sym in TOP_10:
        print(f"  ⬇️ Fetch 1H, 4H & Funding History {sym}...")
        k1 = fetch_klines(sym, 60, start_ms - 100 * 3_600_000, end_ms)
        k4 = fetch_klines(sym, 240, start_ms - 100 * 14_400_000, end_ms)
        fts, fvals = fetch_funding_history(sym, start_ms - 30 * 86_400_000, end_ms)
        if k1 and k4:
            precomp[sym] = precompute_coin(k1, k4, fts, fvals)

    all_ts = sorted({ts for pc in precomp.values() for ts in pc["kl"]["t"] if ts >= start_ms})
    if not all_ts:
        raise SystemExit("❌ Gagal mengambil data Bybit.")

    print("  📐 Menghitung Z-Score Pairs Trading (6 Pasangan)...")
    pair_z = precompute_pairs(precomp, all_ts)

    a_start, a_end = all_ts[0], all_ts[-1]
    day_ms = 86_400_000
    mid_ms = a_start + (a_end - a_start) // 2

    lines = [
        "## 🏆 HASIL TURNAMEN 5 PARADIGMA BARU HIGH-WR (2 TAHUN • 4 METODE UJI • MODAL $100)",
        f"- **Rentang Data:** `{fmt_date(a_start)}` s/d `{fmt_date(a_end)}` (`{TEST_DAYS}` Hari) | **Pool:** `10 Koin` | **Lev:** `{LEVERAGE}x` | **Risk:** `4%` | **Max Slot:** `{MAX_SLOTS_100}`",
        "",
        "| Paradigma Baru | Thn 1 | Thn 2 | Full 2Thn (Saldo / Growth) | Trd (Trd/Mgg) | Avg PnL/Trd (W / L) | WR / PF / MaxSL / DD | WF 90H | Roll 12B (Pos / Med / WorstDD) | MC 2000x (Prob / P5 / Med / DD95 / DD>=50%) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for st in STRATEGIES:
        pid = st["id"]
        r1 = run_sim_paradigm(precomp, pair_z, specs, all_ts, a_start, mid_ms, pid)
        r2 = run_sim_paradigm(precomp, pair_z, specs, all_ts, mid_ms, a_end, pid)
        rf = run_sim_paradigm(precomp, pair_z, specs, all_ts, a_start, a_end, pid)

        n_q = max(1, int((a_end - a_start) // (90 * day_ms)))
        wf_pos = 0
        for q in range(n_q):
            qs = a_start + q * 90 * day_ms
            qe = min(a_end, qs + 90 * day_ms)
            if run_sim_paradigm(precomp, pair_z, specs, all_ts, qs, qe, pid)["growth"] > 0:
                wf_pos += 1

        span_roll = max(1, (a_end - 360 * day_ms) - a_start)
        r_gs, r_dds = [], []
        for k in range(12):
            rs = a_start + int(span_roll * k / 11.0)
            re = min(a_end, rs + 360 * day_ms)
            rr = run_sim_paradigm(precomp, pair_z, specs, all_ts, rs, re, pid)
            r_gs.append(rr["growth"])
            r_dds.append(rr["max_dd"])
        r_gs.sort()
        r_pos = sum(1 for g in r_gs if g > 0)
        r_med = percentile(r_gs, 50)
        r_wdd = max(r_dds) if r_dds else 0.0

        mc = run_mc_full(rf["ret_fracs"], n_runs=MC_RUNS)
        lines.append(
            f"| **{st['label']}** | `{r1['growth']:+.1f}%` | `{r2['growth']:+.1f}%` | "
            f"**${rf['eq']:.2f} ({rf['growth']:+.1f}%)** | "
            f"{rf['tot']} (`{rf['trd_wk']:.2f}/mgg`) | "
            f"**`${rf['avg_pnl']:+.2f}`** (`+${rf['avg_w']:.2f} / -${rf['avg_l']:.2f}`) | "
            f"**{rf['wr']:.1f}%** / PF {rf['pf']:.2f} / {rf['max_sl']}x / -{rf['max_dd']:.1f}% | "
            f"`{wf_pos}/{n_q}` | `{r_pos}/12` / `{r_med:+.1f}%` / `-{r_wdd:.1f}%` | "
            f"`{mc['bt_prob']:.1f}%` / `{mc['bt_p5']:+.1f}%` / `{mc['bt_med']:+.1f}%` / `-{mc['sh_dd95']:.1f}%` / `{mc['sh_dd50']:.1f}%` |"
        )

    lines.append("\nCatatan: hasil P5 (grid) pada candle 1H TIDAK andal; uji ulang dengan data 1 menit.")
    report = "\n".join(lines)
    report += "\n" + run_diagnosis(precomp, pair_z, specs, all_ts, a_start, mid_ms, a_end)
    print("\n" + report)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report + "\n")


if __name__ == "__main__":
    main()
